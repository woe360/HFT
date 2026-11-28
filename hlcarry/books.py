"""Several paper strategy books side by side on the same live data (A/B testing).

  [[paper.books]]  name / strategy ("carry" | "xvenue") / entry_mode / capital / params / limits

Each book has its own capital, files (data/paper/books/<name>/state.json, events.jsonl,
equity.jsonl, daily.json) and limits, and goes through the same risk layer and kill
switch: the KILL file stops every book. One scan per interval is shared by all carry
books, so they decide on identical data.
"""
from __future__ import annotations

import copy
import logging
import shutil
import signal
import time
from pathlib import Path

from .api import InfoClient

log = logging.getLogger("books")

DEFAULT_BOOKS = [
    {"name": "carry-taker", "strategy": "carry", "entry_mode": "taker"},
    {"name": "carry-maker", "strategy": "carry", "entry_mode": "maker_with_fallback"},
    {"name": "xvenue-paper", "strategy": "xvenue"},
]
LEGACY_FILES = ("state.json", "events.jsonl", "equity.jsonl", "daily.json")


def paper_root(cfg: dict) -> Path:
    return Path(cfg.get("paper", {}).get("state_dir", "data/paper"))


def builtin_specs(cfg: dict) -> list[dict]:
    return cfg.get("paper", {}).get("books") or DEFAULT_BOOKS


_SPEC_CACHE: dict[str, tuple[float, list[dict]]] = {}


def paused_names(root: str | Path = ".") -> set[str]:
    import json
    try:
        return set(json.loads((Path(root) / "config" / "strategies" / "_paused.json").read_text()))
    except (OSError, ValueError):
        return set()


def set_paused(name: str, paused: bool, root: str | Path = ".") -> None:
    import json
    p = Path(root) / "config" / "strategies" / "_paused.json"
    names = paused_names(root)
    (names.add if paused else names.discard)(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(sorted(names)))
    _SPEC_CACHE.clear()


def removed_books(root: str | Path = ".") -> dict[str, dict]:
    """Books the owner removed: {name: {"ts", "archive", "spec_file"}} in config/strategies/_removed.json.
    They stay out of the book list across restarts until restored."""
    import json
    try:
        d = json.loads((Path(root) / "config" / "strategies" / "_removed.json").read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def set_removed(name: str, info: dict | None, root: str | Path = ".") -> None:
    import json
    p = Path(root) / "config" / "strategies" / "_removed.json"
    d = removed_books(root)
    if info is None:
        d.pop(name, None)
    else:
        d[name] = info
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(p)
    _SPEC_CACHE.clear()


def book_specs(cfg: dict, root: str | Path = ".") -> list[dict]:
    key = f"{Path(root).resolve()}|{id(cfg)}|{repr(builtin_specs(cfg))}"
    hit = _SPEC_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < 2.0:
        return [dict(s) for s in hit[1]]
    out = _book_specs(cfg, root)
    if len(_SPEC_CACHE) > 50:
        _SPEC_CACHE.clear()
    _SPEC_CACHE[key] = (time.monotonic(), out)
    return [dict(s) for s in out]


def _book_specs(cfg: dict, root: str | Path = ".") -> list[dict]:
    """Books from config, plus strategies made in the builder (config/strategies/*.json) and your own
    strategy files (strategies/user/*.py). Names must be unique; later duplicates are skipped.
    Books listed in config/strategies/_paused.json are paused (they keep their positions)."""
    from .strategies.loader import book_meta, discover, StrategyRejected
    from .strategies.rules import load_specs, to_book_spec, validate
    out, seen = [], set()
    for sp in builtin_specs(cfg):
        out.append(sp)
        seen.add(sp["name"])
    for raw in load_specs(root):
        clean, errs = validate(raw)
        if errs or clean["name"] in seen:
            log.warning("strategy spec %s skipped: %s", raw.get("name"), errs or "duplicate name")
            continue
        out.append(to_book_spec(clean))
        seen.add(clean["name"])
    for path in discover(root):
        try:
            book = book_meta(path)
        except (StrategyRejected, Exception) as e:  # noqa: BLE001 - a broken file becomes a disabled book, not a crash
            book = {"name": path.stem.replace("_", "-"), "load_error": str(e)}
        name = str(book.get("name") or path.stem.replace("_", "-"))
        if name in seen:
            continue
        out.append({"name": name, "strategy": f"user:{path}", "capital": book.get("capital", 10_000),
                    "params": book.get("params", {}), "limits": book.get("limits", {}), "user": True,
                    "label": book.get("label", ""), "load_error": book.get("load_error")})
        seen.add(name)
    caps = (cfg.get("paper", {}).get("capital") or {}).get("books") or {}
    for sp in out:                                   # Settings > Capital overrides (written to config/local.toml)
        o = caps.get(sp["name"])
        if not o:
            continue
        if o.get("capital") is not None:
            sp["capital"] = float(o["capital"])
        lim = dict(sp.get("limits") or {})
        if o.get("max_notional_usd") is not None:
            lim["max_notional_per_coin_usd"] = float(o["max_notional_usd"])
        if o.get("max_daily_loss_usd") is not None:
            lim["max_daily_loss_usd"] = float(o["max_daily_loss_usd"])
        sp["limits"] = lim
    paused = paused_names(root)
    removed = removed_books(root)
    out = [sp for sp in out if sp["name"] not in removed]
    for sp in out:
        if sp["name"] in paused:
            sp["paused"] = True
    return out


def book_dir(cfg: dict, name: str) -> Path:
    return paper_root(cfg) / "books" / name


def book_cfg(cfg: dict, spec: dict) -> dict:
    c = copy.deepcopy(cfg)
    base = {k: v for k, v in cfg.get("paper", {}).items() if k != "books"}
    c["paper"] = {**base, **spec.get("params", {}), "book_name": spec["name"],
                  "strategy": spec.get("strategy", "carry"), "entry_mode": spec.get("entry_mode", "taker"),
                  "state_dir": str(book_dir(cfg, spec["name"])),
                  "equity_usd": float(spec.get("capital", base.get("equity_usd", 10_000)))}
    c["risk"] = {**cfg["risk"], **spec.get("limits", {})}
    return c


def migrate_legacy(cfg: dict) -> bool:
    """Move the original single book (data/paper/*.json[l]) into books/<first carry book>, keeping its history."""
    root = paper_root(cfg)
    target = book_dir(cfg, next((b["name"] for b in book_specs(cfg) if b.get("strategy", "carry") == "carry"), "carry-taker"))
    if not (root / "state.json").exists() or (target / "state.json").exists():
        return False
    target.mkdir(parents=True, exist_ok=True)
    for f in LEGACY_FILES:
        if (root / f).exists():
            shutil.move(str(root / f), str(target / f))
    log.info("migrated the original paper book into %s", target)
    return True


class MultiPaper:
    def __init__(self, cfg: dict, client=None, clock=time.time, mono=time.monotonic, xvenue_kwargs: dict | None = None):
        from .paperloop import PaperLoop
        from .scanner import scan
        self.cfg = cfg
        migrate_legacy(cfg)
        if client is None:
            from .live import RecorderBackedClient
            client = RecorderBackedClient(InfoClient(cfg["network"]["env"]), cfg["recorder"]["data_dir"])
        self.client = client
        self._scan_cache: tuple[float, list] | None = None
        self._stop = False

        def shared_scan():
            now = clock()
            ttl = max(60.0, float(cfg.get("paper", {}).get("rescan_minutes", 30)) * 60 - 120)   # one full scan serves every book
            if self._scan_cache and now - self._scan_cache[0] < ttl:
                return self._scan_cache[1]
            opps = scan(cfg, client=client)
            self._scan_cache = (now, opps)
            return opps

        from .strategies.market import MarketData
        self.market = MarketData(client, cfg["recorder"]["data_dir"], clock=clock, scan_fn=shared_scan,
                                 peek_fn=lambda: self._scan_cache,
                                 scan_ttl_s=float(cfg.get("paper", {}).get("rescan_minutes", 30)) * 60)
        self._shared_scan, self._clock, self._mono = shared_scan, clock, mono
        self._xvenue_kwargs = xvenue_kwargs or {}
        self.books = []
        self._specs: dict[str, dict] = {}
        self._next: dict[str, float] = {}
        self._last_refresh = 0.0
        for spec in book_specs(cfg):
            self._add(spec)

    def _make(self, spec: dict):
        from .paperloop import PaperLoop
        bc = book_cfg(self.cfg, spec)
        strat = spec.get("strategy", "carry")
        meta = {k: spec.get(k) for k in ("label", "paused", "aggressive", "risk_note", "builder", "user", "type")}
        if strat == "carry":
            b = PaperLoop(bc, client=self.client, clock=self._clock, mono=self._mono)
            b.scan_fn = self._shared_scan
            return b
        if strat == "xvenue":
            from .xvenue_book import XVenueBook
            return XVenueBook(bc, clock=self._clock, **self._xvenue_kwargs)
        from .strategies.runtime import StrategyBook
        params = spec.get("params", {})
        if strat == "rules":
            from .strategies.rules import RuleStrategy
            return StrategyBook(bc, lambda: RuleStrategy(params), self.market, self._clock, self._mono, meta=meta)
        if strat.startswith("plugin:"):
            from .strategies.builtin import REGISTRY
            cls = REGISTRY.get(strat.split(":", 1)[1])
            if cls is None:
                log.warning("unknown plugin %r for book %s; skipped", strat, spec["name"])
                return None
            if meta.get("aggressive") is None:
                meta["aggressive"] = cls.aggressive
            return StrategyBook(bc, lambda: cls(params), self.market, self._clock, self._mono, meta=meta)
        if strat.startswith("user:"):
            from .strategies.loader import load_file
            path = strat.split(":", 1)[1]
            return StrategyBook(bc, lambda: load_file(path)[0](params), self.market, self._clock, self._mono,
                                source=path, meta={**meta, "user": True})
        log.warning("unknown strategy %r for book %s; skipped", strat, spec["name"])
        return None

    def _add(self, spec: dict) -> None:
        try:
            b = self._make(spec)
        except Exception:  # noqa: BLE001 - one bad book must not stop the others
            log.exception("could not start book %s", spec.get("name"))
            return
        if b is not None:
            self.books.append(b)
            self._specs[spec["name"]] = spec

    def refresh(self) -> None:
        """Pick up books added, paused/resumed or deleted in the builder (or new user files) without a restart."""
        try:                                              # pick up capital/limit changes written to config/local.toml
            from .config import load_config
            fresh = load_config()
            self.cfg.setdefault("paper", {})["capital"] = fresh.get("paper", {}).get("capital", {})
        except Exception:  # noqa: BLE001
            pass
        specs = {s["name"]: s for s in book_specs(self.cfg)}
        for b in list(self.books):
            name = getattr(b, "name", None)
            if name not in specs:
                info = removed_books().get(name) or {}
                try:
                    if hasattr(b, "flatten"):                 # strategy books
                        b.cancel_all()
                        b.flatten("book removed")
                    elif hasattr(b, "carries"):               # carry books: close both legs at market
                        books = b._refresh_books() or {}
                        for c in list(b.carries.values()):
                            b._close(c, books, "book removed")
                    elif getattr(b, "positions", None):       # cross-venue
                        for coin in list(b.positions):
                            b._close(coin, "book removed")
                    b.save()
                    b.event("paper_stop", why="book removed")
                except Exception:  # noqa: BLE001
                    log.exception("closing removed book %s", name)
                self.books.remove(b)
                self._specs.pop(name, None)
                src = book_dir(self.cfg, name)
                if src.exists():
                    dest = Path(info.get("archive") or paper_root(self.cfg) / "archive" / f"{name}-{int(time.time())}")
                    dest.mkdir(parents=True, exist_ok=True)
                    for f in src.iterdir():
                        shutil.move(str(f), str(dest / f.name))
                    src.rmdir()
            else:
                old, new = self._specs.get(name, {}), specs[name]
                if (old.get("capital"), old.get("limits")) != (new.get("capital"), new.get("limits")):
                    try:
                        b.save()
                    except Exception:  # noqa: BLE001
                        log.exception("saving %s before reload", name)
                    self.books.remove(b)
                    self._specs.pop(name, None)
                    self._add(new)              # reloads its state and books the capital change as a cash flow
                    continue
                if hasattr(b, "paused"):
                    b.paused = bool(new.get("paused"))
        for name, spec in specs.items():
            if name not in self._specs:
                self._add(spec)

    def tick(self, only_due: bool = False) -> None:
        now = time.monotonic()
        if now - self._last_refresh > 30:
            self._last_refresh = now
            try:
                self.refresh()
            except Exception:  # noqa: BLE001
                log.exception("refresh failed")
        interval = float(self.cfg.get("paper", {}).get("interval_seconds", 60))
        for b in self.books:
            if hasattr(b, "rows") and b.rows:
                self.market.xvenue_rows = b.rows
        for b in list(self.books):
            name = getattr(b, "name", "?")
            every = min(interval, float(getattr(b, "tick_s", interval) or interval))
            if only_due and now < self._next.get(name, 0):
                continue
            self._next[name] = now + every
            try:
                b.tick()
            except Exception as e:  # noqa: BLE001 - one book failing must not stop the others
                log.exception("book %s tick failed", getattr(b, "name", "?"))
                try:
                    b.event("tick_error", error=repr(e))
                except Exception:  # noqa: BLE001
                    pass

    def stop(self, *_):
        self._stop = True

    def run(self, interval_s: float | None = None, once: bool = False) -> None:
        interval_s = interval_s or float(self.cfg.get("paper", {}).get("interval_seconds", 60))
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, self.stop)
            except ValueError:
                pass
        try:
            if once:
                self.tick()
                return
            while not self._stop:        # wake every second; each book ticks on its own cadence (tick_s)
                self.tick(only_due=True)
                time.sleep(1.0)
        finally:
            for b in self.books:
                try:
                    b.save()
                    b.event("paper_stop", equity_usd=getattr(getattr(b, "book", None), "equity_usd", getattr(b, "equity", None)))
                except Exception:  # noqa: BLE001
                    log.exception("saving %s failed", getattr(b, "name", "?"))
