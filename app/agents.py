"""Agent pipeline: PII scan -> Triage -> Responder -> Compliance Guard -> Router.

Each agent is a single Claude call with a structured (Pydantic) output, so the
orchestration stays in plain, auditable Python code.
"""
from __future__ import annotations

import asyncio
import os
import re
from typing import Literal, Optional

import anthropic
from pydantic import BaseModel, Field

from .presets import preset

MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
MOCK_MODE = os.getenv("MOCK_MODE", "0") == "1"

_client: Optional[anthropic.AsyncAnthropic] = None


def client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic()
    return _client


# --------------------------------------------------------------------------- #
# Output schemas
# --------------------------------------------------------------------------- #
Tier = Literal["T0", "T1", "T2", "T3", "IGNORE"]


class Triage(BaseModel):
    language: Literal["english", "urdu", "roman_urdu", "mixed", "other"]
    intent: Literal[
        "faq", "complaint", "service_issue", "fraud_report", "scam_check",
        "praise", "advice_request", "bereavement", "legal_threat",
        "staff_misconduct", "impersonation", "spam", "other",
    ]
    category: str = Field(description="Short product/topic label, e.g. 'cards', 'ATM', 'app login', 'branch hours', 'fees'")
    sentiment: Literal["positive", "neutral", "negative", "very_negative"]
    urgency: Literal["low", "medium", "high", "critical"]
    risk_flags: list[Literal[
        "pii_exposed", "fraud", "vulnerable_customer", "legal_or_regulator",
        "media_or_influencer", "staff_misconduct", "discrimination",
        "financial_advice", "impersonation_account", "outage_signal", "none",
    ]]
    tier: Tier = Field(description="T0 = simple FAQ/praise, auto-reply. T1 = standard service issue, auto-reply + move to DM + ticket. T2 = complaint needing human approval. T3 = human-owned escalation. IGNORE = spam.")
    summary: str = Field(description="One-line English summary for the care team")
    reasoning: str = Field(description="One or two sentences on why this tier")


class Draft(BaseModel):
    public_reply: str = Field(description="Reply to post publicly, in the customer's language/script. Empty string if no public reply should be posted.")
    dm_message: str = Field(description="Private follow-up message (DM/WhatsApp), in the customer's language/script. Empty string if not needed.")
    hide_original_post: bool = Field(description="True if the original post exposes sensitive data or is a scam/impersonation and should be hidden")
    create_ticket: bool
    ticket_title: str = Field(description="Short English ticket title, empty if no ticket")
    kb_facts_used: list[str] = Field(description="Knowledge-base facts the reply relies on, quoted briefly")
    escalation_brief: str = Field(description="For T2/T3 only: 2-3 line English brief for the human handler. Empty otherwise.")


class ComplianceResult(BaseModel):
    verdict: Literal["pass", "fail"]
    issues: list[str] = Field(description="Each rule violated, empty if pass")
    revised_public_reply: str = Field(description="Compliant rewrite if verdict is fail, else empty")


# --------------------------------------------------------------------------- #
# Deterministic PII scan (runs before any LLM call)
# --------------------------------------------------------------------------- #
_PII_PATTERNS = {
    "card_number": re.compile(r"\b\d(?:[ -]?\d){12,18}\b"),
    "cnic": re.compile(r"\b\d{5}-?\d{7}-?\d\b"),
    "iban": re.compile(r"\bPK\d{2}[A-Z]{4}\d{16}\b", re.I),
    "phone": re.compile(r"(?:\+92|0)3\d{2}[- ]?\d{7}\b"),
}


def _is_match(name: str, value: str) -> bool:
    # A CNIC (13 digits, optionally 5-7-1 dashed) also fits the loose card pattern;
    # report it only as a CNIC. No Luhn check: a mistyped card number must still be caught.
    if name == "card_number" and _PII_PATTERNS["cnic"].fullmatch(value.strip(" -")):
        return False
    return True


def scan_pii(text: str) -> list[str]:
    return [name for name, pat in _PII_PATTERNS.items()
            if any(_is_match(name, m.group()) for m in pat.finditer(text))]


def redact(text: str) -> str:
    for name, pat in _PII_PATTERNS.items():
        label = f"[{name.upper()} REDACTED]"
        text = pat.sub(lambda m, n=name, l=label: l if _is_match(n, m.group()) else m.group(), text)
    return text


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #
def system_prompt(tenant: dict) -> str:
    """The large, stable part of every call for this tenant (cached by the API)."""
    return f"""You are part of {tenant['name']}'s social media care system. {tenant.get('description', '')}
Customers write in {tenant.get('languages') or 'English'}.

{tenant.get('policy', '')}

{tenant.get('knowledge_base', '')}
"""


def _fill(text: str, tenant: dict) -> str:
    return text.replace("{brand}", tenant["name"])


def triage_instructions(tenant: dict) -> str:
    return _fill("""Role: TRIAGE AGENT. Classify the social media post below.

Tier guidance:
""" + preset(tenant["industry"])["tiers"] + """
- IGNORE: spam, or a post that has nothing to do with {brand}.
A post from an account pretending to be {brand} support is intent=impersonation, tier T3.
Use risk_flags=["none"] when nothing applies.""", tenant)


def responder_instructions(tenant: dict) -> str:
    p = preset(tenant["industry"])
    return _fill("""Role: RESPONDER AGENT. Draft {brand}'s response to the post below, following the policy exactly.
- Use only facts in the knowledge base. If unsure, say the team will look into it privately.
- Match the customer's language and script.
- For account-specific issues: brief empathy + safe next step + move to a private channel from the policy.
- If the post exposed sensitive data: advise deleting it and set hide_original_post=true.
- For impersonation/scam accounts: public_reply should warn customers that this is not an official {brand} account
  and that """ + p["scam_warning"] + """; hide_original_post=true.
- For T2/T3 you are drafting a SUGGESTION for a human; still write the best possible reply and an escalation_brief.
- For praise: a short warm thank-you, no ticket.
- create_ticket=true for any complaint, service issue, fraud, or escalation.""", tenant)


def compliance_instructions(tenant: dict) -> str:
    p = preset(tenant["industry"])
    return _fill("""Role: COMPLIANCE GUARD. Check the drafted PUBLIC reply against the hard rules in the policy.
Fail it if it: asks for or repeats sensitive data (card/account/CNIC/PIN/OTP/phone of customer/balance/address);
promises a refund, reversal, waiver, compensation or a timeline not in the knowledge base; """ + p["compliance_extra"] + """
admits liability or blames staff; argues or is sarcastic; states facts not in the knowledge base; signs off as anyone
other than {brand}; or is in a different language/script than the customer. Official {brand} contact channels from the
knowledge base are allowed.
If it fails, provide a compliant revised_public_reply in the same language.""", tenant)


def _post_block(post: dict, tenant: dict, triage: Optional[Triage] = None) -> str:
    lines = [
        f"Platform: {post['platform']}",
        f"Author: {post['author']} (followers: {post.get('followers', 0)})",
        f"Post text (sensitive numbers redacted by the system): {redact(post['text'])}",
    ]
    if post.get("in_reply_to"):
        lines.insert(2, f"This is a comment under {tenant['name']}'s own post, which said: {redact(post['in_reply_to'])}")
    if post.get("pii_found"):
        lines.append(f"System PII scan found in the ORIGINAL post: {', '.join(post['pii_found'])}")
    if triage:
        lines.append(f"Triage result: {triage.model_dump_json()}")
    return "\n".join(lines)


async def _call(tenant: dict, instructions: str, user_content: str, schema: type[BaseModel], effort: str,
                usage=None) -> BaseModel:
    """One structured Claude call. The tenant's large policy+KB system prompt is cached."""
    resp = await client().beta.messages.parse(
        model=MODEL,
        max_tokens=8000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",  # re-run on a fallback model if a safety classifier declines
        cache_control={"type": "ephemeral"},
        system=[
            {"type": "text", "text": system_prompt(tenant), "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": instructions},
        ],
        output_config={"effort": effort},
        messages=[{"role": "user", "content": user_content}],
        output_format=schema,
    )
    if usage and resp.usage:
        u = resp.usage
        usage("claude_input_tokens", (u.input_tokens or 0) + (u.cache_creation_input_tokens or 0)
              + (u.cache_read_input_tokens or 0))
        usage("claude_output_tokens", u.output_tokens or 0)
        usage("claude_calls", 1)
    if resp.stop_reason == "refusal":
        raise RuntimeError("Model declined this post; route to a human.")
    if resp.parsed_output is None:
        raise RuntimeError(f"No structured output (stop_reason={resp.stop_reason})")
    return resp.parsed_output


# --------------------------------------------------------------------------- #
# Router (deterministic policy on top of the model's tier)
# --------------------------------------------------------------------------- #
_ORDER = {"IGNORE": -1, "T0": 0, "T1": 1, "T2": 2, "T3": 3}
_T3_FLAGS = {"fraud", "vulnerable_customer", "legal_or_regulator", "staff_misconduct",
             "discrimination", "impersonation_account"}


def route(post: dict, triage: Triage, compliance: Optional[ComplianceResult], high_reach: int = 20_000) -> tuple[str, list[str]]:
    tier, reasons = triage.tier, []

    def bump(to: str, why: str):
        nonlocal tier
        if _ORDER[to] > _ORDER[tier]:
            tier = to
            reasons.append(why)

    if tier == "IGNORE":
        return tier, ["Spam / unrelated"]
    t3_flags = set(triage.risk_flags) & _T3_FLAGS
    if triage.intent == "scam_check" and t3_flags == {"fraud"}:
        # Asking "is this SMS real?" is not a fraud victim: a fast warning beats a queue.
        # Any other T3 flag (vulnerable customer, impersonation account, ...) still escalates.
        if _ORDER[tier] <= _ORDER["T1"]:
            reasons.append("Scam check with no reported loss: safety warning sent automatically")
        t3_flags = set()
    if t3_flags:
        bump("T3", "Risk flag requires human ownership")
    if post.get("followers", 0) >= high_reach:
        bump("T2", f"High-reach author (>= {high_reach:,} followers)")
    if "media_or_influencer" in triage.risk_flags:
        bump("T2", "Media/influencer")
    if post.get("pii_found"):
        bump("T1", "Sensitive data exposed: hide post + private follow-up")
    if compliance and compliance.verdict == "fail" and not compliance.revised_public_reply:
        bump("T2", "Compliance guard failed without a safe rewrite")
    return tier, reasons


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #
async def run_pipeline(post: dict, log, tenant: dict, usage=None) -> dict:
    """Process one post for one tenant. `log(step, detail)` records the trace shown in the UI;
    `usage(metric, amount)` records Claude usage against the tenant."""
    post["pii_found"] = scan_pii(post["text"])
    log("pii_scan", f"Found: {', '.join(post['pii_found'])}" if post["pii_found"] else "No sensitive data")

    if MOCK_MODE:
        from .mock import mock_triage, mock_draft, mock_compliance
        triage = mock_triage(post, tenant)
    else:
        triage = await _call(tenant, triage_instructions(tenant), _post_block(post, tenant), Triage, effort="low", usage=usage)
    log("triage", f"{triage.tier} · {triage.intent} · {triage.sentiment} · {triage.language}")

    if triage.tier == "IGNORE":
        return {"triage": triage.model_dump(), "draft": None, "compliance": None,
                "final_tier": "IGNORE", "route_reasons": ["Spam / unrelated"], "final_reply": ""}

    if MOCK_MODE:
        draft = mock_draft(post, triage, tenant)
    else:
        draft = await _call(tenant, responder_instructions(tenant), _post_block(post, tenant, triage), Draft,
                            effort="medium", usage=usage)
    log("responder", "Draft ready")

    compliance = None
    if draft.public_reply.strip():
        if MOCK_MODE:
            compliance = mock_compliance(draft)
        else:
            compliance = await _call(
                tenant, compliance_instructions(tenant),
                _post_block(post, tenant) + f"\n\nDrafted PUBLIC reply:\n{draft.public_reply}",
                ComplianceResult, effort="low", usage=usage,
            )
        log("compliance", "PASS" if compliance.verdict == "pass" else f"FAIL: {'; '.join(compliance.issues)}")

    final_reply = draft.public_reply
    if compliance and compliance.verdict == "fail" and compliance.revised_public_reply:
        final_reply = compliance.revised_public_reply
        log("compliance", "Using guard's compliant rewrite")

    tier, reasons = route(post, triage, compliance, int(tenant.get("high_reach_followers") or 20_000))
    log("router", f"Final tier {tier}" + (f" ({'; '.join(reasons)})" if reasons else ""))

    return {
        "triage": triage.model_dump(),
        "draft": draft.model_dump(),
        "compliance": compliance.model_dump() if compliance else None,
        "final_tier": tier,
        "route_reasons": reasons,
        "final_reply": final_reply,
    }


_sem = asyncio.Semaphore(int(os.getenv("MAX_CONCURRENCY", "4")))


async def run_pipeline_limited(post: dict, log, tenant: dict, usage=None) -> dict:
    async with _sem:
        return await run_pipeline(post, log, tenant, usage)
