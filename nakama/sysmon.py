"""NAS metrics (CPU / memory / disk / LAN) and a list of the services running on the NAS. Owner only.

Standard library only. A background thread reads /proc every few seconds and keeps the recent history in a ring
buffer in memory, so the API answers at once. Nothing is written to disk.

Settings (fleet.yaml `sysmon`):
  enabled: true
  interval: 15            # seconds between samples (5-300)
  history: 240            # samples kept (10-2000)
  disks: ["/"]            # mount points to show; a {path, label} mapping is also fine
  net_interface: ""       # empty = every interface except lo
  proc_root: /proc        # in Docker, mount the host's /proc read-only (e.g. /host/proc) and point this at it

Services come from config/services.json (git-ignored; see config/services.example.json).
"""
from __future__ import annotations

import json
import logging
import shutil
import socket
import threading
import time
from collections import deque
from pathlib import Path

from . import spaces
from .config import CONFIG_DIR, ConfigError, load_fleet

log = logging.getLogger(__name__)

SERVICES_FILE = CONFIG_DIR / "services.json"
MAX_SERVICES = 50
DEFAULTS = {"interval": 15, "history": 240}

_lock = threading.Lock()
_history: deque = deque(maxlen=DEFAULTS["history"])
_latest: dict = {}
_services_state: dict[str, str] = {}
_prev: dict = {}
_thread: threading.Thread | None = None
_error = ""


def config() -> dict:
    try:
        cfg = getattr(load_fleet(), "sysmon", None)
    except ConfigError:
        return {}
    return cfg if isinstance(cfg, dict) else {}


def enabled() -> bool:
    return spaces.feature_on("sysmon", config())


def _int(value, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def _proc_root(cfg: dict) -> Path:
    return Path(str(cfg.get("proc_root") or "/proc"))


# ---------- parsers (pure) ----------

def parse_cpu(text: str) -> tuple[int, int]:
    """(busy, total) jiffies from the first line of /proc/stat."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            v = [int(x) for x in line.split()[1:]]
            idle = v[3] + (v[4] if len(v) > 4 else 0)  # idle + iowait
            total = sum(v[:8])
            return total - idle, total
    raise ValueError("no cpu line")


def parse_meminfo(text: str) -> tuple[int, int]:
    """(used, total) bytes; used = total - MemAvailable."""
    kb = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            kb[key] = int(parts[0]) * 1024
    total = kb["MemTotal"]
    return total - kb.get("MemAvailable", kb.get("MemFree", 0)), total


def parse_net(text: str, iface: str = "") -> tuple[int, int]:
    """(rx_bytes, tx_bytes) of one interface, or of all but lo."""
    rx = tx = 0
    for line in text.splitlines()[2:]:
        name, _, rest = line.partition(":")
        name = name.strip()
        f = rest.split()
        if len(f) < 9 or (iface and name != iface) or (not iface and name == "lo"):
            continue
        rx += int(f[0])
        tx += int(f[8])
    return rx, tx


def _pct(part: float, whole: float) -> float:
    return round(100.0 * part / whole, 1) if whole > 0 else 0.0


# ---------- sampling ----------

def _disks(cfg: dict) -> list[dict]:
    out = []
    raw = cfg.get("disks") or ["/"]
    for item in raw if isinstance(raw, list) else ["/"]:
        path, label = (str(item.get("path", "")), str(item.get("label", ""))) if isinstance(item, dict) else (str(item), "")
        try:
            u = shutil.disk_usage(path)
            out.append({"label": label or path, "used": u.used, "total": u.total, "pct": _pct(u.used, u.total)})
        except (OSError, ValueError):
            out.append({"label": label or path, "used": None, "total": None, "pct": None})  # that row only
    return out


def _tcp_up(target: str) -> bool:
    host, _, port = target.rpartition(":")
    try:
        with socket.create_connection((host, int(port)), timeout=1.0):
            return True
    except (OSError, ValueError):
        return False


def sample_once(cfg: dict | None = None, now: float | None = None) -> dict:
    """Take one sample and append it to the history. Metrics that cannot be read stay None."""
    global _error
    cfg = config() if cfg is None else cfg
    root = _proc_root(cfg)
    now = time.time() if now is None else now
    point: dict = {"t": int(now), "cpu": None, "mem": None, "rx": None, "tx": None}
    errors = []
    try:
        busy, total = parse_cpu((root / "stat").read_text())
        p = _prev.get("cpu")
        if p and total > p[1]:
            point["cpu"] = _pct(busy - p[0], total - p[1])
        _prev["cpu"] = (busy, total)
    except (OSError, ValueError, IndexError) as exc:
        errors.append(f"cpu: {exc}")
    try:
        used, total = parse_meminfo((root / "meminfo").read_text())
        point["mem"] = _pct(used, total)
        point["mem_used"], point["mem_total"] = used, total
    except (OSError, ValueError, KeyError) as exc:
        errors.append(f"mem: {exc}")
    try:
        # /proc/net is per network namespace; a container sees only its own, so pid 1 of a mounted host /proc is used
        net = root / "net" / "dev" if str(root) == "/proc" else root / "1" / "net" / "dev"
        rx, tx = parse_net(net.read_text(), str(cfg.get("net_interface") or ""))
        p = _prev.get("net")
        if p and now > p[2]:
            point["rx"] = max(0, int((rx - p[0]) / (now - p[2])))
            point["tx"] = max(0, int((tx - p[1]) / (now - p[2])))
        _prev["net"] = (rx, tx, now)
    except (OSError, ValueError) as exc:
        errors.append(f"net: {exc}")
    try:
        load = [float(x) for x in (root / "loadavg").read_text().split()[:3]]
    except (OSError, ValueError):
        load = None
    _error = "; ".join(errors)
    with _lock:
        _history.append(point)
        _latest.clear()
        _latest.update(point, load=load, disks=_disks(cfg))
    if errors:
        log.warning("sysmon: could not read %s", _error)
    return point


def _refresh_services() -> None:
    state = {}
    for s in load_services():
        if s.get("check"):
            state[s["id"]] = "up" if _tcp_up(s["check"]) else "down"
    with _lock:
        _services_state.clear()
        _services_state.update(state)


def _loop() -> None:
    while True:
        cfg = config()
        try:
            with _lock:
                want = _int(cfg.get("history"), DEFAULTS["history"], 10, 2000)
                if _history.maxlen != want:
                    items = list(_history)[-want:]
                    _history.clear()
                    globals()["_history"] = deque(items, maxlen=want)
            if spaces.feature_on("sysmon", cfg):
                sample_once(cfg)
                _refresh_services()
        except Exception:  # noqa: BLE001 - keep sampling, never take the server down
            log.exception("sysmon sampling failed")
        time.sleep(_int(cfg.get("interval"), DEFAULTS["interval"], 5, 300))


def start() -> None:
    """Start the sampler once (a no-op while the feature is off)."""
    global _thread
    if _thread is not None or not enabled():
        return
    _thread = threading.Thread(target=_loop, name="nakama-sysmon", daemon=True)
    _thread.start()


# ---------- services ----------

def load_services(path: Path | None = None) -> list[dict]:
    """Rows from services.json. A bad entry becomes an 'unknown' row; a bad file gives an empty list."""
    path = path or SERVICES_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        log.warning("sysmon: cannot read %s: %s", path.name, exc)
        return []
    if isinstance(data, dict):
        data = data.get("services")
    if not isinstance(data, list):
        return []
    rows = []
    for i, e in enumerate(data[:MAX_SERVICES]):
        if not isinstance(e, dict) or not str(e.get("name") or "").strip():
            rows.append({"id": f"#{i}", "name": "(登録を確認してください)", "description": "", "url": "", "check": "", "bad": True})
            continue
        url = str(e.get("url") or "").strip()
        check = str(e.get("check") or "").strip()
        rows.append({"id": f"#{i}", "name": str(e["name"]).strip()[:60], "description": str(e.get("description") or "")[:200],
                     "url": url if url.startswith(("http://", "https://")) else "",
                     "check": check if check.rpartition(":")[2].isdigit() and check.rpartition(":")[0] else "",
                     "bad": bool(url and not url.startswith(("http://", "https://"))) or bool(check and not check.rpartition(":")[2].isdigit())})
    return rows


def services_view() -> list[dict]:
    with _lock:
        st = dict(_services_state)
    out = []
    for s in load_services():
        status = "unknown" if s["bad"] else st.get(s["id"], "unknown" if s["check"] else "")
        out.append({"name": s["name"], "description": s["description"], "url": s["url"], "status": status})
    return out


def view() -> dict:
    """What GET /api/sysmon returns. Raises FileNotFoundError (404) while the feature is off."""
    cfg = config()
    if not spaces.feature_on("sysmon", cfg):
        raise FileNotFoundError("sysmon is disabled")
    start()
    with _lock:
        latest, history = dict(_latest), list(_history)
    return {"interval": _int(cfg.get("interval"), DEFAULTS["interval"], 5, 300), "latest": latest, "history": history,
            "error": _error, "services": services_view()}
