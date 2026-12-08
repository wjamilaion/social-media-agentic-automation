"""Minimal Facebook Page integration (Graph API) for the live demo loop.

Works with a Meta app in development mode on a test Page you admin: no app review needed.
Required permissions on the Page token: pages_manage_engagement, pages_read_user_content,
pages_read_engagement, pages_manage_metadata (to subscribe the app to the Page's `feed` webhook).
"""
from __future__ import annotations

import os

import httpx

GRAPH = f"https://graph.facebook.com/{os.getenv('META_GRAPH_VERSION', 'v23.0')}"
PAGE_ID = os.getenv("META_PAGE_ID", "")
TOKEN = os.getenv("META_PAGE_ACCESS_TOKEN", "")
VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN", "demo-bank-verify")
AUTO_POST = os.getenv("META_AUTO_POST", "0") == "1"


def enabled() -> bool:
    return bool(PAGE_ID and TOKEN)


def parse_feed_webhook(body: dict) -> list[dict]:
    """Extract new comments/visitor posts on the Page from a `feed` webhook payload."""
    posts = []
    for entry in body.get("entry", []):
        for change in entry.get("changes", []):
            v = change.get("value", {})
            if change.get("field") != "feed" or v.get("verb") != "add":
                continue
            if v.get("item") not in ("comment", "post", "status"):
                continue
            sender = v.get("from", {})
            if sender.get("id") == PAGE_ID:  # ignore the Page's own replies
                continue
            text = v.get("message", "")
            if not text:
                continue
            posts.append({
                "platform": "facebook",
                "author": sender.get("name", "Facebook user"),
                "followers": 0,
                "text": text,
                "external_id": v.get("comment_id") or v.get("post_id"),
                "live": True,
            })
    return posts


async def reply(object_id: str, message: str) -> dict:
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{GRAPH}/{object_id}/comments", data={"message": message, "access_token": TOKEN})
        r.raise_for_status()
        return r.json()


async def hide(comment_id: str) -> dict:
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{GRAPH}/{comment_id}", data={"is_hidden": "true", "access_token": TOKEN})
        r.raise_for_status()
        return r.json()
