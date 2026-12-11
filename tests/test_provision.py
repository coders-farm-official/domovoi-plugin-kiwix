"""Provisioner unit tests: ZIM-set signatures and the ensure matrix
(docker CLI mocked)."""

from __future__ import annotations

from domovoi_plugin_kiwix import provision


def test_ensure_zim_dir_creates_incoming(tmp_path):
    root = provision.ensure_zim_dir(str(tmp_path / "zims"))
    assert (root / provision.INCOMING_DIRNAME).is_dir()


def test_zim_set_and_signature_sensitivity(tmp_path):
    zims = tmp_path / "zims"
    zims.mkdir()
    (zims / "b.zim").write_bytes(b"22")
    (zims / "a.zim").write_bytes(b"1")
    (zims / "notes.txt").write_text("ignored")
    (zims / provision.INCOMING_DIRNAME).mkdir()

    assert provision.zim_set(str(zims)) == [("a.zim", 1), ("b.zim", 2)]

    base = provision.signature(image="i", http_port=9467, zim_dir=str(zims))
    # New archive changes the signature (the drop-a-file feature).
    (zims / "c.zim").write_bytes(b"333")
    assert provision.signature(image="i", http_port=9467, zim_dir=str(zims)) != base
    # Port/image changes too.
    (zims / "c.zim").unlink()
    assert provision.signature(image="i", http_port=9999, zim_dir=str(zims)) != base
    assert provision.signature(image="j", http_port=9467, zim_dir=str(zims)) != base
    assert provision.signature(image="i", http_port=9467, zim_dir=str(zims)) == base


class _Docker:
    def __init__(self, monkeypatch, *, state):
        self.calls: list[str] = []
        self._state = state

        async def fake_state(name):
            return self._state

        async def fake_create(**kwargs):
            self.calls.append("create")

        async def fake_start(name):
            self.calls.append("start")

        async def fake_remove(name):
            self.calls.append("remove")

        async def fake_present(image):
            return True

        async def fake_rename(old, new):
            self.calls.append("rename")

        async def fake_stop(name):
            self.calls.append("stop")

        monkeypatch.setattr(provision, "image_present", fake_present)
        monkeypatch.setattr(provision, "_rename", fake_rename)
        monkeypatch.setattr(provision, "stop_container", fake_stop)
        monkeypatch.setattr(provision, "container_state", fake_state)
        monkeypatch.setattr(provision, "create_container", fake_create)
        monkeypatch.setattr(provision, "start_container", fake_start)
        monkeypatch.setattr(provision, "remove_container", fake_remove)


async def test_ensure_matrix(tmp_path, monkeypatch):
    zims = tmp_path / "zims"
    args = dict(name="domovoi-kiwix", image="i", http_port=9467,
                zim_dir=str(zims))
    sig = provision.signature(image="i", http_port=9467, zim_dir=str(zims))

    d = _Docker(monkeypatch, state=None)
    action, got = await provision.ensure_container(**args, applied_signature=None)
    assert (action, got) == ("created", sig) and d.calls == ["create"]

    d = _Docker(monkeypatch, state=("running", None))
    action, _ = await provision.ensure_container(**args, applied_signature=sig)
    assert action == "ok" and d.calls == []

    d = _Docker(monkeypatch, state=("exited", None))
    action, _ = await provision.ensure_container(**args, applied_signature=sig)
    assert action == "started" and d.calls == ["start"]

    d = _Docker(monkeypatch, state=("running", None))
    action, _ = await provision.ensure_container(**args, applied_signature="stale")
    # A swap (1.4.3): the old one renamed and stopped, the new one made,
    # then the old one removed (a leftover from a crashed swap goes first).
    assert action == "recreated" and d.calls == ["remove", "rename", "stop", "create", "remove"]
