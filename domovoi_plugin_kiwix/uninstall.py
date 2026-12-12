"""Uninstall cleanup (Domovoi SDK 1.22, ``ctx.on_uninstall``).

The core runs :func:`run` once when the plugin is uninstalled, with the
admin's data choice, before it removes the plugin's files and (on purge)
its schema (lookup history, download list) and data folder.

* ``keep`` and ``purge``: the server container is removed (``docker rm
  -f``: kiwix-serve only reads the archives, read-only, so there is
  nothing to close first). That is the container under the "Container
  name" setting, the one the server row recorded (if the setting changed
  since), and ``<name>-previous``: what a swap interrupted half way leaves
  (provision._replace_container), possibly still running. Like the rest
  of the plugin, the container is known by its name; a name that isn't a
  container name, or is one of the core's own, is never touched.
* ``purge`` also deletes the unfinished downloads: the ``*.part`` files in
  the archive folder's ``.incoming`` staging folder (and that folder, when
  nothing else is in it). They are the plugin's own and resume only from
  the download list that purge deletes.

The books themselves are never deleted here. They live in the archive
folder the household chose ("Archive folder", default ``~/Kiwix/zims``),
not in the plugin's data folder, so a purge leaves them. Only if that
folder was put inside the plugin's data folder does the core's own purge
of the data folder take them; the uninstall dialog's purge line says so.

The plugin runs no network or volume of its own (the container is on
Docker's default network, with the archive folder as a read-only bind
mount), so there is nothing else to remove.

Only this house's server is removed (SDK 1.27, names.py): the setting's
name is this house's (``<name>-<house suffix>``, or the bare name it
adopted), and a container found under one of the names is removed only
when ``ctx.docker_owned`` says it is this house's. When those names can't
be settled yet (the house's identity unknown, Docker not answering)
nothing is removed, and the admin hears why.

Before any of that, :func:`server.settle` makes sure no reconcile can
start the server again (the watchdog and downloader have already stopped
for an enabled plugin; a background refresh still running is cancelled).
The core gives the hook 180 seconds in all (the manifest declares
``[[containers]]``); every docker call has its own timeout inside that,
and a failure is raised in plain words, so the admin reads "Kiwix Offline
Library's cleanup failed: ...; its server may still be running".
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

from domovoi_plugin_kiwix import names as names_mod
from domovoi_plugin_kiwix import provision, server

log = logging.getLogger(__name__)

# Inside the core's 180 s: settle 15 (+ 10 to cancel a stuck pass)
# + ps 15 + rm 45 + the .part files 20 = 105.
SETTLE_SEC = 15.0
LIST_SEC = 15.0
RM_SEC = 45.0
FILES_SEC = 20.0

# Docker's own container-name rule.
_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}\Z")
# The core's own containers (merged with the core's list when it has one).
_CORE_NAMES = frozenset({
    "domovoi-postgres", "domovoi-flyway", "domovoi-flyway-test",
    "domovoi-searxng", "domovoi-letta", "domovoi-tor", "domovoi-fh-listener",
})
_CORE_PREFIXES = ("domovoi-mpd-", "domovoi-decode-")

_UNREACHABLE = (
    "cannot connect to the docker daemon",
    "error during connect",
    "is the docker daemon running",
    "docker daemon is not running",
    "permission denied while trying to connect",
)


class CleanupError(RuntimeError):
    """Why the server could not be removed, in words for the admin."""


def _core_names() -> tuple[frozenset[str], tuple[str, ...]]:
    try:
        from domovoi.container_guard.model import (
            RESERVED_CONTAINER_NAMES,
            RESERVED_CONTAINER_PREFIXES,
        )
    except Exception:  # noqa: BLE001 — an older core: the local copy
        return _CORE_NAMES, _CORE_PREFIXES
    return (_CORE_NAMES | frozenset(RESERVED_CONTAINER_NAMES),
            _CORE_PREFIXES + tuple(RESERVED_CONTAINER_PREFIXES))


def _usable(name: str) -> bool:
    names, prefixes = _core_names()
    return bool(_NAME_RE.match(name or "")) and name not in names and not name.startswith(prefixes)


def _reason(what: str, err: str) -> str:
    text = (err or "").strip()
    if any(marker in text.lower() for marker in _UNREACHABLE):
        return "Docker isn't running or can't be reached, so the Kiwix server was not stopped"
    first = text.splitlines()[0][:160] if text else "no error text"
    return f"{what} failed: {first}"


async def _docker(what: str, *args: str, timeout: float) -> str:
    try:
        rc, out, err = await provision._run_docker(*args, timeout=timeout)
    except asyncio.TimeoutError:
        raise CleanupError(f"{what} did not finish within {timeout:.0f} seconds") from None
    except OSError as e:
        raise CleanupError(f"the docker command could not be run ({e.strerror or e})") from None
    if rc != 0:
        raise CleanupError(_reason(what, err))
    return out


async def candidates(sdk: Any) -> list[str]:
    """The names the server may run under: the setting's, the row's, and
    each one's ``-previous``."""
    managed = bool(getattr(sdk.config, "manage_server", True))
    # With "Manage the server" off the plugin never touches a container, so a
    # household's own Kiwix may run under the setting's name: only a name the
    # plugin itself created a container under (the row: managed, with the
    # signature written when the container is made) is removed then.
    try:
        row = await server.read_row(sdk)
    except Exception as e:  # noqa: BLE001 — the setting's name still goes
        log.info("kiwix: uninstall: the server row can't be read (%s)", e)
        row = None
    setting = str(getattr(sdk.config, "container_name", "") or "")
    if managed and names_mod.supported() and _usable(setting):
        # This house's name for it (names.py); a plugin never run on SDK
        # 1.27 decides here, the same way it would have at its first start.
        try:
            setting = await names_mod.ensure(sdk, row)
        except names_mod.NotSettled as e:
            raise CleanupError(
                f"it can't be told yet which Kiwix server is this house's ({e}), "
                "so none was removed") from None
    names = [setting] if managed else []
    if row and row.get("container_name") and (
            managed or (row.get("managed") and row.get("zims_signature"))):
        names.append(str(row["container_name"]))
    out: list[str] = []
    for name in names:
        if not _usable(name):
            continue            # nor its "-previous": the name isn't the plugin's to use
        for each in (name, f"{name}{provision.PREVIOUS_SUFFIX}"):
            if _usable(each) and each not in out:
                out.append(each)
    return out


def remove_unfinished_downloads(zim_dir: str) -> int:
    """Delete ``<zim_dir>/.incoming/*.part`` (regular files only) and the
    folder when it is then empty. Never a ``.zim``, never anything else.
    Returns how many files went."""
    incoming = Path(zim_dir).expanduser() / provision.INCOMING_DIRNAME
    if incoming.is_symlink() or not incoming.is_dir():
        return 0
    gone = 0
    for part in incoming.glob("*.part"):
        if part.is_file() and not part.is_symlink():
            part.unlink()
            gone += 1
    try:
        incoming.rmdir()            # only when nothing else is in it
    except OSError:
        pass
    return gone


async def run(sdk: Any, data: str) -> None:
    """Remove the Kiwix server for an uninstall (``data``: keep or purge)."""
    if data not in ("keep", "purge"):
        raise CleanupError(f"unknown data choice {data!r}")
    await server.settle(SETTLE_SEC)

    docker_error: CleanupError | None = None
    if not provision.docker_available():
        if getattr(sdk.config, "manage_server", True):
            docker_error = CleanupError(
                "the docker command was not found, so the Kiwix server was not stopped")
        else:
            # The household runs Kiwix itself and this machine has no
            # docker: nothing of this plugin's can be running here.
            log.info("kiwix: uninstall: no docker CLI and the server is not managed; nothing to stop")
    else:
        try:
            await _remove_server(sdk, data)
        except CleanupError as e:
            docker_error = e

    if data == "purge":
        # Not held up by a docker failure: these are plain files.
        zim_dir = str(getattr(sdk.config, "zim_dir", "") or "")
        if zim_dir:
            try:
                gone = await asyncio.wait_for(
                    asyncio.to_thread(remove_unfinished_downloads, zim_dir), FILES_SEC)
            except (OSError, asyncio.TimeoutError) as e:
                why = getattr(e, "strerror", None) or "it took too long"
                files = f"the unfinished downloads could not be deleted ({why})"
                if docker_error is not None:
                    raise CleanupError(f"{docker_error}; {files}") from None
                raise CleanupError(files) from None
            if gone:
                log.info("kiwix: uninstall (purge): deleted %d unfinished download(s)", gone)
    if docker_error is not None:
        raise docker_error


async def _labels(name: str) -> dict[str, str]:
    """The labels of container ``name``, as JSON (never split from text)."""
    out = await _docker("docker inspect", "inspect", "--type", "container",
                        "--format", "{{json .Config.Labels}}", "--", name, timeout=LIST_SEC)
    try:
        found = json.loads(out.strip() or "null")
    except ValueError:
        raise CleanupError(f"Docker's answer about the container '{name}' couldn't be read") from None
    return {str(k): str(v) for k, v in found.items()} if isinstance(found, dict) else {}


async def _remove_server(sdk: Any, data: str) -> None:
    wanted = await candidates(sdk)
    if not wanted:
        return
    filters: list[str] = []
    for name in wanted:
        filters += ["--filter", f"name={name}"]
    # The name filter matches part of a name: keep only exact ones, and only
    # this house's (names.owned: its label, or a name it adopted).
    listed = {n.strip() for n in (await _docker(
        "docker ps", "ps", "-a", *filters, "--format", "{{.Names}}", timeout=LIST_SEC)).splitlines()}
    here = [n for n in wanted if n in listed]
    allowed: list[str] = []
    left: list[str] = []            # found, and not this house's to remove
    bases: set[str] = set()         # the adopted sets this house may release
    for n in here:
        labels = await _labels(n)
        if not names_mod.owned(n, labels):
            left.append(n)
            continue
        if names_mod.supported():
            # An adopted name is removed only under the claim of its own set,
            # whatever the Container name setting says now (names.guard).
            try:
                await names_mod.guard(n, fresh=True)
            except names_mod.ClaimedElsewhere as e:
                log.warning("kiwix: uninstall (%s): left %s alone: %s", data, n, e)
                left.append(n)
                continue
            except names_mod.NotSettled as e:
                raise CleanupError(
                    f"it can't be told yet whether the Kiwix server '{n}' is this house's "
                    f"({e}), so none was removed") from None
            if names_mod.adopted_only(n, labels):
                bases.add(names_mod.set_base(n))
        allowed.append(n)
    for n in wanted:                # a set whose container is already gone keeps no claim
        if n not in left and names_mod.adopted_only(n, {}):
            bases.add(names_mod.set_base(n))
    if not allowed:
        log.info("kiwix: uninstall (%s): no Kiwix server container to remove", data)
    else:
        await _docker("docker rm", "rm", "-f", *allowed, timeout=RM_SEC)
        log.info("kiwix: uninstall (%s): removed %s", data, ", ".join(allowed))
    # Last, and only when it is this house's: the claim of each adopted set
    # removed (never one of a set that was left).
    for base in sorted(bases):
        try:
            await names_mod.release(base)
        except names_mod.NotSettled as e:
            log.info("kiwix: uninstall: the claim volume %s was not removed (%s)", base, e)
    if left:
        quoted = ", ".join(f"'{n}'" for n in left)
        raise CleanupError(
            f"the Kiwix container {quoted} on this machine is not this house's "
            "(it belongs to another Domovoi house, or this house can't tell), so it "
            "was left running; remove it by hand if it is this house's own")
