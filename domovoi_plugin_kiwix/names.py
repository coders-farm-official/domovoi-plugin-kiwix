"""This house's Docker names for the Kiwix server container (Domovoi 1.6.0,
SDK 1.27; the core's docs/PLUGIN_DEVELOPMENT.md, "Docker names").

Two Domovoi houses can share one machine. Before SDK 1.27 the server ran
under the name in the ``container_name`` setting (``domovoi-kiwix``) on
every house, so a second house's Library replaced the first one's server,
and its uninstall removed it. On SDK 1.27 the container is
``ctx.docker_name(<setting>)`` (``domovoi-kiwix-<house suffix>``; a swap's
``<name>-previous`` follows it, provision._replace_container) and carries
this house's label.

**An existing house keeps its server exactly as it is.** Once, before the
first reconcile on SDK 1.27, the plugin judges whether the container under
the setting's bare name is this house's (:func:`_judge`) and records the
answer with ``ctx.adopt_legacy`` (group ``kiwix``: the container and its
``-previous``). Adopted, the names stay bare for good and nothing is added
to the container's shape (no label), so its signature is unchanged and it
is not recreated. Declined (nothing there, or not this house's), this
house's server gets a suffixed, labelled name.

The container is this house's when this house's own record says it
created a container under that name (the server row's signature, written
only after a create) on the port the container publishes, and the folder
it serves at ``/data`` is this house's archive folder (Docker Desktop's WSL
form doesn't say which folder it is: that is a doubt). When in doubt the
answer is no: a new suffixed server beside the old one is safe;
adopting another house's is not.

**A record is not proof, so an adopted name carries a claim.** Both of two
houses that ran the plugin before 1.6.0 can hold a record that matches the one
old server, and a restored copy of a house carries the first house's record
and decision. What only one house can own is a Docker object: a small
labelled volume, ``<setting>-claim`` (:func:`claim`), made by the first house
to act on the server under its bare name. Before any action that stops,
removes, replaces or starts it, the claim must be this house's
(:func:`guard`); when it is another house's, the plugin changes nothing and
says so (:class:`ClaimedElsewhere`). On an older core (no house identity)
there is no claim, but a container that carries a house label is another
house's, and is left alone.

While the house doesn't know its identity yet (SDK 1.27 at boot), or Docker
doesn't answer the look, :class:`NotSettled` is raised: nothing is
created, stopped or removed, and the next pass tries again. On an older
core the names are the bare ones, as always.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

#: The adoption decision's name.
GROUP = "kiwix"
#: Where the server mounts the archive folder (provision.run_args).
_DATA_MOUNT = "/data"


#: The label a Docker object carries for the house that made it
#: (``domovoi.docker_names.HOUSE_LABEL``). Written out here because an older
#: core has no such module; the same string, and only a 1.6.0 core writes it.
HOUSE_LABEL = "org.domovoi.house"
#: The plugin's own label on the claim volume.
OWNER_LABEL = "org.domovoi.plugin"
OWNER = "kiwix"
#: Longest "Container name" setting: with ``-<house suffix>``, ``-previous``
#: and ``-claim`` added it stays inside Docker's limits (and uninstall's).
MAX_SETTING_LEN = 100
_SETTING_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\Z")


class NotSettled(RuntimeError):
    """The server's name can't be told yet. Create, stop and remove
    nothing."""


class ClaimedElsewhere(RuntimeError):
    """The server under this name belongs to another Domovoi house. Change
    nothing; the message is for the household."""


def valid_setting(value: object) -> bool:
    """Whether the "Container name" setting is a name Docker takes, short
    enough for every name made from it."""
    text = str(value or "")
    return len(text) <= MAX_SETTING_LEN and bool(_SETTING_RE.match(text))


_CTX: Any = None


def bind(ctx: Any) -> None:
    """Keep the plugin context (register): the SDK 1.27 calls are on it."""
    global _CTX
    _CTX = ctx
    _CLAIMED.clear()
    _CLEANED.clear()


def supported() -> bool:
    """The core has per-house Docker names (SDK 1.27)."""
    return _CTX is not None and hasattr(_CTX, "adopt_legacy")


def _identity_unknown() -> type[BaseException]:
    from domovoi.docker_names import IdentityUnknown  # SDK 1.27

    return IdentityUnknown


def bases(setting: str) -> list[str]:
    """What one decision covers: the server under the setting's name and
    the name a swap gives the running one (provision.PREVIOUS_SUFFIX)."""
    from domovoi_plugin_kiwix import provision

    return [setting, f"{setting}{provision.PREVIOUS_SUFFIX}"]


def container_name(setting: str) -> str:
    """This house's name for the server the setting names. Raises
    :class:`NotSettled` on SDK 1.27 until the decision is recorded."""
    if not valid_setting(setting):
        raise NotSettled("the Container name setting isn't a name Docker takes")
    if not supported():
        return setting
    if _CTX.legacy_decision(GROUP) is None:
        raise NotSettled("this house's name for the Kiwix server isn't settled yet")
    try:
        return _CTX.docker_name(setting)
    except _identity_unknown() as e:
        raise NotSettled(f"this house's identity isn't known yet ({e})") from None


def labels(name: str) -> dict[str, str]:
    """This house's label for a server under ``name``; none for a bare
    (adopted, or older core) name, whose shape must not change. Raises
    :class:`NotSettled` when the house can't say who it is right now: a
    server is never made without the label its name calls for."""
    if not supported():
        return {}
    sfx = _CTX.house_suffix
    if not sfx or not name.endswith("-" + sfx):
        return {}
    try:
        # Everything the core stamps (the house, and its home once known).
        return dict(_CTX.docker_labels())
    except _identity_unknown() as e:
        raise NotSettled(f"this house's identity isn't known yet ({e})") from None


def owned(name: str, object_labels: dict[str, str] | None) -> bool:
    """Whether a container under one of the plugin's names is this house's
    to remove. On an older core every one is, as before, except one that
    carries a house label: only a 1.6.0 core writes it, so it is certainly
    another house's."""
    if not supported():
        return not (object_labels or {}).get(HOUSE_LABEL)
    return bool(_CTX.docker_owned(name, object_labels or {}))


def foreign(object_labels: dict[str, str] | None) -> bool:
    """The object is labelled as ANOTHER house's (on an older core, which
    never writes the label: any house label)."""
    house = (object_labels or {}).get(HOUSE_LABEL)
    if not house:
        return False
    if not supported():
        return True
    return house != _CTX.house_suffix


# ─── the claim: proof a record can't give ───────────────────────────────────

_CLAIMED: dict[str, tuple[str, float]] = {}
#: How long a claim found to be this house's isn't asked about again.
_CLAIM_TTL = 60.0


def adopted() -> bool:
    """This house adopted the bare-named server (SDK 1.27)."""
    return supported() and _CTX.legacy_decision(GROUP) is True


def claim_volume(setting: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.\-]", "-", setting) + "-claim"


def _held_by(info: dict[str, Any] | None) -> str:
    found = info.get("labels") if info and isinstance(info.get("labels"), dict) else {}
    return str(found.get(HOUSE_LABEL) or "")


async def _volume(name: str) -> dict[str, Any] | None:
    """Labels of volume ``name``; None when there is none. Raises
    :class:`NotSettled` when Docker doesn't answer."""
    from domovoi_plugin_kiwix import provision

    try:
        rc, out, err = await provision._run_docker(
            "volume", "inspect", "--format", '{"labels":{{json .Labels}}}', "--", name,
            timeout=20.0)
    except (OSError, TimeoutError) as e:
        raise NotSettled(f"Docker didn't answer ({e})") from None
    if rc != 0:
        low = (err or "").lower()
        if "no such volume" in low and "docker.sock" not in low and "connect" not in low:
            return None
        raise NotSettled("Docker didn't answer: " + ((err or "").strip()[:160] or f"exit {rc}"))
    try:
        info = json.loads(out or "{}")
    except ValueError:
        raise NotSettled("Docker's answer about the claim couldn't be read") from None
    return info if isinstance(info, dict) else {"labels": {}}


def _claim_labels() -> dict[str, str]:
    try:
        getter = getattr(_CTX, "docker_volume_labels", None)
        mine = dict(getter()) if getter else {HOUSE_LABEL: _CTX.house_suffix}
    except _identity_unknown() as e:
        raise NotSettled(f"this house's identity isn't known yet ({e})") from None
    return {OWNER_LABEL: OWNER, **mine}


def set_base(name: str) -> str:
    """The name a server's claim is kept under: its own, without the
    ``-previous`` a swap gives it, whatever the Container name setting says
    now (an old set keeps the claim it was adopted under)."""
    suffix = "-previous"
    if name.endswith(suffix) and supported() and _CTX.docker_owned(name[: -len(suffix)], {}):
        return name[: -len(suffix)]
    return name


def adopted_only(name: str, object_labels: dict[str, str] | None) -> bool:
    """The object is this house's only through adoption: no house label, and
    a name this plugin adopted. Only a claim proves that."""
    return (supported() and not (object_labels or {}).get(HOUSE_LABEL)
            and bool(_CTX.docker_owned(name, {})))


async def claim(setting: str, *, fresh: bool = False) -> bool:
    """Whether the server under the setting's bare name is claimed by THIS
    house. The claim is a labelled volume only one house can own: found, it
    is ours when its house label is ours; missing, it is made, and asked
    about AGAIN (``docker volume create`` on a name that exists succeeds
    without changing its labels, so the second look decides a race).
    Raises :class:`NotSettled` while Docker doesn't answer."""
    from domovoi_plugin_kiwix import provision

    sfx = _CTX.house_suffix if supported() else None
    if not sfx:
        raise NotSettled("this house's identity isn't known yet")
    vol = claim_volume(setting)
    cached = None if fresh else _CLAIMED.get(vol)
    if cached and cached[0] == sfx and time.monotonic() < cached[1]:
        return True
    held = await _volume(vol)
    if held is None:
        args = ["volume", "create"]
        for k, v in sorted(_claim_labels().items()):
            args += ["--label", f"{k}={v}"]
        try:
            rc, _out, err = await provision._run_docker(*args, vol, timeout=20.0)
        except (OSError, TimeoutError) as e:
            raise NotSettled(f"Docker didn't answer ({e})") from None
        if rc != 0:
            raise NotSettled("Docker didn't answer: " + ((err or "").strip()[:160] or f"exit {rc}"))
        held = await _volume(vol)
        if held is None:
            raise NotSettled("Docker didn't keep the claim volume")
    ours = _held_by(held) == sfx
    if ours:
        _CLAIMED[vol] = (sfx, time.monotonic() + _CLAIM_TTL)
    else:
        _CLAIMED.pop(vol, None)
    return ours


_CLEANED: set[str] = set()


async def drop_stale_claim(setting: str) -> None:
    """This house's decision about the bare set is "not ours" (the core may
    decline for its own reasons, e.g. in a house it has proved to be a copy):
    a claim volume carrying THIS house's label would refuse the real owner
    for good, so it is removed. Another house's claim is never touched.
    Once per process and set; raises :class:`NotSettled` when Docker doesn't
    answer (the next pass tries again)."""
    from domovoi_plugin_kiwix import provision

    vol = claim_volume(setting)
    _CLAIMED.pop(vol, None)
    if vol in _CLEANED:
        return
    sfx = _CTX.house_suffix
    held = await _volume(vol)
    if held is not None and sfx and _held_by(held) == sfx:
        try:
            rc, _out, err = await provision._run_docker("volume", "rm", "--", vol, timeout=20.0)
        except (OSError, TimeoutError) as e:
            raise NotSettled(f"Docker didn't answer ({e})") from None
        if rc != 0:
            raise NotSettled("Docker didn't answer: " + ((err or "").strip()[:160] or f"exit {rc}"))
        log.info("kiwix: removed this house's claim on a server it does not own")
    _CLEANED.add(vol)


def refusal(name: str) -> str:
    """What the household is told when the server under ``name`` is another
    house's."""
    return (f"The Kiwix container '{name}' on this machine belongs to another "
            "Domovoi house, so this house leaves it alone. To run this house's "
            "own Kiwix server, change the Container name setting.")


async def guard(name: str, *, fresh: bool = False) -> None:
    """Before anything stops, removes, replaces or starts the server under
    ``name`` (this house's own name, an adopted bare one, or a ``-previous``):
    raises :class:`ClaimedElsewhere` when it is another house's, and
    :class:`NotSettled` when that can't be told. A container carrying
    another house's label is never ours, on any core. An object that is this
    house's only through adoption needs the claim of ITS OWN set (derived
    from its name, never from the Container name setting now). ``fresh``:
    look at Docker, not at a minute-old yes (uninstall, recreate)."""
    info = await _inspect(name)
    found = info.get("labels") if info and isinstance(info.get("labels"), dict) else {}
    if foreign(found):
        raise ClaimedElsewhere(refusal(name))
    if adopted_only(name, found):
        if not await claim(set_base(name), fresh=fresh):
            raise ClaimedElsewhere(refusal(name))


async def release(base: str) -> None:
    """Uninstall, last: remove the claim volume of the adopted set ``base``
    (:func:`set_base`), only when it is ours."""
    from domovoi_plugin_kiwix import provision

    if not adopted():
        return
    vol = claim_volume(base)
    held = await _volume(vol)
    _CLAIMED.pop(vol, None)
    if held is not None and _held_by(held) == _CTX.house_suffix:
        rc, _out, err = await provision._run_docker("volume", "rm", "--", vol, timeout=20.0)
        if rc != 0:
            log.info("kiwix: the claim volume wasn't removed: %s", (err or "").strip()[:160])


async def ensure(sdk: Any, row: dict[str, Any] | None) -> str:
    """Decide once (SDK 1.27), then :func:`container_name` for the setting.
    The decision is made before anything is created or reconciled."""
    setting = str(sdk.config.container_name)
    if not valid_setting(setting):
        raise NotSettled(
            "the Container name setting isn't a name Docker takes (letters, digits, "
            f"_ . - only, at most {MAX_SETTING_LEN} characters)")
    if supported() and _CTX.legacy_decision(GROUP) is None:
        try:
            # Said at once: no look at Docker, no wait inside adopt_legacy.
            _CTX.docker_labels()
        except _identity_unknown() as e:
            raise NotSettled(f"this house's identity isn't known yet ({e})") from None
        ours = await _judge(setting, str(sdk.config.zim_dir), row)
        if ours and getattr(_CTX, "legacy_adoptable", lambda: True)() is False:
            # The core already knows it will decline (a proved copy): no claim,
            # no mark in Docker at all.
            ours = False
        if ours:
            # A record both houses can carry is not proof: the claim is.
            await _docker_answers()
            ours = await claim(setting)
        if not ours:
            # A "no" is recorded for good: only once Docker has answered
            # (a daemon that is down must not read as "nothing there").
            await _docker_answers()
        try:
            stood = await _CTX.adopt_legacy(bases(setting), ours, group=GROUP)
        except _identity_unknown() as e:
            raise NotSettled(f"this house's identity isn't known yet ({e})") from None
        log.info("kiwix: the Kiwix server's Docker name: %s",
                 "the existing server is this house's, kept as it is" if stood
                 else "this house's own (suffixed) name")
    if supported() and _CTX.legacy_decision(GROUP) is False:
        # Declined (by the plugin, or by the core): never leave this house's
        # claim on a set it doesn't own.
        await drop_stale_claim(setting)
    return container_name(setting)


# ─── is the bare-named server this house's? ───────────────────────────────

def _absent(err: str | None) -> bool:
    """Docker said there is no such container (not: it couldn't be asked;
    a missing socket also says "no such file or directory")."""
    low = (err or "").lower()
    return (("no such container" in low or "no such object" in low)
            and "docker.sock" not in low and "connect" not in low)


async def _docker_answers() -> None:
    """Raises :class:`NotSettled` unless the Docker daemon answers."""
    from domovoi_plugin_kiwix import provision

    try:
        rc, _out, err = await provision._run_docker(
            "version", "--format", "{{.Server.Version}}", timeout=20.0)
    except (OSError, TimeoutError) as e:
        raise NotSettled(f"Docker didn't answer ({e})") from None
    if rc != 0:
        raise NotSettled("Docker didn't answer: " + ((err or "").strip()[:160] or f"exit {rc}"))


async def _inspect(name: str) -> dict[str, Any] | None:
    """Labels, mounts and published ports of container ``name``; None when
    there is none. Raises :class:`NotSettled` when Docker doesn't answer."""
    from domovoi_plugin_kiwix import provision

    fmt = ('{"labels":{{json .Config.Labels}},"mounts":{{json .Mounts}},'
           '"ports":{{json .HostConfig.PortBindings}}}')
    try:
        rc, out, err = await provision._run_docker(
            "inspect", "--type", "container", "--format", fmt, "--", name, timeout=20.0)
    except (OSError, TimeoutError) as e:
        raise NotSettled(f"Docker didn't answer ({e})") from None
    if rc != 0:
        if _absent(err):
            return None
        raise NotSettled("Docker didn't answer: " + ((err or "").strip()[:160] or f"exit {rc}"))
    try:
        info = json.loads(out or "{}")
    except ValueError:
        raise NotSettled("Docker's answer about the Kiwix server couldn't be read") from None
    return info if isinstance(info, dict) else None


def _host_ports(info: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    bindings = info.get("ports") if isinstance(info.get("ports"), dict) else {}
    for binds in bindings.values():
        for b in binds or []:
            if isinstance(b, dict) and b.get("HostPort"):
                out.add(str(b["HostPort"]))
    return out


async def _judge(setting: str, zim_dir: str, row: dict[str, Any] | None) -> bool:
    """Whether the server under the setting's bare name is this house's
    (module docstring)."""
    from domovoi import docker_names  # SDK 1.27

    info = await _inspect(setting)
    if info is None:
        return False
    found = info.get("labels") if isinstance(info.get("labels"), dict) else {}
    if found.get(docker_names.HOUSE_LABEL):
        return False                           # a 1.6.0 house's, under a bare name
    if not (row and row.get("container_name") == setting and row.get("zims_signature")):
        return False                           # this house never created one there
    try:
        port = str(int(row.get("http_port")))
    except (TypeError, ValueError):
        return False
    if port not in _host_ports(info):
        return False
    folder = Path(zim_dir).expanduser()
    for mount in info.get("mounts") or []:
        if not isinstance(mount, dict) or mount.get("Destination") != _DATA_MOUNT:
            continue
        source = str(mount.get("Source") or "")
        if docker_names.opaque(source):
            return False                       # Docker doesn't say which folder: a doubt, so no
        return docker_names.under(source, folder) and docker_names.under(str(folder), source)
    return False
