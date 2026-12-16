"""
Sign-in through the Arena Portal: when PORTAL_URL and PORTAL_APP_KEY are set
(see use-portal.sh), ArenaHub accounts are the Portal's accounts. The Portal
checks the password and says which ArenaHub role the person has (from their
ArenaHub permissions there); ArenaHub keeps a local row for them so the rest
of the app (audit, favorites, last login) works unchanged.

Every request by a Portal-signed-in user is re-checked against the Portal at
most once a minute, so removing someone or taking their ArenaHub permission
away takes effect within a minute, not when their 8-hour token runs out.
If the Portal cannot be reached, signed-in people stay signed in and local
ArenaHub accounts can sign in, so a Portal outage never locks the hub.
"""

from __future__ import annotations

import logging
import time
from typing import Optional

import httpx

from ..config import settings

log = logging.getLogger(__name__)

RECHECK_SECONDS = 60


class PortalUnreachable(Exception):
    pass


def enabled() -> bool:
    return bool(settings.PORTAL_URL and settings.PORTAL_APP_KEY)


async def _post(path: str, body: dict) -> tuple[int, dict]:
    """POST to the Portal's app API. Replaced in tests."""
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.post(
                settings.PORTAL_URL.rstrip("/") + "/portal/api/apps/" + path,
                json=body,
                headers={"X-App-Key": settings.PORTAL_APP_KEY},
            )
    except httpx.HTTPError as e:
        raise PortalUnreachable(str(e)) from e
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 500 or r.status_code == 404:
        raise PortalUnreachable(f"HTTP {r.status_code}")
    return r.status_code, data


async def check(username: str, password: str, ip: str = "") -> Optional[dict]:
    """The person's Portal record ({username, name, email, hubRole, ...}) if the
    password is right, None if it is wrong. Raises PortalUnreachable."""
    status, data = await _post("check", {"username": username, "password": password, "ip": ip})
    if status == 200:
        _cache[data.get("username", username).lower()] = (time.monotonic(), {**data, "active": True})
        return data
    if status == 429:
        raise TooManyAttempts()
    if status == 401 and "app key" in str(data.get("error", "")):
        log.error("The Portal does not know this ArenaHub's key; pair it again (use-portal.sh)")
        raise PortalUnreachable("unknown app key")
    return None


class TooManyAttempts(Exception):
    pass


_cache: dict[str, tuple[float, dict]] = {}


async def current(username: str) -> Optional[dict]:
    """The person's current Portal record ({active, hubRole, ...}), re-read at
    most once a minute. None when the Portal cannot be reached (keep trusting
    the token)."""
    key = username.lower()
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < RECHECK_SECONDS:
        return hit[1]
    try:
        status, data = await _post("user", {"username": username})
    except PortalUnreachable:
        return hit[1] if hit else None
    if status != 200:
        return hit[1] if hit else None
    _cache[key] = (time.monotonic(), data)
    return data


def forget() -> None:
    _cache.clear()
