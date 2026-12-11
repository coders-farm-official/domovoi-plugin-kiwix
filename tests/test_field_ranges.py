"""Number settings declare their range (core SDK 1.24 refuses a save
outside it), so no interval or timeout can be set to 0 and make a worker
spin. min/max are passed only to a core whose FieldSpec takes them."""

from __future__ import annotations

import dataclasses

import pytest

from domovoi_plugin_kiwix import settings as settings_mod

RANGES = {'downloads_at_once': (1, 3), 'download_min_free_ratio': (1.0, 10), 'download_timeout_sec': (10, 3600), 'download_max_gb': (1, None), 'watchdog_interval_sec': (5, 3600)}


@dataclasses.dataclass
class _OldFieldSpec:
    name: str


def test_an_older_core_gets_no_range(monkeypatch) -> None:
    monkeypatch.setattr(settings_mod, "FieldSpec", _OldFieldSpec)
    assert settings_mod._range(1, 60) == {}


def test_the_declared_ranges_on_this_core() -> None:
    specs = {s.name: s for s in settings_mod.KIWIX_FIELDSPECS}
    if "min" not in {f.name for f in dataclasses.fields(type(next(iter(specs.values()))))}:
        pytest.skip("this core's FieldSpec has no ranges (SDK < 1.24)")
    for name, (lo, hi) in RANGES.items():
        assert (specs[name].min, specs[name].max) == (lo, hi), name


def test_no_interval_or_timeout_may_be_zero() -> None:
    for name, (lo, _hi) in RANGES.items():
        if name.endswith(("interval_sec", "timeout_sec")):
            assert lo > 0, name
