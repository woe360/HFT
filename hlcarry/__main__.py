"""CLI.

  python -m hlcarry scan [--coins ETH,BTC] [--json]
  python -m hlcarry record
  python -m hlcarry watch               # alert when a carry trade clears costs
  python -m hlcarry backtest [--days 180] [--coins HYPE,BTC] [--maker]
  python -m hlcarry paper [--once]      # paper trading loop on live data (no keys, no real orders)
  python -m hlcarry paper-status        # paper equity, PnL, open carries
  python -m hlcarry ui [--port 8787]    # local dashboard: what the paper book is trading
  python -m hlcarry services install|uninstall|status|restart   # macOS launchd agents
  python -m hlcarry kill "reason"       # trip the kill switch from a shell
  python -m hlcarry status              # show kill switch state + data on disk
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
from pathlib import Path

from .config import load_config


def main(argv=None):
    ap = argparse.ArgumentParser(prog="hlcarry")
    ap.add_argument("--config", help="override config file (default config/local.toml)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="rank funding carry opportunities, net of costs")
    s.add_argument("--coins", help="comma separated perp names")
    s.add_argument("--json", action="store_true")
    sub.add_parser("record", help="record raw market data until Ctrl-C")
    sub.add_parser("watch", help="re-scan on a timer and alert when a trade clears costs")
    b = sub.add_parser("backtest", help="replay funding history with simple entry/exit rules")
    b.add_argument("--days", type=float, default=180)
    b.add_argument("--coins", default="BTC,ETH,SOL,HYPE")
    b.add_argument("--maker", action="store_true", help="use maker fees instead of taker fees + slippage")
    p = sub.add_parser("paper", help="paper trading loop: scanner -> risk -> paper executor")
    p.add_argument("--once", action="store_true", help="run one tick and exit")
    sub.add_parser("paper-status", help="paper equity, PnL and open carries")
    u = sub.add_parser("ui", help="local read-only dashboard")
    u.add_argument("--port", type=int, default=8787)
    u.add_argument("--host", default=None, help="default: [dashboard] host in the config (127.0.0.1)")
    xs = sub.add_parser("xscan", help="cross-venue funding spreads (Hyperliquid vs Binance/Bybit), read-only")
    xs.add_argument("--json", action="store_true")
    xs.add_argument("-n", type=int, default=20)
    mb = sub.add_parser("makerbt", help="maker vs taker entry costs on the recorder's data")
    mb.add_argument("--every", type=int, default=600, help="seconds between simulated entries")
    hp = sub.add_parser("health", help="data coverage per stream and the gaps in it")
    hp.add_argument("--days", type=int, default=7)
    bk = sub.add_parser("backup", help="back up the paper books, journal and local config now")
    rs = sub.add_parser("restore", help="verify (and optionally restore) a backup")
    rs.add_argument("archive")
    rs.add_argument("--dry-run", action="store_true", default=False)
    rs.add_argument("--to", help="restore into this directory (never over the live data)")
    sm = sub.add_parser("summary", help="build yesterday's morning summary")
    sm.add_argument("--date", help="YYYY-MM-DD (default: yesterday, local time)")
    sm.add_argument("--notify", action="store_true", help="also send a macOS notification")
    st = sub.add_parser("strategy", help="your own strategies: new / list / check / backtest")
    st.add_argument("action", choices=["new", "list", "check", "backtest", "lab"])
    st.add_argument("name", nargs="?", help="strategy name (new) or file / builder name (check, backtest)")
    st.add_argument("--days", type=int, default=30)
    sv = sub.add_parser("services", help="run the four programs as macOS launchd agents")
    sv.add_argument("action", choices=["install", "uninstall", "status", "restart"])
    k = sub.add_parser("kill", help="trip the kill switch")
    k.add_argument("reason", nargs="?", default="manual")
    sub.add_parser("status")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = load_config(args.config)
    from .api import configure
    configure(cfg, {"record": "recorder", "watch": "watcher", "paper": "paper", "ui": "dashboard",
                    "backtest": "backtest"}.get(args.cmd, "cli"))

    if args.cmd == "scan":
        from .scanner import format_table, scan
        coins = args.coins.split(",") if args.coins else None
        opps = scan(cfg, coins=coins)
        if args.json:
            print(json.dumps([o.as_dict() for o in opps], indent=2))
        else:
            print(format_table(opps, cfg["scanner"]["min_net_edge_bps"], cfg["scanner"]["hold_hours"]))
    elif args.cmd == "record":
        from .recorder import Recorder
        rec = Recorder(cfg)
        loop = asyncio.new_event_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, rec.stop)
        loop.run_until_complete(rec.run())
    elif args.cmd == "watch":
        from .watch import Watcher
        try:
            from .api import InfoClient
            from .live import RecorderBackedClient
            from .scanner import scan
            backed = RecorderBackedClient(InfoClient(cfg["network"]["env"]), cfg["recorder"]["data_dir"])
            Watcher(cfg, scan_fn=lambda c: scan(c, client=backed),
                    reload_fn=lambda: load_config(args.config)).run_forever()
        except KeyboardInterrupt:
            pass
    elif args.cmd == "backtest":
        from .backtest import format_results, run
        res = run(cfg, args.coins.split(","), args.days, maker=args.maker)
        print(format_results(res, args.days, args.maker))
    elif args.cmd == "paper":
        from .books import MultiPaper
        try:
            MultiPaper(cfg).run(once=args.once)
        except KeyboardInterrupt:
            pass
    elif args.cmd == "paper-status":
        from .books import book_cfg, book_specs, migrate_legacy
        from .paperloop import summary
        migrate_legacy(cfg)
        for spec in book_specs(cfg):
            print(f"== {spec['name']} ({spec.get('strategy', 'carry')}, {spec.get('entry_mode', '')})".rstrip(", )") + ")")
            print(summary(book_cfg(cfg, spec)))
    elif args.cmd == "ui":
        from .ui import serve
        serve(cfg, args.host, args.port)
    elif args.cmd == "xscan":
        from .api import InfoClient
        from .storage import HourlyJsonlWriter
        from .venues import format_xscan, xscan
        res = xscan(cfg, InfoClient(cfg["network"]["env"]))
        w = HourlyJsonlWriter(cfg["recorder"]["data_dir"])
        w.write("xvenue.scan", {"status": res["status"], "rows": res["rows"][:50]})
        w.close()
        print(json.dumps(res, indent=2, default=str) if args.json else format_xscan(res, args.n))
    elif args.cmd == "makerbt":
        from .maker import backtest, summary_table
        from .scanner import scan as _scan
        apr = {o.coin: o.funding_mean_apr for o in _scan(cfg)}
        res = backtest(cfg["recorder"]["data_dir"], cfg["recorder"]["coins"], cfg["fees"],
                       cfg["scanner"]["notional_usd"], every_s=args.every, funding_apr=apr)
        print(summary_table(res))
    elif args.cmd == "health":
        from .books import book_dir, book_specs
        from .health import Health, format_report
        ev = []
        for spec in book_specs(cfg):
            p = book_dir(cfg, spec["name"]) / "events.jsonl"
            if p.exists():
                ev += [json.loads(l) for l in open(p) if '"resumed"' in l]
        res = [(e["ts"], e["gap_minutes"]) for e in ev if e.get("event") == "resumed"]
        print(format_report(Health(cfg["recorder"]["data_dir"]).report(args.days, res)))
    elif args.cmd == "backup":
        from .backup import make_backup, write_status
        from .config import ROOT
        b = cfg.get("backup", {})
        try:
            res = make_backup(ROOT, b.get("dest", "~/FlamingoBackups"), bool(b.get("include_raw", False)))
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "error": repr(e), "ts": __import__("time").time()}
        write_status(ROOT, res)
        try:
            from .journal import Journal
            Journal(ROOT / "data" / "journal").append({"type": "backup", "source": "backup",
                "summary": (f"backup {Path(res['file']).name} ({res['files']} files)" if res.get("ok") else f"backup failed: {res.get('error')}"), "data": res})
        except Exception:  # noqa: BLE001
            pass
        print(json.dumps(res, indent=2, default=str))
        if not res.get("ok"):
            raise SystemExit(1)
    elif args.cmd == "restore":
        from .backup import restore
        if not args.dry_run and not args.to:
            raise SystemExit("restore needs --dry-run or --to <empty directory>; it never writes over the live data")
        print(json.dumps(restore(args.archive, args.to, dry_run=args.dry_run or not args.to), indent=2))
    elif args.cmd == "strategy":
        import json as _json
        from pathlib import Path as _P
        from .books import book_specs
        from .strategies.loader import check_source, load_file, new_strategy, StrategyRejected
        if args.action == "lab":
            from .api import InfoClient
            from .strategies.lab import run_and_save
            res = run_and_save(cfg, InfoClient(cfg["network"]["env"]), _P(cfg["recorder"]["data_dir"]).parent / "leverage_lab.json")
            for r in res["rows"]:
                if r.get("allowed"):
                    print(f"  {r['label']:32} {str(r['leverage']):>5}x  {r['return_pct']:+9.1f}%  max DD {r['max_drawdown_pct']:5.1f}%  "
                          f"liquidations {r['liquidations']}  wiped {r.get('p_wiped', 0):.0f}% of 90-day starts")
                else:
                    print(f"  {r['label']:32} {r['leverage']:>5}x  {r['note']}")
        elif args.action == "new":
            if not args.name:
                raise SystemExit("usage: python -m hlcarry strategy new my-idea")
            p = new_strategy(args.name)
            print(f"created {p}\nEdit it, then the paper loop picks it up within 30 s as book '{args.name}'.")
        elif args.action == "list":
            for sp in book_specs(cfg):
                kind = "your file" if sp.get("user") else "builder" if sp.get("builder") else "built-in"
                print(f"  {sp['name']:<18} {sp.get('strategy', 'carry'):<24} {kind}{'  (paused)' if sp.get('paused') else ''}")
        elif args.action == "check":
            path = _P(args.name or "")
            try:
                check_source(path.read_text(), str(path))
                cls, book = load_file(path)
                print(f"ok: {cls.__name__}, book {book.get('name', path.stem)}")
            except (OSError, StrategyRejected) as e:
                raise SystemExit(f"rejected: {e}")
        else:
            from .api import InfoClient
            from .strategies.backtest import backtest
            from .strategies.rules import spec_dir, validate
            spec, errs = validate(_json.loads((spec_dir() / f"{args.name}.json").read_text()))
            if errs:
                raise SystemExit("invalid spec: " + "; ".join(f"{e['field']}: {e['msg']}" for e in errs))
            r = backtest(spec, InfoClient(cfg["network"]["env"]), days=args.days, raw_dir=cfg["recorder"]["data_dir"],
                         fees=cfg["fees"])
            print(_json.dumps(r.get("metrics") or r, indent=1, default=str))
    elif args.cmd == "summary":
        from datetime import date as _date
        from .summary import run as run_summary
        s = run_summary(cfg, _date.fromisoformat(args.date) if args.date else None, send=args.notify)
        print(s["headline"])
        for b in s["books"]:
            print(f"  {b['name']:<14} net {b['net']:+.2f}  funding {b['funding']:+.2f}  fees {b['fees']:.2f}  price {b['price']:+.2f}  total {b['cumulative']:+.2f}")
        for n in s["notable"]:
            print("  •", n)
    elif args.cmd == "services":
        from . import services
        print(getattr(services, args.action)())
    elif args.cmd == "kill":
        from .risk import KillSwitch
        KillSwitch(cfg["risk"]["kill_switch_file"]).trip(args.reason)
        print(f"kill switch tripped; delete {cfg['risk']['kill_switch_file']} to re-arm")
    elif args.cmd == "status":
        kf = Path(cfg["risk"]["kill_switch_file"])
        print("kill switch:", f"TRIPPED ({kf.read_text().strip()})" if kf.exists() else "armed (not tripped)")
        root = Path(cfg["recorder"]["data_dir"])
        if root.exists():
            for d in sorted(p for p in root.iterdir() if p.is_dir()):
                files = list(d.glob("*/*.jsonl.gz"))
                size = sum(f.stat().st_size for f in files)
                print(f"  {d.name:<24} {len(files):>4} files {size/1e6:>8.2f} MB")
        else:
            print("no recorded data yet")


if __name__ == "__main__":
    main()
