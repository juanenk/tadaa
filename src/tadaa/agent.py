"""tadaa-agent: reports the relay and the Pi to the web panel and runs its orders.

Runs as its own systemd service, separate from the relay, so it can say
"the relay is down" and restart it. Only standard library.

Every ``interval_s`` seconds it POSTs a JSON report to the web
(``X-Token`` header). The answer may carry orders; only the ones in
``COMMANDS`` exist, and their results are sent back straight away.

Config file (default /etc/tadaa/agent.json):

    {"url": "https://tado.hotelperros.com/api.php",
     "token": "...",
     "interval_s": 30,
     "relay_url": "http://127.0.0.1:8080",
     "service": "tadaa-relay"}
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import platform
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from tadaa import __version__

log = logging.getLogger("tadaa.agent")

DEFAULTS = {
    "url": "",
    "token": "",
    "interval_s": 30,
    "relay_url": "http://127.0.0.1:8080",
    "service": "tadaa-relay",
    "update_script": "/opt/tadaa/deploy/actualizar.sh",
    "repo_dir": "/opt/tadaa",
}
MAX_OUTPUT = 20_000
# Routine lines of an orderly shutdown, left out of the previous boot's log.
_SHUTDOWN_NOISE = re.compile(
    r"systemd(?:\[\d+\])?: .*(?:Stopp(?:ed|ing)|Closed|Removed|Deactivated|Consumed|Unmount(?:ed|ing)|Deactivating"
    r"|Reached target|Finished|Unset automount)|wireplumber\[|systemd-shutdown|systemd-journald|kernel: zram")


# ---------------------------------------------------------------- helpers
def _run(cmd: list[str], timeout: float = 30, keep: int = MAX_OUTPUT) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = (p.stdout + p.stderr).strip()
        return p.returncode, out[-keep:]
    except FileNotFoundError:
        return 127, f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{' '.join(cmd)}: timed out"


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip("\x00\n ")
    except OSError:
        return None


def _http_json(url: str, data: dict | None = None, headers: dict | None = None,
               timeout: float = 20) -> dict:
    body = None if data is None else json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, method="GET" if body is None else "POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", f"tadaa-agent/{__version__}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        # The relay answers /health with 503 + JSON; the web answers errors with JSON.
        try:
            return json.loads(e.read().decode())
        except ValueError:
            raise e from None


# ---------------------------------------------------------------- data collection
def system_info(cfg: dict) -> dict:
    info: dict = {
        "hostname": socket.gethostname(),
        "model": _read("/proc/device-tree/model"),
        "os": _os_name(),
        "python": platform.python_version(),
    }
    up = _read("/proc/uptime")
    if up:
        info["uptime_s"] = int(float(up.split()[0]))
    try:
        info["load1"] = round(os.getloadavg()[0], 2)
    except (OSError, AttributeError):
        pass
    t = _read("/sys/class/thermal/thermal_zone0/temp")
    if t and t.isdigit():
        info["cpu_temp_c"] = round(int(t) / 1000, 1)
    mem = _meminfo()
    if mem:
        info["mem_used_pct"] = mem
    try:
        du = shutil.disk_usage("/")
        info["disk_used_pct"] = round(du.used / du.total * 100, 1)
    except OSError:
        pass
    info["ip"] = _local_ip()
    wifi = _wifi()
    if wifi:
        info["wifi"] = wifi
    thr = _throttled()
    if thr:
        info["throttled"] = thr
    rc, commit = _run(["git", "-C", cfg["repo_dir"], "log", "-1", "--format=%h %cs %s"], timeout=5)
    if rc == 0:
        info["git"] = commit[:120]
    return info


def _os_name() -> str | None:
    txt = _read("/etc/os-release") or ""
    for line in txt.splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip('"')
    return platform.platform()


def _meminfo() -> float | None:
    txt = _read("/proc/meminfo")
    if not txt:
        return None
    vals = {}
    for line in txt.splitlines():
        k, _, rest = line.partition(":")
        vals[k] = int(rest.split()[0]) if rest.split() else 0
    total, avail = vals.get("MemTotal"), vals.get("MemAvailable")
    if not total or avail is None:
        return None
    return round((total - avail) / total * 100, 1)


def _local_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # no packet is sent for UDP connect
            return s.getsockname()[0]
    except OSError:
        return None


def _wifi() -> dict | None:
    txt = _read("/proc/net/wireless")
    if not txt:
        return None
    for line in txt.splitlines()[2:]:
        parts = line.split()
        if len(parts) >= 4:
            try:
                d = {"iface": parts[0].rstrip(":"), "dbm": float(parts[3].rstrip("."))}
            except ValueError:
                continue
            rc, ssid = _run(["iwgetid", "-r"], timeout=5)
            if rc == 0 and ssid:
                d["ssid"] = ssid
            return d
    return None


def _throttled() -> dict | None:
    rc, out = _run(["vcgencmd", "get_throttled"], timeout=5)
    if rc != 0 or "=" not in out:
        return None
    try:
        v = int(out.split("=", 1)[1], 16)
    except ValueError:
        return None
    return {
        "raw": f"0x{v:X}",
        "undervoltage_now": bool(v & 0x1),
        "freq_capped_now": bool(v & 0x2),
        "throttled_now": bool(v & 0x4),
        "undervoltage_since_boot": bool(v & 0x10000),
        "throttled_since_boot": bool(v & 0x40000),
    }


def service_info(name: str) -> dict:
    rc, out = _run(["systemctl", "show", name, "--no-pager",
                    "--property=ActiveState,SubState,NRestarts,ActiveEnterTimestampMonotonic,ExecMainStatus"],
                   timeout=10)
    info: dict = {"name": name}
    if rc != 0:
        info["error"] = out[:200]
        return info
    for line in out.splitlines():
        k, _, v = line.partition("=")
        info[k] = v
    return info


def relay_stats(cfg: dict) -> tuple[dict | None, str | None]:
    try:
        return _http_json(cfg["relay_url"].rstrip("/") + "/stats", timeout=5), None
    except (OSError, ValueError) as exc:
        return None, str(exc)[:200]


# ---------------------------------------------------------------- orders
def _sudo(*args: str, timeout: float = 60) -> tuple[int, str]:
    return _run(["sudo", "-n", *args], timeout=timeout)


def execute(cmd: dict, cfg: dict) -> tuple[dict, str | None]:
    """Run one order. Returns (ack, follow_up) where follow_up is
    "exit" or "reboot" when that has to happen after the ack is sent."""
    cid = cmd.get("id")
    kind = cmd.get("type")
    args = cmd.get("args") or {}
    ok, msg, output, follow = True, "", None, None

    if kind == "ping":
        msg = "pong"
    elif kind == "restart_relay":
        rc, output = _sudo("systemctl", "restart", cfg["service"])
        ok, msg = rc == 0, "relay restarted" if rc == 0 else "restart failed"
    elif kind == "restart_agent":
        msg, follow = "agent restarting", "exit"
    elif kind == "reboot":
        msg, follow = "rebooting", "reboot"
    elif kind == "settings":
        if not isinstance(args, dict) or not args:
            ok, msg = False, "no settings given"
        else:
            try:
                res = _http_json(cfg["relay_url"].rstrip("/") + "/settings", data=args, timeout=5)
                ok = "error" not in res
                msg = res.get("error", "settings applied")
                output = json.dumps(res)
            except (OSError, ValueError) as exc:
                ok, msg = False, f"relay not reachable: {exc}"
    elif kind == "logs":
        n = max(10, min(int(args.get("lines", 100)), 500))
        if args.get("unit") == "previous":
            # Whole system, end of the previous boot: what happened before a hang or reboot.
            # The routine shutdown steps are left out: they would push out what caused it.
            rc, output = _run(["journalctl", "-b", "-1", "-n", "3000", "--no-pager", "-o", "short-iso"],
                              timeout=30, keep=2_000_000)
            if rc != 0 and not output.strip():
                output = "No previous boot in the journal (it is kept only once the journal is persistent)."
            else:
                output = "\n".join([ln for ln in output.splitlines() if not _SHUTDOWN_NOISE.search(ln)][-n:])
            ok, msg = rc == 0, f"last {n} lines of the previous boot (routine shutdown steps left out)"
        elif args.get("unit") == "red":
            # What the network watchdog (deploy/vigilante-red.sh) did, across reboots.
            rc, output = _run(["journalctl", "-t", "tadaa-red", "-n", str(n), "--no-pager", "-o", "short-iso"], timeout=20)
            if rc == 0 and (not output.strip() or "-- No entries --" in output):
                output = "The network watchdog has not logged anything: the connection has not failed."
            ok, msg = rc == 0, f"last {n} lines of the network watchdog"
        else:
            unit = cfg["service"] if args.get("unit") != "agent" else "tadaa-agent"
            rc, output = _run(["journalctl", "-u", unit, "-n", str(n), "--no-pager", "-o", "short-iso"], timeout=20)
            ok, msg = rc == 0, f"last {n} log lines of {unit}"
    elif kind == "update":
        rc, output = _run([cfg["update_script"]], timeout=600)
        ok = rc == 0
        if ok:
            rc2, out2 = _sudo("systemctl", "restart", cfg["service"])
            output = (output or "") + "\n" + (out2 or "")
            ok = rc2 == 0
            msg, follow = ("updated, relay restarted, agent restarting", "exit") if ok else ("updated but relay restart failed", None)
        else:
            msg = "update failed"
    else:
        ok, msg = False, f"unknown order {kind!r}"

    log.info("Order %s %s: %s", cid, kind, msg)
    ack = {"id": cid, "ok": ok, "msg": msg, "time": int(time.time())}
    if output:
        ack["output"] = output[-MAX_OUTPUT:]
    return ack, follow


# ---------------------------------------------------------------- main loop
def build_report(cfg: dict, acks: list[dict]) -> dict:
    stats, err = relay_stats(cfg)
    return {
        "v": 1,
        "agent_version": __version__,
        "time": int(time.time()),
        "relay": stats,
        "relay_error": err,
        "service": service_info(cfg["service"]),
        "system": system_info(cfg),
        "acks": acks,
        "escucha": _escucha_result(),
    }


ESCUCHA_FILE = Path("/var/lib/tadaa/escucha.json")


def _escucha_result() -> dict | None:
    """Result of the last tadaa-escucha run (radio energy listener), if any."""
    try:
        return json.loads(ESCUCHA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def send(cfg: dict, report: dict) -> dict:
    return _http_json(cfg["url"], data=report, headers={"X-Token": cfg["token"]}, timeout=30)


def load_config(path: str) -> dict:
    cfg = dict(DEFAULTS)
    cfg.update(json.loads(Path(path).read_text(encoding="utf-8")))
    if not cfg["url"] or not cfg["token"]:
        raise SystemExit(f"{path}: 'url' and 'token' are required")
    if not cfg["url"].startswith("https://") and "127.0.0.1" not in cfg["url"] and "localhost" not in cfg["url"]:
        raise SystemExit("The web address must use https://")
    cfg["interval_s"] = max(10, min(int(cfg["interval_s"]), 600))
    return cfg


def loop(cfg: dict, once: bool = False) -> None:
    acks: list[dict] = []
    interval = cfg["interval_s"]
    while True:
        follow = None
        try:
            answer = send(cfg, build_report(cfg, acks))
            acks = []
            if not answer.get("ok", False):
                log.warning("Web answered: %s", answer.get("error", answer))
            interval = max(10, min(int(answer.get("interval_s", cfg["interval_s"])), 600))
            orders = answer.get("commands") or []
            for cmd in orders[:10]:
                ack, f = execute(cmd, cfg)
                acks.append(ack)
                follow = follow or f
            if acks:
                # Report results now rather than at the next interval.
                send(cfg, build_report(cfg, acks))
                acks = []
        except (OSError, ValueError) as exc:
            log.warning("Cannot reach the web: %s", exc)
        if follow == "exit":
            log.info("Exiting so systemd restarts the agent")
            sys.exit(0)
        if follow == "reboot":
            _sudo("systemctl", "reboot")
        if once:
            return
        time.sleep(interval)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="tadaa-agent", description=__doc__.split("\n")[0])
    p.add_argument("-c", "--config", default="/etc/tadaa/agent.json")
    p.add_argument("--once", action="store_true", help="Send one report and exit")
    p.add_argument("--print", action="store_true", help="Print the report instead of sending it")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.print:
        cfg = dict(DEFAULTS)
        if Path(args.config).is_file():
            cfg.update(json.loads(Path(args.config).read_text(encoding="utf-8")))
        print(json.dumps(build_report(cfg, []), indent=2))
        return
    loop(load_config(args.config), once=args.once)


if __name__ == "__main__":
    main()
