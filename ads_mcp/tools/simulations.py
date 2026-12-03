"""Campaign bid and budget simulations: the "Simulate changes" panel in the UI.

campaign_simulation can also be read through `search`, but the raw rows carry
micros as strings and no campaign context. This tool returns each point in
currency units with ROAS, CPA, per-day figures, the extra daily budget the UI
shows, and which point matches the campaign's current target or budget.
"""

import re
from datetime import date
from typing import Any, Dict, List, Optional

from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool
from mcp.types import ToolAnnotations
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.coordinator import mcp
from ads_mcp.tools.actions import _format_api_error, _run_query
import ads_mcp.utils as utils

# Simulation type -> the campaign_simulation point list that holds its points.
POINT_LISTS = {
    "TARGET_ROAS": "target_roas_point_list",
    "TARGET_CPA": "target_cpa_point_list",
    "BUDGET": "budget_point_list",
    "CPC_BID": "cpc_bid_point_list",
    "TARGET_IMPRESSION_SHARE": "target_impression_share_point_list",
}

# The point field that is compared with the campaign's current setting.
_CURRENT_FIELD = {
    "TARGET_ROAS": "target_roas",
    "TARGET_CPA": "target_cpa",
    "BUDGET": "budget_amount",
}

_MONEY_FIELDS = {
    "cost", "biddable_conversions_value", "required_budget_amount",
    "budget_amount", "target_cpa", "cpc_bid", "required_cpc_bid_ceiling",
}


def _convert_point(point) -> Dict[str, Any]:
    """Returns the fields set on a simulation point, micros as currency units."""
    out: Dict[str, Any] = {}
    for name in type(point).meta.fields:
        if name not in point:
            continue
        value = getattr(point, name)
        if name.endswith("_micros"):
            name, value = name[: -len("_micros")], value / 1_000_000
        if isinstance(value, float):
            value = round(value, 2 if name in _MONEY_FIELDS else 4)
        out[name] = value
    return out


def _current_settings(row: Dict[str, Any]) -> Dict[str, Any]:
    """The campaign's own budget and targets (portfolio strategies show none)."""
    roas = (row.get("campaign.maximize_conversion_value.target_roas")
            or row.get("campaign.target_roas.target_roas"))
    cpa = (row.get("campaign.maximize_conversions.target_cpa_micros")
           or row.get("campaign.target_cpa.target_cpa_micros"))
    budget = row.get("campaign_budget.amount_micros")
    return {
        "budget_amount": round(int(budget) / 1_000_000, 2) if budget else None,
        "target_roas": roas or None,
        "target_cpa": round(int(cpa) / 1_000_000, 2) if cpa else None,
    }


def get_campaign_simulations(
    customer_id: str,
    campaign_ids: Optional[List[str]] = None,
    simulation_types: Optional[List[str]] = None,
    login_customer_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Bid and budget simulations for campaigns, as in "Simulate changes" in the UI.

    Each simulation is a curve of points: "if the target ROAS / target CPA /
    daily budget / CPC bid / target impression share were X, Google estimates
    this cost, conversion value, conversions, clicks and impressions".

    Point metrics (cost, biddable_conversions_value, biddable_conversions,
    clicks, impressions) are totals for the simulation period start_date to
    end_date (usually 7 days); *_per_day divides them by `days`.
    required_budget_amount is a daily budget, and additional_budget_per_day is
    how much it exceeds the current daily budget (the UI's "Additional
    budget/day required"; 0 when the current budget suffices). Money is in the
    account currency; target_roas is a ratio (1.14 = 114%); roas is
    biddable_conversions_value / cost. is_current marks the point that equals
    the campaign's current target ROAS, target CPA or daily budget; a target
    set by a portfolio bidding strategy is not read, so no point is marked.

    Google produces simulations only for some campaigns and types (for
    example Performance Max: TARGET_ROAS, TARGET_CPA, BUDGET). A campaign with
    no simulation is listed in campaigns_without_simulations. Read-only.

    Args:
        customer_id: Google Ads customer ID, digits only.
        campaign_ids: Campaign IDs; all campaigns with simulations if omitted.
        simulation_types: Any of TARGET_ROAS, TARGET_CPA, BUDGET, CPC_BID,
            TARGET_IMPRESSION_SHARE; all of them if omitted.
        login_customer_id: Manager account (MCC) ID for sub-accounts.
    """
    customer_id = utils.clean_customer_id(customer_id)
    campaign_ids = [str(c).strip() for c in campaign_ids or []]
    ids = [customer_id, *campaign_ids]
    if login_customer_id is not None:
        login_customer_id = utils.clean_customer_id(login_customer_id)
        ids.append(login_customer_id)
    if any(not re.fullmatch(r"[1-9][0-9]*", value) for value in ids):
        raise ToolError("Customer and campaign IDs must be positive digits")
    types = [t.strip().upper() for t in simulation_types or POINT_LISTS]
    unknown = sorted(set(types) - set(POINT_LISTS))
    if unknown:
        raise ToolError(
            f"Unknown simulation_types {unknown}; allowed: {sorted(POINT_LISTS)}"
        )

    point_fields = [f"campaign_simulation.{POINT_LISTS[t]}.points" for t in types]
    conditions = [
        "campaign_simulation.type IN ({})".format(
            ", ".join(f"'{t}'" for t in types)
        )
    ]
    if campaign_ids:
        conditions.append(
            f"campaign_simulation.campaign_id IN ({', '.join(campaign_ids)})"
        )
    query = f"""
        SELECT campaign_simulation.campaign_id, campaign_simulation.type,
               campaign_simulation.modification_method,
               campaign_simulation.start_date, campaign_simulation.end_date,
               {', '.join(point_fields)}
        FROM campaign_simulation
        WHERE {' AND '.join(conditions)}
        ORDER BY campaign_simulation.campaign_id
    """
    try:
        ga_service = utils.get_googleads_service(
            "GoogleAdsService", login_customer_id=login_customer_id
        )
        simulations = [
            row.campaign_simulation
            for batch in ga_service.search_stream(customer_id=customer_id, query=query)
            for row in batch.results
        ]
        found_ids = sorted({str(s.campaign_id) for s in simulations}, key=int)
        campaigns: Dict[str, Dict[str, Any]] = {}
        if found_ids:
            for row in _run_query(customer_id, f"""
                SELECT campaign.id, campaign.name, campaign.status,
                       campaign.advertising_channel_type,
                       campaign.bidding_strategy_type,
                       campaign_budget.amount_micros,
                       campaign.maximize_conversion_value.target_roas,
                       campaign.target_roas.target_roas,
                       campaign.maximize_conversions.target_cpa_micros,
                       campaign.target_cpa.target_cpa_micros
                FROM campaign
                WHERE campaign.id IN ({', '.join(found_ids)})
            """, login_customer_id):
                campaigns[str(row["campaign.id"])] = row
    except GoogleAdsException as ex:
        raise ToolError(_format_api_error(ex))

    results = []
    for sim in simulations:
        campaign_id = str(sim.campaign_id)
        sim_type = sim.type_.name
        campaign = campaigns.get(campaign_id, {})
        current = _current_settings(campaign)
        days = (date.fromisoformat(sim.end_date)
                - date.fromisoformat(sim.start_date)).days + 1
        current_field = _CURRENT_FIELD.get(sim_type)
        current_value = current.get(current_field) if current_field else None
        points = []
        for raw in getattr(sim, POINT_LISTS[sim_type]).points:
            point = _convert_point(raw)
            cost = point.get("cost") or 0
            value = point.get("biddable_conversions_value") or 0
            conversions = point.get("biddable_conversions") or 0
            point["roas"] = round(value / cost, 4) if cost else None
            point["cpa"] = round(cost / conversions, 2) if conversions else None
            point["cost_per_day"] = round(cost / days, 2)
            point["conversions_value_per_day"] = round(value / days, 2)
            required = point.get("required_budget_amount")
            if required is not None and current["budget_amount"] is not None:
                point["additional_budget_per_day"] = round(
                    max(0.0, required - current["budget_amount"]), 2
                )
            point["is_current"] = (
                current_value is not None
                and current_field in point
                and abs(point[current_field] - current_value) < 1e-4
            )
            points.append(point)
        results.append({
            "campaign_id": campaign_id,
            "campaign_name": campaign.get("campaign.name"),
            "campaign_status": campaign.get("campaign.status"),
            "channel_type": campaign.get("campaign.advertising_channel_type"),
            "bidding_strategy_type": campaign.get("campaign.bidding_strategy_type"),
            "current": current,
            "type": sim_type,
            "modification_method": sim.modification_method.name,
            "start_date": sim.start_date,
            "end_date": sim.end_date,
            "days": days,
            "points": points,
        })
    return {
        "customer_id": customer_id,
        "simulations": results,
        "campaigns_without_simulations": [
            c for c in campaign_ids if c not in {r["campaign_id"] for r in results}
        ],
    }


mcp.add_tool(Tool.from_function(
    get_campaign_simulations,
    annotations=ToolAnnotations(readOnlyHint=True),
))
