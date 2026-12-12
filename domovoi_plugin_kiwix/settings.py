"""Kiwix plugin settings — env prefix ``KIWIX_``.

Values persist to ``~/.domovoi/plugins/kiwix.env`` via the core config
bridge; OS env vars shadow the file (documented core-wide caveat).

Container-shape fields (port, image, ZIM folder) are ``hot``: the
watchdog reconciles drift by recreating the container — and the ZIM
FILE SET is part of the drift signature, so a freshly dropped (or
freshly downloaded) archive appears within one tick.
"""

from __future__ import annotations

import dataclasses
import re

from pydantic_settings import BaseSettings, SettingsConfigDict

from domovoi.sdk import FieldSpec

from domovoi_plugin_kiwix.provision import DEFAULT_IMAGE


def _range(lo: float | None = None, hi: float | None = None) -> dict:
    """``min=`` / ``max=`` for a number setting, on a core whose FieldSpec
    takes them (SDK 1.24: the core refuses a save outside the range). An
    older core's FieldSpec has neither, and gets nothing."""
    names = {f.name for f in dataclasses.fields(FieldSpec)}
    return {k: v for k, v in (("min", lo), ("max", hi)) if v is not None and k in names}


_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\Z")
#: Longest Container name: the names made from it (``-<house suffix>``,
#: ``-previous``, ``-claim``) stay inside Docker's limits (names.py).
MAX_CONTAINER_NAME = 100


class KiwixSettings(BaseSettings):
    @classmethod
    def model_validate(cls, obj, *args, **kwargs):
        """A save is checked (the core validates through here); loading what
        is stored is not, so a name stored before the check (too long, say)
        never keeps the plugin from loading: it waits, saying so in plain
        words (names.ensure), until an admin saves a valid one."""
        inst = super().model_validate(obj, *args, **kwargs)
        name = str(inst.container_name)
        if len(name) > MAX_CONTAINER_NAME or not _NAME_RE.match(name):
            raise ValueError(
                "Container name must be a Docker container name: letters, digits, _ . - only, "
                f"starting with a letter or digit, at most {MAX_CONTAINER_NAME} characters")
        return inst

    model_config = SettingsConfigDict(
        env_prefix="KIWIX_", env_file_encoding="utf-8", extra="ignore"
    )

    # ── Server ──────────────────────────────────────────────────────────
    manage_server: bool = True
    # 9467 = "ZIMS" on a phone keypad (the 6369=MEOW naming tradition).
    http_port: int = 9467
    external_url: str = ""

    # ── Archives ────────────────────────────────────────────────────────
    # Host folder holding the .zim files, mounted read-only into the
    # container. Created on first provision. Downloads land in a hidden
    # .incoming/ subfolder and move here when complete.
    zim_dir: str = "~/Kiwix/zims"
    # Official remote catalog the download manager browses.
    remote_catalog_url: str = "https://library.kiwix.org"

    # ── Search & answers ────────────────────────────────────────────────
    # Comma-separated 3-letter language codes searched by default.
    search_langs: str = "eng"
    # Multi-ZIM search width (kept <= the server's --searchLimit).
    search_max_books: int = 8
    search_page_length: int = 10
    # Progressive voice answers: speak the extract instantly, then
    # announce the local-LLM summary when it lands.
    summarize_enabled: bool = True
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "llama3.2:3b"
    summarize_timeout_sec: float = 30.0
    context_max_chars: int = 3000
    # /suggest is kiwix's PRIVATE API — fallback disabled by default.
    suggest_fallback: bool = False
    # History: lookups older than this many days are deleted by the
    # cleanup worker (0: no limit of its own). Never longer than the
    # house keeps voice history when the core says (history.retention_days). Each row holds the question asked
    # and, for admins, who asked: 30 days by default.
    lookup_retention_days: int = 30
    history_cleanup_interval_sec: float = 3600.0

    # ── Downloads ───────────────────────────────────────────────────────
    downloader_enabled: bool = True
    downloader_interval_sec: float = 10.0
    # How many archives download side by side (1-3). Smaller books start
    # first, so a small one never waits behind a huge one.
    downloads_at_once: int = 2
    # Refuse a download unless free disk >= size * this factor.
    download_min_free_ratio: float = 1.15
    # Per-operation HTTP timeout for archive transfers (connect/read/
    # write): a stalled mirror fails the row instead of holding the
    # worker forever.
    download_timeout_sec: float = 120.0
    # Ceiling for a transfer whose size the library didn't declare. A
    # declared size is honoured instead (plus a little slack).
    download_max_gb: float = 200.0

    # ── Advanced ────────────────────────────────────────────────────────
    # A version tag pinned to its digest (provision.DEFAULT_IMAGE).
    image_tag: str = DEFAULT_IMAGE
    # The Kiwix container's memory limit, in MB (0: none).
    server_memory_mb: int = 1024
    container_name: str = "domovoi-kiwix"
    watchdog_enabled: bool = True
    watchdog_interval_sec: float = 60.0
    probe_timeout_sec: float = 5.0
    start_wait_sec: float = 60.0


KIWIX_FIELDSPECS: list[FieldSpec] = [
    FieldSpec(
        name="manage_server", label="Manage the server",
        help="Provision and supervise a Kiwix container on this machine. "
             "Turn off to point the Library tab at a server you already run.",
        group="Server", kind="bool",
    ),
    FieldSpec(
        name="http_port", label="HTTP port",
        help="LAN port the Kiwix reader is served on. Applies within one "
             "watchdog tick (the container is recreated; archives are files, "
             "nothing is lost).",
        group="Server", kind="int",
    ),
    FieldSpec(
        name="external_url", label="External server URL",
        help="Only used when 'Manage the server' is off — the base URL of "
             "your existing kiwix-serve, e.g. http://192.168.1.20:8080.",
        group="Server", kind="text",
    ),
    FieldSpec(
        name="zim_dir", label="Archive folder",
        help="Host folder holding your .zim files. Drop archives here (or "
             "use the Library tab's download manager) — they appear within "
             "a minute.",
        group="Archives", kind="text",
    ),
    FieldSpec(
        name="search_langs", label="Search languages",
        help="Comma-separated 3-letter codes (eng,spa,...). Voice lookups "
             "search archives in these languages.",
        group="Search & answers", kind="text",
    ),
    FieldSpec(
        name="summarize_enabled", label="Spoken summaries",
        help="After the instant extract, summarize the article with the "
             "local Ollama model and announce it when ready.",
        group="Search & answers", kind="bool",
    ),
    FieldSpec(
        name="ollama_model", label="Summary model",
        help="Local Ollama model used for summaries.",
        group="Search & answers", kind="text",
    ),
    FieldSpec(
        name="suggest_fallback", label="Title-suggest fallback",
        help="When full-text search finds nothing, try kiwix's title "
             "autocomplete. Off by default: it's kiwix's private API and "
             "may change without notice.",
        group="Search & answers", kind="bool",
    ),
    FieldSpec(
        name="lookup_retention_days", label="Lookup history (days)",
        help="The Library's History keeps each lookup (the question, the "
             "room, and for admins who asked) this many days, then deletes "
             "it, and never longer than Domovoi keeps voice history. 30 by "
             "default. 0 sets no limit of its own: lookups are kept as long "
             "as Domovoi keeps voice history, or until an admin clears them "
             "on a Domovoi that doesn't say how long that is.",
        group="Search & answers", kind="int",
    ),
    FieldSpec(
        name="downloader_enabled", label="Download worker",
        help="Processes the archive download queue.",
        group="Downloads", kind="bool", tier="restart",
    ),
    FieldSpec(
        name="downloads_at_once", **_range(1, 3), label="Downloads at once",
        help="How many archives download side by side, 1 to 3. When one "
             "finishes, the smallest waiting book starts next.",
        group="Downloads", kind="int",
    ),
    FieldSpec(
        name="download_min_free_ratio", **_range(1.0, 10), label="Disk safety factor",
        help="A download is refused unless free disk is at least the "
             "archive size times this factor; one is started only when what "
             "the running downloads still have to write plus this one, times "
             "this factor, fits.",
        group="Downloads", kind="float",
    ),
    FieldSpec(
        name="download_timeout_sec", **_range(10, 3600), label="Download timeout",
        help="Seconds a single connect/read/write may take before the "
             "transfer is given up on. The partial file is kept and the "
             "next attempt resumes from it.",
        group="Downloads", kind="float",
    ),
    FieldSpec(
        name="download_max_gb", **_range(1, None), label="Download ceiling",
        help="Largest transfer accepted when the library doesn't declare "
             "a size, in GiB. A declared size is used instead.",
        group="Downloads", kind="float",
    ),
    FieldSpec(
        name="image_tag", label="Docker image",
        help="Changing it recreates the container on the next watchdog tick. "
             "The default names a Kiwix version and its digest, so the image "
             "can't change under the same name.",
        group="Advanced", kind="text",
    ),
    FieldSpec(
        name="server_memory_mb", label="Server memory (MB)",
        help="Most memory the Kiwix server may use. Raise it if the server "
             "keeps restarting while it searches a very large library. "
             "At least 128 (a smaller number counts as 128); 0 sets no limit. "
             "Changing it recreates the container on the next watchdog tick.",
        group="Advanced", kind="int",
    ),
    FieldSpec(
        name="container_name", label="Container name",
        help="Name of the managed Docker container.",
        group="Advanced", kind="text",
    ),
    FieldSpec(
        name="watchdog_enabled", label="Watchdog worker",
        help="Keep the server converged with settings and refresh its "
             "status every tick.",
        group="Advanced", kind="bool", tier="restart",
    ),
    FieldSpec(
        name="watchdog_interval_sec", **_range(5, 3600), label="Watchdog interval",
        help="Seconds between watchdog ticks.",
        group="Advanced", kind="float",
    ),
    FieldSpec(
        name="ollama_url", label="Ollama URL",
        help="Local Ollama endpoint for summaries.",
        group="Advanced", kind="text",
    ),
]
