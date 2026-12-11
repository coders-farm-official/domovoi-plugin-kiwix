"""The summary asks the house's answer model the way the house's own
answers do: the house's keep_alive and context window, so a summary
neither unloads the model early nor reloads it at another window (the
same fault as Storytime's, reported 2026-12-03)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from domovoi_plugin_kiwix import answers


class FakeOllama:
    def __init__(self, loaded=None):
        self.posts: list[dict] = []
        self.gets: list[str] = []
        self.loaded = loaded or []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        self.gets.append(url)
        return SimpleNamespace(status_code=200, json=lambda: {"models": self.loaded})

    async def post(self, url, json=None):
        assert url.endswith("/api/generate")
        self.posts.append(json)
        return SimpleNamespace(status_code=200, json=lambda: {"response": "Bread is baked."})


def _lookup() -> answers.Lookup:
    return answers.Lookup(lookup_id=0, question="q", article_title="T", book_name="b",
                          article_path="A/T", lead_text="", html="<p>Bread is baked.</p>")


async def _ask(stub_sdk, ollama, model="llama3.2:3b", **core) -> dict:
    stub_sdk.config = stub_sdk.config.model_copy(update={"ollama_model": model})
    stub_sdk.core_config = SimpleNamespace(use_stubs=True, **core)
    stub_sdk.http = type("H", (), {"client": staticmethod(lambda **kw: ollama)})()
    assert await answers.summarize(stub_sdk, _lookup()) == "Bread is baked."
    (body,) = ollama.posts
    return body


@pytest.mark.asyncio
async def test_the_houses_model_gets_the_houses_keep_alive_and_window(stub_sdk):
    body = await _ask(stub_sdk, FakeOllama(), ollama_model="llama3.2:3b",
                      ollama_keep_alive="24h", ollama_num_ctx=8192)
    assert body["keep_alive"] == "24h" and body["options"] == {"num_ctx": 8192}


@pytest.mark.asyncio
async def test_unset_settings_go_out_as_the_core_sends_them(stub_sdk):
    body = await _ask(stub_sdk, FakeOllama(), ollama_model="llama3.2:3b",
                      ollama_keep_alive="", ollama_num_ctx=0)
    assert "keep_alive" not in body and "options" not in body
    body = await _ask(stub_sdk, FakeOllama(), ollama_model="llama3.2:3b",
                      ollama_keep_alive="-1", ollama_num_ctx="4096")
    assert body["keep_alive"] == -1 and body["options"] == {"num_ctx": 4096}


@pytest.mark.asyncio
async def test_a_core_that_doesnt_share_them_keeps_the_loaded_window(stub_sdk):
    ollama = FakeOllama(loaded=[{"name": "llama3.2:3b", "context_length": 8192}])
    body = await _ask(stub_sdk, ollama, ollama_model="llama3.2:3b")
    assert body["keep_alive"] == "24h" and body["options"] == {"num_ctx": 8192}


@pytest.mark.asyncio
async def test_another_model_keeps_ollamas_schedule_and_its_loaded_window(stub_sdk):
    ollama = FakeOllama(loaded=[{"name": "qwen3:8b", "context_length": 16384}])
    body = await _ask(stub_sdk, ollama, model="qwen3:8b", ollama_model="llama3.2:3b",
                      ollama_keep_alive="24h", ollama_num_ctx=8192)
    assert "keep_alive" not in body and body["options"] == {"num_ctx": 16384}
