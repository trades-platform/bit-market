"""Protocol-aware connectivity checks for configured LLM providers.

Supports two API wire protocols:
- ``openai``: OpenAI-compatible ``POST {base_url}/chat/completions``
- ``anthropic``: Claude-compatible ``POST {base_url}/messages``

The check issues a minimal (1-token) completion to validate that the base URL,
credentials, and model name all work together. It never raises on a provider or
network failure; it returns a structured result so callers can surface a message.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

OPENAI = "openai"
ANTHROPIC = "anthropic"
SUPPORTED_PROTOCOLS = (OPENAI, ANTHROPIC)

_TIMEOUT = 15.0


@dataclass(frozen=True)
class ConnectivityResult:
    ok: bool
    status: int | None
    message: str


def _build_request(
    protocol: str, base_url: str, api_key: str, model: str
) -> tuple[str, dict[str, str], dict]:
    root = base_url.rstrip("/")
    if protocol == ANTHROPIC:
        url = f"{root}/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        }
    else:  # default to OpenAI-compatible
        url = f"{root}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "content-type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        }
    return url, headers, payload


async def test_connection(
    *, protocol: str, base_url: str, api_key: str, model: str
) -> ConnectivityResult:
    if protocol not in SUPPORTED_PROTOCOLS:
        return ConnectivityResult(False, None, f"Unsupported protocol '{protocol}'")

    url, headers, payload = _build_request(protocol, base_url, api_key, model)
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as http:
            resp = await http.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        return ConnectivityResult(False, None, f"连接失败: {exc}")

    if resp.is_success:
        return ConnectivityResult(True, resp.status_code, "连接成功")

    # Surface a concise reason from the provider error body when available.
    detail = ""
    try:
        body = resp.json()
        detail = (body.get("error", {}) or {}).get("message") or body.get("message") or ""
    except (ValueError, AttributeError):
        detail = resp.text[:200]
    message = f"HTTP {resp.status_code}"
    if detail:
        message += f": {detail}"
    return ConnectivityResult(False, resp.status_code, message)
