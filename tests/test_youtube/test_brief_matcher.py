"""Brief prescreening, requirement scoring and brief selection."""

from datetime import timedelta

import pytest

from bitcast.validator.llm.client import LLMError
from bitcast.validator.youtube import brief_matcher

from ..conftest import FakeLLM


class TestUniqueIdentifier:
    def test_no_identifier_always_passes(self):
        assert brief_matcher.check_unique_identifier({"id": "b"}, "anything")
        assert brief_matcher.check_unique_identifier({"id": "b", "unique_identifier": "  "}, "anything")

    def test_identifier_matched_case_insensitively(self):
        brief = {"id": "b", "unique_identifier": "XYZ123"}
        assert brief_matcher.check_unique_identifier(brief, "get xyz123 today")
        assert not brief_matcher.check_unique_identifier(brief, "no code here")
        assert not brief_matcher.check_unique_identifier(brief, None)


class TestPublishDateRange:
    def test_within_range(self, today):
        brief = {
            "start_date": (today - timedelta(days=5)).isoformat(),
            "end_date": (today + timedelta(days=5)).isoformat(),
        }
        assert brief_matcher.check_publish_date_range(brief, f"{today.isoformat()}T12:00:00Z")

    def test_release_buffer_before_start(self, today):
        brief = {"start_date": today.isoformat(), "end_date": (today + timedelta(days=5)).isoformat()}
        buffered = today - timedelta(days=3)
        assert brief_matcher.check_publish_date_range(brief, f"{buffered.isoformat()}T00:00:00Z")
        too_early = today - timedelta(days=4)
        assert not brief_matcher.check_publish_date_range(brief, f"{too_early.isoformat()}T00:00:00Z")

    def test_end_of_day_inclusive(self, today):
        brief = {"start_date": (today - timedelta(days=5)).isoformat(), "end_date": today.isoformat()}
        assert brief_matcher.check_publish_date_range(brief, f"{today.isoformat()}T23:59:00Z")

    def test_bad_dates_fail(self):
        assert not brief_matcher.check_publish_date_range({"start_date": "nope"}, "2026-07-01T00:00:00Z")
        assert not brief_matcher.check_publish_date_range({}, "not-a-date")


class TestChannelSelection:
    def test_open_brief_passes_every_channel(self):
        assert brief_matcher.check_channel_selected({"id": "b"}, "UCany")

    def test_restricted_brief_passes_only_listed_channels(self):
        brief = {"id": "b", "allowed_channels": ["UCa", "UCb"]}
        assert brief_matcher.check_channel_selected(brief, "UCb")
        assert not brief_matcher.check_channel_selected(brief, "UCc")
        assert not brief_matcher.check_channel_selected(brief, "")

    def test_empty_list_pays_nobody(self):
        assert not brief_matcher.check_channel_selected({"id": "b", "allowed_channels": []}, "UCa")


REQUIREMENTS = [
    {"text": "Niche: Bittensor", "mandatory": True},
    {"text": "Link in description", "mandatory": True, "description_contains": ["https://www.Widgets.io/"]},
    {"text": "At least 3.5 minutes", "mandatory": True, "min_seconds": 210},
    {"text": "Highlight: speed"},
    {"text": "Highlight: price"},
    {"text": "CTA: try it", "weight": 2},
]
BRIEF = {"id": "b", "brief": "Widgets", "requirements": REQUIREMENTS}
VIDEO = {"duration": "PT4M", "description": "Try widgets.io today"}


class TestCodeChecks:
    def test_description_terms_ignore_scheme_www_and_case(self):
        assert brief_matcher.check_in_code(REQUIREMENTS[1], VIDEO) is True
        assert brief_matcher.check_in_code(REQUIREMENTS[1], {"description": "no link"}) is False

    def test_duration_bounds(self):
        assert brief_matcher.check_in_code(REQUIREMENTS[2], {"duration": "PT3M30S"}) is True
        assert brief_matcher.check_in_code(REQUIREMENTS[2], {"duration": "PT3M29S"}) is False
        assert brief_matcher.check_in_code({"text": "max", "max_seconds": 1200}, {"duration": "PT1H"}) is False
        assert brief_matcher.check_in_code(REQUIREMENTS[2], {"duration": "garbage"}) is False

    def test_model_judged_requirements_are_left_to_the_model(self):
        assert brief_matcher.check_in_code(REQUIREMENTS[0], VIDEO) is None

    def test_duration_seconds(self):
        assert brief_matcher.duration_seconds("P1DT1H2M3S") == 90123
        assert brief_matcher.duration_seconds("PT0S") == 0
        assert brief_matcher.duration_seconds("") is None


class TestScoreBrief:
    async def test_only_model_judged_requirements_are_sent(self):
        llm = FakeLLM(matching_ids={"b"})
        sent = {}

        async def capture(brief, video_data, transcript, requirements):
            sent.update(requirements)
            return dict.fromkeys(requirements, 1.0)

        llm.evaluate_requirements = capture
        await brief_matcher.score_brief(llm, BRIEF, VIDEO, "t")
        assert sent == {
            "r1": "Niche: Bittensor",
            "r4": "Highlight: speed",
            "r5": "Highlight: price",
            "r6": "CTA: try it",
        }

    async def test_everything_met_pays_in_full_without_feedback(self):
        result = await brief_matcher.score_brief(FakeLLM(matching_ids={"b"}), BRIEF, VIDEO, "t")
        assert result == brief_matcher.BriefResult(compliance=1.0, reasoning=None)

    async def test_missed_optional_requirements_scale_by_weight(self):
        llm = FakeLLM(matching_ids={"b"}, p_met={"Highlight: price": 0.74})  # just under the 0.75 threshold
        result = await brief_matcher.score_brief(llm, BRIEF, VIDEO, "t")
        assert result.compliance == pytest.approx(3 / 4)  # weights 1 + 1 + 2, price (1) missed
        assert result.reasoning == "Earning 75% of full payout. Not met: Highlight: price"

    async def test_missed_mandatory_requirement_pays_nothing(self):
        llm = FakeLLM(matching_ids={"b"}, p_met={"Highlight: speed": 0.0})
        result = await brief_matcher.score_brief(llm, BRIEF, {**VIDEO, "description": "no link"}, "t")
        assert result.compliance == 0.0
        assert result.reasoning == (
            "Not paid. Mandatory requirement not met: Link in description. Also not met: Highlight: speed"
        )

    async def test_brief_without_optional_requirements_is_all_or_nothing(self):
        brief = {"id": "b", "requirements": REQUIREMENTS[:3]}
        assert (await brief_matcher.score_brief(FakeLLM(matching_ids={"b"}), brief, VIDEO, "t")).compliance == 1.0


class TestMatching:
    async def test_only_eligible_briefs_hit_the_llm(self, briefs):
        llm = FakeLLM(matching_ids={"brief-1", "brief-2"})
        results = await brief_matcher.match_briefs(llm, briefs, [True, False], VIDEO, "transcript")
        assert llm.calls == 1
        assert results[0].compliance == 1.0
        assert results[1] == brief_matcher.BriefResult(0.0, brief_matcher.PRESCREEN_FAILED, evaluated=False)

    async def test_model_failure_is_unmatched_with_retry_notice(self, briefs):
        llm = FakeLLM(error=LLMError("402 credits"))
        results = await brief_matcher.match_briefs(llm, briefs, [True, True], VIDEO, "transcript")
        unavailable = brief_matcher.BriefResult(0.0, brief_matcher.EVALUATION_UNAVAILABLE, evaluated=False)
        assert all(r == unavailable for r in results)


class TestSelectBriefs:
    """Briefs exactly as /api/v2/validator/briefs serves them: there is no ``weight`` field."""

    FEED = [
        {"id": "first", "format": "integration", "boost": 1.0, "cap": 1.0},
        {"id": "richer", "format": "dedicated", "boost": 1.0, "cap": 1.0},
        {"id": "pp", "format": "productPlacement", "boost": 1.0, "cap": 1.0},
    ]

    def test_higher_earned_reward_wins_over_feed_order(self):
        earned = {"first": 40.0, "richer": 90.0, "pp": 5.0}
        assert brief_matcher.select_briefs(self.FEED, earned) == ["richer", "pp"]

    def test_compliance_scaled_reward_decides(self):
        # 'richer' pays more in full but only earns 30% of it; 'first' earns all of its smaller reward.
        earned = {"first": 40.0, "richer": 100.0 * 0.3, "pp": 5.0}
        assert brief_matcher.select_briefs(self.FEED, earned) == ["first", "pp"]

    def test_ties_keep_feed_order(self):
        assert brief_matcher.select_briefs(self.FEED[:2], {"first": 0.0, "richer": 0.0}) == ["first"]
