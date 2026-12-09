"""Demo Bank social care MVP: FastAPI backend.

Run: uvicorn app.main:app --reload   (from the project root)
"""
from __future__ import annotations

import asyncio
import itertools
import json
import time
from collections import Counter
from pathlib import Path
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

from . import agents, meta, socialcrawl

ROOT = Path(__file__).resolve().parent.parent
app = FastAPI(title="Demo Bank Social Care Agent")

ITEMS: dict[str, dict] = {}
TICKETS: list[dict] = []
_ids = itertools.count(1)
_ticket_ids = itertools.count(1001)


# --------------------------------------------------------------------------- #
# Processing
# --------------------------------------------------------------------------- #
def _new_item(post: dict) -> dict:
    item_id = f"p{next(_ids)}"
    item = {
        "id": item_id, "received_at": time.time(), "status": "processing",
        "platform": post.get("platform", "facebook"), "author": post.get("author", "Unknown"),
        "followers": int(post.get("followers", 0)), "text": post["text"],
        "external_id": post.get("external_id"), "live": post.get("live", False),
        "trace": [], "result": None, "handled_at": None, "ticket": None, "error": None,
        "sent_reply": None, "hidden": False,
        # set for posts pulled from a read-only source (SocialCrawl): nothing is posted back
        "source": post.get("source"), "source_url": post.get("source_url"),
        "in_reply_to": post.get("in_reply_to"),
    }
    ITEMS[item_id] = item
    return item


def _log(item: dict):
    def log(step: str, detail: str):
        item["trace"].append({"t": round(time.time() - item["received_at"], 2), "step": step, "detail": detail})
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


async def process(item: dict):
    log = _log(item)
    post = {k: item[k] for k in ("platform", "author", "followers", "text", "in_reply_to")}
    try:
        result = await agents.run_pipeline_limited(post, log)
    except Exception as e:  # noqa: BLE001 - any failure goes to a human
        item.update(status="needs_human", error=str(e), handled_at=time.time())
        log("error", f"{type(e).__name__}: {e}. Routed to human queue.")
        return
    item["result"] = result
    tier = result["final_tier"]
    draft = result.get("draft") or {}

    if draft.get("create_ticket"):
        ticket = {
            "id": f"DB-{next(_ticket_ids)}", "item_id": item["id"], "title": draft.get("ticket_title") or result["triage"]["summary"],
            "category": result["triage"]["category"], "tier": tier, "priority": result["triage"]["urgency"],
            "status": "open", "created_at": time.time(),
        }
        TICKETS.append(ticket)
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


async def _process_many(posts: list[dict], stagger: float):
    tasks = []
    for p in posts:
        item = _new_item(p)
        tasks.append(asyncio.create_task(process(item)))
        await asyncio.sleep(stagger)
    await asyncio.gather(*tasks)


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #
@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/status")
def status():
    return {"model": agents.MODEL, "mock_mode": agents.MOCK_MODE,
            "meta_live": meta.enabled(), "meta_auto_post": meta.AUTO_POST,
            "socialcrawl": socialcrawl.enabled(), "socialcrawl_sources": socialcrawl.configured_sources()}


@app.post("/api/ingest/socialcrawl")
async def ingest_socialcrawl(bg: BackgroundTasks, platforms: Optional[str] = None):
    """Pull new real public posts/comments (read-only) and run them through the agents."""
    try:
        posts, notes = await socialcrawl.pull(platforms.split(",") if platforms else None)
    except socialcrawl.SocialCrawlError as e:
        raise HTTPException(400, str(e))
    bg.add_task(_process_many, posts, 0.3)
    return {"queued": len(posts), "notes": notes}


@app.get("/api/items")
def list_items():
    return sorted(ITEMS.values(), key=lambda i: i["received_at"], reverse=True)


@app.post("/api/replay")
async def replay(bg: BackgroundTasks, stagger: float = 0.6):
    posts = json.loads((ROOT / "data" / "replay_posts.json").read_text(encoding="utf-8"))
    bg.add_task(_process_many, posts, stagger)
    return {"queued": len(posts)}


@app.post("/api/reset")
def reset():
    ITEMS.clear()
    TICKETS.clear()
    return {"ok": True}


class SimulatedPost(BaseModel):
    text: str
    author: str = "Live demo user"
    platform: str = "facebook"
    followers: int = 50


@app.post("/api/simulate")
async def simulate(p: SimulatedPost, bg: BackgroundTasks):
    item = _new_item(p.model_dump())
    bg.add_task(process, item)
    return {"id": item["id"]}


class Approval(BaseModel):
    reply: Optional[str] = None


def _get(item_id: str) -> dict:
    if item_id not in ITEMS:
        raise HTTPException(404, "Unknown item")
    return ITEMS[item_id]


@app.post("/api/items/{item_id}/approve")
async def approve(item_id: str, body: Approval):
    item = _get(item_id)
    reply = body.reply if body.reply is not None else (item["result"] or {}).get("final_reply", "")
    edited = body.reply is not None and body.reply != (item["result"] or {}).get("final_reply")
    _log(item)("human", "Approved" + (" with edits" if edited else ""))
    await _publish(item, reply)
    item["status"] = "sent"
    return item


@app.post("/api/items/{item_id}/escalate")
def escalate(item_id: str):
    item = _get(item_id)
    item["status"] = "escalated"
    _log(item)("human", "Escalated to senior care / crisis team")
    return item


@app.post("/api/items/{item_id}/dismiss")
def dismiss(item_id: str):
    item = _get(item_id)
    item["status"] = "dismissed"
    _log(item)("human", "Dismissed, no reply")
    return item


@app.get("/api/tickets")
def tickets():
    return list(reversed(TICKETS))


@app.get("/api/insights")
def insights():
    done = [i for i in ITEMS.values() if i["result"]]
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
        "total": len(ITEMS), "processed": len(done),
        "processing": sum(1 for i in ITEMS.values() if i["status"] == "processing"),
        "auto_handled_pct": round(100 * len(auto) / len(actionable)) if actionable else 0,
        "avg_seconds": round(sum(times) / len(times), 1) if times else 0,
        "awaiting_approval": sum(1 for i in ITEMS.values() if i["status"] == "awaiting_approval"),
        "escalated": sum(1 for i in ITEMS.values() if i["status"] == "escalated"),
        "compliance_rewrites": blocked, "tickets": len(TICKETS),
        "tiers": dict(tiers), "top_categories": cats.most_common(6),
        "sentiment": dict(sentiment), "languages": dict(langs), "risk_flags": flags.most_common(6),
    }


# --------------------------------------------------------------------------- #
# Meta webhook (live Facebook Page loop)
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
    body = await request.json()
    for post in meta.parse_feed_webhook(body):
        item = _new_item(post)
        bg.add_task(process, item)
    return {"ok": True}
