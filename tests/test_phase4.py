"""Phase 4: plans, seats, billing view, audit export and webhook signatures."""
import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from conftest import sign_in


def test_billing_shows_plan_caps_and_usage(client, app_modules):
    app_modules["db"].add_usage("ptcl", "claude_calls", 12)
    b = client.get("/api/t/ptcl/billing").json()
    assert b["plan_id"] == "trial" and b["plan"]["seats"] == 3
    assert b["usage_month"]["claude_calls"] == 12 and b["caps"]["claude_calls"]["month"] == 300
    assert b["by_day"][0]["metric"] == "claude_calls" and b["can_change_plan"] is True


def test_only_platform_admins_change_plans(client, app_modules):
    client.post("/api/t/ptcl/members", json={"email": "boss@example.test", "role": "admin", "password": "boss-pass-123"})
    boss = TestClient(app_modules["main"].app)
    sign_in(boss, "boss@example.test", "boss-pass-123")
    assert boss.put("/api/t/ptcl/plan", json={"plan": "pro"}).status_code == 403
    assert boss.get("/api/t/ptcl/billing").json()["can_change_plan"] is False
    assert client.put("/api/t/ptcl/plan", json={"plan": "gold"}).status_code == 422
    assert client.put("/api/t/ptcl/plan", json={"plan": "pro"}).status_code == 200
    assert client.get("/api/t/ptcl/billing").json()["plan"]["label"] == "Pro"
    assert "plan_changed" in [a["action"] for a in client.get("/api/t/ptcl/audit").json()]


def test_seat_limit(client):
    for n in range(3):
        r = client.post("/api/t/ptcl/members", json={"email": f"u{n}@example.test", "role": "viewer", "password": "seat-pass-123"})
        assert r.status_code == 201
    r = client.post("/api/t/ptcl/members", json={"email": "u9@example.test", "role": "viewer", "password": "seat-pass-123"})
    assert r.status_code == 409 and "3 seats" in r.json()["detail"]
    # changing the role of an existing member is not a new seat
    assert client.post("/api/t/ptcl/members", json={"email": "u0@example.test", "role": "agent"}).status_code == 201


def test_audit_csv_neutralises_formulas(client, app_modules):
    app_modules["db"].audit("ptcl", "=HYPERLINK(\"x\")", "test", "+cmd")
    r = client.get("/api/t/ptcl/audit.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    assert "'=HYPERLINK" in r.text and "'+cmd" in r.text
    assert client.get("/api/t/demo-bank/audit.csv").status_code == 200


def test_meta_webhook_signature(anon, monkeypatch):
    monkeypatch.setenv("META_APP_SECRET", "s3cret")
    body = json.dumps({"entry": []}).encode()
    assert anon.post("/webhook/meta", content=body).status_code == 403
    sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert anon.post("/webhook/meta", content=body, headers={"X-Hub-Signature-256": sig}).status_code == 200


def test_healthz(anon):
    assert anon.get("/healthz").json() == {"ok": True}
