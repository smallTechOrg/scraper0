"""LLM calls over plain HTTP (no SDKs), always to router0: smallTech's OpenAI-compatible LLM gateway
(settings.router0_base_url, POST /chat/completions). No other provider is supported. Text and vision. Retries on
429/5xx with Retry-After. Returns token counts so callers can meter cost.
"""
from __future__ import annotations

import base64
import re
import time
from dataclasses import dataclass

import httpx
import structlog

from scraper0.config import get_settings

log = structlog.get_logger(__name__)

ROUTER0 = "router0"
KINDS = (ROUTER0,)


class LLMError(RuntimeError):
    pass


@dataclass
class ProviderConfig:
    """A router0 token and the router0 model names to call with it."""
    model: str
    api_key: str
    vision_model: str | None = None
    price_in_per_mtok: float = 0.0
    price_out_per_mtok: float = 0.0
    id: str | None = None
    name: str = ""
    byo: bool = False
    kind: str = ROUTER0

    def base(self) -> str:
        return get_settings().router0_base_url.rstrip("/")

    def cost(self, tin: int, tout: int) -> float:
        return (tin * self.price_in_per_mtok + tout * self.price_out_per_mtok) / 1_000_000


@dataclass
class LLMResult:
    text: str
    input_tokens: int
    output_tokens: int
    model: str


def complete(p: ProviderConfig, prompt: str, image: bytes | None = None, mime: str = "image/jpeg",
             max_tokens: int = 2000, timeout: float = 90.0, retries: int = 4,
             client: httpx.Client | None = None) -> LLMResult:
    if p.kind != ROUTER0:
        raise LLMError(f"unsupported provider kind {p.kind!r}: every LLM call goes through router0")
    model = (p.vision_model or p.model) if image is not None else p.model
    url = f"{p.base()}/chat/completions"
    headers = {"authorization": f"Bearer {p.api_key}", "content-type": "application/json"}
    content: list | str = prompt
    if image is not None:
        content = [{"type": "text", "text": prompt},
                   {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(image).decode()}"}}]
    body = {"model": model, "max_tokens": max_tokens, "temperature": 0,
            "messages": [{"role": "user", "content": content}]}

    own = client is None
    client = client or httpx.Client(timeout=timeout)
    try:
        last_err = "no attempt"
        for attempt in range(retries + 1):
            try:
                r = client.post(url, headers=headers, json=body)
            except httpx.HTTPError as e:
                last_err = f"{type(e).__name__}: {e}"
                time.sleep(min(2 ** attempt, 20))
                continue
            if r.status_code == 200:
                return _parse(r.json(), model)
            if r.status_code in (429, 500, 502, 503, 529) and attempt < retries:
                wait = _retry_after(r, default=min(2 ** (attempt + 1), 30))
                log.warning("llm_retry", kind=p.kind, status=r.status_code, wait_s=wait, attempt=attempt + 1)
                time.sleep(wait)
                continue
            last_err = f"HTTP {r.status_code}: {r.text[:300]}"
            break
        raise LLMError(last_err)
    finally:
        if own:
            client.close()


def _retry_after(r: httpx.Response, default: float) -> float:
    try:
        return min(float(r.headers.get("retry-after", "")), 60.0)
    except ValueError:
        m = re.search(r"try again in (\d+(?:\.\d+)?)s", r.text, re.I)
        return float(m.group(1)) + 0.5 if m else default


def _parse(data: dict, model: str) -> LLMResult:
    choice = (data.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content") or ""
    u = data.get("usage") or {}
    return LLMResult(text, int(u.get("prompt_tokens", 0)), int(u.get("completion_tokens", 0)), model)
