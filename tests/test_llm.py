"""Every LLM call goes to router0's OpenAI-compatible endpoint; providers of any other kind are never used."""
import json

import httpx
import pytest

from scraper0.core import llm
from scraper0.db.models import AIProvider
from scraper0.services import ai as ai_svc


def _client(seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                         "usage": {"prompt_tokens": 7, "completion_tokens": 2}})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_text_and_vision_calls_go_to_router0():
    seen: list[httpx.Request] = []
    cfg = llm.ProviderConfig(model="claude-haiku-5-5", vision_model="claude-sonnet-5-5", api_key="r0-token")
    r = llm.complete(cfg, "hi", client=_client(seen))
    assert (r.text, r.input_tokens, r.output_tokens, r.model) == ("ok", 7, 2, "claude-haiku-5-5")
    llm.complete(cfg, "what is this", image=b"\x89PNG", mime="image/png", client=_client(seen))
    assert [str(q.url) for q in seen] == ["https://api.router0.smalltech.in/v1/chat/completions"] * 2
    assert all(q.headers["authorization"] == "Bearer r0-token" for q in seen)
    bodies = [json.loads(q.content) for q in seen]
    assert [b["model"] for b in bodies] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert bodies[1]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_other_kinds_are_refused():
    with pytest.raises(llm.LLMError, match="router0"):
        llm.complete(llm.ProviderConfig(model="m", api_key="k", kind="groq"), "hi", client=_client([]))


def test_only_enabled_router0_rows_are_picked():
    old = AIProvider(id="old", name="old", kind="openai_compat", model="m", api_key_enc="x", enabled=True,
                     is_default=True)
    new = AIProvider(id="new", name="new", kind="router0", model="m", api_key_enc="x", enabled=True, is_default=False)
    assert ai_svc._pick([old, new]) is new
    assert ai_svc._pick([old]) is None
