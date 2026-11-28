"""Async OpenRouter client: brief requirements via the decisions API, injection audits via chat.

Brief requirements are judged by one decisions request per (video, brief): the
request carries the brief, the grading rules and the video evidence, with one
MET/NOT_MET choice question per model-judged requirement. The answer is
P(MET) for each requirement; the caller applies the consensus threshold.
"""

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Protocol

import bittensor as bt
import httpx

from bitcast.config import LLM_CACHE_TTL, REQUIREMENT_MODEL, TRANSCRIPT_MAX_LENGTH, get_settings
from bitcast.http import request_with_retry
from bitcast.utils.cache import JsonlCache, TTLCache
from bitcast.validator.llm.prompts import REQUIREMENT_RULES, build_injection_prompt

OPENROUTER_URL = "https://openrouter.ai/api"
CHAT_MODEL = "qwen/qwen3-32b:nitro"
EXTRA_HEADERS = {"HTTP-Referer": "https://bitcast.ai", "X-Title": "Bitcast Validator"}
REQUIREMENT_CRITERIA = {
    "MET": "Clear evidence meets the requirement under the rules.",
    "NOT_MET": "Evidence is missing, too vague, contradicted, or only in the description for a content requirement.",
}

_MAX_TOKENS = 4096
_REQUEST_TIMEOUT = 90.0


class _Cache(Protocol):
    """Minimal slice of TTLCache / JsonlCache used by LLMClient."""

    def get(self, key: Any, default: Any = ...) -> Any: ...
    def set(self, key: Any, value: Any) -> None: ...


class LLMError(Exception):
    """An OpenRouter request failed after retries or returned an unusable answer."""


def transcript_lines(transcript: list | str) -> str:
    """Render a transcript as ``[start seconds] text`` lines, cropped to the input budget."""
    if isinstance(transcript, list):
        lines = []
        for segment in transcript:
            if not isinstance(segment, dict):
                continue
            try:
                start = int(float(segment.get("start", 0)))
            except (TypeError, ValueError):
                start = 0
            lines.append(f"[{start}] {str(segment.get('subtitle', segment.get('text', ''))).strip()}")
        text = "\n".join(lines)
    else:
        text = str(transcript)
    return text[:TRANSCRIPT_MAX_LENGTH]


def parse_injection_response(text: str) -> dict:
    """Extract the injection verdict; a missing verdict fails open (no injection)."""
    verdict = re.search(r"## Verdict\s*\n\s*(TRUE|FALSE)", text, re.IGNORECASE)
    if verdict is None:
        bt.logging.warning("Injection response had no parseable verdict; assuming no injection.")
    analysis = re.search(r"## Analysis\s*\n\s*(.*?)(?:\n##|\n```|$)", text, re.DOTALL | re.IGNORECASE)
    return {
        "injection_detected": verdict.group(1).upper() == "TRUE" if verdict else False,
        "reasoning": analysis.group(1).strip() if analysis else (text.strip() or "No reasoning provided"),
    }


class LLMClient:
    """OpenRouter client with one pooled session and an optional response cache."""

    def __init__(self, api_key: str | None = None, cache_path: Path | None = None) -> None:
        settings = get_settings()
        self.api_key = api_key or settings.openrouter_api_key
        self.request_count = 0
        cache: _Cache | None = None
        # When cache_path is provided we persist to a JSONL file (validator in
        # prod on EFS); otherwise we keep the cache in-memory only (tests,
        # ephemeral use). JSONL is NFS-safe — no SQLite/WAL coordination.
        if not settings.disable_llm_caching:
            cache = (
                JsonlCache(cache_path, ttl=LLM_CACHE_TTL, sliding=True)
                if cache_path is not None
                else TTLCache(ttl=LLM_CACHE_TTL, sliding=True)
            )
        self._cache: _Cache | None = cache
        # One pooled session for the client's lifetime. Created lazily on the
        # first request so construction stays sync and loop-independent.
        self._session: httpx.AsyncClient | None = None
        self._session_lock = asyncio.Lock()

    def compact_cache(self) -> int:
        """Dedupe the on-disk JSONL. No-op when caching is disabled or in-memory only."""
        if isinstance(self._cache, JsonlCache):
            return self._cache.compact()
        return 0

    async def _get_session(self) -> httpx.AsyncClient:
        """Return the pooled session, opening one if absent or already closed."""
        if self._session is None or self._session.is_closed:
            async with self._session_lock:
                if self._session is None or self._session.is_closed:
                    self._session = httpx.AsyncClient()
        return self._session

    async def aclose(self) -> None:
        """Close the pooled session. Idempotent; safe before any request."""
        session, self._session = self._session, None
        if session is not None and not session.is_closed:
            await session.aclose()

    async def __aenter__(self) -> "LLMClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def _post(self, path: str, payload: dict) -> dict:
        """POST to OpenRouter with retries; returns the JSON body or raises LLMError."""
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json", **EXTRA_HEADERS}
        self.request_count += 1
        try:
            response = await request_with_retry(
                await self._get_session(),
                "POST",
                f"{OPENROUTER_URL}{path}",
                json=payload,
                headers=headers,
                timeout=_REQUEST_TIMEOUT,
                label=f"openrouter {path}",
            )
        except (TimeoutError, httpx.HTTPError) as err:
            raise LLMError(f"OpenRouter {path} unreachable: {err!r}") from err
        if response.status_code >= 400:
            raise LLMError(f"OpenRouter {path} returned {response.status_code}: {response.text[:300]}")
        data = response.json()
        if "error" in data:
            raise LLMError(f"OpenRouter {path} error: {str(data['error'])[:300]}")
        return data

    async def _make_request(self, prompt: str) -> str:
        """One chat completion; returns the message content."""
        payload = {
            "model": CHAT_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": _MAX_TOKENS,
        }
        data = await self._post("/v1/chat/completions", payload)
        return data["choices"][0]["message"]["content"]

    async def evaluate_requirements(
        self, brief: dict, video_data: dict, transcript: list | str, requirements: dict[str, str]
    ) -> dict[str, float]:
        """P(MET) for each requirement in ``requirements`` (question id -> requirement text).

        Raises:
            LLMError: The request failed or the answer is missing a question.
                Failures are never cached, so the next cycle retries.
        """
        payload = {
            "model": REQUIREMENT_MODEL,
            "state": {
                "campaign_brief": brief.get("brief", ""),
                "rules": REQUIREMENT_RULES,
                "video": {
                    "title": video_data.get("title", ""),
                    "duration": video_data.get("duration", ""),
                    "description": video_data.get("description", ""),
                    "transcript": transcript_lines(transcript),
                },
            },
            "questions": {
                question_id: {
                    "type": "choice",
                    "instructions": f"Following `rules`, does this video meet this campaign brief requirement? "
                    f"Requirement: {text}",
                    "criteria": REQUIREMENT_CRITERIA,
                }
                for question_id, text in requirements.items()
            },
        }
        cache_key = json.dumps(payload, sort_keys=True)
        if self._cache is not None:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cached

        data = await self._post("/alpha/decisions", payload)
        try:
            p_met = {qid: float(data["answers"][qid]["probabilities"]["MET"]) for qid in requirements}
        except (KeyError, TypeError, ValueError) as err:
            raise LLMError(f"Decisions answer missing a requirement: {err!r}") from err

        if self._cache is not None:
            self._cache.set(cache_key, p_met)
        return p_met

    async def check_for_prompt_injection(self, description: str, transcript: list | str) -> bool:
        """Audit creator content for evaluation-manipulation attempts.

        Fails open (returns False) on errors, matching v1 behaviour. Cached by
        the tokenless template so the random delimiter doesn't bust the cache.
        """
        prompt, template = build_injection_prompt(description, transcript_lines(transcript))
        if self._cache is not None:
            cached = self._cache.get(template)
            if cached is not None:
                return cached

        try:
            response = await self._make_request(prompt)
        except LLMError as err:
            bt.logging.warning(f"Prompt-injection check failed ({err}); treating as clean.")
            return False

        detected = parse_injection_response(response)["injection_detected"]
        if self._cache is not None:
            self._cache.set(template, detected)
        return detected
