from __future__ import annotations

from urllib.parse import urlsplit


def normalize_url(url: str) -> str:
    """Reduce a URL to a comparable key: no scheme, no www, query, fragment or trailing slash."""
    parts = urlsplit(url.strip())
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/").lower()
    return f"{host}{path}"
