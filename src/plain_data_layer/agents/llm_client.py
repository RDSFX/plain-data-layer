"""Pure-stdlib OpenAI-compatible Chat Completions client for all 7 agent roles."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


class LLMClientError(RuntimeError):
    """Raised when an OpenAI-compatible endpoint fails or rejects parameters."""


def chat_completion(
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    reasoning_effort: str | None = None,
    temperature: float | None = None,
    timeout_sec: int = 120,
) -> dict[str, Any]:
    """Call OpenAI-compatible /chat/completions endpoint."""
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        if url.endswith("/v1") or "/v1/" in url:
            url = f"{url}/chat/completions"
        else:
            url = f"{url}/v1/chat/completions"

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    if temperature is not None:
        payload["temperature"] = temperature

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        if reasoning_effort and ("reasoning_effort" in err_body.lower() or exc.code == 400):
            raise LLMClientError(
                f"Endpoint rejected request (HTTP {exc.code}); if model '{model}' does not support reasoning_effort='{reasoning_effort}', clear reasoning_effort in config/agents/llm.yaml. Detail: {err_body[:400]}"
            ) from exc
        raise LLMClientError(f"LLM HTTP {exc.code} from {url}: {err_body[:400]}") from exc
    except Exception as exc:
        raise LLMClientError(f"LLM request failed to {url}: {exc}") from exc
