"""Nightly backups of what can't be re-downloaded: the paper books, the journal and the
local config overrides. Raw market data is optional (config, off by default: it's big).

  python -m hlcarry backup              # make one now
  python -m hlcarry restore <file> --dry-run [--to DIR]

Each backup is flamingo-YYYY-MM-DD[-HHMM].tar.gz with a manifest.json inside (files,
sizes, sha256). Retention keeps the newest 14 daily copies plus one per ISO week for
8 weeks. config/local.toml is checked for anything that looks like a secret first;
if it finds one, that file is left out and the status says why.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
import time
from datetime import datetime
from pathlib import Path

SECRET_RE = re.compile(r"(sk-ant-[A-Za-z0-9_-]{10,}|api[_-]?key\s*=|secret\s*=|private[_-]?key\s*=|password\s*=)", re.I)


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def collect(root: Path, include_raw: bool = False) -> tuple[list[tuple[str, Path]], list[str]]:
    """(archive name, path) pairs, plus notes about anything skipped."""
    items, notes = [], []
    for sub in ("data/paper", "data/journal", "data/summaries"):
        d = root / sub
        if d.exists():
            items += [(str(p.relative_to(root)), p) for p in sorted(d.rglob("*")) if p.is_file() and p.suffix != ".tmp"]
    for f in ("data/backtest.json", "data/settings.json"):
        if (root / f).exists():
            items.append((f, root / f))
    lt = root / "config" / "local.toml"
    if lt.exists():
        if SECRET_RE.search(lt.read_text()):
            notes.append("config/local.toml looks like it contains a secret; left out of the backup")
        else:
            items.append(("config/local.toml", lt))
    if include_raw and (root / "data/raw").exists():
        items += [(str(p.relative_to(root)), p) for p in sorted((root / "data/raw").rglob("*.jsonl.gz"))]
    return items, notes


def make_backup(root: str | Path, dest: str | Path, include_raw: bool = False, now: float | None = None) -> dict:
    root, dest = Path(root), Path(dest).expanduser()
    now = now or time.time()
    dest.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(now)
    name = f"flamingo-{stamp:%Y-%m-%d}.tar.gz"
    if (dest / name).exists():
        name = f"flamingo-{stamp:%Y-%m-%d-%H%M%S}.tar.gz"
    items, notes = collect(root, include_raw)
    manifest = {"created": now, "created_local": stamp.isoformat(timespec="seconds"), "files": [], "notes": notes,
                "include_raw": include_raw}
    tmp = dest / (name + ".part")
    with tarfile.open(tmp, "w:gz") as tar:
        for arc, p in items:
            b = p.read_bytes()
            manifest["files"].append({"path": arc, "bytes": len(b), "sha256": _sha(b)})
            info = tarfile.TarInfo(arc)
            info.size, info.mtime = len(b), int(p.stat().st_mtime)
            tar.addfile(info, io.BytesIO(b))
        mb = json.dumps(manifest, indent=1).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size, info.mtime = len(mb), int(now)
        tar.addfile(info, io.BytesIO(mb))
    tmp.rename(dest / name)
    removed = prune(dest, now)
    return {"ok": True, "file": str(dest / name), "bytes": (dest / name).stat().st_size, "files": len(items),
            "notes": notes, "removed": removed, "ts": now}


def prune(dest: Path, now: float | None = None, daily: int = 14, weekly: int = 8) -> list[str]:
    files = sorted(dest.glob("flamingo-*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
    keep = set(files[:daily])
    weeks = {}
    for p in files:
        y, w, _ = datetime.fromtimestamp(p.stat().st_mtime).isocalendar()
        weeks.setdefault((y, w), p)          # newest copy of each week
    for k in sorted(weeks, reverse=True)[:weekly]:
        keep.add(weeks[k])
    removed = []
    for p in files:
        if p not in keep:
            p.unlink()
            removed.append(p.name)
    return removed


def restore(archive: str | Path, target: str | Path | None = None, dry_run: bool = True) -> dict:
    """Verify every file against the manifest; extract into `target` unless dry_run."""
    archive = Path(archive).expanduser()
    with tarfile.open(archive, "r:gz") as tar:
        manifest = json.loads(tar.extractfile("manifest.json").read())
        problems, ok = [], 0
        for f in manifest["files"]:
            m = tar.getmember(f["path"])
            b = tar.extractfile(m).read()
            if _sha(b) != f["sha256"] or len(b) != f["bytes"]:
                problems.append(f["path"])
                continue
            ok += 1
            if not dry_run:
                if ".." in Path(f["path"]).parts or Path(f["path"]).is_absolute():
                    problems.append(f["path"] + " (unsafe path)")
                    continue
                out = Path(target) / f["path"]
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b)
    return {"archive": str(archive), "created": manifest["created_local"], "files_ok": ok, "problems": problems,
            "dry_run": dry_run, "target": str(target) if target else None, "notes": manifest.get("notes", [])}


def status_path(root: Path) -> Path:
    return Path(root) / "data" / "backup_status.json"


def write_status(root: Path, res: dict) -> None:
    p = status_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(res, indent=1, default=str))


def read_status(root: Path) -> dict | None:
    try:
        return json.loads(status_path(root).read_text())
    except (OSError, ValueError):
        return None
