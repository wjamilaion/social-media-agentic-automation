import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def app_modules(tmp_path, monkeypatch):
    """Fresh modules on a temporary database, offline (mock agents, no scheduler loop)."""
    monkeypatch.setenv("MOCK_MODE", "1")
    monkeypatch.setenv("SCHEDULER_ENABLED", "0")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("APP_SECRET_KEY", "test-secret")
    monkeypatch.delenv("SOCIALCRAWL_API_KEY", raising=False)
    monkeypatch.setenv("ADMIN_EMAIL", ADMIN[0])
    monkeypatch.setenv("ADMIN_PASSWORD", ADMIN[1])
    from app import agents, auth, db, main, plans, scheduler, secrets_store, service, socialcrawl, tenants
    mods = (db, secrets_store, agents, socialcrawl, plans, tenants, service, scheduler, auth, main)
    for m in mods:
        importlib.reload(m)
    db._conn = None
    yield {m.__name__.split(".")[-1]: m for m in mods}
    if db._conn:
        db._conn.close()
        db._conn = None


ADMIN = ("root@example.test", "test-password-123")


def sign_in(c: TestClient, email: str, password: str):
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture()
def anon(app_modules):
    """A client that has not signed in."""
    with TestClient(app_modules["main"].app) as c:
        yield c


@pytest.fixture()
def client(anon):
    """Signed in as the platform admin (admin of every tenant)."""
    sign_in(anon, *ADMIN)
    return anon
