"""Run the four programs as background services that restart if they crash.

  python -m hlcarry services install|status|restart|uninstall

macOS: launchd user agents in ~/Library/LaunchAgents (com.hlcarry.*), start at login.
Linux: systemd system units in /etc/systemd/system (flamingo-*.service), run as the
       "flamingo" user, start at boot. install/uninstall/restart need root (sudo).

launchd does not keep a sleeping Mac awake: while the lid is closed nothing runs,
and on wake each program recovers by itself (the recorder reconnects, the paper
loop books missed funding hours from fundingHistory and logs a "resumed" event).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from .config import ROOT

TEMPLATE = ROOT / "deploy" / "launchd" / "com.hlcarry.service.plist.template"
SYSTEMD_TEMPLATE = ROOT / "deploy" / "linux" / "flamingo.service.template"
SYSTEMD_DIR = Path("/etc/systemd/system")
AGENTS = {  # label suffix -> (CLI command, log file under data/)
    "recorder": ("record", "recorder.log"),
    "watcher": ("watch", "watch.log"),
    "paper": ("paper", "paper.log"),
    "dashboard": ("ui", "ui.log"),
}
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
JOB_TEMPLATE = ROOT / "deploy" / "launchd" / "com.hlcarry.job.plist.template"
JOBS = {  # scheduled once a day (local time): name -> (CLI args, log, hour, minute)
    "backup": (["backup"], "backup.log", 3, 30),
    "summary": (["summary", "--notify"], "summary.log", 8, 0),
}


def render_job(name: str, python: str | None = None, workdir: Path | None = None) -> str:
    args, logname, hour, minute = JOBS[name]
    workdir = Path(workdir or ROOT)
    python = python or str(workdir / ".venv" / "bin" / "python")
    out = JOB_TEMPLATE.read_text()
    for k, v in {"LABEL": label(name), "PYTHON": python, "WORKDIR": str(workdir), "LOG": str(workdir / "data" / logname),
                 "HOUR": str(hour), "MINUTE": str(minute),
                 "ARGS": "\n".join(f"    <string>{a}</string>" for a in args)}.items():
        out = out.replace("{{" + k + "}}", v)
    return out


def label(name: str) -> str:
    return f"com.hlcarry.{name}"


def render(name: str, python: str | None = None, workdir: Path | None = None) -> str:
    cmd, logname = AGENTS[name]
    workdir = Path(workdir or ROOT)
    python = python or str(workdir / ".venv" / "bin" / "python")
    out = TEMPLATE.read_text()
    for k, v in {"LABEL": label(name), "PYTHON": python, "COMMAND": cmd,
                 "WORKDIR": str(workdir), "LOG": str(workdir / "data" / logname)}.items():
        out = out.replace("{{" + k + "}}", v)
    return out


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def _require_mac():
    if sys.platform != "darwin":
        raise SystemExit("launchd services are macOS only")


def _mac_install() -> str:
    """(Re)load agents whose plist changed, leave unchanged running ones alone, and load the daily jobs."""
    _require_mac()
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    (ROOT / "data").mkdir(exist_ok=True)
    lines = []
    wanted = [(n, render(n)) for n in AGENTS] + [(n, render_job(n)) for n in JOBS]
    for name, xml in wanted:
        path = LAUNCH_AGENTS / f"{label(name)}.plist"
        loaded = _launchctl("print", f"{_domain()}/{label(name)}").returncode == 0
        if loaded and path.exists() and path.read_text() == xml:
            lines.append(f"{label(name)}: unchanged, left running")
            continue
        if loaded:
            _launchctl("bootout", f"{_domain()}/{label(name)}")
        path.write_text(xml)
        r = _launchctl("bootstrap", _domain(), str(path))
        lines.append(f"{label(name)}: {'loaded' if r.returncode == 0 else 'FAILED ' + (r.stderr or r.stdout).strip()}")
    time.sleep(2)
    return "\n".join(lines) + "\n\n" + _mac_status()


def _mac_uninstall() -> str:
    _require_mac()
    lines = []
    for name in list(AGENTS) + list(JOBS):
        r = _launchctl("bootout", f"{_domain()}/{label(name)}")
        path = LAUNCH_AGENTS / f"{label(name)}.plist"
        if path.exists():
            path.unlink()
        lines.append(f"{label(name)}: {'unloaded' if r.returncode == 0 else 'not loaded'}")
    return "\n".join(lines)


def _mac_restart() -> str:
    _require_mac()
    for name in AGENTS:
        _launchctl("kickstart", "-k", f"{_domain()}/{label(name)}")
    time.sleep(2)
    return _mac_status()


def _mac_agent_status(name: str) -> dict:
    r = _launchctl("print", f"{_domain()}/{label(name)}")
    if r.returncode != 0:
        return {"name": name, "label": label(name), "loaded": False, "state": "not loaded", "pid": None, "last_exit": None}
    info = {"name": name, "label": label(name), "loaded": True, "state": "?", "pid": None, "last_exit": None}
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.startswith("state = ") and info["state"] == "?":  # first one is the job; later ones are its endpoints
            info["state"] = line.split("=", 1)[1].strip()
        elif line.startswith("pid = ") and info["pid"] is None:
            info["pid"] = int(line.split("=", 1)[1])
        elif line.startswith("last exit code = "):
            info["last_exit"] = line.split("=", 1)[1].strip()
    return info


def _mac_statuses() -> list[dict]:
    out = [_mac_agent_status(n) for n in AGENTS]
    for n in JOBS:
        st = _mac_agent_status(n)
        if st["loaded"] and st["state"] != "running":
            st["state"] = f"daily {JOBS[n][2]:02d}:{JOBS[n][3]:02d}"
        out.append(st)
    return out


def _mac_status() -> str:
    _require_mac()
    rows = [f"{'agent':<24}{'state':<14}{'pid':>8}  last exit"]
    for s in _mac_statuses():
        rows.append(f"{s['label']:<24}{s['state']:<14}{s['pid'] or '-':>8}  {s['last_exit'] or '-'}")
    return "\n".join(rows)


# ---------------------------------------------------------------- Linux (systemd)
def unit_name(name: str) -> str:
    return f"flamingo-{name}.service"


def render_systemd(name: str, user: str = "flamingo", python: str | None = None, workdir: Path | None = None) -> str:
    cmd, logname = AGENTS[name]
    workdir = Path(workdir or ROOT)
    python = python or str(workdir / ".venv" / "bin" / "python")
    out = SYSTEMD_TEMPLATE.read_text()
    for k, v in {"NAME": name, "USER": user, "PYTHON": python, "COMMAND": cmd,
                 "WORKDIR": str(workdir), "LOG": str(workdir / "data" / logname)}.items():
        out = out.replace("{{" + k + "}}", v)
    return out


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", *args], capture_output=True, text=True)


def _need_root():
    if os.geteuid() != 0:
        raise SystemExit("run this with sudo: it writes /etc/systemd/system and manages system services")


def render_systemd_job(name: str, user: str = "flamingo", python: str | None = None, workdir: Path | None = None,
                       backup_dir: str = "/var/backups/flamingo") -> tuple[str, str]:
    args, logname, hour, minute = JOBS[name]
    workdir = Path(workdir or ROOT)
    python = python or str(workdir / ".venv" / "bin" / "python")
    vals = {"NAME": name, "USER": user, "PYTHON": python, "WORKDIR": str(workdir), "LOG": str(workdir / "data" / logname),
            "ARGS": " ".join(args), "HOUR": f"{hour:02d}", "MINUTE": f"{minute:02d}", "BACKUP_DIR": backup_dir}
    out = []
    for t in ("flamingo-job.service.template", "flamingo-job.timer.template"):
        text = (ROOT / "deploy" / "linux" / t).read_text()
        for k, v in vals.items():
            text = text.replace("{{" + k + "}}", v)
        out.append(text)
    return out[0], out[1]


def _linux_install() -> str:
    _need_root()
    user = os.environ.get("FLAMINGO_USER", "flamingo")
    (ROOT / "data").mkdir(exist_ok=True)
    for name in AGENTS:
        (SYSTEMD_DIR / unit_name(name)).write_text(render_systemd(name, user=user))
    for name in JOBS:
        svc, timer = render_systemd_job(name, user=user)
        (SYSTEMD_DIR / f"flamingo-{name}.service").write_text(svc)
        (SYSTEMD_DIR / f"flamingo-{name}.timer").write_text(timer)
    _systemctl("daemon-reload")
    for name in JOBS:
        _systemctl("enable", "--now", f"flamingo-{name}.timer")
    lines = []
    for name in AGENTS:
        r = _systemctl("enable", "--now", unit_name(name))
        lines.append(f"{unit_name(name)}: {'enabled' if r.returncode == 0 else 'FAILED ' + (r.stderr or r.stdout).strip()}")
    return "\n".join(lines) + "\n\n" + _linux_status()


def _linux_uninstall() -> str:
    _need_root()
    lines = []
    for name in AGENTS:
        _systemctl("disable", "--now", unit_name(name))
        p = SYSTEMD_DIR / unit_name(name)
        if p.exists():
            p.unlink()
        lines.append(f"{unit_name(name)}: removed")
    _systemctl("daemon-reload")
    return "\n".join(lines)


def _linux_restart() -> str:
    _need_root()
    for name in AGENTS:
        _systemctl("restart", unit_name(name))
    time.sleep(2)
    return _linux_status()


def _linux_agent_status(name: str) -> dict:
    r = _systemctl("show", unit_name(name), "-p", "ActiveState", "-p", "MainPID", "-p", "ExecMainStatus", "-p", "LoadState")
    kv = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    loaded = kv.get("LoadState") == "loaded"
    pid = int(kv.get("MainPID", "0") or 0)
    return {"name": name, "label": unit_name(name), "loaded": loaded,
            "state": kv.get("ActiveState", "unknown") if loaded else "not loaded",
            "pid": pid or None, "last_exit": kv.get("ExecMainStatus")}


def _linux_statuses() -> list[dict]:
    return [_linux_agent_status(n) for n in AGENTS]


def _linux_status() -> str:
    rows = [f"{'unit':<28}{'state':<14}{'pid':>8}  last exit"]
    for s in _linux_statuses():
        rows.append(f"{s['label']:<28}{s['state']:<14}{s['pid'] or '-':>8}  {s['last_exit'] or '-'}")
    return "\n".join(rows)


# ---------------------------------------------------------------- dispatch by platform
def platform() -> str:
    if sys.platform == "darwin":
        return "launchd"
    if sys.platform.startswith("linux"):
        return "systemd"
    raise SystemExit(f"background services aren't supported on {sys.platform}")


def install() -> str:
    return _mac_install() if platform() == "launchd" else _linux_install()


def uninstall() -> str:
    return _mac_uninstall() if platform() == "launchd" else _linux_uninstall()


def restart() -> str:
    return _mac_restart() if platform() == "launchd" else _linux_restart()


def status() -> str:
    return _mac_status() if platform() == "launchd" else _linux_status()


def statuses() -> list[dict]:
    try:
        kind = platform()
    except SystemExit:
        return []
    return _mac_statuses() if kind == "launchd" else _linux_statuses()
