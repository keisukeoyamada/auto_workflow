"""Per-user encrypted store for the family / guest chat log and notes (stdlib only).

Cipher: the `cryptography` package is not a dependency of this project, so the file is protected with a
stdlib construction: HMAC-SHA256 in counter mode as the keystream, then an HMAC-SHA256 tag over
nonce + ciphertext (encrypt-then-MAC, separate sub-keys derived from the master key). A tampered file is
rejected instead of being decrypted.

The master key lives in its own file (NAKAMA_USERKEY_FILE, default userkey/userstore.key; mode 600, git-ignored,
created on first use). One file per user in workspace/userdata/; the file name is an HMAC of the user id, so
neither the id nor any name appears on disk. Conversation text is never logged.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .config import ROOT, WORKSPACE_DIR

RETENTION_DAYS = 90
_lock = threading.RLock()


def data_dir() -> Path:
    return Path(os.environ.get("NAKAMA_USERDATA_DIR") or WORKSPACE_DIR / "userdata")


def key_file() -> Path:
    return Path(os.environ.get("NAKAMA_USERKEY_FILE") or ROOT / "userkey" / "userstore.key")


def _master() -> bytes:
    path = key_file()
    with _lock:
        try:
            raw = bytes.fromhex(path.read_text(encoding="ascii").strip())
            if len(raw) >= 32:
                return raw
        except (OSError, ValueError):
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = secrets.token_bytes(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(raw.hex())
        os.chmod(path, 0o600)
        return raw


def _sub(label: bytes) -> bytes:
    return hmac.new(_master(), b"nakama-userstore|" + label, hashlib.sha256).digest()


def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < n:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:n])


def encrypt(plain: bytes) -> bytes:
    nonce = secrets.token_bytes(16)
    ct = bytes(a ^ b for a, b in zip(plain, _stream(_sub(b"enc"), nonce, len(plain))))
    tag = hmac.new(_sub(b"mac"), nonce + ct, hashlib.sha256).digest()
    return b"NU1" + nonce + ct + tag


def decrypt(blob: bytes) -> bytes:
    if not blob.startswith(b"NU1") or len(blob) < 3 + 16 + 32:
        raise ValueError("bad file")
    nonce, ct, tag = blob[3:19], blob[19:-32], blob[-32:]
    if not hmac.compare_digest(tag, hmac.new(_sub(b"mac"), nonce + ct, hashlib.sha256).digest()):
        raise ValueError("bad file")
    return bytes(a ^ b for a, b in zip(ct, _stream(_sub(b"enc"), nonce, len(ct))))


def _path(uid: str) -> Path:
    name = hmac.new(_sub(b"name"), uid.encode("utf-8"), hashlib.sha256).hexdigest()[:40]
    return data_dir() / f"{name}.bin"


def exists(uid: str) -> bool:
    return _path(uid).is_file()


def _empty() -> dict[str, Any]:
    return {"chat": [], "memo": [], "usage": {}}


def load(uid: str) -> dict[str, Any]:
    try:
        data = json.loads(decrypt(_path(uid).read_bytes()).decode("utf-8"))
    except (OSError, ValueError):
        return _empty()
    return data | {k: v for k, v in _empty().items() if k not in data} if isinstance(data, dict) else _empty()


def _save(uid: str, data: dict[str, Any]) -> None:
    path = _path(uid)
    if not data["chat"] and not data["memo"] and not data["usage"]:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(encrypt(json.dumps(data, ensure_ascii=False).encode("utf-8")))
    tmp.replace(path)


def update(uid: str, fn) -> Any:
    """Load this user's data, let `fn` change it in place, save. Returns fn's result."""
    with _lock:
        data = load(uid)
        result = fn(data)
        _save(uid, data)
        return result


def add_item(data: dict, kind: str, **fields) -> dict:
    item = {"id": uuid.uuid4().hex[:12], "t": time.time(), **fields}
    data[kind].append(item)
    return item


def purge_old(now: float | None = None, days: int = RETENTION_DAYS) -> int:
    """Delete chat messages / notes older than `days` (by their last change); returns how many were removed."""
    cutoff = (now or time.time()) - days * 86400
    removed = 0
    folder = data_dir()
    if not folder.is_dir():
        return 0
    with _lock:
        for path in folder.glob("*.bin"):
            try:
                data = json.loads(decrypt(path.read_bytes()).decode("utf-8"))
            except (OSError, ValueError):
                continue
            for kind in ("chat", "memo"):
                keep = [x for x in data.get(kind, []) if x.get("u", x.get("t", 0)) >= cutoff]
                removed += len(data.get(kind, [])) - len(keep)
                data[kind] = keep
            data["usage"] = {d: n for d, n in data.get("usage", {}).items() if d >= time.strftime("%Y-%m-%d", time.localtime(cutoff))}
            tmp = path.with_suffix(".tmp")
            if not data["chat"] and not data["memo"] and not data["usage"]:
                path.unlink(missing_ok=True)
                continue
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(encrypt(json.dumps(data, ensure_ascii=False).encode("utf-8")))
            tmp.replace(path)
    return removed


def start_daily_purge() -> None:
    """Purge now and then once a day, in a daemon thread."""
    def loop():
        while True:
            try:
                purge_old()
            except Exception:  # noqa: BLE001 - never log content; the next round retries
                pass
            time.sleep(86400)
    threading.Thread(target=loop, daemon=True, name="userstore-purge").start()
