"""Sign-in, sessions and per-tenant roles.

- Passwords: PBKDF2-SHA256 with a random salt.
- Sessions: random token in an HttpOnly, SameSite=Strict cookie; only its SHA-256 is stored.
- Roles per tenant: viewer < agent < admin. A superadmin is an admin of every tenant and
  can create tenants and change plans.
- The first superadmin comes from ADMIN_EMAIL / ADMIN_PASSWORD when the database has no users.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
import uuid
from typing import Optional

from fastapi import Depends, HTTPException, Request, Response

from . import db

COOKIE = "sca_session"
SESSION_TTL = float(os.getenv("SESSION_TTL_HOURS", "12")) * 3600
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "0") == "1"  # set to 1 behind HTTPS
ROLES = {"viewer": 1, "agent": 2, "admin": 3}
PBKDF2_ROUNDS = 240_000
MIN_PASSWORD = 10

# Failed sign-ins per email: after MAX_FAILS within the window, sign-in is locked for the window.
MAX_FAILS, FAIL_WINDOW = 5, 300
_fails: dict[str, list[float]] = {}


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS).hex()
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, rounds, salt, digest = stored.split("$")
    except ValueError:
        return False
    test = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds)).hex()
    return hmac.compare_digest(test, digest)


def check_password_rules(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise HTTPException(422, f"Password must be at least {MIN_PASSWORD} characters")


def create_user(email: str, name: str, password: str, is_superadmin: bool = False) -> dict:
    check_password_rules(password)
    email = email.strip().lower()
    if "@" not in email or len(email) > 200:
        raise HTTPException(422, "Enter a valid email address")
    if db.get_user_by_email(email):
        raise HTTPException(409, "A user with this email already exists")
    return db.create_user(uuid.uuid4().hex, email, name.strip() or email, hash_password(password), is_superadmin)


def bootstrap() -> Optional[str]:
    """Create the first superadmin from env, only when there are no users at all."""
    email, password = os.getenv("ADMIN_EMAIL", ""), os.getenv("ADMIN_PASSWORD", "")
    if db.count_users() or not (email and password):
        return None
    create_user(email, "Platform admin", password, is_superadmin=True)
    return email


# --------------------------------------------------------------------------- #
# Sessions
# --------------------------------------------------------------------------- #
def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _locked(email: str) -> bool:
    now = time.time()
    recent = [t for t in _fails.get(email, []) if now - t < FAIL_WINDOW]
    _fails[email] = recent
    return len(recent) >= MAX_FAILS


def login(email: str, password: str, response: Response) -> dict:
    email = email.strip().lower()
    if _locked(email):
        raise HTTPException(429, "Too many failed sign-ins. Try again in a few minutes.")
    user = db.get_user_by_email(email)
    if not user or not verify_password(password, user["pw_hash"]):
        _fails.setdefault(email, []).append(time.time())
        raise HTTPException(401, "Wrong email or password")
    _fails.pop(email, None)
    token = secrets.token_urlsafe(32)
    db.create_session(_hash(token), user["id"], SESSION_TTL)
    response.set_cookie(COOKIE, token, max_age=int(SESSION_TTL), httponly=True, samesite="strict",
                        secure=COOKIE_SECURE, path="/")
    return user


def logout(request: Request, response: Response) -> None:
    token = request.cookies.get(COOKIE)
    if token:
        db.delete_session(_hash(token))
    response.delete_cookie(COOKIE, path="/")


def current_session_hash(request: Request) -> Optional[str]:
    token = request.cookies.get(COOKIE)
    return _hash(token) if token else None


def current_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE)
    user = db.session_user(_hash(token)) if token else None
    if not user:
        raise HTTPException(401, "Sign in required")
    return user


def superadmin(user: dict = Depends(current_user)) -> dict:
    if not user["is_superadmin"]:
        raise HTTPException(403, "Platform admins only")
    return user


def role_in(user: dict, tenant_id: str) -> Optional[str]:
    return "admin" if user["is_superadmin"] else db.get_role(user["id"], tenant_id)


class Access(dict):
    """The tenant plus who is acting and their role. Behaves like the tenant dict."""

    @property
    def user(self) -> dict:
        return self["__user"]

    @property
    def role(self) -> str:
        return self["__role"]

    @property
    def tenant(self) -> dict:
        return {k: v for k, v in self.items() if not k.startswith("__")}


def require(min_role: str):
    """Dependency: the caller must have at least `min_role` in the path's tenant.

    Unknown tenants and tenants the caller has no role in both give 404, so tenant
    ids cannot be probed.
    """
    def dep(tenant_id: str, user: dict = Depends(current_user)) -> Access:
        tenant = db.get_tenant(tenant_id)
        role = role_in(user, tenant_id) if tenant else None
        if not tenant or not role:
            raise HTTPException(404, "Unknown tenant")
        if ROLES[role] < ROLES[min_role]:
            raise HTTPException(403, f"This needs the {min_role} role")
        return Access({**tenant, "__user": user, "__role": role})
    return dep


def actor(a: Access) -> str:
    return a.user["email"]
