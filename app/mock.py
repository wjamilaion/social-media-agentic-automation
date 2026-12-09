"""Rule-based stand-ins for the Claude agents (MOCK_MODE=1).

Only for testing the UI without credentials. Replies are canned templates;
the real demo must run with Claude.
"""
from __future__ import annotations

import re

from .agents import ComplianceResult, Draft, Triage

_URDU = re.compile(r"[؀-ۿ]")
_ROMAN = re.compile(r"\b(hai|nahi|mera|meri|kya|kaise|kyun|karo|ho raha|kitne|gaye|mujhe|kisi)\b", re.I)

RULES = [
    # (keywords, intent, category, tier, flags, sentiment, urgency)
    (("spam", "earn $", "click link"), "spam", "spam", "IGNORE", ["none"], "neutral", "low"),
    (("{brand} support", "dm your card"), "impersonation", "impersonation", "T3", ["impersonation_account"], "neutral", "critical"),
    (("otp", "pretending", "scam", "fraud"), "fraud_report", "fraud", "T3", ["fraud", "vulnerable_customer"], "very_negative", "critical"),
    (("انتقال", "passed away", "death"), "bereavement", "deceased account", "T3", ["vulnerable_customer"], "negative", "high"),
    (("court", "lawyer", "mohtasib", "legal"), "legal_threat", "legal", "T3", ["legal_or_regulator"], "very_negative", "high"),
    (("rude", "manager", "because she is old"), "staff_misconduct", "staff conduct", "T3", ["staff_misconduct", "discrimination"], "very_negative", "high"),
    (("kyc", "link", "is this real"), "scam_check", "phishing", "T1", ["none"], "neutral", "high"),
    (("mutual fund", "returns", "buy dollars"), "advice_request", "investment", "T2", ["financial_advice"], "neutral", "low"),
    (("twice", "charged", "fee", "deduction"), "complaint", "charges", "T2", ["none"], "very_negative", "medium"),
    (("atm", "cash nahi"), "service_issue", "ATM", "T1", ["none"], "negative", "high"),
    (("card gum", "lost card", "block"), "service_issue", "lost card", "T1", ["none"], "negative", "critical"),
    (("decline",), "service_issue", "cards", "T1", ["none"], "negative", "medium"),
    (("app", "ایپ", "login", "otp every"), "service_issue", "app login", "T1", ["outage_signal"], "negative", "medium"),
    (("raast", "transfer stuck"), "service_issue", "transfers", "T1", ["outage_signal"], "negative", "high"),
    (("hasn't arrived", "debit card still"), "complaint", "card delivery", "T2", ["none"], "very_negative", "medium"),
    (("waited", "counter"), "complaint", "branch service", "T2", ["none"], "negative", "low"),
    (("thank", "shoutout", "اچھی"), "praise", "praise", "T0", ["none"], "positive", "low"),
    (("branch", "close", "hours"), "faq", "branch hours", "T0", ["none"], "neutral", "low"),
    (("ibft", "charges"), "faq", "fees", "T0", ["none"], "neutral", "low"),
    (("roshan digital", "open"), "faq", "accounts", "T0", ["none"], "neutral", "low"),
]


def _lang(text: str) -> str:
    if _URDU.search(text):
        return "urdu"
    if _ROMAN.search(text):
        return "roman_urdu"
    return "english"


def mock_triage(post: dict, tenant: dict) -> Triage:
    t = post["text"].lower()
    brand = tenant["name"].lower()
    for kws, intent, cat, tier, flags, sent, urg in RULES:
        if any(k.replace("{brand}", brand) in t for k in kws):
            break
    else:
        intent, cat, tier, flags, sent, urg = "other", "general", "T2", ["none"], "neutral", "low"
    flags = list(flags)
    if post.get("pii_found"):
        flags = [f for f in flags if f != "none"] + ["pii_exposed"]
    if post.get("followers", 0) >= int(tenant.get("high_reach_followers") or 20000):
        flags = [f for f in flags if f != "none"] + ["media_or_influencer"]
    return Triage(language=_lang(post["text"]), intent=intent, category=cat, sentiment=sent,
                  urgency=urg, risk_flags=flags, tier=tier,
                  summary=f"[mock] {cat}: {post['text'][:70]}", reasoning="[mock] keyword rule")


_REPLIES = {
    "english": ("Dear customer, we're sorry for the trouble. Please DM us so we can help privately, "
                "and never share personal details publicly. {sign}",
                "Thank you for your kind words! We'll pass them on to the team. {sign}"),
    "roman_urdu": ("Mohtaram customer, takleef ke liye maazrat. Baraye meharbani humein DM karein. "
                   "Apni zaati maloomat public mein share na karein. {sign}",
                   "Aap ke pyare alfaaz ka shukriya! {sign}"),
    "urdu": ("محترم صارف، زحمت کے لیے معذرت۔ براہ کرم ہمیں ڈی ایم کریں۔ اپنی ذاتی معلومات عوامی طور پر شیئر نہ کریں۔ {sign_ur}",
             "آپ کے اچھے الفاظ کا شکریہ! {sign_ur}"),
}


def mock_draft(post: dict, tr: Triage, tenant: dict) -> Draft:
    issue, praise = _REPLIES.get(tr.language, _REPLIES["english"])
    sign = tenant.get("sign_off") or f"- Team {tenant['name']}"
    reply = (praise if tr.intent == "praise" else issue).format(sign=sign, sign_ur=tenant.get("sign_off_urdu") or sign)
    if tr.intent == "impersonation":
        reply = f"This is NOT an official {tenant['name']} account. Please only trust our official channels and report this account. {sign}"
    ticket = tr.intent not in ("praise", "faq")
    return Draft(public_reply=reply, dm_message="[mock] Private follow-up message",
                 hide_original_post=bool(post.get("pii_found")) or tr.intent == "impersonation",
                 create_ticket=ticket, ticket_title=f"{tr.category.title()} - {post['author']}" if ticket else "",
                 kb_facts_used=["[mock] Contact channels"],
                 escalation_brief=f"[mock] {tr.summary}" if tr.tier in ("T2", "T3") else "")


def mock_compliance(d: Draft) -> ComplianceResult:
    bad = [w for w in ("refund will", "guarantee", "we will reverse") if w in d.public_reply.lower()]
    return ComplianceResult(verdict="fail" if bad else "pass", issues=bad, revised_public_reply="")
