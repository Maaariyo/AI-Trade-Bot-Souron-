"""One guarded way to fetch an owner-supplied URL (transcript PDFs, RSS feeds).

Every hop, including redirects, must be https, must not be an IP literal or a
local name, and must not be on the CLAUDE.md rule-5 list of sites that are never
fetched programmatically. Bodies are size-capped.
"""

import ipaddress
import urllib.request
from typing import Any
from urllib.parse import urlparse

# CLAUDE.md non-negotiable 5: never fetch from these programmatically.
BLOCKED_HOSTS = ("nseindia.com", "bseindia.com", "screener.in", "moneycontrol.com")
USER_AGENT = "NiveshCouncil/0.1 (personal research)"


class FetchRefused(ValueError):
    pass


def check_url(url: str) -> str:
    """Return the normalised host, or raise FetchRefused."""
    parts = urlparse(url)
    host = (parts.hostname or "").rstrip(".").lower()
    if parts.scheme != "https" or not host:
        raise FetchRefused(f"URL must be https: {url}")
    if host == "localhost" or host.endswith(".localhost") or "." not in host:
        raise FetchRefused(f"local host refused: {host}")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise FetchRefused(f"IP addresses are refused: {host}")
    if any(host == b or host.endswith("." + b) for b in BLOCKED_HOSTS):
        raise FetchRefused(
            f"{host} is not fetched automatically (CLAUDE.md rule 5). "
            "Download the file yourself and pass --file."
        )
    return host


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> urllib.request.Request | None:
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_CheckedRedirects)


def fetch_https(url: str, *, max_bytes: int, timeout: float = 30.0) -> bytes:
    check_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with _opener.open(req, timeout=timeout) as resp:
        check_url(resp.geturl())
        data: bytes = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise FetchRefused(f"response larger than {max_bytes} bytes: {url}")
    return data
