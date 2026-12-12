"""What a household or open read may see of the server row (security
review 2026-11-23 L59). No imports beyond the standard library: the web
process uses it too."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

#: How a "waiting for the house's name" line starts (server.py); what
#: follows it can carry the core's or Docker's own text, which only an admin
#: reads (:func:`household_server`).
WAITING_PREFIX = "waiting before starting the Kiwix server"

# The server card's fields. Never the archive folder (the OS account's
# path), which only the household-tier overview carries.
SERVER_FIELDS = (
    "managed", "desired_state", "status", "container_state",
    "container_name", "image_tag", "http_port", "external_url",
    "book_count", "last_error", "last_checked_at", "last_online_at",
)


#: The room id prefix the core gives a phone's (or a browser chat's) turns.
PHONE_ROOM_PREFIX = "phone-"

#: A SQL condition on ``kiwix_lookups``: the History rows any paired device
#: may read (security round 7, R7-KIWIX-1). A lookup asked in a chat is
#: private like the chat (1.5.0: a home-server chat is its device's and the
#: admins'; the phone's own chat is never stored on the house), so since
#: 1.4.3 none is recorded; rows from before that (origin ``lookup_source``,
#: or a turn credited to a ``phone-`` room) are left to admins until the
#: retention window deletes them. Room voice lookups and the Library's
#: own search stay household reads, as the core's own voice history is.
HOUSEHOLD_LOOKUPS_SQL = (
    "(origin <> 'lookup_source' AND "
    f"(room_id IS NULL OR room_id NOT LIKE '{PHONE_ROOM_PREFIX}%'))"
)


def public_url(url: str | None) -> str | None:
    """The URL without any user name or password in it."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return None
    if "@" not in parts.netloc:
        return url
    if ":" in host:
        host = f"[{host}]"
    netloc = host + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


_SUFFIXED = re.compile(r"-[0-9a-f]{8}\Z")


def household_server(card: dict[str, Any] | None) -> dict[str, Any] | None:
    """The server card as a household device may read it: without this
    house's suffix in the container name, and without the core's or Docker's
    own error text from a name that isn't settled yet. Admin reads keep both."""
    if card is None:
        return None
    out = dict(card)
    if isinstance(out.get("container_name"), str):
        out["container_name"] = _SUFFIXED.sub("", out["container_name"])
    err = out.get("last_error")
    if isinstance(err, str) and err.startswith(WAITING_PREFIX):
        out["last_error"] = WAITING_PREFIX
    return out


def public_server(row: dict[str, Any] | None, *, admin: bool = False) -> dict[str, Any] | None:
    """The server card's fields of a ``kiwix_server`` row, credentials
    stripped from the external URL, times as ISO strings; for a household
    device (the default) see :func:`household_server`."""
    if row is None:
        return None
    out = {}
    for k in SERVER_FIELDS:
        if k not in row:
            continue
        v = row[k]
        if k == "external_url":
            v = public_url(v)
        out[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return out if admin else household_server(out)
