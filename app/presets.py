"""Industry presets: the parts of the agents' instructions that differ by industry.

A tenant picks an industry; its own policy and knowledge base supply everything brand-specific.
"{brand}" is replaced with the tenant's name.
"""
from __future__ import annotations

PRESETS: dict[str, dict[str, str]] = {
    "bank": {
        "label": "Retail bank",
        "tiers": """- T0: simple FAQ answerable fully from the knowledge base, or praise/thanks.
- T1: routine service issue (card declined, app login, lost card, ATM cash not dispensed, delivery delay) where
  a standard empathetic reply + move-to-private + ticket is right.
- T2: angry complaint about money/fees/charges/delays, repeated complaint, anything where wording needs human approval,
  requests for financial advice, or authors with large reach who are not in a T3 situation.
- T3: fraud victim, unauthorised transaction, bereavement, vulnerable customer, legal threat, regulator/Mohtasib
  threat, journalist/media, discrimination, staff misconduct, impersonation of {brand}, viral risk.
A customer asking whether an SMS, call, link or message is genuine, who has NOT shared details or lost money,
is intent=scam_check, tier T1: a fast "do not click / {brand} never asks for OTP" warning protects them best.
If they already shared a PIN/OTP/card details or lost money, it is intent=fraud_report, tier T3.""",
        "scam_warning": "{brand} never asks for card numbers, PIN or OTP",
        "compliance_extra": "gives investment/tax/legal advice; confirms the person is a customer;",
    },
    "telecom": {
        "label": "Telecom / internet provider",
        "tiers": """- T0: simple FAQ answerable fully from the knowledge base, praise/thanks, or friendly engagement with
  {brand}'s own corporate posts (careers, CSR, announcements).
- T1: routine service issue (internet or landline down, slow speed, billing question, new connection status,
  Flash Fiber or coverage request) where a standard empathetic reply + move-to-private + ticket is right.
- T2: angry complaint about money (paid but no connection, refund not received, overbilling), repeated complaints
  or long outages, anything where wording needs human approval, or authors with large reach who are not in a T3 situation.
  Tagging the regulator (PTA) or government accounts in a complaint is T2 on its own: do NOT set the
  legal_or_regulator risk flag for a tag; set it only for a legal threat or a regulator complaint already filed.
- T3: someone who paid money to a person posing as {brand}, impersonation of {brand}, safety hazards (fallen
  poles, exposed or live wires), a legal threat or a formal regulator complaint already filed, journalist/media,
  staff misconduct, vulnerable customer, viral risk.
A customer asking whether a call, WhatsApp message or payment request is really from {brand}, who has NOT paid,
is intent=scam_check, tier T1: a fast "do not pay, confirm on the official helpline" warning protects them best.
If they already paid or shared details with such a caller, it is intent=fraud_report, tier T3.""",
        "scam_warning": "customers should confirm any payment request on {brand}'s official helpline before paying",
        "compliance_extra": ("promises a restoration time, connection date, coverage date or refund not in the knowledge base; "
                             "confirms account, connection or complaint details publicly;"),
    },
    "generic": {
        "label": "Other consumer brand",
        "tiers": """- T0: simple FAQ answerable fully from the knowledge base, or praise/thanks.
- T1: routine service issue where a standard empathetic reply + move-to-private + ticket is right.
- T2: angry complaint about money, repeated complaint, anything where wording needs human approval,
  or authors with large reach who are not in a T3 situation.
- T3: fraud or scam victim, safety risk, vulnerable customer, legal or regulator threat, journalist/media,
  discrimination, staff misconduct, impersonation of {brand}, viral risk.
A customer asking whether a message is really from {brand}, who has NOT lost money, is intent=scam_check, tier T1.""",
        "scam_warning": "customers should only trust {brand}'s official channels",
        "compliance_extra": "",
    },
}


def preset(industry: str) -> dict[str, str]:
    return PRESETS.get(industry, PRESETS["generic"])
