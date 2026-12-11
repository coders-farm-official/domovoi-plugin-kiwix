"""SIB-3 / F-P008 — what a download may point at, and where it may land.

DB-free: a refused URL never reaches the queue, and the naming rules and
metalink handling are plain functions. The queue behaviour itself lives
in test_downloads.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from domovoi_plugin_kiwix import downloads, provision

LIBRARY = "https://library.kiwix.org"
MIRROR_URL = (
    "https://download.kiwix.org/zim/wikipedia/wikipedia_en_simple.zim.meta4"
)

_ENTRY_XML = """
  <entry>
    <name>{name}</name>
    <title>{title}</title>
    <summary>{summary}</summary>
    <language>eng</language>
    <link rel="http://opds-spec.org/acquisition/open-access"
          type="application/x-zim" length="12345"
          href="{href}"/>
  </entry>"""
_FEED = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<feed xmlns="http://www.w3.org/2005/Atom">{}\n</feed>\n'
)


class _Response:
    def __init__(self, text: str) -> None:
        self.status_code = 200
        self.text = text
        self.content = text.encode("utf-8")
        self.headers = {"content-type": "application/atom+xml"}


class _Client:
    """The library's catalog as library.kiwix.org answers it: ``q=`` is a
    free-text search over titles and descriptions (a machine name like
    ``wikipedia_en_simple`` matches nothing), ``name=`` filters on the
    name exactly and answers every flavour of that book."""

    def __init__(self, entries: list[dict], metalink: bytes = b"") -> None:
        self.entries = entries
        self.metalink = metalink
        # The .sha256 beside a direct link (since 1.4.3 one is required).
        self.sidecar: str | None = None
        self.gets: list[str] = []
        self.params: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None, headers=None, follow_redirects=True):
        self.gets.append(url)
        self.params.append(dict(params or {}))
        if url.endswith((".meta4", ".metalink")):
            return _Response(self.metalink.decode("utf-8"))
        if url.endswith(".sha256"):
            if self.sidecar is None:
                missing = _Response("")
                missing.status_code = 404
                return missing
            return _Response(self.sidecar)
        params = params or {}
        hits = self.entries
        if params.get("q"):
            words = params["q"].lower().split()
            hits = [e for e in hits
                    if all(w in (e["title"] + " " + e["summary"]).lower() for w in words)]
        if params.get("name"):
            hits = [e for e in hits if e["name"] == params["name"]]
        return _Response(_FEED.format("".join(_ENTRY_XML.format(**e) for e in hits)))


def _entry(href: str = MIRROR_URL, name: str = "wikipedia_en_simple") -> dict:
    return {"name": name, "title": "Simple Wikipedia",
            "summary": "Simple English Wikipedia", "href": href}


def _wire(sdk, *, href: str = MIRROR_URL, entries: bool = True,
          metalink: bytes = b"", extra: list[dict] | None = None) -> _Client:
    listed = ([_entry(href)] if entries else []) + list(extra or [])
    client = _Client(listed, metalink)
    sdk.http = type("F", (), {"client": staticmethod(lambda **kw: client)})()
    return client


# ─── which URLs may be fetched ─────────────────────────────────────────────
async def test_the_configured_librarys_own_origin_is_accepted(stub_sdk):
    client = _wire(stub_sdk)
    assert await downloads.check_download_url(
        stub_sdk, f"{LIBRARY}/zim/wikipedia_en_simple.zim", "wikipedia_en_simple"
    ) is None
    assert client.gets == [], "no catalog lookup needed for the library itself"


async def test_the_mirror_the_catalog_names_is_accepted(stub_sdk):
    _wire(stub_sdk)
    assert await downloads.check_download_url(
        stub_sdk, MIRROR_URL, "wikipedia_en_simple"
    ) is None


async def test_the_book_is_looked_up_by_its_name_not_a_text_search(stub_sdk):
    """F-P023: the check searched the catalog with ``q=<machine name>``,
    which the library's text search never matches, so every archive the
    page offered was refused as "not listed by the library"."""
    client = _wire(stub_sdk)
    assert await downloads.check_download_url(
        stub_sdk, MIRROR_URL, "wikipedia_en_simple"
    ) is None
    catalog_calls = [p for p in client.params if p]
    assert catalog_calls and catalog_calls[-1].get("name") == "wikipedia_en_simple"
    assert "q" not in catalog_calls[-1]


async def test_any_flavour_the_library_lists_under_that_name_is_accepted(stub_sdk):
    """maxi, nopic and mini share one name; the page may pick any of them."""
    base = "https://download.kiwix.org/zim/wikipedia/"
    _wire(stub_sdk, entries=False, extra=[
        _entry(base + "wikipedia_en_ray-charles_maxi_2026-08.zim.meta4", "wikipedia_en_ray-charles"),
        _entry(base + "wikipedia_en_ray-charles_nopic_2026-08.zim.meta4", "wikipedia_en_ray-charles"),
        _entry(base + "wikipedia_en_ray-charles_mini_2026-08.zim.meta4", "wikipedia_en_ray-charles"),
    ])
    for flavour in ("maxi", "nopic", "mini"):
        url = base + f"wikipedia_en_ray-charles_{flavour}_2026-08.zim.meta4"
        assert await downloads.check_download_url(stub_sdk, url, "wikipedia_en_ray-charles") is None, flavour
    refusal = await downloads.check_download_url(
        stub_sdk, base + "wikipedia_en_ray-charles_tiny_2026-08.zim.meta4", "wikipedia_en_ray-charles"
    )
    assert refusal and "not the one the library lists" in refusal


async def test_a_url_on_another_host_is_refused(stub_sdk):
    _wire(stub_sdk)
    refusal = await downloads.check_download_url(
        stub_sdk, "https://elsewhere.example/wikipedia_en_simple.zim",
        "wikipedia_en_simple",
    )
    assert refusal and "not the one the library lists" in refusal


async def test_a_loopback_url_is_refused(stub_sdk):
    _wire(stub_sdk)
    refusal = await downloads.check_download_url(
        stub_sdk, "http://127.0.0.1:6370/v1/admin/config", "wikipedia_en_simple"
    )
    assert refusal is not None


async def test_a_book_the_library_does_not_list_is_refused(stub_sdk):
    _wire(stub_sdk, entries=False)
    refusal = await downloads.check_download_url(
        stub_sdk, "https://elsewhere.example/x.zim", "x"
    )
    assert refusal and "not listed by the library" in refusal


@pytest.mark.parametrize(
    "url", ["file:///etc/passwd", "ftp://library.kiwix.org/x.zim", "not a url"]
)
async def test_only_http_urls_are_considered(stub_sdk, url):
    _wire(stub_sdk)
    refusal = await downloads.check_download_url(stub_sdk, url, "x")
    assert refusal and "http" in refusal


async def test_enqueue_refuses_a_foreign_url_with_400(stub_sdk):
    """The refusal happens before anything is queued or written."""
    _wire(stub_sdk, entries=False)
    result = await downloads.enqueue(
        stub_sdk, url="https://elsewhere.example/x.zim", book_name="x",
        title="X", size_bytes=10,
    )
    assert result["ok"] is False
    assert result["status"] == 400


# ─── where the file lands ──────────────────────────────────────────────────
@pytest.mark.parametrize(
    "url,expected",
    [
        (f"{LIBRARY}/zim/wikipedia_en_simple.zim", "wikipedia_en_simple.zim"),
        (f"{LIBRARY}/zim/wikipedia_en_simple.zim?token=abc&x=1",
         "wikipedia_en_simple.zim"),
        (MIRROR_URL, "wikipedia_en_simple.zim"),
        (f"{LIBRARY}/zim/..\\..\\escape.zim", "escape.zim"),
        (f"{LIBRARY}/zim/nested/deeper/book.zim", "book.zim"),
        (f"{LIBRARY}/zim/plain", "plain.zim"),
        (f"{LIBRARY}/zim/", "the_book.zim"),
        (f"{LIBRARY}/zim/..", "the_book.zim"),
        (f"{LIBRARY}/zim/.hidden.zim", "the_book.zim"),
    ],
)
def test_the_destination_is_a_basename_inside_the_archive_folder(
    tmp_path, url, expected
):
    dest = downloads.dest_filename(url, "the_book")
    assert dest == expected
    assert downloads.DEST_RE.fullmatch(dest)
    root = Path(tmp_path)
    assert (root / dest).parent.resolve() == root.resolve()


def test_an_unusable_book_name_still_yields_a_zim_name():
    assert downloads.dest_filename("https://library.kiwix.org/zim/", "../..") == (
        "archive.zim"
    )


# ─── metalink descriptions are followed, not saved (F-P008) ────────────────
def test_metalink_urls_are_parsed():
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<metalink xmlns="urn:ietf:params:xml:ns:metalink"><file name="x.zim">'
        '<url location="us" priority="1">https://download.kiwix.org/zim/x.zim</url>'
        '<url>ftp://download.kiwix.org/zim/x.zim</url>'
        "</file></metalink>"
    ).encode()
    assert downloads.metalink_urls(body) == [
        "https://download.kiwix.org/zim/x.zim"
    ]


def test_a_body_that_is_not_a_metalink_yields_nothing():
    assert downloads.metalink_urls(b"<html>nope</html>") == []


async def test_a_plain_archive_url_is_used_as_is(stub_sdk):
    _wire(stub_sdk).sidecar = "a" * 64 + "  wikipedia_en_simple.zim"
    url = f"{LIBRARY}/zim/wikipedia_en_simple.zim"
    assert await downloads.resolve_archive_url(stub_sdk, url) == url
    assert (await downloads.resolve_archive(stub_sdk, url)).sha256 == "a" * 64


async def test_a_plain_archive_url_without_a_checksum_is_refused(stub_sdk):
    """Since 1.4.3 (security round 7 delta, item 5) a direct https link
    needs the checksum file beside it."""
    _wire(stub_sdk).sidecar = None
    url = f"{LIBRARY}/zim/wikipedia_en_simple.zim"
    with pytest.raises(RuntimeError, match="no checksum"):
        await downloads.resolve_archive(stub_sdk, url)


async def test_a_plain_http_library_link_is_held_to_its_host_unchecked(stub_sdk):
    """A plain-http library on the house network can offer no https
    checksum: its link is used as is (its bytes from that host only)."""
    _wire(stub_sdk).sidecar = None
    url = "http://192.168.1.20:8080/zim/wikipedia_en_simple.zim"
    source = await downloads.resolve_archive(stub_sdk, url)
    assert source.urls == (url,) and source.sha256 is None


async def test_a_metalink_resolves_to_the_archive_on_the_same_host(stub_sdk):
    _wire(stub_sdk, metalink=(
        '<?xml version="1.0"?><metalink xmlns="urn:ietf:params:xml:ns:metalink">'
        "<file><url>https://download.kiwix.org/zim/wikipedia_en_simple_2026-09.zim"
        "</url></file></metalink>"
    ).encode())
    resolved = await downloads.resolve_archive_url(stub_sdk, MIRROR_URL)
    assert resolved.endswith("wikipedia_en_simple_2026-09.zim")


async def test_a_metalink_pointing_somewhere_else_is_refused(stub_sdk):
    _wire(stub_sdk, metalink=(
        '<?xml version="1.0"?><metalink xmlns="urn:ietf:params:xml:ns:metalink">'
        "<file><url>https://elsewhere.example/x.zim</url></file></metalink>"
    ).encode())
    with pytest.raises(RuntimeError) as err:
        await downloads.resolve_archive_url(stub_sdk, MIRROR_URL)
    assert "won't take it from a mirror it can't check" in str(err.value)


# ─── a finished file must be a ZIM ─────────────────────────────────────────
def test_a_zim_file_is_installed(tmp_path):
    part = tmp_path / "book.zim.part"
    part.write_bytes(downloads.ZIM_MAGIC + b"payload")
    downloads._require_zim(part)
    assert part.is_file()


def test_a_metalink_saved_under_a_zim_name_is_refused(tmp_path):
    part = tmp_path / "book.zim.part"
    part.write_bytes(b'<?xml version="1.0"?><metalink/>')
    with pytest.raises(RuntimeError) as err:
        downloads._require_zim(part)
    assert "not a ZIM archive" in str(err.value)
    assert not part.exists()


# ─── the transfer is bounded ───────────────────────────────────────────────
def test_a_declared_size_sets_the_ceiling(stub_sdk):
    cap = downloads._size_cap(stub_sdk, 1000)
    assert 1000 < cap <= 1000 * downloads.SIZE_SLACK + (1 << 20)


def test_without_a_declared_size_the_configured_ceiling_applies(stub_sdk):
    assert downloads._size_cap(stub_sdk, None) == int(
        float(stub_sdk.config.download_max_gb) * 2**30
    )


def test_the_incoming_folder_is_inside_the_archive_folder(stub_sdk):
    root = provision.ensure_zim_dir(stub_sdk.config.zim_dir)
    part = root / provision.INCOMING_DIRNAME / "book.zim.part"
    assert root.resolve() in part.resolve().parents


# ─── the library's load balancer lists only third-party mirrors (F-P008) ──
# What lb.download.kiwix.org really answers for devdocs_en_cmake (2026-10-17,
# trimmed): MirrorBrain, a SHA-256, the size, and mirrors on OTHER hosts.
LB_META = "https://lb.download.kiwix.org/zim/devdocs/devdocs_en_cmake_2026-08.zim.meta4"
SHA = "74244f1581bc8f9cbf96e03a8712c2efa839ba782057d86c995cc9e6f5421b49"


def _lb_metalink(*, sha: str | None = SHA, extra: str = "") -> bytes:
    hashes = f'<hash type="sha-256">{sha}</hash>' if sha else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<metalink xmlns="urn:ietf:params:xml:ns:metalink">'
        "<generator>MirrorBrain/2.19.0</generator>"
        "<origin dynamic=\"true\">" + LB_META + "</origin>"
        "<publisher><name>Kiwix project</name><url>https://kiwix.org</url></publisher>"
        '<file name="devdocs_en_cmake_2026-08.zim"><size>2570785</size>'
        '<hash type="md5">cb2cd568c633c558c16c46a95e8644c5</hash>'
        f"{hashes}"
        '<url location="us" priority="1">https://wi.mirror.driftle.ss/kiwix/zim/devdocs/devdocs_en_cmake_2026-08.zim</url>'
        '<url location="nl" priority="2">http://ftp.nluug.nl/pub/kiwix/zim/devdocs/devdocs_en_cmake_2026-08.zim</url>'
        '<url location="xx" priority="3">https://192.168.1.20/zim/devdocs_en_cmake_2026-08.zim</url>'
        '<url location="fr" priority="4">https://mirror.download.kiwix.org/zim/devdocs/devdocs_en_cmake_2026-08.zim</url>'
        f"{extra}</file></metalink>"
    ).encode()


@pytest.fixture
def no_dns(monkeypatch):
    """The outbound check without DNS: literal addresses are judged for
    real (192.168.1.20 is refused), names are taken as public."""
    from domovoi import net_safety

    real = net_safety.check_outbound_url
    monkeypatch.setattr(
        net_safety, "check_outbound_url",
        lambda url, **kw: real(url, require_resolution=False),
    )


def test_the_metalink_checksum_and_size_are_read():
    assert downloads.metalink_checksum(_lb_metalink()) == (SHA, 2570785)
    assert downloads.metalink_checksum(_lb_metalink(sha=None)) == (None, 2570785)
    assert downloads.metalink_checksum(_lb_metalink(sha="not-a-hash")) == (None, 2570785)
    assert downloads.metalink_checksum(b"<html/>") == (None, None)


async def test_with_a_checksum_the_mirrors_are_used_https_and_public_only(stub_sdk, no_dns):
    _wire(stub_sdk, metalink=_lb_metalink())
    source = await downloads.resolve_archive(stub_sdk, LB_META)
    assert source.urls == (
        "https://wi.mirror.driftle.ss/kiwix/zim/devdocs/devdocs_en_cmake_2026-08.zim",
        "https://mirror.download.kiwix.org/zim/devdocs/devdocs_en_cmake_2026-08.zim",
    ), "plain http and a house-network address are never used"
    assert (source.sha256, source.size) == (SHA, 2570785)


async def test_without_a_checksum_another_host_is_still_refused(stub_sdk, no_dns):
    _wire(stub_sdk, metalink=_lb_metalink(sha=None))
    with pytest.raises(RuntimeError) as err:
        await downloads.resolve_archive(stub_sdk, LB_META)
    assert "no checksum" in str(err.value) and "drop it into the archive folder" in str(err.value)


async def test_the_metalinks_own_host_comes_first(stub_sdk, no_dns):
    _wire(stub_sdk, metalink=_lb_metalink(extra=(
        "<url>https://lb.download.kiwix.org/zim/devdocs/devdocs_en_cmake_2026-08.zim</url>")))
    source = await downloads.resolve_archive(stub_sdk, LB_META)
    assert source.urls[0].startswith("https://lb.download.kiwix.org/")
