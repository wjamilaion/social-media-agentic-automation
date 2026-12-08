# Conversation export: agentic automation for bank social media care

*Exported 2026-12-08. The user's messages are verbatim. Claude's replies are reproduced in full or close to it. Tool calls, logs and the diagnostic back-and-forth are summarised.*

---

## 1. User

> Let's brainstorm below concept to replace human with agentic automation
>
> Bank has social marketing team who currently is responsible for reply/solving issues which are being highlighted by people on the social platforms to make sure public issues are being addressed.

## 1. Claude: brainstorm

**My view:** fully removing people from public replies is risky for a bank. Replies on social platforms are public, regulated and permanent. A better target is to automate about 70–85% of the volume and shrink the team to a small group that supervises the agents and handles complaints.

### What the team does today, broken into tasks

| # | Task | Can an agent do it? |
|---|---|---|
| 1 | Watch mentions, DMs, comments and hashtags on X, Facebook, Instagram, LinkedIn, TikTok, YouTube, app-store reviews and Google reviews | ✅ Fully |
| 2 | Triage: complaint, question, praise, fraud alert, crisis or spam | ✅ Fully |
| 3 | Reply to FAQs (branch hours, card replacement, fees, app how-to) | ✅ Fully |
| 4 | Move the conversation to a private channel | ✅ Fully |
| 5 | Verify identity and look up the account or transaction | ⚠️ Only through a secure handoff link, never in the social thread |
| 6 | Fix the issue (refund, card block, dispute, app bug) | ⚠️ Partly: opens a ticket; money actions need approval |
| 7 | Follow up and close the loop publicly | ✅ Fully |
| 8 | Handle a crisis (viral post, outage, influencer, journalist) | ❌ Human-led, with an agent drafting |
| 9 | Report trends to product, ops and compliance | ✅ Fully |

### Proposed agent design
Listener → Triage → Responder / Resolver / Escalation → Compliance Guard → Follow-up → Insights.
The agents need access to: a knowledge base (FAQs, fees, approved templates), CRM and ticketing, an incident and status feed, and a secure handoff link.

### Autonomy tiers
- **T0, auto:** FAQs and praise.
- **T1, auto + log:** standard service issues get an empathy reply, are moved to DM, and get a ticket.
- **T2, draft → approve:** complaints about fees or delays, and high-reach accounts.
- **T3, human-owned:** fraud, bereavement, vulnerable customers, legal threats, regulators, media, discrimination, viral posts.

Start in shadow mode, then move topics down the tiers as accuracy is proven.

### Guardrails
- No personal data in public.
- No financial advice and no promises.
- Detect impersonation and scams.
- Log social complaints as formal complaints (SBP, CBUAE, SAMA, FCA, etc.).
- Keep a full audit trail.
- Have a kill switch and a crisis mode.
- Support English, Urdu and Roman Urdu, including code-switching.

### KPIs
- First response time.
- Share of mentions handled with no person involved.
- Escalation precision.
- Compliance violations (target: 0).
- Change in sentiment.
- Resolution rate.
- Cost per resolved mention.

### Rollout
Shadow (4–6 weeks) → Assist → Autonomous → Proactive.

### What happens to the people
They become agent supervisors and QA, knowledge-base owners, and crisis and VIP handlers. That means roughly a 60–80% smaller team, not zero.

### Open questions for the bank
- Platforms, languages and monthly volume.
- Existing tools (Sprinklr, Brandwatch, Khoros, Sprout).
- The regulator's position and whether AI replies must be disclosed.
- Which systems the agent may call.
- Data residency.

---

## 2. User

> Does the proposed solution valid for example the API's does provide this what we are trying to achive or do we need scraping?

## 2. Claude: API feasibility

**No scraping is needed, and scraping would be a bad idea for a bank.** Official APIs fully cover the bank's own channels: comments on its posts, @mentions, DMs and reviews. Those are where the agent replies. Posts that mention the bank without tagging it mostly aren't reachable through official APIs; for those, license a social listening vendor.

| Platform | Read comments and mentions | Reply | DM | Untagged mentions | Notes |
|---|---|---|---|---|---|
| Facebook (Graph API) | ✅ | ✅ | ✅ Messenger | ❌ | App review and business verification. 24-hour messaging window (Human Agent tag extends to 7 days). |
| Instagram (Graph API) | ✅ Own posts and @mentions | ✅ | ✅ | ⚠️ Hashtags only (about 30 per week) | Business account required |
| X (API v2) | ✅ | ✅ | ✅ | ✅ At a higher paid tier | Expensive; terms change often |
| LinkedIn (Community Management API) | ✅ | ✅ | ❌ | ❌ | Needs partner-program approval |
| YouTube (Data API) | ✅ | ✅ | n/a | ⚠️ Limited by quota | |
| TikTok (Business API) | ⚠️ | ⚠️ | ❌ | ❌ | Weakest coverage |
| Google reviews / App Store / Play Store | ✅ | ✅ | n/a | n/a | |
| WhatsApp Business API | n/a | n/a | ✅ | n/a | The secure "move to private" channel |

**Why not scrape:**
- It breaks the platforms' terms of service.
- Scraping only reads. Replying would mean automating a logged-in account, which gets it banned.
- Scrapers are fragile.
- It creates data-protection exposure.

**Data layer:**
- Owned channels go through the official APIs.
- Untagged mentions go through a licensed listening vendor (Brandwatch, Talkwalker, Meltwater, Sprinklr, YouScan).
- If the bank already uses Sprinklr, Khoros, Emplifi or Sprout, the agents can sit on that platform's API instead. That is usually the fastest and lowest-risk route.

---

## 3. User

> I want to showcase quick mvp to bank so wgat is the fastest way?

## 3. Claude: fastest MVP plan (about 2 weeks, nothing needed from the bank)

Combine two things:
1. **A replay dashboard** built on real public posts about the bank, anonymized.
2. **One live loop** on a test Facebook or Instagram page you own. A Meta app in development mode needs no app review.

**Why it's fast:**
- A test page avoids Meta review.
- X and LinkedIn posts appear only in the replay data.
- A mock CRM stands in for the bank's systems.
- Only public data is used, so there are no compliance blockers.

**Stack:**
- Claude for the triage, responder and compliance agents.
- A FastAPI backend with a Meta webhook.
- A knowledge base built from the bank's public FAQs and fees.
- A one-page dashboard.

**Plan (2 people, 10 days):**
- Days 1–2: collect data and the knowledge base.
- Days 3–5: write and tune the prompts.
- Days 4–6: set up the Meta webhook.
- Days 6–8: build the dashboard.
- Days 9–10: rehearse, and record a backup.

**Demo script (15 minutes):**
1. Replay the last 30 days, with insights.
2. An FAQ reply sent automatically.
3. A complaint moved to DM, with a ticket created.
4. The personal-data guardrail.
5. An escalation card.
6. A live comment from a phone.
7. KPIs and the pilot plan.

---

## 4. User

> Start building it, use Demo Bank, English and Urdu

## 4. Claude: build

Built a Python project (it was later pushed to this repository):

| File | Purpose |
|---|---|
| `app/kb.py` | Fictional Demo Bank knowledge base and brand/compliance policy (English, Urdu, Roman Urdu rules) |
| `app/agents.py` | Pipeline: regex PII scan and redaction → Triage agent → Responder agent → Compliance Guard → deterministic Router. Each agent is one structured Claude call (`claude-opus-5-5`, Pydantic outputs, cached system prompt, server-side refusal fallback). |
| `app/mock.py` | Offline rule-based stand-in (`MOCK_MODE=1`) for testing the UI without credentials |
| `app/meta.py` | Facebook Page webhook parsing, reply and hide-comment calls (Graph API) |
| `app/main.py` | FastAPI: replay, simulate, approve/escalate/dismiss, tickets, insights, Meta webhook verify/receive |
| `data/replay_posts.json` | 24 sample posts covering FAQ, PII exposure, fraud, bereavement, legal threat, impersonation, influencer, spam and praise, in English, Urdu and Roman Urdu |
| `static/index.html` | Dashboard: KPI row, inbox with tier filters, agent workspace (triage, editable reply, compliance result, DM, knowledge-base grounding, audit trace), live-test box, insights, mock CRM tickets |
| `README.md` | Run instructions, demo script, Facebook live-loop setup, known limitations |

Tested in mock mode:
- The replay processed 24 posts across the tiers T0 5, T1 7, T2 5, T3 7 and IGNORE 1, and created 18 tickets.
- A post containing a card number was detected and the post was hidden.
- Approving an edited reply worked.
- Webhook verification and comment ingestion worked.
- The dashboard rendered with no console errors and Urdu shown right-to-left.

---

## 5. User

> use this repo, and is demo ready?
> https://github.com/wjamilaion/social-media-agentic-automation

## 5. Claude

- The repository couldn't be reached at first (no GitHub access). The code was committed locally instead.
- **Demo readiness: not yet.** Everything works in offline mock mode, but the real Claude replies (triage accuracy, Urdu reply quality, compliance checks, speed) haven't been run, because the environment has no Claude credentials.
- Remaining steps:
  1. Run with Claude.
  2. Check the tier and reply for every sample post, and tune the prompts.
  3. Check how long each post takes (three calls per post).
  4. Optionally connect a Facebook test page.
  5. Rehearse, and record a backup.

---

## 6–8. User

> access fixed, push it to the repo
>
> Clone the repository wjamilaion/social-media-agentic-automation into this session.
>
> access fixed, push it now

## 6–8. Claude

- The first attempt still couldn't see the repo; the GitHub App didn't have access to it.
- After access was granted to read it, the empty repo was cloned and the MVP commit was moved onto `main`. A push then returned 403, because write access was still missing.
- After access was fixed, the push succeeded. `main` on GitHub matches the local commit `aa06d3e` ("Demo Bank social care agent MVP").

**Next step:** run it with a Claude key, replay all 24 posts, review the English and Urdu replies, tune the prompts, and rehearse the demo.

---

## 9. User

> export this conversation into file

## 9. Claude

Wrote this file: `docs/conversation-export.md`.
