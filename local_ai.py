"""Thin client for a local LM Studio / Bionic server (OpenAI-compatible /v1/chat/completions).

Not wired into bot.py yet - this is the standalone foundation piece, meant to be proven
working on its own (`python local_ai.py`) before any Discord command calls into it.

Config (matches bot.py's existing load_dotenv() + os.getenv pattern, so these can live in
the same .env once this gets wired in):
  LOCAL_AI_BASE_URL - default http://localhost:1234/v1
  LOCAL_AI_MODEL    - default openai/gpt-oss-20b (see /v1/models on your server for others)

Timeout is deliberately generous (120s default): a cold, not-yet-loaded model can take
several minutes to load on first use (observed ~5m49s for a 20B model when something else
was competing for GPU memory) - a short timeout would abort that load entirely, which is
worse than just waiting, and does not affect a warm model's real response time.
"""
from __future__ import annotations

import asyncio
import os

import aiohttp
from dotenv import load_dotenv

load_dotenv()

BASE_URL = os.getenv("LOCAL_AI_BASE_URL", "http://localhost:1234/v1")
MODEL = os.getenv("LOCAL_AI_MODEL", "openai/gpt-oss-20b")


class LocalAiError(RuntimeError):
    """Raised when the local model server is unreachable or returns something unusable."""


async def ask_local_model(
    prompt: str,
    *,
    system: str | None = None,
    max_tokens: int = 500,
    model: str = MODEL,
    base_url: str = BASE_URL,
    timeout: float = 120.0,
) -> str:
    """Sends one user prompt (optionally with a system prompt) to the local model and
    returns its text reply. Raises LocalAiError on any failure - callers (a future Discord
    command) decide how to surface that, rather than this function silently returning an
    empty/placeholder string that could be mistaken for a real (if boring) answer."""
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    payload = {"model": model, "messages": messages, "max_tokens": max_tokens}
    client_timeout = aiohttp.ClientTimeout(total=timeout)

    try:
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.post(f"{base_url}/chat/completions", json=payload) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    raise LocalAiError(f"local model server returned HTTP {resp.status}: {body[:300]}")
                data = await resp.json()
    except asyncio.TimeoutError as exc:
        raise LocalAiError(
            f"local model server did not respond within {timeout:.0f}s "
            "(a cold model load can take several minutes on first use - try again once warm)"
        ) from exc
    except aiohttp.ClientConnectorError as exc:
        raise LocalAiError(f"could not reach local model server at {base_url} - is it running?") from exc

    choices = data.get("choices") or []
    if not choices:
        raise LocalAiError(f"local model server returned no choices: {data}")
    content = (choices[0].get("message") or {}).get("content")
    if not content:
        raise LocalAiError(f"local model server returned an empty response: {data}")
    return content.strip()


async def _smoke_test() -> None:
    print(f"Asking {MODEL} at {BASE_URL} a test question...")
    reply = await ask_local_model("Say hello in exactly one short sentence.", max_tokens=60)
    print(f"\nModel replied:\n{reply}")


if __name__ == "__main__":
    asyncio.run(_smoke_test())
