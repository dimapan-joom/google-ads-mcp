"""Tests for get_campaign_simulations.

Simulation rows are real Google Ads protos; only the API calls are mocked.
The numbers come from a Performance Max "Simulate changes" panel: 7 days,
$15,000 daily budget, current target ROAS 114%.
"""

import unittest
from unittest import mock

from fastmcp.exceptions import ToolError
from google.ads.googleads.v25.common.types import simulation
from google.ads.googleads.v25.resources.types.campaign_simulation import (
    CampaignSimulation,
)
from google.ads.googleads.v25.services.types.google_ads_service import (
    GoogleAdsRow,
)

from ads_mcp.tools import simulations

CUSTOMER = "1234567890"

ROAS_POINTS = [
    # target_roas, cost, conversion value, required daily budget
    (1.14, 59_484.88, 86_484.09, 8_497.84),
    (0.76, 125_934.26, 136_611.70, 17_990.61),
    (0.29, 178_757.73, 153_406.11, 25_536.82),
]


def micros(value):
    return round(value * 1_000_000)


def roas_simulation(campaign_id=11):
    sim = CampaignSimulation(
        campaign_id=campaign_id,
        type_="TARGET_ROAS",
        modification_method="UNIFORM",
        start_date="2026-11-25",
        end_date="2026-12-01",
    )
    for target, cost, value, budget in ROAS_POINTS:
        sim.target_roas_point_list.points.append(simulation.TargetRoasSimulationPoint(
            target_roas=target,
            cost_micros=micros(cost),
            biddable_conversions_value=value,
            biddable_conversions=1000.0,
            required_budget_amount_micros=micros(budget),
            clicks=500,
        ))
    return sim


def budget_simulation(campaign_id=11):
    sim = CampaignSimulation(
        campaign_id=campaign_id,
        type_="BUDGET",
        modification_method="UNIFORM",
        start_date="2026-11-25",
        end_date="2026-12-01",
    )
    sim.budget_point_list.points.append(simulation.BudgetSimulationPoint(
        budget_amount_micros=micros(15_000), cost_micros=micros(70_000),
        biddable_conversions_value=90_000.0,
    ))
    return sim


class GetCampaignSimulationsTest(unittest.TestCase):
    def setUp(self):
        self.simulations = [roas_simulation(), budget_simulation()]
        self.campaign_rows = [{
            "campaign.id": 11,
            "campaign.name": "pmax_main",
            "campaign.status": "ENABLED",
            "campaign.advertising_channel_type": "PERFORMANCE_MAX",
            "campaign.bidding_strategy_type": "MAXIMIZE_CONVERSION_VALUE",
            "campaign_budget.amount_micros": micros(15_000),
            "campaign.maximize_conversion_value.target_roas": 1.14,
            "campaign.target_roas.target_roas": 0.0,
            "campaign.maximize_conversions.target_cpa_micros": 0,
            "campaign.target_cpa.target_cpa_micros": 0,
        }]
        self.service = mock.MagicMock()
        self.service.search_stream.side_effect = self.fake_stream
        self.campaign_queries = []
        patches = [
            mock.patch.object(
                simulations.utils, "get_googleads_service",
                return_value=self.service,
            ),
            mock.patch.object(
                simulations, "_run_query", side_effect=self.fake_query
            ),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def fake_stream(self, customer_id, query):
        self.assertEqual(customer_id, CUSTOMER)
        self.simulation_query = query
        batch = mock.MagicMock()
        batch.results = [
            GoogleAdsRow(campaign_simulation=s) for s in self.simulations
        ]
        return [batch]

    def fake_query(self, customer_id, sql, login_customer_id=None):
        self.campaign_queries.append(sql)
        return self.campaign_rows

    def test_target_roas_curve_matches_the_ui(self):
        result = simulations.get_campaign_simulations(
            CUSTOMER, campaign_ids=["11"], simulation_types=["target_roas"]
        )

        self.assertIn("campaign_simulation.target_roas_point_list.points",
                      self.simulation_query)
        self.assertNotIn("budget_point_list", self.simulation_query)
        self.assertIn("campaign_simulation.type IN ('TARGET_ROAS')",
                      self.simulation_query)
        self.assertIn("campaign_simulation.campaign_id IN (11)",
                      self.simulation_query)
        roas = result["simulations"][0]
        self.assertEqual(roas["campaign_name"], "pmax_main")
        self.assertEqual(roas["type"], "TARGET_ROAS")
        self.assertEqual(roas["modification_method"], "UNIFORM")
        self.assertEqual(roas["days"], 7)
        self.assertEqual(roas["current"], {
            "budget_amount": 15_000.0, "target_roas": 1.14, "target_cpa": None,
        })
        current, low, lowest = roas["points"]
        self.assertTrue(current["is_current"])
        self.assertFalse(low["is_current"])
        self.assertEqual(current["cost"], 59_484.88)
        self.assertEqual(current["biddable_conversions_value"], 86_484.09)
        self.assertEqual(current["roas"], round(86_484.09 / 59_484.88, 4))
        self.assertEqual(current["cpa"], 59.48)
        self.assertEqual(current["cost_per_day"], 8_497.84)
        self.assertEqual(current["additional_budget_per_day"], 0.0)
        self.assertEqual(low["additional_budget_per_day"], 2_990.61)
        self.assertEqual(lowest["additional_budget_per_day"], 10_536.82)
        self.assertEqual(low["clicks"], 500)
        self.assertNotIn("cost_micros", low)
        self.assertEqual(result["campaigns_without_simulations"], [])

    def test_all_types_by_default_and_budget_current_point(self):
        result = simulations.get_campaign_simulations(CUSTOMER)

        for point_list in simulations.POINT_LISTS.values():
            self.assertIn(point_list, self.simulation_query)
        self.assertNotIn("campaign_id IN", self.simulation_query)
        self.assertIn("campaign.id IN (11)", self.campaign_queries[0])
        budget = result["simulations"][1]
        self.assertEqual(budget["type"], "BUDGET")
        self.assertEqual(budget["points"][0]["budget_amount"], 15_000.0)
        self.assertTrue(budget["points"][0]["is_current"])
        self.assertNotIn("additional_budget_per_day", budget["points"][0])

    def test_campaign_without_simulations_skips_campaign_read(self):
        self.simulations = []

        result = simulations.get_campaign_simulations(
            CUSTOMER, campaign_ids=["11", "22"]
        )

        self.assertEqual(result["simulations"], [])
        self.assertEqual(result["campaigns_without_simulations"], ["11", "22"])
        self.assertEqual(self.campaign_queries, [])

    def test_portfolio_target_marks_no_point(self):
        self.campaign_rows[0]["campaign.maximize_conversion_value.target_roas"] = 0.0

        result = simulations.get_campaign_simulations(
            CUSTOMER, simulation_types=["TARGET_ROAS"]
        )

        self.assertIsNone(result["simulations"][0]["current"]["target_roas"])
        self.assertFalse(any(p["is_current"]
                             for p in result["simulations"][0]["points"]))

    def test_rejects_bad_input(self):
        for kwargs in (
            {"campaign_ids": ["11 OR 1=1"]},
            {"campaign_ids": ["011"]},
            {"simulation_types": ["BID_MODIFIER"]},
            {"login_customer_id": "x"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ToolError):
                simulations.get_campaign_simulations(CUSTOMER, **kwargs)
        self.service.search_stream.assert_not_called()


if __name__ == "__main__":
    unittest.main()
