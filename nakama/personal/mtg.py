"""MTG tab (Personal): shows the owner's MTG Tracker (a separate app on the NAS) inside the dashboard.

fleet.yaml:
    mtg:
      enabled: true
      url: "https://<nas>.<tailnet>.ts.net:8443/"   # the tracker over HTTPS (tailscale serve on the NAS)

The browser loads the URL in an iframe; nakama does not proxy it. Use an https:// URL: an http:// page inside a
dashboard opened over HTTPS is blocked by the browser (mixed content). The URL is handed out by the owner-only
GET /api/mtg (not in GUEST_TAB_APIS), so a family login neither sees the tab nor learns the address.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from .. import spaces
from ..config import ConfigError, load_fleet


def config() -> dict:
    try:
        cfg = getattr(load_fleet(), "mtg", None)
    except ConfigError:
        return {}
    return cfg if isinstance(cfg, dict) else {}


def check_url(url: str) -> str:
    """The configured URL if it is a plain http(s) address with a host; ValueError otherwise."""
    url = str(url or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("mtg.url must be an http(s) URL, e.g. https://<nas>.<tailnet>.ts.net:8443/")
    return url


def view() -> dict:
    """What GET /api/mtg returns. FileNotFoundError (404) while off; ValueError (400) for a bad URL."""
    cfg = config()
    if not spaces.feature_on("mtg", cfg):
        raise FileNotFoundError("mtg is disabled")
    url = check_url(cfg.get("url", ""))
    return {"url": url, "https": url.startswith("https://")}
