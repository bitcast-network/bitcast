"""OpenRouter client: requirements decisions, injection audits and session reuse (no network)."""

import asyncio
import json

import pytest

from bitcast.config import INJECTION_DETECTED_THRESHOLD, INJECTION_MODEL
from bitcast.validator.llm.client import LLMClient, LLMError, transcript_lines
from bitcast.validator.llm.prompts import INJECTION_POLICY, REQUIREMENT_RULES

BRIEF = {"id": "b1", "brief": "Make a video about widgets."}
VIDEO = {"title": "Widgets", "duration": "PT5M", "description": "widgets.io"}
TRANSCRIPT = [{"subtitle": "widgets are great", "start": 12.7, "dur": 2.0}]


class StubResponse:
    def __init__(self, body: dict, status_code: int = 200):
        self._body = body
        self.status_code = status_code
        self.text = json.dumps(body)

    def json(self) -> dict:
        return self._body


def decisions_answer(**p_met: float) -> dict:
    return {
        "answers": {qid: {"type": "choice", "probabilities": {"MET": p, "NOT_MET": 1 - p}} for qid, p in p_met.items()}
    }


def injection_answer(p_yes: float) -> dict:
    return {"answers": {"injection": {"type": "choice", "probabilities": {"YES": p_yes, "NO": 1 - p_yes}}}}


@pytest.fixture
def requests(monkeypatch):
    """Record outbound requests and answer them from a queue of stub responses."""
    sent: list[dict] = []
    replies: list[StubResponse | Exception] = []

    async def fake_request(client, method, url, **kwargs):
        sent.append({"client": client, "url": url, "json": kwargs["json"]})
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("bitcast.validator.llm.client.request_with_retry", fake_request)
    return sent, replies


class TestTranscriptLines:
    def test_segments_become_second_stamped_lines(self):
        segments = [{"subtitle": " hi ", "start": "3.9"}, {"subtitle": 42, "start": 10}]
        assert transcript_lines(segments) == "[3] hi\n[10] 42"

    def test_cropped_to_budget(self):
        assert len(transcript_lines("x" * 300_000)) == 250_000


class TestEvaluateRequirements:
    async def test_one_decisions_request_with_a_question_per_requirement(self, requests):
        sent, replies = requests
        replies.append(StubResponse(decisions_answer(r1=0.9, r3=0.2)))
        client = LLMClient(api_key="k")
        result = await client.evaluate_requirements(BRIEF, VIDEO, TRANSCRIPT, {"r1": "Explain widgets", "r3": "CTA"})
        assert result == {"r1": 0.9, "r3": 0.2}
        assert len(sent) == 1 and sent[0]["url"].endswith("/alpha/decisions")
        body = sent[0]["json"]
        assert body["model"] == "perplexity/pplx-decider-v1.2"
        assert set(body["questions"]) == {"r1", "r3"}
        assert "Requirement: Explain widgets" in body["questions"]["r1"]["instructions"]
        assert set(body["questions"]["r1"]["criteria"]) == {"MET", "NOT_MET"}
        assert body["state"]["rules"] == REQUIREMENT_RULES
        assert body["state"]["video"]["transcript"] == "[12] widgets are great"

    async def test_answers_are_cached(self, requests):
        sent, replies = requests
        replies.append(StubResponse(decisions_answer(r1=0.8)))
        client = LLMClient(api_key="k")
        first = await client.evaluate_requirements(BRIEF, VIDEO, TRANSCRIPT, {"r1": "Explain widgets"})
        second = await client.evaluate_requirements(BRIEF, VIDEO, TRANSCRIPT, {"r1": "Explain widgets"})
        assert first == second == {"r1": 0.8}
        assert len(sent) == 1

    @pytest.mark.parametrize(
        "reply",
        [
            StubResponse({"error": {"message": "credits"}}, status_code=402),
            StubResponse({"error": {"message": "upstream"}}),
            StubResponse(decisions_answer(other=0.9)),
            TimeoutError("slow"),
        ],
    )
    async def test_failures_raise_and_are_not_cached(self, requests, reply):
        sent, replies = requests
        replies.extend([reply, StubResponse(decisions_answer(r1=0.9))])
        client = LLMClient(api_key="k")
        with pytest.raises(LLMError):
            await client.evaluate_requirements(BRIEF, VIDEO, TRANSCRIPT, {"r1": "Explain widgets"})
        assert await client.evaluate_requirements(BRIEF, VIDEO, TRANSCRIPT, {"r1": "Explain widgets"}) == {"r1": 0.9}
        assert len(sent) == 2


class TestPromptInjection:
    async def test_one_decisions_request_flagged_at_the_threshold(self, requests):
        sent, replies = requests
        replies.append(StubResponse(injection_answer(INJECTION_DETECTED_THRESHOLD + 0.1)))
        client = LLMClient(api_key="k")
        assert await client.check_for_prompt_injection("d", TRANSCRIPT) is True
        assert len(sent) == 1 and sent[0]["url"].endswith("/alpha/decisions")
        body = sent[0]["json"]
        assert body["model"] == INJECTION_MODEL
        assert body["state"]["policy"] == INJECTION_POLICY
        assert body["state"]["video"] == {"description": "d", "transcript": "[12] widgets are great"}
        assert set(body["questions"]["injection"]["criteria"]) == {"YES", "NO"}

    async def test_below_the_threshold_is_clean_and_cached(self, requests):
        sent, replies = requests
        replies.append(StubResponse(injection_answer(INJECTION_DETECTED_THRESHOLD - 0.1)))
        client = LLMClient(api_key="k")
        assert await client.check_for_prompt_injection("d", TRANSCRIPT) is False
        assert await client.check_for_prompt_injection("d", TRANSCRIPT) is False
        assert len(sent) == 1

    async def test_failure_fails_open(self, requests):
        _, replies = requests
        replies.append(TimeoutError("down"))
        assert await LLMClient(api_key="k").check_for_prompt_injection("d", "t") is False

    async def test_unusable_answer_fails_open_and_is_not_cached(self, requests):
        sent, replies = requests
        replies.append(StubResponse({"answers": {"other": {}}}))
        replies.append(StubResponse(injection_answer(0.99)))
        client = LLMClient(api_key="k")
        assert await client.check_for_prompt_injection("d", TRANSCRIPT) is False
        assert await client.check_for_prompt_injection("d", TRANSCRIPT) is True
        assert len(sent) == 2


class TestSessionLifecycle:
    """One AsyncClient per LLMClient — a fresh client per request throws away
    the connection pool and leaks sockets under concurrent evaluation."""

    @staticmethod
    def reply() -> StubResponse:
        return StubResponse(injection_answer(0.01))

    async def exercise(self, client: LLMClient, tag: str) -> None:
        await client.check_for_prompt_injection(f"d-{tag}", "t")

    async def test_requests_reuse_one_session(self, requests):
        sent, replies = requests
        replies.extend([self.reply(), self.reply()])
        client = LLMClient(api_key="k")
        await self.exercise(client, "a")
        await self.exercise(client, "b")
        assert sent[0]["client"] is sent[1]["client"]
        assert not sent[0]["client"].is_closed
        await client.aclose()

    async def test_concurrent_requests_share_one_session(self, requests):
        sent, replies = requests
        replies.extend(self.reply() for _ in range(5))
        client = LLMClient(api_key="k")
        await asyncio.gather(*(self.exercise(client, str(i)) for i in range(5)))
        assert len({id(request["client"]) for request in sent}) == 1
        await client.aclose()

    async def test_aclose_closes_the_session(self, requests):
        sent, replies = requests
        replies.append(self.reply())
        client = LLMClient(api_key="k")
        await self.exercise(client, "a")
        await client.aclose()
        assert sent[0]["client"].is_closed

    async def test_aclose_is_idempotent_and_safe_before_use(self):
        client = LLMClient(api_key="k")
        await client.aclose()
        await client.aclose()

    async def test_session_is_recreated_after_close(self, requests):
        sent, replies = requests
        replies.extend([self.reply(), self.reply()])
        client = LLMClient(api_key="k")
        await self.exercise(client, "a")
        await client.aclose()
        await self.exercise(client, "b")
        assert sent[0]["client"] is not sent[1]["client"]
        assert not sent[1]["client"].is_closed
        await client.aclose()
