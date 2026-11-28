"""Brief matching: cheap prescreening gates, requirement scoring and brief selection.

A brief is a list of requirements. Description and duration requirements are
checked in code; the rest go to the requirements model in one request per
(video, brief). A video's compliance with a brief is 0 when any mandatory
requirement is not met, otherwise the weighted share of optional requirements
met (1.0 when the brief has none). Compliance scales the video's reward.
"""

import asyncio
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Protocol

import bittensor as bt

from bitcast.config import REQUIREMENT_MET_THRESHOLD, YT_VIDEO_RELEASE_BUFFER
from bitcast.validator.llm.client import LLMError
from bitcast.validator.youtube.timestamps import parse_timestamp

_MAX_CONCURRENT_LLM_CALLS = 5
PRESCREEN_FAILED = "Failed prescreening (allowed channels, unique identifier or publish window)"
EVALUATION_UNAVAILABLE = "Evaluation unavailable this cycle; it will be retried."
_ISO_DURATION = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")


class LLMMatcher(Protocol):
    """The slice of the LLM client that brief matching depends on."""

    async def evaluate_requirements(
        self, brief: dict, video_data: dict, transcript: list | str, requirements: dict[str, str]
    ) -> dict[str, float]: ...

    async def check_for_prompt_injection(self, description: str, transcript: list | str) -> bool: ...


@dataclass(frozen=True)
class BriefResult:
    """One (video, brief) evaluation: reward share and creator-facing feedback (None when all met).

    ``evaluated`` is False when the brief was never scored (failed prescreening or the
    requirements model was unavailable); such results carry no full-compliance reward.
    """

    compliance: float
    reasoning: str | None
    evaluated: bool = True


def check_channel_selected(brief: dict, channel_id: str) -> bool:
    """Pass unless the brief restricts its channels and this one is not listed.

    Restricted briefs list the channels they pay in ``allowed_channels``; an empty
    list pays nobody. Briefs without the field are open to every channel.
    """
    allowed_channels = brief.get("allowed_channels")
    return allowed_channels is None or channel_id in allowed_channels


def check_unique_identifier(brief: dict, description: str | None) -> bool:
    """Pass unless the brief requires an identifier the description lacks."""
    unique_identifier = brief.get("unique_identifier")
    if not unique_identifier or not str(unique_identifier).strip():
        return True
    if description is None:
        return False
    return str(unique_identifier).strip().lower() in description.lower()


def check_publish_date_range(brief: dict, published_at: str) -> bool:
    """The video must be published within [brief start - buffer, brief end 23:59:59]."""
    published = parse_timestamp(published_at)
    if published is None:
        return False
    try:
        allowed_start = date.fromisoformat(brief["start_date"]) - timedelta(days=YT_VIDEO_RELEASE_BUFFER)
        allowed_end = datetime.combine(date.fromisoformat(brief["end_date"]), time.max, tzinfo=published.tzinfo)
    except (KeyError, ValueError):
        return False
    return allowed_start <= published.date() and published <= allowed_end


def prescreen_briefs(briefs: list[dict], video_data: dict, channel_id: str) -> list[bool]:
    """Per-brief eligibility before any transcript or LLM cost is paid."""
    description = video_data.get("description")
    published_at = video_data.get("publishedAt", "")
    return [
        check_channel_selected(brief, channel_id)
        and check_unique_identifier(brief, description)
        and check_publish_date_range(brief, published_at)
        for brief in briefs
    ]


def duration_seconds(iso_duration: str) -> int | None:
    """Seconds in a YouTube ISO 8601 duration such as ``PT1H2M3S``; None when unparseable."""
    match = _ISO_DURATION.fullmatch(iso_duration or "")
    if match is None or not any(match.groups()):
        return None
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def _normalise_link_text(text: str) -> str:
    """Casefold and drop ``http(s)://`` and ``www.`` so links match however they are written."""
    text = re.sub(r"https?://", "", text.casefold())
    return re.sub(r"(^|[\s/(])www\.", r"\1", text)


def check_in_code(requirement: dict, video_data: dict) -> bool | None:
    """Result of a description or duration requirement; None for model-judged requirements."""
    if "description_contains" in requirement:
        description = _normalise_link_text(video_data.get("description") or "")
        terms = (_normalise_link_text(term).rstrip("/") for term in requirement["description_contains"])
        return all(term in description for term in terms)
    if "min_seconds" in requirement or "max_seconds" in requirement:
        seconds = duration_seconds(video_data.get("duration", ""))
        if seconds is None:
            return False
        if "min_seconds" in requirement:
            return seconds >= requirement["min_seconds"]
        return seconds <= requirement["max_seconds"]
    return None


def compliance(requirements: list[dict], met: list[bool]) -> float:
    """0 if a mandatory requirement is not met, else the weighted share of optional requirements met."""
    pairs = list(zip(requirements, met, strict=True))
    if any(req.get("mandatory", False) and not ok for req, ok in pairs):
        return 0.0
    optional = [(req.get("weight", 1), ok) for req, ok in pairs if not req.get("mandatory")]
    total = sum(weight for weight, _ in optional)
    if total == 0:
        return 1.0
    return sum(weight for weight, ok in optional if ok) / total


def feedback(requirements: list[dict], met: list[bool], share: float) -> str | None:
    """Creator-facing summary of what was missed; None when every requirement was met."""
    pairs = list(zip(requirements, met, strict=True))
    missed_mandatory = [req["text"] for req, ok in pairs if not ok and req.get("mandatory")]
    missed_optional = [req["text"] for req, ok in pairs if not ok and not req.get("mandatory")]
    if missed_mandatory:
        message = f"Not paid. Mandatory requirement not met: {'; '.join(missed_mandatory)}"
        return f"{message}. Also not met: {'; '.join(missed_optional)}" if missed_optional else message
    if missed_optional:
        return f"Earning {round(share * 100)}% of full payout. Not met: {'; '.join(missed_optional)}"
    return None


async def score_brief(llm: LLMMatcher, brief: dict, video_data: dict, transcript: list | str) -> BriefResult:
    """Check every requirement of one brief and return the video's compliance with it.

    Raises:
        LLMError: The requirements model could not answer; nothing is cached.
    """
    requirements = brief["requirements"]
    results = [check_in_code(req, video_data) for req in requirements]
    questions = {f"r{idx + 1}": req["text"] for idx, req in enumerate(requirements) if results[idx] is None}
    if questions:
        p_met = await llm.evaluate_requirements(brief, video_data, transcript, questions)
        for question_id, probability in p_met.items():
            results[int(question_id[1:]) - 1] = probability >= REQUIREMENT_MET_THRESHOLD
    met = [bool(result) for result in results]
    share = compliance(requirements, met)
    return BriefResult(compliance=share, reasoning=feedback(requirements, met, share))


async def match_briefs(
    llm: LLMMatcher,
    briefs: list[dict],
    eligible: list[bool],
    video_data: dict,
    transcript: list | str,
) -> list[BriefResult]:
    """Score every eligible brief; ineligible or unavailable briefs get compliance 0."""
    semaphore = asyncio.Semaphore(_MAX_CONCURRENT_LLM_CALLS)

    async def evaluate(brief: dict, is_eligible: bool) -> BriefResult:
        if not is_eligible:
            return BriefResult(compliance=0.0, reasoning=PRESCREEN_FAILED, evaluated=False)
        async with semaphore:
            try:
                return await score_brief(llm, brief, video_data, transcript)
            except LLMError as err:
                bt.logging.warning(f"Requirements evaluation failed for brief {brief.get('id')}: {err}")
                return BriefResult(compliance=0.0, reasoning=EVALUATION_UNAVAILABLE, evaluated=False)

    return list(await asyncio.gather(*(evaluate(brief, ok) for brief, ok in zip(briefs, eligible, strict=True))))


def select_briefs(matched: list[dict], earned_usd: dict[str, float]) -> list[str]:
    """Brief ids a video is paid for: every productPlacement brief plus the best-paying regular one.

    ``matched`` is in feed order; ties keep the earlier brief.
    """
    placements = [brief["id"] for brief in matched if brief.get("format") == "productPlacement"]
    regular = [brief["id"] for brief in matched if brief.get("format") != "productPlacement"]
    if not regular:
        return placements
    best = max(regular, key=lambda brief_id: (earned_usd[brief_id], -regular.index(brief_id)))
    if len(regular) > 1:
        bt.logging.info("Multiple regular briefs matched; keeping the best-paying one.")
    return [brief["id"] for brief in matched if brief["id"] == best or brief["id"] in placements]
