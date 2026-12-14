"""
Optional BYO-LLM Streaming Adapter (OpenAI-compatible / Gemini) with deterministic safety guardrails.

When OPENAI_API_KEY (or compatible LLM_API_KEY + LLM_BASE_URL) is configured in environment
variables, streams natural conversational voice phrasing grounded strictly in the deterministic
triage_engine state (ticket IDs, safety advisories, crew ETA). When no LLM key is set (e.g.
offline CI tests or zero-cost local demo), streams the verified deterministic reply token-by-token
with realistic low-latency pacing so ConversationRelay works out of the box!
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, AsyncIterator

import httpx

SYSTEM_PROMPT = (
    "You are DispatchRelay, a calm, concise 24/7 commercial emergency voice dispatcher on a live phone call. "
    "Keep every response under 45 spoken words, use natural spoken English (no markdown, no bullet symbols, "
    "no asterisks), and ALWAYS preserve every exact safety instruction, ticket ID, technician name, and ETA "
    "from the deterministic dispatch brief provided."
)


async def stream_voice_tokens(
    user_utterance: str,
    deterministic_reply: str,
    incident_state: dict[str, Any],
) -> AsyncIterator[str]:
    """Yield incremental voice text tokens suitable for Twilio ConversationRelay."""
    api_key = os.getenv("OPENAI_API_KEY") or os.getenv("LLM_API_KEY")
    base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.getenv("LLM_MODEL", "gpt-4o-mini")

    if api_key:
        try:
            payload = {
                "model": model,
                "stream": True,
                "temperature": 0.2,
                "max_tokens": 110,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": (
                            f"Caller just said: {user_utterance}\n"
                            f"Current verified dispatch state: {json.dumps(incident_state)}\n"
                            f"Required facts to speak naturally: {deterministic_reply}"
                        ),
                    },
                ],
            }
            async with httpx.AsyncClient(timeout=12.0) as client:
                async with client.stream(
                    "POST",
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=payload,
                ) as resp:
                    if resp.status_code == 200:
                        emitted = False
                        async for line in resp.aiter_lines():
                            if not line.startswith("data: "):
                                continue
                            data_str = line[6:].strip()
                            if data_str == "[DONE]":
                                break
                            chunk = json.loads(data_str)
                            delta = (chunk.get("choices") or [{}])[0].get("delta", {}).get("content", "")
                            if delta:
                                emitted = True
                                yield delta
                        if emitted:
                            return
        except Exception:
            # Never drop a live emergency call if an external LLM API blips — fall back seamlessly!
            pass

    # Deterministic low-latency word-chunk stream (works offline & during LLM outage)
    words = deterministic_reply.split(" ")
    chunk_size = 4
    for i in range(0, len(words), chunk_size):
        piece = " ".join(words[i : i + chunk_size])
        if i + chunk_size < len(words):
            piece += " "
        yield piece
        await asyncio.sleep(0.015)
