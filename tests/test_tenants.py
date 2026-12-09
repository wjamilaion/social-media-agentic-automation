"""Tenant isolation and core flows, run offline (MOCK_MODE=1, temporary database)."""
import importlib
import os
import time

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_MODE", "1")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("SOCIALCRAWL_API_KEY", raising=False)
    from app import agents, db, main, socialcrawl
    for m in (db, agents, socialcrawl, main):
        importlib.reload(m)
    db._conn = None
    with TestClient(main.app) as c:
        yield c
    if db._conn:
        db._conn.close()
        db._conn = None


def _wait(c, tid, n):
    for _ in range(100):
        items = c.get(f"/api/t/{tid}/items").json()
        if len(items) >= n and all(i["status"] != "processing" for i in items):
            return items
        time.sleep(0.05)
    raise AssertionError("items did not finish processing")


def test_seeded_tenants(client):
    ids = {t["id"] for t in client.get("/api/tenants").json()}
    assert {"demo-bank", "ptcl"} <= ids
    assert client.get("/api/t/ptcl/profile").json()["industry"] == "telecom"
    assert client.get("/api/t/nope/items").status_code == 404


def test_same_post_uses_each_tenants_brand(client):
    text = "Thank you for the quick help today"
    for tid in ("demo-bank", "ptcl"):
        client.post(f"/api/t/{tid}/simulate", json={"text": text})
    bank = _wait(client, "demo-bank", 1)[0]
    ptcl = _wait(client, "ptcl", 1)[0]
    assert "Demo Bank" in bank["sent_reply"] and "PTCL" not in bank["sent_reply"]
    assert "PTCL" in ptcl["sent_reply"] and "Demo Bank" not in ptcl["sent_reply"]


def test_tenants_cannot_see_each_others_data(client):
    r = client.post("/api/t/demo-bank/simulate", json={"text": "my card was charged twice, fee deduction again"})
    item_id = r.json()["id"]
    item = _wait(client, "demo-bank", 1)[0]
    assert item["ticket"].startswith("DB-")
    assert client.get("/api/t/ptcl/items").json() == []
    assert client.get("/api/t/ptcl/tickets").json() == []
    for action in ("approve", "escalate", "dismiss"):
        assert client.post(f"/api/t/ptcl/items/{item_id}/{action}", json={}).status_code == 404
    client.post("/api/t/ptcl/reset")
    assert len(client.get("/api/t/demo-bank/items").json()) == 1


def test_approval_is_audited_and_persisted(client):
    client.post("/api/t/demo-bank/simulate", json={"text": "my card was charged twice, fee deduction again"})
    item = _wait(client, "demo-bank", 1)[0]
    assert item["status"] == "awaiting_approval"
    client.post(f"/api/t/demo-bank/items/{item['id']}/approve", json={"reply": "Edited reply - Team Demo Bank"})
    stored = client.get("/api/t/demo-bank/items").json()[0]
    assert stored["status"] == "sent" and stored["sent_reply"] == "Edited reply - Team Demo Bank"
    actions = [a["action"] for a in client.get("/api/t/demo-bank/audit").json()]
    assert "approve" in actions
    assert "approve" not in [a["action"] for a in client.get("/api/t/ptcl/audit").json()]


def test_replay_only_where_data_exists(client):
    assert client.post("/api/t/ptcl/replay").status_code == 404
    assert client.get("/api/t/demo-bank/status").json()["has_replay"] is True


def test_profile_update_and_validation(client):
    r = client.put("/api/t/ptcl/profile", json={"sign_off": "- PTCL Care"})
    assert r.status_code == 200 and r.json()["sign_off"] == "- PTCL Care"
    assert client.put("/api/t/ptcl/profile", json={"industry": "casino"}).status_code == 422
    assert client.post("/api/tenants", json={"id": "Bad Id", "name": "x"}).status_code == 422
    r = client.post("/api/tenants", json={"id": "acme", "name": "Acme", "industry": "generic"})
    assert r.status_code == 201
    assert client.post("/api/tenants", json={"id": "acme", "name": "Acme"}).status_code == 409


def test_socialcrawl_needs_key_and_accounts(client):
    assert client.post("/api/t/ptcl/ingest/socialcrawl").status_code == 400
    st = client.get("/api/t/ptcl/status").json()
    assert st["socialcrawl_sources"] == {"linkedin": "2879538"} and st["socialcrawl_ready"] is False
