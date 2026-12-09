"""Processing shared by the API and the scheduler: run posts through the agents, act on
the result, and pull new posts from a tenant's connected accounts."""
from __future__ import annotations

import asyncio
import time
import uuid
from typing import Optional

from . import agents, db, meta, plans, secrets_store, socialcrawl


# --------------------------------------------------------------------------- #
# Items
# --------------------------------------------------------------------------- #
def new_item(tenant: dict, post: dict) -> dict:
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


def logger(item: dict):
    def log(step: str, detail: str):
        item["trace"].append({"t": round(time.time() - item["received_at"], 2), "step": step, "detail": detail})
        db.save_item(item)
    return log


def _live(item: dict) -> bool:
    return bool(item["live"] and item["external_id"] and meta.enabled() and meta.AUTO_POST)


async def hide_if_flagged(item: dict):
    """Hide a post that exposes sensitive data or comes from a scam account.

    This is protective, not a reply, so it happens at every tier: a T3 impersonation
    post must not stay visible while it waits for a person.
    """
    draft = (item["result"] or {}).get("draft") or {}
    if item["hidden"] or not draft.get("hide_original_post"):
        return
    if item.get("source") == "socialcrawl":
        logger(item)("hide", "Should be hidden, but this is a read-only source: a person must hide it on the platform")
        return
    if _live(item):
        await meta.hide(item["external_id"])
        logger(item)("hide", "Post hidden on Facebook Page")
    else:
        logger(item)("hide", "Post hidden (simulated)")
    item["hidden"] = True


async def publish(item: dict, reply: str):
    """Post the reply on the live channel, if this item came from one."""
    await hide_if_flagged(item)
    if _live(item):
        if reply:
            await meta.reply(item["external_id"], reply)
        logger(item)("publish", "Posted to Facebook Page")
    elif item.get("source") == "socialcrawl":
        logger(item)("publish", "Not posted: read-only source (SocialCrawl). Reply is drafted only")
    else:
        logger(item)("publish", "Simulated post (replay / no live channel)")
    item["sent_reply"] = reply


async def process(tenant: dict, item: dict):
    log = logger(item)
    why = plans.blocked(tenant, "claude_calls", plans.CLAUDE_CALLS_PER_POST)
    if why:
        item.update(status="needs_human", error=f"{why}: not processed by the agents.", handled_at=time.time())
        log("limit", f"{why}. Routed to human queue.")
        return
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
            await hide_if_flagged(item)
        except Exception as e:  # noqa: BLE001 - a failed hide must not stop routing
            log("hide", f"Hide failed: {type(e).__name__}: {e}. A person must hide it.")

    if tier == "IGNORE":
        item["status"] = "ignored"
    elif tier in ("T0", "T1"):
        await publish(item, result["final_reply"])
        item["status"] = "auto_sent"
    elif tier == "T2":
        item["status"] = "awaiting_approval"
    else:
        item["status"] = "escalated"
    item["handled_at"] = time.time()
    db.save_item(item)


async def process_many(tenant: dict, posts: list[dict], stagger: float):
    tasks = []
    for p in posts:
        item = new_item(tenant, p)
        tasks.append(asyncio.create_task(process(tenant, item)))
        await asyncio.sleep(stagger)
    await asyncio.gather(*tasks)


# --------------------------------------------------------------------------- #
# Pulling from connected accounts
# --------------------------------------------------------------------------- #
_background: set[asyncio.Task] = set()


def spawn(coro) -> asyncio.Task:
    """Start a background task and keep a reference so it is not garbage-collected mid-run."""
    t = asyncio.create_task(coro)
    _background.add(t)
    t.add_done_callback(_background.discard)
    return t


class PullRefused(RuntimeError):
    pass


_pull_locks: dict[str, asyncio.Lock] = {}


def socialcrawl_key(tenant_id: str) -> str:
    """The tenant's own SocialCrawl key if it set one, else the platform's."""
    enc = db.get_source(tenant_id, "socialcrawl").get("api_key_enc")
    return secrets_store.decrypt(enc) if enc else socialcrawl.API_KEY


def socialcrawl_ready(tenant_id: str) -> bool:
    return bool(socialcrawl_key(tenant_id)) and bool(socialcrawl.configured(db.get_source(tenant_id, "socialcrawl")))


async def pull_socialcrawl(tenant: dict, actor: str, platforms: Optional[list[str]] = None) -> dict:
    """Pull new posts for one tenant and queue them for the agents. One pull per tenant at a time."""
    tid = tenant["id"]
    lock = _pull_locks.setdefault(tid, asyncio.Lock())
    if lock.locked():
        raise PullRefused("A pull for this tenant is already running")
    async with lock:
        why = plans.blocked(tenant, "socialcrawl_credits", 1)
        if why:
            raise PullRefused(why)
        cfg = db.get_source(tid, "socialcrawl")
        res = await socialcrawl.pull(cfg, platforms, is_seen=lambda key: bool(db.seen_source_keys(tid, [key])),
                                     api_key=socialcrawl_key(tid))
        merged = {**cfg, **res["config"]}  # keeps the encrypted key, which the connector never sees
        if merged != cfg:
            db.save_source(tid, "socialcrawl", merged)  # keep resolved ids, so the next pull skips the lookup
        db.add_usage(tid, "socialcrawl_credits", res["credits"])
        db.audit(tid, actor, "socialcrawl_pull",
                 f"{len(res['items'])} new, {res['credits']} credits; " + "; ".join(res["notes"]))
    spawn(process_many(tenant, res["items"], 0.3))
    return {"queued": len(res["items"]), "notes": res["notes"], "credits": res["credits"]}
