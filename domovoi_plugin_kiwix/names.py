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

While the house doesn't know its identity yet (SDK 1.27 at boot), or Docker
doesn't answer the look, :class:`NotSettled` is raised: nothing is
created, stopped or removed, and the next pass tries again. On an older
core the names are the bare ones, as always.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

#: The adoption decision's name.
GROUP = "kiwix"
#: Where the server mounts the archive folder (provision.run_args).
_DATA_MOUNT = "/data"


class NotSettled(RuntimeError):
    """The server's name can't be told yet. Create, stop and remove
    nothing."""


_CTX: Any = None


def bind(ctx: Any) -> None:
    """Keep the plugin context (register): the SDK 1.27 calls are on it."""
    global _CTX
    _CTX = ctx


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
    (adopted, or older core) name, whose shape must not change."""
    if not supported():
        return {}
    sfx = _CTX.house_suffix
    if not sfx or not name.endswith("-" + sfx):
        return {}
    try:
        # Everything the core stamps (the house, and its home once known).
        return dict(_CTX.docker_labels())
    except _identity_unknown():
        return {}


def owned(name: str, object_labels: dict[str, str] | None) -> bool:
    """Whether a container under one of the plugin's names is this house's
    to remove. On an older core every one is, as before."""
    if not supported():
        return True
    return bool(_CTX.docker_owned(name, object_labels or {}))


async def ensure(sdk: Any, row: dict[str, Any] | None) -> str:
    """Decide once (SDK 1.27), then :func:`container_name` for the setting.
    The decision is made before anything is created or reconciled."""
    setting = str(sdk.config.container_name)
    if supported() and _CTX.legacy_decision(GROUP) is None:
        try:
            # Said at once: no look at Docker, no wait inside adopt_legacy.
            _CTX.docker_labels()
        except _identity_unknown() as e:
            raise NotSettled(f"this house's identity isn't known yet ({e})") from None
        ours = await _judge(setting, str(sdk.config.zim_dir), row)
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
