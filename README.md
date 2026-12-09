# Social Care Agent (multi-tenant MVP)

Agentic automation for brands' social media care teams. Each brand is a **tenant** with its own voice, policy, knowledge base, connected accounts and data. Incoming posts (English, Urdu and Roman Urdu) go through:

1. **PII scan.** Deterministic regex checks for card numbers, CNIC, IBAN and phone numbers. Matches are redacted before any LLM call.
2. **Triage agent.** Classifies intent, category, sentiment, urgency, language, risk flags and an autonomy tier (T0–T3 or IGNORE).
3. **Responder agent.** Drafts a public reply and a private DM in the customer's language, grounded only on the knowledge base.
4. **Compliance guard.** Checks the public reply against the bank's hard rules and rewrites it if it fails.
5. **Router.** Applies deterministic policy on top of the model's tier: risk flags force T3, high-reach authors force T2 or higher, and exposed PII hides the post.
6. **Actions.** T0/T1 replies are sent automatically. T2 goes to the approval queue. T3 is escalated with a brief. Tickets are created in a mock CRM.

Every step is written to an audit trace shown in the dashboard.

## Tenants

Each tenant lives in `tenants/<id>/` and is loaded into the database on first start:

- `tenant.json`: name, industry preset (`bank`, `telecom` or `generic`), sign-off, colour, ticket prefix,
  high-reach threshold, live-test examples and connected accounts (`sources`).
- `policy.md`: voice, hard rules for public replies and what must escalate.
- `knowledge_base.md`: the only facts the agents may quote.
- `replay.json` (optional): sample posts for the "Replay" button.

The industry preset (`app/presets.py`) supplies the tier guidance and compliance checks that differ by industry.
After the first start the database is the source of truth: edit a tenant with `PUT /api/t/<id>/profile`, or set
`SEED_OVERWRITE=1` to reload the files. Create a new tenant with `POST /api/tenants`.

Seeded tenants:
- **Demo Bank** (`demo-bank`): fictional bank; every fact and replay post is invented.
- **PTCL** (`ptcl`): an unofficial starter profile for a demo, not reviewed by PTCL. Its knowledge base holds only a few
  confirmed facts; the rest is marked "to be provided by PTCL". Real public comments come from its LinkedIn page through SocialCrawl.

Storage is SQLite (`var/app.db`, set `DATABASE_PATH` to change). Every route that touches customer data is under
`/api/t/<tenant_id>/` and reads or writes only that tenant's rows. Claude calls, tokens and SocialCrawl credits are
counted per tenant per day (`GET /api/t/<id>/status`), and human actions go to a per-tenant audit log (`GET /api/t/<id>/audit`).

Tests (offline, mock mode): `pip install -r requirements-dev.txt && pytest -q tests`.

## Run

```bash
pip install -r requirements.txt
ant auth login            # or: export ANTHROPIC_API_KEY=...
export ADMIN_EMAIL=you@example.com ADMIN_PASSWORD='a-long-password'   # first platform admin
uvicorn app.main:app --port 8000
# open http://localhost:8000 and sign in
```

The first platform admin is created from `ADMIN_EMAIL`/`ADMIN_PASSWORD` only when the database has no users. Set `APP_SECRET_KEY` to a long random value and keep it safe: it encrypts tenants' own API keys. Behind HTTPS, set `COOKIE_SECURE=1`. All settings are listed in `.env.example`.

- **Offline UI test without Claude:** `MOCK_MODE=1 uvicorn app.main:app --port 8000`. This uses keyword rules and canned replies. Use it only to test the UI, not for the demo.
- **Zero-cost browser testing:** the `saas-mock` launch config (`.claude/launch.json`) runs mock agents, a local fake SocialCrawl (`scripts/fake_socialcrawl.py`, port 8001) and a separate database (`var/browser-test.db`), so nothing calls Claude or spends SocialCrawl credits.
- **Docker:** `docker compose up --build`. The database lives on the `app-data` volume; secrets come from `.env`.
- **Model:** `CLAUDE_MODEL` (default `claude-opus-5-5`). Server-side refusal fallback is enabled.

## Demo script

0. Pick a tenant in the header.
1. **Replay last 30 days** (Demo Bank). 24 realistic posts stream in. Point to the KPIs and the insights panel.
2. Open a **T0** item (branch hours, IBFT fees): the reply was sent automatically, with the knowledge-base facts it used.
3. Open the **ATM post with a card number**: the PII was detected, the post hidden, a safe reply sent and a ticket created.
4. Open a **T2** item (double charge, influencer): edit the suggested reply and click **Approve & send**.
5. Open a **T3** item (fraud victim, bereavement, legal threat, fake "support" account): the agent did not reply and wrote an escalation brief instead.
6. **Live test:** type a post (or use the example chips) in Urdu or Roman Urdu and watch it go through the pipeline.

## SaaS features

- **Sign-in and roles.** Email and password sign-in. Each user has a role per tenant: *viewer* (reads the inbox), *agent* (also approves, escalates, dismisses, sends test posts and pulls), *admin* (also settings, members, audit). Platform admins open every tenant and create tenants. A tenant a user has no role in looks like it does not exist.
- **Settings** (`/settings`): brand, policy and knowledge base, connected accounts (a tenant can use its own SocialCrawl key, stored encrypted), scheduled pulls, members, plan and usage, audit log with CSV export, new tenant, and password change.
- **Plans and limits** (`app/plans.py`): Trial, Starter and Pro set seats, monthly Claude calls, monthly SocialCrawl credits and the shortest pull interval. Admins can add daily caps. When a cap is hit, pulls are refused and new posts go to a human instead of Claude. Prices are placeholders; no payment provider is connected, and only platform admins change plans.
- **Scheduler:** pulls run on each tenant's interval, back off after failures (up to 6 hours), and skip without counting a failure when a cap is reached.

## Optional: live Facebook Page loop

1. Create a Meta app (development mode) and a test Page you admin. Add the Webhooks and Pages products.
2. Get a Page access token with `pages_manage_engagement`, `pages_read_user_content`, `pages_read_engagement` and `pages_manage_metadata`.
3. Expose the server over HTTPS (e.g. `cloudflared tunnel --url http://localhost:8000`) and set the callback URL to `https://<host>/webhook/meta` with verify token `META_VERIFY_TOKEN`.
4. Subscribe the Page to the `feed` field. Set `META_PAGE_ID`, `META_PAGE_ACCESS_TOKEN` and `META_AUTO_POST=1`.
5. Comment on the test Page from a phone: the reply is posted (and the comment hidden if it contains PII).

The Page belongs to the tenant in `META_TENANT` (default `demo-bank`). Set `META_APP_SECRET` so webhook calls must carry a valid `X-Hub-Signature-256`; set `REQUIRE_WEBHOOK_SIGNATURE=1` to refuse calls when the secret is missing.

## Not production-ready (by design)

- The CRM is a mock and replies are never posted to LinkedIn or X (SocialCrawl is read-only).
- Billing has no payment provider; plan prices are placeholders.
- SQLite on one server: fine for a pilot, but move to Postgres before running several app instances.
- No password reset by email and no single sign-on yet.
