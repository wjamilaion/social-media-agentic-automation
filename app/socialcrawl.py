"""Read-only ingestion of real public posts through SocialCrawl (https://www.socialcrawl.dev).

SocialCrawl is a third-party data API. It can READ public posts and comments on X, Facebook
and LinkedIn, but it cannot post, reply or hide anything. Items pulled from it go through the
full agent pipeline, and their replies are drafted and shown in the dashboard, never posted.

What is pulled, per configured account (all optional):
- X:        mentions of the handle, plus replies under its latest tweets.
- Facebook: mentions of the Page, plus comments under its latest posts.
- LinkedIn: comments under the company Page's latest posts.

Every response uses SocialCrawl's unified shape: rows at data.items[i].post or
data.items[i].comment, each with text, author and published_at.
"""
from __future__ import annotations

import asyncio
import os
from typing import Any, Optional

import httpx

BASE = "https://www.socialcrawl.dev/v1"
API_KEY = os.getenv("SOCIALCRAWL_API_KEY", "")
X_HANDLE = os.getenv("SOCIALCRAWL_X_HANDLE", "").lstrip("@")
FACEBOOK_PAGE = os.getenv("SOCIALCRAWL_FACEBOOK_PAGE", "")      # Page URL or username
LINKEDIN_COMPANY = os.getenv("SOCIALCRAWL_LINKEDIN_COMPANY", "")  # company Page URL, slug or numeric id (best: numeric, saves a lookup)
POSTS_PER_ACCOUNT = int(os.getenv("SOCIALCRAWL_POSTS_PER_ACCOUNT", "2"))  # brand posts to read comments under
MAX_ITEMS_PER_SOURCE = int(os.getenv("SOCIALCRAWL_MAX_ITEMS_PER_SOURCE", "8"))

# Items already pulled in this server run, so a second pull only adds new ones.
_seen: set[str] = set()


def enabled() -> bool:
    return bool(API_KEY)


def configured_sources() -> dict[str, str]:
    return {k: v for k, v in {"x": X_HANDLE, "facebook": FACEBOOK_PAGE, "linkedin": LINKEDIN_COMPANY}.items() if v}


class SocialCrawlError(RuntimeError):
    pass


async def _get(c: httpx.AsyncClient, path: str, **params: Any) -> dict:
    params = {k: v for k, v in params.items() if v not in (None, "")}
    for attempt in range(3):
        r = await c.get(f"{BASE}{path}", params=params)
        if r.status_code in (429, 503) and attempt < 2:
            await asyncio.sleep(min(float(r.headers.get("Retry-After", "2")), 10))
            continue
        try:
            body = r.json()
        except ValueError:
            raise SocialCrawlError(f"{path}: HTTP {r.status_code}, not JSON")
        if not body.get("success", r.is_success):
            err = body.get("error") or {}
            raise SocialCrawlError(f"{path}: {err.get('type') or r.status_code}: {err.get('message') or ''}".strip())
        return body
    raise SocialCrawlError(f"{path}: still rate limited")


def _rows(body: dict, key: str) -> list[dict]:
    return [row[key] for row in (body.get("data") or {}).get("items") or [] if isinstance(row, dict) and row.get(key)]


def _author(obj: dict) -> str:
    a = obj.get("author") or {}
    name = a.get("display_name") or a.get("username") or "Unknown"
    return f"@{a['username']}" if a.get("username") and not a.get("display_name") else name


def _text(obj: dict) -> str:
    # posts keep text under content.text, comments directly under text
    return ((obj.get("content") or {}).get("text") or obj.get("text") or "").strip()


def _to_item(obj: dict, platform: str, kind: str, parent: Optional[dict] = None) -> Optional[dict]:
    text = _text(obj)
    flags = obj.get("flags") or {}
    if not text or flags.get("deleted"):
        return None
    ext = obj.get("ext") or {}
    ref = obj.get("url") or obj.get("id") or text[:80]
    key = f"{platform}:{ref}"
    if key in _seen:
        return None
    _seen.add(key)
    return {
        "platform": platform,
        "author": _author(obj),
        "followers": int(ext.get("author_followers") or 0),
        "text": text,
        "external_id": None,  # read-only source: nothing is ever posted back
        "live": False,
        "source": "socialcrawl",
        "source_kind": kind,
        "source_url": obj.get("url") or (parent or {}).get("url"),
        "published_at": obj.get("published_at"),
        "in_reply_to": _text(parent)[:300] if parent else None,
    }


async def _comments_under(c, platform, posts_path, posts_params, comments_path, comments_params) -> list[dict]:
    posts = _rows(await _get(c, posts_path, **posts_params), "post")[:POSTS_PER_ACCOUNT]
    out: list[dict] = []
    for p in posts:
        if not p.get("url"):
            continue
        for cm in _rows(await _get(c, comments_path, url=p["url"], **comments_params), "comment"):
            item = _to_item(cm, platform, "comment", parent=p)
            if item:
                out.append(item)
            if len(out) >= MAX_ITEMS_PER_SOURCE:
                return out
    return out


async def _mentions(c, platform, path, **params) -> list[dict]:
    out = []
    for p in _rows(await _get(c, path, **params), "post"):
        item = _to_item(p, platform, "mention")
        if item:
            out.append(item)
        if len(out) >= MAX_ITEMS_PER_SOURCE:
            break
    return out


_company_ids: dict[str, str] = {}


async def _linkedin_company_id(c: httpx.AsyncClient, ref: str) -> str:
    """SocialCrawl's company posts take only a numeric id; resolve a slug or Page URL once."""
    ref = ref.strip()
    if ref.isdigit():
        return ref
    if ref not in _company_ids:
        url = ref if ref.startswith("http") else f"https://www.linkedin.com/company/{ref.strip('/')}/"
        author = ((await _get(c, "/linkedin/company", url=url)).get("data") or {}).get("author") or {}
        if not author.get("id"):
            raise SocialCrawlError(f"LinkedIn company {ref!r} not found")
        _company_ids[ref] = str(author["id"])
    return _company_ids[ref]


async def _linkedin_comments(c: httpx.AsyncClient) -> list[dict]:
    cid = await _linkedin_company_id(c, LINKEDIN_COMPANY)
    return await _comments_under(c, "linkedin", "/linkedin/company/posts", {"company_id": cid, "sort_by": "recent"},
                                 "/linkedin/post/comments", {"sort_order": "recent"})


async def pull(platforms: Optional[list[str]] = None) -> tuple[list[dict], list[str]]:
    """Fetch new public posts/comments. Returns (items, per-source notes)."""
    if not enabled():
        raise SocialCrawlError("SOCIALCRAWL_API_KEY is not set")
    want = set(platforms or ["x", "facebook", "linkedin"])
    jobs: dict[str, Any] = {}
    async with httpx.AsyncClient(timeout=60, headers={"x-api-key": API_KEY}) as c:
        if "x" in want and X_HANDLE:
            jobs["X mentions"] = _mentions(c, "x", "/twitter/search/mentions", handle=X_HANDLE)
            jobs["X replies"] = _comments_under(c, "x", "/twitter/user/tweets", {"handle": X_HANDLE},
                                                "/twitter/tweet/replies", {"sort": "latest"})
        if "facebook" in want and FACEBOOK_PAGE:
            page_url = FACEBOOK_PAGE if FACEBOOK_PAGE.startswith("http") else f"https://www.facebook.com/{FACEBOOK_PAGE}"
            jobs["Facebook mentions"] = _mentions(c, "facebook", "/facebook/search/mentions", handle=FACEBOOK_PAGE)
            jobs["Facebook comments"] = _comments_under(c, "facebook", "/facebook/profile/posts", {"url": page_url},
                                                        "/facebook/post/comments", {})
        if "linkedin" in want and LINKEDIN_COMPANY:
            jobs["LinkedIn comments"] = _linkedin_comments(c)
        if not jobs:
            raise SocialCrawlError("No accounts configured for the requested platforms")
        results = await asyncio.gather(*jobs.values(), return_exceptions=True)

    items, notes = [], []
    for name, res in zip(jobs, results):
        if isinstance(res, Exception):
            notes.append(f"{name}: failed ({res})")
        else:
            items.extend(res)
            notes.append(f"{name}: {len(res)} new")
    return items, notes
