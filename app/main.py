"""Social care agent: multi-tenant FastAPI backend.

Run: uvicorn app.main:app --reload   (from the project root)

Every customer-data route lives under /api/t/{tenant_id}/, needs a signed-in user with a
role in that tenant (viewer < agent < admin), and only reads or writes that tenant's rows.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import time
from collections import Counter
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import agents, auth, db, meta, plans, scheduler, secrets_store, service, socialcrawl, tenants
from .auth import Access, actor, require
from .presets import PRESETS

ROOT = db.ROOT
# Which tenant the (single, env-configured) Meta test Page belongs to. Per-tenant Meta apps come later.
META_TENANT = os.getenv("META_TENANT", "demo-bank")
log = logging.getLogger("app")

viewer, agent, admin = require("viewer"), require("agent"), require("admin")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.conn()
    tenants.seed()
    if auth.bootstrap():
        log.warning("Created the first platform admin from ADMIN_EMAIL")
    elif not db.count_users():
        log.warning("No users yet: set ADMIN_EMAIL and ADMIN_PASSWORD and restart to create the first admin")
    db.fail_stuck_items()
    task = asyncio.create_task(scheduler.loop()) if scheduler.enabled() else None
    yield
    if task:
        task.cancel()


app = FastAPI(title="Social Care Agent", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


# --------------------------------------------------------------------------- #
# Pages (the pages themselves are public; their data needs a session)
# --------------------------------------------------------------------------- #
@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/login")
def login_page():
    return FileResponse(ROOT / "static" / "login.html")


@app.get("/settings")
def settings_page():
    return FileResponse(ROOT / "static" / "settings.html")


@app.get("/healthz")
def healthz():
    db.count_users()
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Sign-in
# --------------------------------------------------------------------------- #
class Credentials(BaseModel):
    email: str
    password: str


def _me(user: dict) -> dict:
    roles = ({t["id"]: "admin" for t in db.list_tenants()} if user["is_superadmin"]
             else db.user_tenant_roles(user["id"]))
    return {"id": user["id"], "email": user["email"], "name": user["name"],
            "is_superadmin": user["is_superadmin"], "roles": roles}


@app.post("/api/auth/login")
def login(body: Credentials, response: Response):
    return _me(auth.login(body.email, body.password, response))


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    auth.logout(request, response)
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: dict = Depends(auth.current_user)):
    return _me(user)


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


@app.post("/api/auth/password")
def change_password(body: PasswordChange, request: Request, user: dict = Depends(auth.current_user)):
    if not auth.verify_password(body.current_password, user["pw_hash"]):
        raise HTTPException(403, "Current password is wrong")
    auth.check_password_rules(body.new_password)
    db.set_password(user["id"], auth.hash_password(body.new_password))
    db.delete_user_sessions(user["id"], keep=auth.current_session_hash(request))  # sign out other devices
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Platform-level API
# --------------------------------------------------------------------------- #
def _summary(t: dict) -> dict:
    return {k: t.get(k) for k in ("id", "name", "short_name", "industry", "color", "plan")}


@app.get("/api/status")
def platform_status(user: dict = Depends(auth.current_user)):
    return {"model": agents.MODEL, "mock_mode": agents.MOCK_MODE,
            "meta_live": meta.enabled(), "meta_tenant": META_TENANT, "socialcrawl": socialcrawl.enabled(),
            "scheduler": scheduler.enabled(), "industries": {k: v["label"] for k, v in PRESETS.items()},
            "plans": plans.PLANS}


@app.get("/api/tenants")
def list_tenants(user: dict = Depends(auth.current_user)):
    mine = _me(user)["roles"]
    return [_summary(t) | {"role": mine[t["id"]]} for t in db.list_tenants() if t["id"] in mine]


@app.post("/api/tenants", status_code=201)
def create_tenant(profile: tenants.TenantProfile, user: dict = Depends(auth.superadmin)):
    if db.get_tenant(profile.id):
        raise HTTPException(409, "A tenant with this id already exists")
    data = profile.model_dump()
    data["has_replay"] = False  # replay files come only from the tenants/ folder
    db.save_tenant(data)
    db.audit(profile.id, user["email"], "tenant_created", profile.name)
    return data


# --------------------------------------------------------------------------- #
# Tenant profile, accounts, schedule, members
# --------------------------------------------------------------------------- #
@app.get("/api/t/{tenant_id}/profile")
def get_profile(a: Access = Depends(viewer)):
    return a.tenant | {"my_role": a.role}


class ProfileUpdate(BaseModel):
    name: Optional[str] = None
    short_name: Optional[str] = None
    industry: Optional[str] = None
    description: Optional[str] = None
    languages: Optional[str] = None
    sign_off: Optional[str] = None
    sign_off_urdu: Optional[str] = None
    color: Optional[str] = None
    ticket_prefix: Optional[str] = None
    high_reach_followers: Optional[int] = None
    placeholder: Optional[str] = None
    examples: Optional[list[tuple[str, str]]] = None
    policy: Optional[str] = None
    knowledge_base: Optional[str] = None
    daily_claude_calls_limit: Optional[int] = None
    daily_socialcrawl_credits_limit: Optional[int] = None


@app.put("/api/t/{tenant_id}/profile")
def update_profile(body: ProfileUpdate, a: Access = Depends(admin)):
    changes = body.model_dump(exclude_none=True)
    try:
        updated = tenants.TenantProfile(**{**a.tenant, **changes}).model_dump()
    except ValueError as e:
        raise HTTPException(422, str(e))
    db.save_tenant(updated)
    changed = sorted(k for k in changes if updated.get(k) != a.tenant.get(k))
    db.audit(a["id"], actor(a), "profile_updated", ", ".join(changed) or "no changes")
    return updated


def _job_view(tenant: dict) -> dict:
    job = db.get_job(tenant["id"], "socialcrawl")
    return {k: job[k] for k in ("enabled", "interval_min", "next_run_at", "last_run_at", "last_status", "failures")} | {
        "effective_interval_min": scheduler.effective_interval(tenant, job),
        "min_interval_min": plans.plan_of(tenant)["min_poll_minutes"]}


@app.get("/api/t/{tenant_id}/status")
def tenant_status(a: Access = Depends(viewer)):
    t = a.tenant
    cfg = db.get_source(t["id"], "socialcrawl")
    u = plans.usage(t["id"])
    return {"socialcrawl_sources": socialcrawl.configured(cfg), "socialcrawl_ready": service.socialcrawl_ready(t["id"]),
            "socialcrawl_own_key": bool(cfg.get("api_key_enc")), "socialcrawl_platform_key": socialcrawl.enabled(),
            "meta_live": meta.enabled() and t["id"] == META_TENANT,
            "has_replay": bool(tenants.replay_path(t["id"])),
            "usage_today": u["today"], "usage_month": u["month"], "caps": plans.caps(t),
            "plan": plans.plan_of(t)["label"], "schedule": _job_view(t), "my_role": a.role}


class SocialCrawlSource(BaseModel):
    x_handle: str = ""
    facebook_page: str = ""
    linkedin_company: str = ""
    api_key: Optional[str] = None  # tenant's own key: None = keep, "" = remove, else replace


@app.put("/api/t/{tenant_id}/sources/socialcrawl")
def set_socialcrawl_source(body: SocialCrawlSource, a: Access = Depends(admin)):
    tid = a["id"]
    old = db.get_source(tid, "socialcrawl")
    cfg = {k: getattr(body, k).strip() for k in socialcrawl.ACCOUNT_FIELDS.values() if getattr(body, k).strip()}
    if body.api_key is None:
        if old.get("api_key_enc"):
            cfg["api_key_enc"] = old["api_key_enc"]
    elif body.api_key.strip():
        cfg["api_key_enc"] = secrets_store.encrypt(body.api_key.strip())
    db.save_source(tid, "socialcrawl", cfg)
    shown = {k: v for k, v in cfg.items() if k != "api_key_enc"}
    key_note = "" if body.api_key is None else ("; own API key removed" if not body.api_key.strip() else "; own API key set")
    db.audit(tid, actor(a), "source_updated", "socialcrawl: " + json.dumps(shown) + key_note)
    return shown | {"own_key": bool(cfg.get("api_key_enc"))}


@app.get("/api/t/{tenant_id}/sources/socialcrawl")
def get_socialcrawl_source(a: Access = Depends(admin)):
    cfg = db.get_source(a["id"], "socialcrawl")
    return {k: v for k, v in cfg.items() if k != "api_key_enc"} | {"own_key": bool(cfg.get("api_key_enc"))}


class Schedule(BaseModel):
    enabled: bool
    interval_min: int = 60


@app.put("/api/t/{tenant_id}/schedule")
def set_schedule(body: Schedule, a: Access = Depends(admin)):
    t = a.tenant
    job = db.get_job(t["id"], "socialcrawl")
    minimum = plans.plan_of(t)["min_poll_minutes"]
    if body.interval_min < minimum:
        raise HTTPException(422, f"The {plans.plan_of(t)['label']} plan allows at most one pull every {minimum} minutes")
    if body.enabled and not service.socialcrawl_ready(t["id"]):
        raise HTTPException(422, "Connect an account and an API key before turning on scheduled pulls")
    job.update(enabled=body.enabled, interval_min=body.interval_min, failures=0,
               next_run_at=time.time() if body.enabled else None)
    db.save_job(job)
    db.audit(t["id"], actor(a), "schedule_updated", f"{'on' if body.enabled else 'off'}, every {body.interval_min} min")
    return _job_view(t)


@app.get("/api/t/{tenant_id}/members")
def list_members(a: Access = Depends(admin)):
    return db.list_members(a["id"])


class NewMember(BaseModel):
    email: str
    role: str = "agent"
    name: str = ""
    password: Optional[str] = None  # needed only when the email has no account yet


def _check_role(role: str) -> None:
    if role not in auth.ROLES:
        raise HTTPException(422, f"role must be one of {', '.join(auth.ROLES)}")


@app.post("/api/t/{tenant_id}/members", status_code=201)
def add_member(body: NewMember, a: Access = Depends(admin)):
    _check_role(body.role)
    user = db.get_user_by_email(body.email)
    members = db.list_members(a["id"])
    seats = plans.plan_of(a.tenant)["seats"]
    if not (user and any(m["id"] == user["id"] for m in members)) and len(members) >= seats:
        raise HTTPException(409, f"The {plans.plan_of(a.tenant)['label']} plan includes {seats} seats, all in use")
    if not user:
        if not body.password:
            raise HTTPException(422, "This email has no account yet: set a first password for it")
        user = auth.create_user(body.email, body.name, body.password)
    db.set_membership(user["id"], a["id"], body.role)
    db.audit(a["id"], actor(a), "member_added", f"{user['email']} as {body.role}")
    return {"id": user["id"], "email": user["email"], "name": user["name"], "role": body.role}


class RoleChange(BaseModel):
    role: str


def _admins_left(tenant_id: str, without: str) -> int:
    return sum(1 for m in db.list_members(tenant_id) if m["role"] == "admin" and m["id"] != without)


@app.put("/api/t/{tenant_id}/members/{user_id}")
def change_member(user_id: str, body: RoleChange, a: Access = Depends(admin)):
    _check_role(body.role)
    member = next((m for m in db.list_members(a["id"]) if m["id"] == user_id), None)
    if not member:
        raise HTTPException(404, "Not a member of this tenant")
    if member["role"] == "admin" and body.role != "admin" and not _admins_left(a["id"], user_id):
        raise HTTPException(409, "A tenant needs at least one admin")
    db.set_membership(user_id, a["id"], body.role)
    db.audit(a["id"], actor(a), "member_role_changed", f"{member['email']}: {member['role']} -> {body.role}")
    return {"ok": True}


@app.delete("/api/t/{tenant_id}/members/{user_id}")
def remove_member(user_id: str, a: Access = Depends(admin)):
    member = next((m for m in db.list_members(a["id"]) if m["id"] == user_id), None)
    if not member:
        raise HTTPException(404, "Not a member of this tenant")
    if member["role"] == "admin" and not _admins_left(a["id"], user_id):
        raise HTTPException(409, "A tenant needs at least one admin")
    db.remove_membership(user_id, a["id"])
    db.audit(a["id"], actor(a), "member_removed", member["email"])
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Plan, usage and exports
# --------------------------------------------------------------------------- #
@app.get("/api/t/{tenant_id}/billing")
def billing(days: int = 30, a: Access = Depends(admin)):
    t = a.tenant
    p = plans.plan_of(t)
    u = plans.usage(t["id"])
    since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - max(1, min(days, 366)) * 86400))
    return {"plan_id": t.get("plan") or plans.DEFAULT_PLAN, "plan": p, "caps": plans.caps(t),
            "usage_today": u["today"], "usage_month": u["month"],
            "seats_used": len(db.list_members(t["id"])), "by_day": db.usage_by_day(t["id"], since),
            "can_change_plan": a.user["is_superadmin"]}


class PlanChange(BaseModel):
    plan: str


@app.put("/api/t/{tenant_id}/plan")
def change_plan(body: PlanChange, a: Access = Depends(admin)):
    if not a.user["is_superadmin"]:
        raise HTTPException(403, "Only platform admins can change a tenant's plan")
    if body.plan not in plans.PLANS:
        raise HTTPException(422, f"plan must be one of {', '.join(plans.PLANS)}")
    old = a.tenant.get("plan") or plans.DEFAULT_PLAN
    db.save_tenant(a.tenant | {"plan": body.plan})
    db.audit(a["id"], actor(a), "plan_changed", f"{old} -> {body.plan}")
    return {"plan": body.plan}


def _csv_cell(v) -> str:
    """Neutralise spreadsheet formulas in exported text (CSV injection)."""
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


@app.get("/api/t/{tenant_id}/audit.csv")
def audit_csv(a: Access = Depends(admin)):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["time_utc", "actor", "action", "item_id", "detail"])
    for r in db.list_audit(a["id"], limit=100_000):
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(r["at"])), _csv_cell(r["actor"]),
                    _csv_cell(r["action"]), _csv_cell(r["item_id"]), _csv_cell(r["detail"])])
    db.audit(a["id"], actor(a), "audit_exported", "CSV download")
    name = f"audit-{a['id']}-{time.strftime('%Y%m%d', time.gmtime())}.csv"
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --------------------------------------------------------------------------- #
# Inbox
# --------------------------------------------------------------------------- #
@app.post("/api/t/{tenant_id}/ingest/socialcrawl")
async def ingest_socialcrawl(platforms: Optional[str] = None, a: Access = Depends(agent)):
    """Pull new real public posts/comments (read-only) and run them through the agents."""
    try:
        return await service.pull_socialcrawl(a.tenant, actor(a), platforms.split(",") if platforms else None)
    except (socialcrawl.SocialCrawlError, service.PullRefused) as e:
        raise HTTPException(400, str(e))


@app.get("/api/t/{tenant_id}/items")
def list_items(a: Access = Depends(viewer)):
    return db.list_items(a["id"])


@app.post("/api/t/{tenant_id}/replay")
async def replay(bg: BackgroundTasks, stagger: float = 0.6, a: Access = Depends(agent)):
    path = tenants.replay_path(a["id"])
    if not path:
        raise HTTPException(404, "This tenant has no replay data")
    posts = json.loads(path.read_text(encoding="utf-8"))
    db.audit(a["id"], actor(a), "replay", f"{len(posts)} sample posts")
    bg.add_task(service.process_many, a.tenant, posts, stagger)
    return {"queued": len(posts)}


@app.post("/api/t/{tenant_id}/reset")
def reset(a: Access = Depends(admin)):
    db.reset_tenant(a["id"])
    db.audit(a["id"], actor(a), "reset", "Inbox and tickets cleared")
    return {"ok": True}


class SimulatedPost(BaseModel):
    text: str
    author: str = "Live demo user"
    platform: str = "facebook"
    followers: int = 50


@app.post("/api/t/{tenant_id}/simulate")
async def simulate(p: SimulatedPost, bg: BackgroundTasks, a: Access = Depends(agent)):
    item = service.new_item(a.tenant, p.model_dump())
    bg.add_task(service.process, a.tenant, item)
    return {"id": item["id"]}


class Approval(BaseModel):
    reply: Optional[str] = None


def _get(a: Access, item_id: str) -> dict:
    item = db.get_item(a["id"], item_id)
    if not item:
        raise HTTPException(404, "Unknown item")
    return item


def _human(a: Access, item: dict, action: str, detail: str):
    service.logger(item)("human", f"{detail} by {actor(a)}")
    db.audit(a["id"], actor(a), action, detail, item["id"])


@app.post("/api/t/{tenant_id}/items/{item_id}/approve")
async def approve(item_id: str, body: Approval, a: Access = Depends(agent)):
    item = _get(a, item_id)
    reply = body.reply if body.reply is not None else (item["result"] or {}).get("final_reply", "")
    edited = body.reply is not None and body.reply != (item["result"] or {}).get("final_reply")
    _human(a, item, "approve", "Approved" + (" with edits" if edited else ""))
    await service.publish(item, reply)
    item["status"] = "sent"
    db.save_item(item)
    return item


@app.post("/api/t/{tenant_id}/items/{item_id}/escalate")
def escalate(item_id: str, a: Access = Depends(agent)):
    item = _get(a, item_id)
    item["status"] = "escalated"
    _human(a, item, "escalate", "Escalated to senior care / crisis team")
    return item


@app.post("/api/t/{tenant_id}/items/{item_id}/dismiss")
def dismiss(item_id: str, a: Access = Depends(agent)):
    item = _get(a, item_id)
    item["status"] = "dismissed"
    _human(a, item, "dismiss", "Dismissed, no reply")
    return item


@app.get("/api/t/{tenant_id}/tickets")
def tickets(a: Access = Depends(viewer)):
    return db.list_tickets(a["id"])


@app.get("/api/t/{tenant_id}/audit")
def audit_log(a: Access = Depends(admin)):
    return db.list_audit(a["id"])


@app.get("/api/t/{tenant_id}/insights")
def insights(a: Access = Depends(viewer)):
    items = db.list_items(a["id"])
    done = [i for i in items if i["result"]]
    tiers = Counter(i["result"]["final_tier"] for i in done)
    cats = Counter(i["result"]["triage"]["category"].lower() for i in done if i["result"]["final_tier"] != "IGNORE")
    sentiment = Counter(i["result"]["triage"]["sentiment"] for i in done)
    langs = Counter(i["result"]["triage"]["language"] for i in done)
    flags = Counter(f for i in done for f in i["result"]["triage"]["risk_flags"] if f != "none")
    times = [i["handled_at"] - i["received_at"] for i in done if i["handled_at"]]
    actionable = [i for i in done if i["result"]["final_tier"] != "IGNORE"]
    auto = [i for i in actionable if i["result"]["final_tier"] in ("T0", "T1")]
    blocked = sum(1 for i in done if (i["result"].get("compliance") or {}).get("verdict") == "fail")
    return {
        "total": len(items), "processed": len(done),
        "processing": sum(1 for i in items if i["status"] == "processing"),
        "auto_handled_pct": round(100 * len(auto) / len(actionable)) if actionable else 0,
        "avg_seconds": round(sum(times) / len(times), 1) if times else 0,
        "awaiting_approval": sum(1 for i in items if i["status"] == "awaiting_approval"),
        "escalated": sum(1 for i in items if i["status"] == "escalated"),
        "compliance_rewrites": blocked, "tickets": len(db.list_tickets(a["id"])),
        "tiers": dict(tiers), "top_categories": cats.most_common(6),
        "sentiment": dict(sentiment), "languages": dict(langs), "risk_flags": flags.most_common(6),
    }


# --------------------------------------------------------------------------- #
# Meta webhook (live Facebook Page loop, one env-configured Page -> META_TENANT)
# --------------------------------------------------------------------------- #
@app.get("/webhook/meta")
def meta_verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == meta.VERIFY_TOKEN:
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403, "Verification failed")


@app.post("/webhook/meta")
async def meta_event(request: Request, bg: BackgroundTasks):
    raw = await request.body()
    secret = os.getenv("META_APP_SECRET", "")
    if secret:
        expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, request.headers.get("X-Hub-Signature-256", "")):
            raise HTTPException(403, "Bad signature")
    elif os.getenv("REQUIRE_WEBHOOK_SIGNATURE", "0") == "1":
        raise HTTPException(503, "META_APP_SECRET is not set")
    tenant = db.get_tenant(META_TENANT)
    if not tenant:
        raise HTTPException(503, "META_TENANT is not a known tenant")
    body = json.loads(raw or b"{}")
    for post in meta.parse_feed_webhook(body):
        item = service.new_item(tenant, post)
        bg.add_task(service.process, tenant, item)
    return {"ok": True}
