"""Docker provisioning for the managed kiwix-serve container.

Same shape as the jellyfin plugin's provisioner (docker CLI via
subprocess, idempotent ensure, drift-recreate) with one kiwix-specific
twist: **the ZIM file set is part of the drift signature.** kiwix-serve
is handed ``*.zim`` at start and doesn't watch the folder, so dropping
in (or downloading) an archive recreates the container on the next
watchdog tick — recreate is instant and lossless, archives are just
files on the host.

Server flags: ``-z`` (nodatealiases) keeps article URLs stable across
dump refreshes (wikipedia_en_all_2026-06 also answers as
wikipedia_en_all); ``--searchLimit`` bounds multi-ZIM searches.

**The container runs as the Domovoi process's own user** on a POSIX host
(``--user uid:gid``). The Linux and WSL services run under a 0027 umask,
so a downloaded archive is 0640 and the folder 0750, owned by the
service user, and the image's own user (uid 1001) can read neither.
kiwix-serve's ``-k`` then skips every archive and serves an empty
library that still answers "online" (1.1.1, found on a real install:
"online · 0 archives" after a finished download). The owner of the
files is the one user certain to read them, so no permissions are
loosened. The user is part of the signature, so a container made before
1.1.2 is recreated by itself. Docker Desktop on a Windows host has no
uid to pass and needs none.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

_DOCKER_NAME_RE = re.compile(r"[^a-zA-Z0-9_.\-]")
_KIWIX_INTERNAL_PORT = 8080
SEARCH_LIMIT = 8
INCOMING_DIRNAME = ".incoming"

#: The kiwix-serve image the plugin runs by default (security round 7,
#: R7-KIWIX-4): a version tag AND the digest of that version's
#: multi-platform index, so whoever can move a tag can't choose what runs
#: here. 3.8.2's index, read from ghcr.io on 2026-11-29 (the same index
#: ``latest`` named that day). Bump both together in a plugin release.
DEFAULT_IMAGE = (
    "ghcr.io/kiwix/kiwix-serve:3.8.2"
    "@sha256:e478554a9920412eeb5ce1d73f24e4b28445ebed233187cdd03c623c32be46a5"
)

#: The container's limits and hardening (R7-KIWIX-4). kiwix-serve parses
#: ZIM files (native code) and answers the LAN, so it gets no Linux
#: capabilities (it listens on 8080 and runs as a plain user), can't gain
#: privileges, has a read-only root file system (the image's start script
#: writes nothing unless told to download, which the plugin never does),
#: a bounded number of processes and a memory limit ("Server memory").
PIDS_LIMIT = 256
TMPFS = "/tmp:rw,noexec,nosuid,size=16m"
#: Version of the run arguments: part of the signature, so a container
#: made with an older shape (before 1.4.3: no limits) is recreated once.
RUN_SHAPE = 2


def docker_available() -> bool:
    return shutil.which("docker") is not None


async def _run_docker(*args: str, timeout: float = 60.0) -> tuple[int, str, str]:
    """Run ``docker <args>``. Returns (returncode, stdout, stderr).

    On a timeout, and when the caller is cancelled (the uninstall hook
    cancels a reconcile still running, uninstall.py), the docker process is
    killed too: a ``docker run`` must not go on after the task that asked
    for it is gone."""
    proc = await asyncio.create_subprocess_exec(
        "docker", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=5.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        raise
    rc = proc.returncode if proc.returncode is not None else -1
    return rc, (stdout or b"").decode(errors="replace"), (stderr or b"").decode(errors="replace")


def _parse_docker_time(raw: str) -> datetime | None:
    if not raw or raw.startswith("0001-01-01"):
        return None
    m = re.match(
        r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$",
        raw,
    )
    if not m:
        return None
    base, frac, tz = m.groups()
    frac = (frac or "")[:6].ljust(6, "0")
    tz = "+00:00" if tz in (None, "Z") else tz
    try:
        return datetime.fromisoformat(f"{base}.{frac}{tz}")
    except ValueError:
        return None


class DockerUnanswered(RuntimeError):
    """Docker didn't say whether the container is there: not the same as
    "there is none"."""


async def container_state(name: str) -> tuple[str, datetime | None] | None:
    """The container's state, or None when Docker says there is no such
    container. Raises :class:`DockerUnanswered` when Docker doesn't answer."""
    from domovoi_plugin_kiwix import names

    rc, out, err = await _run_docker(
        "inspect", "-f", "{{.State.Status}}|{{.State.StartedAt}}", name,
        timeout=10.0,
    )
    if rc != 0:
        if names._absent(err):
            return None
        raise DockerUnanswered("Docker didn't answer: " + ((err or "").strip()[:160] or f"exit {rc}"))
    if not out.strip():
        return None
    status, _, started_raw = out.strip().partition("|")
    return status.strip(), _parse_docker_time(started_raw.strip())


async def start_container(name: str) -> None:
    rc, _, err = await _run_docker("start", name, timeout=60.0)
    if rc != 0:
        raise RuntimeError(f"docker start {name}: {err.strip()[:300]}")


async def stop_container(name: str) -> None:
    rc, _, err = await _run_docker("stop", name, timeout=60.0)
    if rc != 0:
        raise RuntimeError(f"docker stop {name}: {err.strip()[:300]}")


async def remove_container(name: str) -> None:
    rc, _, err = await _run_docker("rm", "-f", name, timeout=60.0)
    if rc != 0 and "No such container" not in err:
        raise RuntimeError(f"docker rm -f {name}: {err.strip()[:300]}")


# ─── ZIM folder + signature ──────────────────────────────────────────────

def ensure_zim_dir(zim_dir: str) -> Path:
    """Create the archive folder (and its .incoming download staging
    subfolder, dot-named so kiwix-serve's ``*.zim`` glob and human
    browsing both ignore it)."""
    root = Path(zim_dir).expanduser()
    (root / INCOMING_DIRNAME).mkdir(parents=True, exist_ok=True)
    return root


def zim_set(zim_dir: str) -> list[tuple[str, int]]:
    """Sorted ``(filename, size)`` pairs of the archives on disk —
    size (not mtime) so a same-file re-download doesn't churn."""
    root = Path(zim_dir).expanduser()
    if not root.exists():
        return []
    return sorted(
        (p.name, p.stat().st_size)
        for p in root.glob("*.zim")
        if p.is_file()
    )


def container_user() -> str | None:
    """``uid:gid`` of this process, which owns the archives it downloads
    (module docstring); None where the platform has no uids (Windows)."""
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if getuid is None or getgid is None:
        return None
    return f"{getuid()}:{getgid()}"


def signature(*, image: str, http_port: int, zim_dir: str, memory_mb: int = 0,
              labels: dict[str, str] | None = None) -> str:
    """The container's shape, recorded at create and compared on every pass
    (a change recreates it). ``labels`` (this house's, SDK 1.27, names.py)
    are part of it only when there are any: a server under a bare name keeps
    the signature it had."""
    parts = [f"image={image}", f"port={http_port}",
             f"dir={Path(zim_dir).expanduser().as_posix()}",
             f"shape={RUN_SHAPE}"]
    parts += [f"house={k}={v}" for k, v in sorted((labels or {}).items())]
    if memory_mb:
        parts.append(f"memory={int(memory_mb)}m")
    user = container_user()
    if user is not None:
        parts.append(f"user={user}")
    parts += [f"{name}:{size}" for name, size in zim_set(zim_dir)]
    return "|".join(parts)


# ─── create / ensure ──────────────────────────────────────────────────────

def run_args(
    *, name: str, image: str, http_port: int, root: str,
    zims: list[tuple[str, int]], user: str | None, memory_mb: int = 0,
    pull_never: bool = False, labels: dict[str, str] | None = None,
) -> list[str]:
    """The ``docker run`` arguments for the managed server (no docker
    here, so the shape is testable).

    The port is published on every interface: the household's browsers
    open the reader at the house's own address on this port (the Library
    page's links), and the core reaches it on 127.0.0.1. Loopback alone
    would break the reader; one LAN address is fragile (DHCP, WSL's
    forwarding), so the host's interfaces stay as Docker publishes them.

    ``pull_never``: the household's internet answer is "never" (R7-KIWIX-12):
    Docker must not fetch the image; an image that isn't on the machine
    fails the start with Docker's own message.

    ``labels``: this house's (SDK 1.27, names.py), on a server under this
    house's own name."""
    return [
        "run", "-d",
        "--name", name,
        *(a for k, v in sorted((labels or {}).items()) for a in ("--label", f"{k}={v}")),
        "--restart", "unless-stopped",
        *(("--pull", "never") if pull_never else ()),
        *(("--user", user) if user is not None else ()),
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--read-only",
        "--tmpfs", TMPFS,
        "--pids-limit", str(PIDS_LIMIT),
        *(("--memory", f"{int(memory_mb)}m") if memory_mb and memory_mb > 0 else ()),
        "-p", f"{http_port}:{_KIWIX_INTERNAL_PORT}",
        "-v", f"{root}:/data:ro",
        image,
        # NOTE: the image ENTRYPOINT already pins --port=8080 — passing
        # our own --port duplicates it and kiwix-serve exits printing
        # usage (found by the integration smoke). Flags use the =-form
        # the docopt help documents.
        "-z",
        "-k",
        f"--searchLimit={SEARCH_LIMIT}",
        *(f"/data/{filename}" for filename, _size in zims),
    ]


async def create_container(
    *, name: str, image: str, http_port: int, zim_dir: str,
    memory_mb: int = 0, pull_never: bool = False, labels: dict[str, str] | None = None,
) -> None:
    root = ensure_zim_dir(zim_dir)
    # The image entrypoint is kiwix-serve directly — no shell, so no
    # glob expansion (verified by the integration smoke: a literal
    # "*.zim" prints usage and exits 0). Enumerate the archives
    # host-side; the ZIM set is in the drift signature, so file changes
    # recreate the container with a fresh list anyway. -k skips a
    # corrupt archive instead of refusing to start; -z keeps names
    # date-stable across dump refreshes.
    zims = zim_set(zim_dir)
    if not zims:
        raise RuntimeError("no .zim archives in the folder")
    rc, _, err = await _run_docker(
        *run_args(name=name, image=image, http_port=http_port, root=root.as_posix(),
                  zims=zims, user=container_user(), memory_mb=memory_mb,
                  pull_never=pull_never, labels=labels),
        timeout=900.0,
    )
    if rc != 0:
        if pull_never and "no such image" in err.lower():
            raise RuntimeError(
                "the Kiwix server image is not on this machine, and the "
                "household's internet answer is never, so it isn't downloaded"
            )
        raise RuntimeError(f"docker run {name}: {err.strip()[:500]}")
    log.info("kiwix: created container %s (port %d, %d archives)",
             name, http_port, len(zims))


#: The running server's name while its replacement starts (a swap).
PREVIOUS_SUFFIX = "-previous"
#: The smallest memory limit the server is given, in MB: a smaller one
#: fails to start or restarts in a loop (security round 7 delta, item 10).
MEMORY_FLOOR_MB = 128


def memory_limit(value: object) -> int:
    """The "Server memory (MB)" setting as passed to Docker: 0 (or
    anything unusable) for no limit; 1 to 127 raised to the floor."""
    try:
        mb = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    if mb <= 0:
        return 0
    return max(mb, MEMORY_FLOOR_MB)


async def image_present(image: str) -> bool:
    """Whether Docker already holds ``image`` (by tag and digest)."""
    rc, _, _ = await _run_docker("image", "inspect", "--format", "{{.Id}}", image, timeout=30.0)
    return rc == 0


async def pull_image(image: str) -> None:
    rc, _, err = await _run_docker("pull", image, timeout=900.0)
    if rc != 0:
        raise RuntimeError(
            "couldn't download the Kiwix server image; the current server keeps "
            f"running: {err.strip()[:300]}"
        )


async def _rename(old: str, new: str) -> None:
    rc, _, err = await _run_docker("rename", old, new, timeout=30.0)
    if rc != 0:
        raise RuntimeError(f"docker rename {old}: {err.strip()[:300]}")


async def _replace_container(
    *, name: str, image: str, http_port: int, zim_dir: str,
    memory_mb: int, pull_never: bool, labels: dict[str, str] | None = None,
) -> None:
    """Swap the running server for one with the wanted shape without ever
    leaving the Library down (security round 7 delta, item 1):

    1. the new image must be on the machine first: it is pulled if absent,
       never while the household's internet answer is "never"; if it can't
       be had, nothing is touched and the error says so;
    2. the running container is renamed ``<name>-previous`` and stopped
       (it holds the port), and the new one is created;
    3. if the new one fails, it is removed, the previous one gets its name
       back and is started again, and the error says so;
    4. only then is the previous one removed.
    """
    if not await image_present(image):
        if pull_never:
            raise RuntimeError(
                "the new Kiwix server image is not on this machine, and the "
                "household's internet answer is never, so it isn't downloaded; "
                "the current server keeps running"
            )
        await pull_image(image)
    previous = f"{name}{PREVIOUS_SUFFIX}"
    await remove_container(previous)          # a swap an earlier crash left half done
    await _rename(name, previous)
    try:
        await stop_container(previous)
        await create_container(
            name=name, image=image, http_port=http_port, zim_dir=zim_dir,
            memory_mb=memory_mb, pull_never=pull_never, labels=labels,
        )
    except Exception as e:  # noqa: BLE001 — put the old server back, then report
        try:
            await remove_container(name)
            await _rename(previous, name)
            await start_container(name)
        except Exception as back:  # noqa: BLE001
            raise RuntimeError(
                f"the new Kiwix server didn't start ({str(e)[:200]}), and the "
                f"previous one couldn't be started again ({str(back)[:200]})"
            ) from e
        raise RuntimeError(
            f"the new Kiwix server didn't start, so the previous one is running "
            f"again: {str(e)[:300]}"
        ) from e
    await remove_container(previous)


async def ensure_container(
    *, name: str, image: str, http_port: int, zim_dir: str,
    applied_signature: str | None, memory_mb: int = 0, pull_never: bool = False,
    labels: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Converge toward "running with the wanted shape". Returns
    ``(action, signature)`` — created | started | recreated | ok."""
    wanted = signature(image=image, http_port=http_port, zim_dir=zim_dir, memory_mb=memory_mb,
                       labels=labels)
    state = await container_state(name)

    recreating = (
        state is not None and applied_signature is not None
        and applied_signature != wanted
    )
    if recreating:
        log.info("kiwix: container %s drifted (settings or ZIM set); recreating", name)
        await _replace_container(
            name=name, image=image, http_port=http_port, zim_dir=zim_dir,
            memory_mb=memory_mb, pull_never=pull_never, labels=labels,
        )
        return "recreated", wanted

    if state is None:
        await create_container(
            name=name, image=image, http_port=http_port, zim_dir=zim_dir,
            memory_mb=memory_mb, pull_never=pull_never, labels=labels,
        )
        return ("recreated" if recreating else "created"), wanted

    status, _started = state
    if status == "running":
        return "ok", wanted
    await start_container(name)
    return "started", wanted
