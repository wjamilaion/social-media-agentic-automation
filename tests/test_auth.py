"""Phase 3: sign-in, sessions and per-tenant roles."""
from fastapi.testclient import TestClient

from conftest import ADMIN, sign_in


def _member(client, tid, email, role, password="member-pass-123"):
    r = client.post(f"/api/t/{tid}/members", json={"email": email, "role": role, "password": password})
    assert r.status_code == 201, r.text
    return r.json()


def _as(app_modules, email, password="member-pass-123"):
    c = TestClient(app_modules["main"].app)
    sign_in(c, email, password)
    return c


def test_everything_needs_sign_in(anon):
    for path in ("/api/status", "/api/tenants", "/api/t/ptcl/items", "/api/auth/me"):
        assert anon.get(path).status_code == 401
    assert anon.post("/api/t/ptcl/simulate", json={"text": "hi"}).status_code == 401
    assert anon.get("/healthz").status_code == 200 and anon.get("/login").status_code == 200


def test_wrong_password_and_lockout(anon):
    for _ in range(5):
        assert anon.post("/api/auth/login", json={"email": ADMIN[0], "password": "nope"}).status_code == 401
    r = anon.post("/api/auth/login", json={"email": ADMIN[0], "password": ADMIN[1]})
    assert r.status_code == 429


def test_session_cookie_is_httponly_and_strict(anon):
    r = anon.post("/api/auth/login", json={"email": ADMIN[0], "password": ADMIN[1]})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert anon.post("/api/auth/logout").status_code == 200
    assert anon.get("/api/auth/me").status_code == 401


def test_roles_limit_what_members_can_do(client, app_modules):
    _member(client, "ptcl", "viewer@example.test", "viewer")
    _member(client, "ptcl", "agent@example.test", "agent")
    v, ag = _as(app_modules, "viewer@example.test"), _as(app_modules, "agent@example.test")

    assert [t["id"] for t in v.get("/api/tenants").json()] == ["ptcl"]
    assert v.get("/api/t/ptcl/items").status_code == 200
    assert v.post("/api/t/ptcl/simulate", json={"text": "hi"}).status_code == 403
    assert v.get("/api/t/demo-bank/items").status_code == 404  # not a member: looks like no such tenant

    assert ag.post("/api/t/ptcl/simulate", json={"text": "hi"}).status_code == 200
    assert ag.put("/api/t/ptcl/profile", json={"sign_off": "x"}).status_code == 403
    assert ag.get("/api/t/ptcl/members").status_code == 403
    assert ag.post("/api/t/ptcl/reset").status_code == 403
    assert ag.post("/api/tenants", json={"id": "acme", "name": "Acme"}).status_code == 403


def test_tenant_admin_manages_members_but_keeps_one_admin(client, app_modules):
    boss = _member(client, "ptcl", "boss@example.test", "admin")
    b = _as(app_modules, "boss@example.test")
    staff = b.post("/api/t/ptcl/members", json={"email": "staff@example.test", "role": "viewer",
                                                "password": "staff-pass-123"}).json()
    assert b.put(f"/api/t/ptcl/members/{staff['id']}", json={"role": "agent"}).status_code == 200
    assert b.put(f"/api/t/ptcl/members/{boss['id']}", json={"role": "agent"}).status_code == 409
    assert b.delete(f"/api/t/ptcl/members/{boss['id']}").status_code == 409
    assert b.post("/api/t/ptcl/members", json={"email": "new@example.test", "role": "agent"}).status_code == 422
    assert b.post("/api/t/ptcl/members", json={"email": "x@example.test", "role": "owner",
                                               "password": "long-enough-1"}).status_code == 422
    assert b.post("/api/t/ptcl/members", json={"email": "y@example.test", "role": "agent",
                                               "password": "short"}).status_code == 422
    actions = [x["action"] for x in b.get("/api/t/ptcl/audit").json()]
    assert "member_added" in actions and "member_role_changed" in actions
    assert b.get("/api/t/demo-bank/members").status_code == 404


def test_password_change_signs_out_other_sessions(client, app_modules):
    _member(client, "ptcl", "pw@example.test", "agent")
    first, second = _as(app_modules, "pw@example.test"), _as(app_modules, "pw@example.test")
    assert first.post("/api/auth/password", json={"current_password": "wrong", "new_password": "new-pass-1234"}).status_code == 403
    assert first.post("/api/auth/password", json={"current_password": "member-pass-123",
                                                  "new_password": "new-pass-1234"}).status_code == 200
    assert first.get("/api/auth/me").status_code == 200
    assert second.get("/api/auth/me").status_code == 401
    sign_in(TestClient(app_modules["main"].app), "pw@example.test", "new-pass-1234")


def test_actions_are_audited_with_the_users_email(client):
    client.put("/api/t/ptcl/profile", json={"sign_off": "- PTCL Care"})
    entry = client.get("/api/t/ptcl/audit").json()[0]
    assert entry["actor"] == ADMIN[0] and entry["action"] == "profile_updated"


def test_profile_never_leaks_user_secrets(client):
    body = client.get("/api/t/ptcl/profile").text
    assert "pw_hash" not in body and "__user" not in body
