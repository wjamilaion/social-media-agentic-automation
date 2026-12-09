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
    from app import agents, db, main, plans, scheduler, secrets_store, service, socialcrawl, tenants
    mods = (db, secrets_store, agents, socialcrawl, plans, tenants, service, scheduler, main)
    for m in mods:
        importlib.reload(m)
    db._conn = None
    yield {m.__name__.split(".")[-1]: m for m in mods}
    if db._conn:
        db._conn.close()
        db._conn = None


@pytest.fixture()
def client(app_modules):
    with TestClient(app_modules["main"].app) as c:
        yield c
