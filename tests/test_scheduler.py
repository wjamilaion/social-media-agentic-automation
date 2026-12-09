"""Phase 2: scheduled pulls, backoff, usage limits and per-tenant keys (no network)."""
import asyncio
import time


def _fake_pull(items=1, credits=5, fail=False):
    calls = []

    async def pull(cfg, platforms=None, is_seen=lambda k: False, api_key=None):
        calls.append({"cfg": cfg, "api_key": api_key})
        if fail:
            return {"items": [], "notes": ["LinkedIn comments: failed (boom)"], "credits": 0, "config": cfg}
        posts = [{"platform": "linkedin", "author": f"User {len(calls)}-{n}", "followers": 10,
                  "text": "Thank you for the quick help", "source": "socialcrawl",
                  "source_key": f"linkedin:{time.time()}:{n}"} for n in range(items)]
        return {"items": posts, "notes": [f"LinkedIn comments: {items} new"], "credits": credits,
                "config": {**cfg, "linkedin_company": "2879538"}}
    pull.calls = calls
    return pull


def test_schedule_respects_plan_minimum_and_needs_a_key(client):
    r = client.put("/api/t/ptcl/schedule", json={"enabled": True, "interval_min": 5})
    assert r.status_code == 422 and "one pull every 60 minutes" in r.json()["detail"]
    r = client.put("/api/t/ptcl/schedule", json={"enabled": True, "interval_min": 60})
    assert r.status_code == 422 and "API key" in r.json()["detail"]


def test_own_key_is_encrypted_kept_and_removable(client, app_modules):
    db = app_modules["db"]
    r = client.put("/api/t/ptcl/sources/socialcrawl", json={"linkedin_company": "ptcl-official", "api_key": "sk-test-123"})
    assert r.json()["own_key"] is True and "api_key" not in r.json()
    stored = db.get_source("ptcl", "socialcrawl")
    assert "sk-test-123" not in str(stored) and stored["api_key_enc"]
    assert app_modules["service"].socialcrawl_key("ptcl") == "sk-test-123"
    client.put("/api/t/ptcl/sources/socialcrawl", json={"linkedin_company": "ptcl-official"})  # None keeps the key
    assert client.get("/api/t/ptcl/status").json()["socialcrawl_own_key"] is True
    client.put("/api/t/ptcl/sources/socialcrawl", json={"linkedin_company": "ptcl-official", "api_key": ""})
    assert client.get("/api/t/ptcl/status").json()["socialcrawl_own_key"] is False


def test_scheduler_pulls_due_tenants_and_keeps_key(client, app_modules, monkeypatch):
    service, scheduler, db = app_modules["service"], app_modules["scheduler"], app_modules["db"]
    fake = _fake_pull(items=2)
    monkeypatch.setattr(service.socialcrawl, "pull", fake)
    client.put("/api/t/ptcl/sources/socialcrawl", json={"linkedin_company": "ptcl-official", "api_key": "sk-test"})
    assert client.put("/api/t/ptcl/schedule", json={"enabled": True, "interval_min": 60}).status_code == 200
    now = time.time()
    [job] = asyncio.run(scheduler.tick(now))
    assert job["last_status"].startswith("ok: 2 new") and job["next_run_at"] == now + 3600
    assert fake.calls[0]["api_key"] == "sk-test"
    cfg = db.get_source("ptcl", "socialcrawl")
    assert cfg["linkedin_company"] == "2879538" and cfg["api_key_enc"]  # resolved id saved, key kept
    assert asyncio.run(scheduler.tick(now + 60)) == []  # not due yet
    assert db.usage_totals("ptcl")["socialcrawl_credits"] == 5
    assert "socialcrawl_pull" in [a["action"] for a in db.list_audit("ptcl")]


def test_scheduler_backs_off_on_failure(client, app_modules, monkeypatch):
    service, scheduler = app_modules["service"], app_modules["scheduler"]
    monkeypatch.setattr(service.socialcrawl, "pull", _fake_pull(fail=True))
    client.put("/api/t/ptcl/sources/socialcrawl", json={"linkedin_company": "1", "api_key": "k"})
    client.put("/api/t/ptcl/schedule", json={"enabled": True, "interval_min": 60})
    now = time.time()
    [job] = asyncio.run(scheduler.tick(now))
    assert job["failures"] == 1 and job["next_run_at"] == now + 2 * 3600
    [job] = asyncio.run(scheduler.tick(job["next_run_at"]))
    assert job["failures"] == 2 and job["last_status"].startswith("failed (2x)")


def test_credit_limit_skips_pull_without_counting_failure(client, app_modules, monkeypatch):
    service, scheduler, db = app_modules["service"], app_modules["scheduler"], app_modules["db"]
    fake = _fake_pull()
    monkeypatch.setattr(service.socialcrawl, "pull", fake)
    client.put("/api/t/ptcl/sources/socialcrawl", json={"linkedin_company": "1", "api_key": "k"})
    client.put("/api/t/ptcl/profile", json={"daily_socialcrawl_credits_limit": 10})
    db.add_usage("ptcl", "socialcrawl_credits", 10)
    client.put("/api/t/ptcl/schedule", json={"enabled": True, "interval_min": 60})
    [job] = asyncio.run(scheduler.tick(time.time()))
    assert job["failures"] == 0 and "Daily SocialCrawl credits limit" in job["last_status"] and not fake.calls
    r = client.post("/api/t/ptcl/ingest/socialcrawl")
    assert r.status_code == 400 and "limit" in r.json()["detail"]


def test_claude_limit_routes_posts_to_a_person(client):
    client.put("/api/t/demo-bank/profile", json={"daily_claude_calls_limit": 2})
    client.post("/api/t/demo-bank/simulate", json={"text": "hello"})
    for _ in range(50):
        items = client.get("/api/t/demo-bank/items").json()
        if items and items[0]["status"] != "processing":
            break
        time.sleep(0.05)
    assert items[0]["status"] == "needs_human" and "Daily Claude calls limit" in items[0]["error"]
