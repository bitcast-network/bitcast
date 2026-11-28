"""Daily miner emission budget: block emission x on-chain miner slot x mechanism split."""

from types import SimpleNamespace

import pytest

from bitcast.validator.reward.pricing import PricingService

# SN93's SubnetEmissionWeights since block 9,607,465: owner 18%, validator 41%, miner 40.70%,
# with 0.15% gamma each to SN53 and SN117 making up the rest of u64::MAX.
SN93_WEIGHTS = [0, 0, 3320329489486196244, 7563207292111677685, 7507867059890549032]
# Before any gamma share: miner 41% (41.00023% exactly).
SN93_WEIGHTS_BEFORE_GAMMA = [0, 0, 3320329489486196244, 7563207292111677685, 7563207292111677686]


class FakeSubtensor:
    """One alpha per block, mechanisms split 2/98 as SDK 10.5.0 reports it, and a subnet split."""

    def __init__(self, weights: object) -> None:
        self.weights = weights

    def subnet(self, netuid: int) -> SimpleNamespace:
        assert netuid == 93
        return SimpleNamespace(alpha_out_emission=SimpleNamespace(tao=1.0))

    def get_mechanism_emission_split(self, netuid: int) -> list[int]:
        assert netuid == 93
        return [2, 98]

    def query_subtensor(self, name: str, params: list[int]) -> SimpleNamespace:
        assert (name, params) == ("SubnetEmissionWeights", [93])
        return SimpleNamespace(value=self.weights)


class TestDailyMinerAlpha:
    def test_uses_the_subnets_miner_slot(self):
        pricing = PricingService(FakeSubtensor(SN93_WEIGHTS), netuid=93, mechid=0)
        assert pricing.get_total_daily_miner_alpha() == pytest.approx(7200 * 0.4070022888532845 * 0.02)

    def test_follows_owner_changes_to_the_split(self):
        before = PricingService(FakeSubtensor(SN93_WEIGHTS_BEFORE_GAMMA), netuid=93, mechid=0)
        now = PricingService(FakeSubtensor(SN93_WEIGHTS), netuid=93, mechid=0)
        ratio = now.get_total_daily_miner_alpha() / before.get_total_daily_miner_alpha()
        assert ratio == pytest.approx(SN93_WEIGHTS[4] / SN93_WEIGHTS_BEFORE_GAMMA[4])

    @pytest.mark.parametrize(
        "weights",
        [None, [0, 0, 0, 0], [0, 0, 3320329489486196244, 2**64 - 1 - 3320329489486196244, 0]],
    )
    def test_refuses_an_unusable_split(self, weights):
        pricing = PricingService(FakeSubtensor(weights), netuid=93, mechid=0)
        with pytest.raises(ConnectionError, match="emission"):
            pricing.get_total_daily_miner_alpha()
