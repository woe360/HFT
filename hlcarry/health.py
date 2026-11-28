"""Data health: how complete the recorded market data is, and why it isn't.

For every stream in data/raw it measures, per UTC hour file (cached by size+mtime so
re-runs are cheap): message count, first/last receive time and internal gaps longer
than the stream's expected cadence. From that: coverage per day, a gap list with the
likely cause, messages per minute and the newest message age.

Causes come from what was logged at the time: the recorder's _events (ws_stale,
ws_error, recorder_stop) and the paper loop's "resumed" events, which fire when the
Mac woke up after sleeping.
"""
from __future__ import annotations

import gzip
import json
import time
from datetime import datetime, timezone
from pathlib import Path

# Longest normal silence per stream type before we call it a gap (seconds).
GAP_S = {"l2Book": 60, "activeAssetCtx": 120, "rest": 180, "trades": None, "xvenue": None, "_events": None}
CORE_PREFIXES = ("l2Book.",)   # what "data quality" is judged on


def gap_threshold(stream: str) -> float | None:
    return GAP_S.get(stream.split(".")[0], 120)


def _file_stats(path: Path, gap_s: float | None) -> dict:
    n, first, last, gaps, prev = 0, None, None, [], None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                try:
                    t = json.loads(line)["recv_ns"] / 1e9
                except (ValueError, KeyError):
                    break
                n += 1
                first = t if first is None else first
                if prev is not None and gap_s and t - prev > gap_s:
                    gaps.append([prev, t])
                prev = last = t
    except (EOFError, OSError):
        pass
    return {"n": n, "first": first, "last": last, "gaps": gaps}


class Health:
    def __init__(self, data_dir: str | Path, cache_dir: str | Path | None = None, clock=time.time):
        self.raw = Path(data_dir)
        self.cache_path = Path(cache_dir or self.raw.parent / "cache") / "health.json"
        self.clock = clock
        try:
            self.cache = json.loads(self.cache_path.read_text())
        except (OSError, ValueError):
            self.cache = {}

    def _save_cache(self) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cache))
            tmp.replace(self.cache_path)
        except OSError:
            pass

    def stream_files(self, stream: str) -> list[dict]:
        out = []
        for p in sorted((self.raw / stream).glob("*/*.jsonl.gz")):
            st = p.stat()
            key = f"{stream}/{p.parent.name}/{p.name}"
            hit = self.cache.get(key)
            if not hit or hit["size"] != st.st_size or hit["mtime"] != st.st_mtime:
                hit = {"size": st.st_size, "mtime": st.st_mtime, **_file_stats(p, gap_threshold(stream))}
                self.cache[key] = hit
            out.append(hit)
        return out

    def events(self) -> list[dict]:
        out = []
        for p in sorted((self.raw / "_events").glob("*/*.jsonl.gz")):
            try:
                with gzip.open(p, "rt", encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            r = json.loads(line)
                            out.append({"ts": r["recv_ns"] / 1e9, **r["msg"]})
                        except (ValueError, KeyError):
                            break
            except (EOFError, OSError):
                continue
        return out

    @staticmethod
    def cause(gap: list[float], rec_events: list[dict], resumes: list[tuple[float, float]]) -> str:
        a, b = gap
        inside = [e for e in rec_events if a - 5 <= e["ts"] <= b + 5]
        kinds = {e.get("event") for e in inside}
        if "recorder_stop" in kinds or "recorder_start" in kinds:
            return "recorder restarted"
        for r_end, minutes in resumes:   # the paper loop logs "resumed" on the first tick after a sleep
            if a - 60 <= r_end - minutes * 60 <= b + 60 and r_end >= b - 300:
                return "Mac asleep"
        if "ws_stale" in kinds:
            return "feed went quiet (stale)"
        if "ws_error" in kinds:
            return "connection dropped"
        return "unknown"

    def report(self, days: int = 7, resumes: list[tuple[float, float]] | None = None) -> dict:
        now = self.clock()
        rec_ev = self.events()
        resumes = resumes or []
        streams = sorted(p.name for p in self.raw.iterdir() if p.is_dir()) if self.raw.exists() else []
        start_day = datetime.fromtimestamp(now - (days - 1) * 86400, tz=timezone.utc).date()
        day_keys = [(start_day.toordinal() + i) for i in range(days)]
        rows, all_gaps = [], []
        for s in streams:
            files = self.stream_files(s)
            if not files:
                continue
            gap_s = gap_threshold(s)
            first = min(f["first"] for f in files if f["first"]) if any(f["first"] for f in files) else None
            last = max(f["last"] for f in files if f["last"]) if any(f["last"] for f in files) else None
            gaps = [g for f in files for g in f["gaps"]]
            # gaps between files (e.g. a whole hour missing) count too
            spans = sorted((f["first"], f["last"]) for f in files if f["first"])
            for (a1, b1), (a2, b2) in zip(spans, spans[1:]):
                if gap_s and a2 - b1 > gap_s:
                    gaps.append([b1, a2])
            if gap_s and last and now - last > gap_s:
                gaps.append([last, now])          # silent right now
            gaps.sort()
            cov = {}
            for d in day_keys:
                d0 = datetime.fromordinal(d).replace(tzinfo=timezone.utc).timestamp()
                lo, hi = max(d0, first or d0), min(d0 + 86400, now)
                if not first or hi <= lo:
                    cov[str(datetime.fromordinal(d).date())] = None
                    continue
                missing = sum(max(0.0, min(b, hi) - max(a, lo)) for a, b in gaps) if gap_s else 0.0
                cov[str(datetime.fromordinal(d).date())] = max(0.0, 1 - missing / (hi - lo))
            recent = sum(f["n"] for f in files[-2:])
            span_recent = (files[-1]["last"] or now) - (files[-2]["first"] if len(files) > 1 else files[-1]["first"] or now)
            rows.append({"stream": s, "gap_threshold_s": gap_s, "first": first, "last": last,
                         "age_s": now - last if last else None, "files": len(files),
                         "messages": sum(f["n"] for f in files),
                         "per_min": recent / (span_recent / 60) if span_recent > 0 else None,
                         "coverage": cov, "gaps": len(gaps)})
            if s.startswith(CORE_PREFIXES):
                for g in gaps:
                    if g[1] - g[0] >= 120:
                        all_gaps.append({"stream": s, "start": g[0], "end": g[1], "minutes": (g[1] - g[0]) / 60,
                                         "cause": self.cause(g, rec_ev, resumes)})
        self._save_cache()
        merged = merge_gaps(all_gaps)
        core = [r for r in rows if r["stream"].startswith(CORE_PREFIXES)]
        overall = {d: (sum(r["coverage"][d] for r in core if r["coverage"].get(d) is not None) /
                       max(1, sum(r["coverage"].get(d) is not None for r in core))) if any(r["coverage"].get(d) is not None for r in core) else None
                   for d in (str(datetime.fromordinal(k).date()) for k in day_keys)}
        return {"now": now, "days": [str(datetime.fromordinal(k).date()) for k in day_keys], "streams": rows,
                "gaps": merged[::-1][:200], "overall": overall,
                "reconnects": sum(e.get("event") == "ws_connected" for e in rec_ev if e["ts"] > now - days * 86400)}

    def window_quality(self, t0: float, t1: float | None = None) -> dict:
        """Share of [t0, t1] covered by the core streams, and the gaps inside it."""
        t1 = t1 or self.clock()
        rep = self.report(days=max(1, int((t1 - t0) // 86400) + 2))
        gaps = [g for g in rep["gaps"] if g["end"] > t0 and g["start"] < t1]
        missing = sum(min(g["end"], t1) - max(g["start"], t0) for g in gaps)
        span = max(1.0, t1 - t0)
        return {"coverage": max(0.0, 1 - missing / span), "gaps": gaps, "missing_minutes": missing / 60}


def merge_gaps(gaps: list[dict]) -> list[dict]:
    """One row per outage: overlapping gaps across streams merged, listing the streams hit."""
    out: list[dict] = []
    for g in sorted(gaps, key=lambda g: g["start"]):
        if out and g["start"] <= out[-1]["end"] + 60:
            o = out[-1]
            o["end"] = max(o["end"], g["end"])
            o["minutes"] = (o["end"] - o["start"]) / 60
            o["streams"] = sorted(set(o["streams"]) | {g["stream"]})
            if o["cause"] == "unknown":
                o["cause"] = g["cause"]
        else:
            out.append({"start": g["start"], "end": g["end"], "minutes": g["minutes"], "cause": g["cause"],
                        "streams": [g["stream"]]})
    return out


def format_report(rep: dict) -> str:
    days = rep["days"]
    lines = ["Data health (coverage per UTC day; gaps longer than each stream's normal cadence)",
             f"{'stream':<26}" + "".join(f"{d[5:]:>8}" for d in days) + f"{'msg/min':>9}{'last':>8}"]
    for r in rep["streams"]:
        cov = "".join(f"{('—' if r['coverage'][d] is None else format(r['coverage'][d], '.0%')):>8}" for d in days)
        age = "—" if r["age_s"] is None else (f"{r['age_s']:.0f}s" if r["age_s"] < 120 else f"{r['age_s'] / 60:.0f}m")
        lines.append(f"{r['stream']:<26}{cov}{(format(r['per_min'], '.0f') if r['per_min'] else '—'):>9}{age:>8}")
    lines.append("")
    lines.append(f"Outages (order books, newest first; {rep['reconnects']} reconnects in the window):")
    for g in rep["gaps"][:15]:
        a = datetime.fromtimestamp(g["start"]).strftime("%b %d %H:%M")
        b = datetime.fromtimestamp(g["end"]).strftime("%H:%M")
        lines.append(f"  {a} → {b}  {g['minutes']:6.1f} min  {g['cause']:<24} {len(g['streams'])} streams")
    return "\n".join(lines)
