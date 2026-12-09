"""Social care agent: multi-tenant FastAPI backend.

Run: uvicorn app.main:app --reload   (from the project root)

Every customer-data route lives under /api/t/{tenant_id}/ and only reads or writes that
tenant's rows. There is no sign-in yet (Phase 3), so anyone who can reach the server can
open any tenant: run it only on a trusted network.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections import Counter
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

from . import agents, db, meta, plans, scheduler, secrets_store, service, socialcrawl, tenants
from .presets import PRESETS

ROOT = db.ROOT
# Which tenant the (single, env-configured) Meta test Page belongs to. Per-tenant Meta apps come later.
META_TENANT = os.getenv("META_TENANT", "demo-bank")
OPERATOR = "operator"  # actor recorded for dashboard actions until sign-in exists


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.conn()
    tenants.seed()
    db.fail_stuck_items()
    task = asyncio.create_task(scheduler.loop()) if scheduler.enabled() else None
    yield
    if task:
        task.cancel()


app = FastAPI(title="Social Care Agent", lifespan=lifespan)


def current_tenant(tenant_id: str) -> dict:
    t = db.get_tenant(tenant_id)
    if not t:
        raise HTTPException(404, "Unknown tenant")
    return t


# --------------------------------------------------------------------------- #
# Platform-level API
# --------------------------------------------------------------------------- #
@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


def _summary(t: dict) -> dict:
    return {k: t.get(k) for k in ("id", "name", "short_name", "industry", "color")}


@app.get("/api/status")
def platform_status():
    return {"model": agents.MODEL, "mock_mode": agents.MOCK_MODE,
            "meta_live": meta.enabled(), "meta_tenant": META_TENANT, "socialcrawl": socialcrawl.enabled(),
            "scheduler": scheduler.enabled(), "industries": {k: v["label"] for k, v in PRESETS.items()},
            "plans": plans.PLANS}


@app.get("/api/tenants")
def list_tenants():
    return [_summary(t) for t in db.list_tenants()]


@app.post("/api/tenants", status_code=201)
def create_tenant(profile: tenants.TenantProfile):
    if db.get_tenant(profile.id):
        raise HTTPException(409, "A tenant with this id already exists")
    data = profile.model_dump()
    data["has_replay"] = False  # replay files come only from the tenants/ folder
    db.save_tenant(data)
    db.audit(profile.id, OPERATOR, "tenant_created", profile.name)
    return data


# --------------------------------------------------------------------------- #
# Tenant-scoped API
# --------------------------------------------------------------------------- #
@app.get("/api/t/{tenant_id}/profile")
def get_profile(tenant: dict = Depends(current_tenant)):
    return tenant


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
def update_profile(body: ProfileUpdate, tenant: dict = Depends(current_tenant)):
    changes = body.model_dump(exclude_none=True)
    try:
        updated = tenants.TenantProfile(**{**tenant, **changes}).model_dump()
    except ValueError as e:
        raise HTTPException(422, str(e))
    db.save_tenant(updated)
    db.audit(tenant["id"], OPERATOR, "profile_updated", ", ".join(sorted(changes)) or "no changes")
    return updated


def _job_view(tenant: dict) -> dict:
    job = db.get_job(tenant["id"], "socialcrawl")
    return {k: job[k] for k in ("enabled", "interval_min", "next_run_at", "last_run_at", "last_status", "failures")} | {
        "effective_interval_min": scheduler.effective_interval(tenant, job),
        "min_interval_min": plans.plan_of(tenant)["min_poll_minutes"]}


@app.get("/api/t/{tenant_id}/status")
def tenant_status(tenant: dict = Depends(current_tenant)):
    cfg = db.get_source(tenant["id"], "socialcrawl")
    u = plans.usage(tenant["id"])
    return {"socialcrawl_sources": socialcrawl.configured(cfg), "socialcrawl_ready": service.socialcrawl_ready(tenant["id"]),
            "socialcrawl_own_key": bool(cfg.get("api_key_enc")),
            "meta_live": meta.enabled() and tenant["id"] == META_TENANT,
            "has_replay": bool(tenants.replay_path(tenant["id"])),
            "usage_today": u["today"], "usage_month": u["month"], "caps": plans.caps(tenant),
            "plan": plans.plan_of(tenant)["label"], "schedule": _job_view(tenant)}


class SocialCrawlSource(BaseModel):
    x_handle: str = ""
    facebook_page: str = ""
    linkedin_company: str = ""
    api_key: Optional[str] = None  # tenant's own key: None = keep, "" = remove, else replace


@app.put("/api/t/{tenant_id}/sources/socialcrawl")
def set_socialcrawl_source(body: SocialCrawlSource, tenant: dict = Depends(current_tenant)):
    old = db.get_source(tenant["id"], "socialcrawl")
    cfg = {k: getattr(body, k).strip() for k in socialcrawl.ACCOUNT_FIELDS.values() if getattr(body, k).strip()}
    if body.api_key is None:
        if old.get("api_key_enc"):
            cfg["api_key_enc"] = old["api_key_enc"]
    elif body.api_key.strip():
        cfg["api_key_enc"] = secrets_store.encrypt(body.api_key.strip())
    db.save_source(tenant["id"], "socialcrawl", cfg)
    shown = {k: v for k, v in cfg.items() if k != "api_key_enc"}
    key_note = "" if body.api_key is None else ("; own API key removed" if not body.api_key.strip() else "; own API key set")
    db.audit(tenant["id"], OPERATOR, "source_updated", "socialcrawl: " + json.dumps(shown) + key_note)
    return shown | {"own_key": bool(cfg.get("api_key_enc"))}


class Schedule(BaseModel):
    enabled: bool
    interval_min: int = 60


@app.put("/api/t/{tenant_id}/schedule")
def set_schedule(body: Schedule, tenant: dict = Depends(current_tenant)):
    job = db.get_job(tenant["id"], "socialcrawl")
    minimum = plans.plan_of(tenant)["min_poll_minutes"]
    if body.interval_min < minimum:
        raise HTTPException(422, f"The {plans.plan_of(tenant)['label']} plan allows pulls every {minimum} minutes at most")
    if body.enabled and not service.socialcrawl_ready(tenant["id"]):
        raise HTTPException(422, "Connect an account and an API key before turning on scheduled pulls")
    job.update(enabled=body.enabled, interval_min=body.interval_min, failures=0,
               next_run_at=time.time() if body.enabled else None)
    db.save_job(job)
    db.audit(tenant["id"], OPERATOR, "schedule_updated",
             f"{'on' if body.enabled else 'off'}, every {body.interval_min} min")
    return _job_view(tenant)


@app.post("/api/t/{tenant_id}/ingest/socialcrawl")
async def ingest_socialcrawl(platforms: Optional[str] = None, tenant: dict = Depends(current_tenant)):
    """Pull new real public posts/comments (read-only) and run them through the agents."""
    try:
        return await service.pull_socialcrawl(tenant, OPERATOR, platforms.split(",") if platforms else None)
    except (socialcrawl.SocialCrawlError, service.PullRefused) as e:
        raise HTTPException(400, str(e))


@app.get("/api/t/{tenant_id}/items")
def list_items(tenant: dict = Depends(current_tenant)):
    return db.list_items(tenant["id"])


@app.post("/api/t/{tenant_id}/replay")
async def replay(bg: BackgroundTasks, stagger: float = 0.6, tenant: dict = Depends(current_tenant)):
    path = tenants.replay_path(tenant["id"])
    if not path:
        raise HTTPException(404, "This tenant has no replay data")
    posts = json.loads(path.read_text(encoding="utf-8"))
    db.audit(tenant["id"], OPERATOR, "replay", f"{len(posts)} sample posts")
    bg.add_task(service.process_many, tenant, posts, stagger)
    return {"queued": len(posts)}


@app.post("/api/t/{tenant_id}/reset")
def reset(tenant: dict = Depends(current_tenant)):
    db.reset_tenant(tenant["id"])
    db.audit(tenant["id"], OPERATOR, "reset", "Inbox and tickets cleared")
    return {"ok": True}


class SimulatedPost(BaseModel):
    text: str
    author: str = "Live demo user"
    platform: str = "facebook"
    followers: int = 50


@app.post("/api/t/{tenant_id}/simulate")
async def simulate(p: SimulatedPost, bg: BackgroundTasks, tenant: dict = Depends(current_tenant)):
    item = service.new_item(tenant, p.model_dump())
    bg.add_task(service.process, tenant, item)
    return {"id": item["id"]}


class Approval(BaseModel):
    reply: Optional[str] = None


def _get(tenant: dict, item_id: str) -> dict:
    item = db.get_item(tenant["id"], item_id)
    if not item:
        raise HTTPException(404, "Unknown item")
    return item


def _human(tenant: dict, item: dict, action: str, detail: str):
    service.logger(item)("human", detail)
    db.audit(tenant["id"], OPERATOR, action, detail, item["id"])


@app.post("/api/t/{tenant_id}/items/{item_id}/approve")
async def approve(item_id: str, body: Approval, tenant: dict = Depends(current_tenant)):
    item = _get(tenant, item_id)
    reply = body.reply if body.reply is not None else (item["result"] or {}).get("final_reply", "")
    edited = body.reply is not None and body.reply != (item["result"] or {}).get("final_reply")
    _human(tenant, item, "approve", "Approved" + (" with edits" if edited else ""))
    await service.publish(item, reply)
    item["status"] = "sent"
    db.save_item(item)
    return item


@app.post("/api/t/{tenant_id}/items/{item_id}/escalate")
def escalate(item_id: str, tenant: dict = Depends(current_tenant)):
    item = _get(tenant, item_id)
    item["status"] = "escalated"
    _human(tenant, item, "escalate", "Escalated to senior care / crisis team")
    return item


@app.post("/api/t/{tenant_id}/items/{item_id}/dismiss")
def dismiss(item_id: str, tenant: dict = Depends(current_tenant)):
    item = _get(tenant, item_id)
    item["status"] = "dismissed"
    _human(tenant, item, "dismiss", "Dismissed, no reply")
    return item


@app.get("/api/t/{tenant_id}/tickets")
def tickets(tenant: dict = Depends(current_tenant)):
    return db.list_tickets(tenant["id"])


@app.get("/api/t/{tenant_id}/audit")
def audit_log(tenant: dict = Depends(current_tenant)):
    return db.list_audit(tenant["id"])


@app.get("/api/t/{tenant_id}/insights")
def insights(tenant: dict = Depends(current_tenant)):
    items = db.list_items(tenant["id"])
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
        "compliance_rewrites": blocked, "tickets": len(db.list_tickets(tenant["id"])),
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
    # NOTE: for anything beyond a demo, verify the X-Hub-Signature-256 header with the app secret.
    tenant = db.get_tenant(META_TENANT)
    if not tenant:
        raise HTTPException(503, "META_TENANT is not a known tenant")
    body = await request.json()
    for post in meta.parse_feed_webhook(body):
        item = service.new_item(tenant, post)
        bg.add_task(service.process, tenant, item)
    return {"ok": True}
