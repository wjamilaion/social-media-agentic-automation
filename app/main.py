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
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

from . import agents, db, meta, socialcrawl, tenants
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
    yield


app = FastAPI(title="Social Care Agent", lifespan=lifespan)


def current_tenant(tenant_id: str) -> dict:
    t = db.get_tenant(tenant_id)
    if not t:
        raise HTTPException(404, "Unknown tenant")
    return t


# --------------------------------------------------------------------------- #
# Processing
# --------------------------------------------------------------------------- #
def _new_item(tenant: dict, post: dict) -> dict:
    item = {
        "id": uuid.uuid4().hex[:12], "tenant_id": tenant["id"], "received_at": time.time(), "status": "processing",
        "platform": post.get("platform", "facebook"), "author": post.get("author", "Unknown"),
        "followers": int(post.get("followers", 0)), "text": post["text"],
        "external_id": post.get("external_id"), "live": post.get("live", False),
        "trace": [], "result": None, "handled_at": None, "ticket": None, "error": None,
        "sent_reply": None, "hidden": False,
        # set for posts pulled from a read-only source (SocialCrawl): nothing is posted back
        "source": post.get("source"), "source_key": post.get("source_key"), "source_url": post.get("source_url"),
        "in_reply_to": post.get("in_reply_to"),
    }
    db.save_item(item)
    return item


def _log(item: dict):
    def log(step: str, detail: str):
        item["trace"].append({"t": round(time.time() - item["received_at"], 2), "step": step, "detail": detail})
        db.save_item(item)
    return log


def _live(item: dict) -> bool:
    return bool(item["live"] and item["external_id"] and meta.enabled() and meta.AUTO_POST)


async def _hide_if_flagged(item: dict):
    """Hide a post that exposes sensitive data or comes from a scam account.

    This is protective, not a reply, so it happens at every tier: a T3 impersonation
    post must not stay visible while it waits for a person.
    """
    draft = (item["result"] or {}).get("draft") or {}
    if item["hidden"] or not draft.get("hide_original_post"):
        return
    if item.get("source") == "socialcrawl":
        _log(item)("hide", "Should be hidden, but this is a read-only source: a person must hide it on the platform")
        return
    if _live(item):
        await meta.hide(item["external_id"])
        _log(item)("hide", "Post hidden on Facebook Page")
    else:
        _log(item)("hide", "Post hidden (simulated)")
    item["hidden"] = True


async def _publish(item: dict, reply: str):
    """Post the reply on the live channel, if this item came from one."""
    await _hide_if_flagged(item)
    if _live(item):
        if reply:
            await meta.reply(item["external_id"], reply)
        _log(item)("publish", "Posted to Facebook Page")
    elif item.get("source") == "socialcrawl":
        _log(item)("publish", "Not posted: read-only source (SocialCrawl). Reply is drafted only")
    else:
        _log(item)("publish", "Simulated post (replay / no live channel)")
    item["sent_reply"] = reply


async def process(tenant: dict, item: dict):
    log = _log(item)
    post = {k: item[k] for k in ("platform", "author", "followers", "text", "in_reply_to")}
    usage = lambda metric, amount: db.add_usage(tenant["id"], metric, amount)  # noqa: E731
    try:
        result = await agents.run_pipeline_limited(post, log, tenant, usage)
    except Exception as e:  # noqa: BLE001 - any failure goes to a human
        item.update(status="needs_human", error=str(e), handled_at=time.time())
        log("error", f"{type(e).__name__}: {e}. Routed to human queue.")
        return
    item["result"] = result
    tier = result["final_tier"]
    draft = result.get("draft") or {}

    if draft.get("create_ticket"):
        ticket = db.create_ticket(tenant["id"], tenant.get("ticket_prefix") or "TK", {
            "item_id": item["id"], "title": draft.get("ticket_title") or result["triage"]["summary"],
            "category": result["triage"]["category"], "tier": tier, "priority": result["triage"]["urgency"],
            "status": "open",
        })
        item["ticket"] = ticket["id"]
        log("crm", f"Ticket {ticket['id']} created")

    if tier != "IGNORE":
        try:
            await _hide_if_flagged(item)
        except Exception as e:  # noqa: BLE001 - a failed hide must not stop routing
            log("hide", f"Hide failed: {type(e).__name__}: {e}. A person must hide it.")

    if tier == "IGNORE":
        item["status"] = "ignored"
    elif tier in ("T0", "T1"):
        await _publish(item, result["final_reply"])
        item["status"] = "auto_sent"
    elif tier == "T2":
        item["status"] = "awaiting_approval"
    else:
        item["status"] = "escalated"
    item["handled_at"] = time.time()
    db.save_item(item)


async def _process_many(tenant: dict, posts: list[dict], stagger: float):
    tasks = []
    for p in posts:
        item = _new_item(tenant, p)
        tasks.append(asyncio.create_task(process(tenant, item)))
        await asyncio.sleep(stagger)
    await asyncio.gather(*tasks)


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
            "industries": {k: v["label"] for k, v in PRESETS.items()}}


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


@app.get("/api/t/{tenant_id}/status")
def tenant_status(tenant: dict = Depends(current_tenant)):
    sc = socialcrawl.configured(db.get_source(tenant["id"], "socialcrawl"))
    return {"socialcrawl_sources": sc, "socialcrawl_ready": socialcrawl.enabled() and bool(sc),
            "meta_live": meta.enabled() and tenant["id"] == META_TENANT,
            "has_replay": bool(tenants.replay_path(tenant["id"])),
            "usage_today": db.usage_totals(tenant["id"], time.strftime("%Y-%m-%d", time.gmtime())),
            "usage_total": db.usage_totals(tenant["id"])}


class SocialCrawlSource(BaseModel):
    x_handle: str = ""
    facebook_page: str = ""
    linkedin_company: str = ""


@app.put("/api/t/{tenant_id}/sources/socialcrawl")
def set_socialcrawl_source(body: SocialCrawlSource, tenant: dict = Depends(current_tenant)):
    cfg = {k: v.strip() for k, v in body.model_dump().items() if v.strip()}
    db.save_source(tenant["id"], "socialcrawl", cfg)
    db.audit(tenant["id"], OPERATOR, "source_updated", "socialcrawl: " + json.dumps(cfg))
    return cfg


@app.post("/api/t/{tenant_id}/ingest/socialcrawl")
async def ingest_socialcrawl(bg: BackgroundTasks, platforms: Optional[str] = None,
                             tenant: dict = Depends(current_tenant)):
    """Pull new real public posts/comments (read-only) and run them through the agents."""
    tid = tenant["id"]
    cfg = db.get_source(tid, "socialcrawl")
    try:
        res = await socialcrawl.pull(cfg, platforms.split(",") if platforms else None,
                                     is_seen=lambda key: bool(db.seen_source_keys(tid, [key])))
    except socialcrawl.SocialCrawlError as e:
        raise HTTPException(400, str(e))
    if res["config"] != cfg:
        db.save_source(tid, "socialcrawl", res["config"])  # keep resolved ids, so the next pull skips the lookup
    db.add_usage(tid, "socialcrawl_credits", res["credits"])
    db.audit(tid, OPERATOR, "socialcrawl_pull", f"{len(res['items'])} new, {res['credits']} credits; " + "; ".join(res["notes"]))
    bg.add_task(_process_many, tenant, res["items"], 0.3)
    return {"queued": len(res["items"]), "notes": res["notes"], "credits": res["credits"]}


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
    bg.add_task(_process_many, tenant, posts, stagger)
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
    item = _new_item(tenant, p.model_dump())
    bg.add_task(process, tenant, item)
    return {"id": item["id"]}


class Approval(BaseModel):
    reply: Optional[str] = None


def _get(tenant: dict, item_id: str) -> dict:
    item = db.get_item(tenant["id"], item_id)
    if not item:
        raise HTTPException(404, "Unknown item")
    return item


def _human(tenant: dict, item: dict, action: str, detail: str):
    _log(item)("human", detail)
    db.audit(tenant["id"], OPERATOR, action, detail, item["id"])


@app.post("/api/t/{tenant_id}/items/{item_id}/approve")
async def approve(item_id: str, body: Approval, tenant: dict = Depends(current_tenant)):
    item = _get(tenant, item_id)
    reply = body.reply if body.reply is not None else (item["result"] or {}).get("final_reply", "")
    edited = body.reply is not None and body.reply != (item["result"] or {}).get("final_reply")
    _human(tenant, item, "approve", "Approved" + (" with edits" if edited else ""))
    await _publish(item, reply)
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
        item = _new_item(tenant, post)
        bg.add_task(process, tenant, item)
    return {"ok": True}
