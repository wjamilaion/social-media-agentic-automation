"""Plans and usage limits.

Each tenant is on a plan with monthly caps. A tenant can also have tighter daily caps
(profile fields daily_claude_calls_limit / daily_socialcrawl_credits_limit; 0 = no daily cap).
Prices are placeholders: set your own list prices here. No payment provider is connected.
"""
from __future__ import annotations

import time
from typing import Optional

from . import db

PLANS: dict[str, dict] = {
    "trial":   {"label": "Trial",   "price_usd_month": 0,   "seats": 3,  "claude_calls_month": 300,
                "socialcrawl_credits_month": 100,   "min_poll_minutes": 60},
    "starter": {"label": "Starter", "price_usd_month": 49,  "seats": 5,  "claude_calls_month": 3_000,
                "socialcrawl_credits_month": 1_000, "min_poll_minutes": 30},
    "pro":     {"label": "Pro",     "price_usd_month": 199, "seats": 20, "claude_calls_month": 20_000,
                "socialcrawl_credits_month": 10_000, "min_poll_minutes": 15},
}
DEFAULT_PLAN = "trial"
CLAUDE_CALLS_PER_POST = 3  # triage + responder + compliance (worst case)


def plan_of(tenant: dict) -> dict:
    return PLANS.get(tenant.get("plan") or DEFAULT_PLAN, PLANS[DEFAULT_PLAN])


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _month_start() -> str:
    return time.strftime("%Y-%m-01", time.gmtime())


def usage(tenant_id: str) -> dict:
    return {"today": db.usage_totals(tenant_id, _today()), "month": db.usage_totals(tenant_id, _month_start())}


def caps(tenant: dict) -> dict:
    p = plan_of(tenant)
    return {
        "claude_calls": {"month": p["claude_calls_month"], "day": int(tenant.get("daily_claude_calls_limit") or 0)},
        "socialcrawl_credits": {"month": p["socialcrawl_credits_month"],
                                "day": int(tenant.get("daily_socialcrawl_credits_limit") or 0)},
    }


def blocked(tenant: dict, metric: str, needed: int = 1) -> Optional[str]:
    """Why `needed` more units of `metric` would exceed a cap, or None if allowed."""
    u = usage(tenant["id"])
    c = caps(tenant)[metric]
    label = {"claude_calls": "Claude calls", "socialcrawl_credits": "SocialCrawl credits"}.get(metric, metric.replace("_", " "))
    if c["day"] and u["today"].get(metric, 0) + needed > c["day"]:
        return f"Daily {label} limit reached ({c['day']:,})"
    if c["month"] and u["month"].get(metric, 0) + needed > c["month"]:
        return f"Monthly {label} limit for the {plan_of(tenant)['label']} plan reached ({c['month']:,})"
    return None
