"""Read-only ingestion of real public posts through SocialCrawl (https://www.socialcrawl.dev).

SocialCrawl is a third-party data API. It can READ public posts and comments on X, Facebook
and LinkedIn, but it cannot post, reply or hide anything. Items pulled from it go through the
full agent pipeline, and their replies are drafted and shown in the dashboard, never posted.

Each tenant has its own accounts (the "socialcrawl" source config):
- x_handle:         mentions of the handle, plus replies under its latest tweets.
- facebook_page:    mentions of the Page, plus comments under its latest posts.
- linkedin_company: comments under the company Page's latest posts (numeric id, slug or Page URL).

The API key is the platform's (SOCIALCRAWL_API_KEY); credits used are counted per tenant.
Every response uses SocialCrawl's unified shape: rows at data.items[i].post or
data.items[i].comment, each with text, author and published_at.
"""
from __future__ import annotations

import asyncio
import os
from typing import Any, Callable, Optional

import httpx

BASE = os.getenv("SOCIALCRAWL_BASE") or "https://www.socialcrawl.dev/v1"  # override only for local testing
API_KEY = os.getenv("SOCIALCRAWL_API_KEY", "")
POSTS_PER_ACCOUNT = int(os.getenv("SOCIALCRAWL_POSTS_PER_ACCOUNT", "2"))  # brand posts to read comments under
MAX_ITEMS_PER_SOURCE = int(os.getenv("SOCIALCRAWL_MAX_ITEMS_PER_SOURCE", "8"))
ACCOUNT_FIELDS = {"x": "x_handle", "facebook": "facebook_page", "linkedin": "linkedin_company"}


def enabled() -> bool:
    return bool(API_KEY)


def configured(cfg: dict) -> dict[str, str]:
    """Platform -> account, for the accounts set in a tenant's config."""
    return {p: cfg[f] for p, f in ACCOUNT_FIELDS.items() if cfg.get(f)}


class SocialCrawlError(RuntimeError):
    pass


def _rows(body: dict, key: str) -> list[dict]:
    return [row[key] for row in (body.get("data") or {}).get("items") or [] if isinstance(row, dict) and row.get(key)]


def _author(obj: dict) -> str:
    a = obj.get("author") or {}
    name = a.get("display_name") or a.get("username") or "Unknown"
    return f"@{a['username']}" if a.get("username") and not a.get("display_name") else name


def _text(obj: Optional[dict]) -> str:
    # posts keep text under content.text, comments directly under text
    obj = obj or {}
    return ((obj.get("content") or {}).get("text") or obj.get("text") or "").strip()


class _Pull:
    """One pull for one tenant: counts credits and skips items seen before."""

    def __init__(self, c: httpx.AsyncClient, is_seen: Callable[[str], bool]):
        self.c, self.is_seen = c, is_seen
        self.credits = 0
        self.keys: set[str] = set()

    async def get(self, path: str, **params: Any) -> dict:
        params = {k: v for k, v in params.items() if v not in (None, "")}
        for attempt in range(3):
            r = await self.c.get(f"{BASE}{path}", params=params)
            if r.status_code in (429, 503) and attempt < 2:
                await asyncio.sleep(min(float(r.headers.get("Retry-After", "2")), 10))
                continue
            try:
                body = r.json()
            except ValueError:
                raise SocialCrawlError(f"{path}: HTTP {r.status_code}, not JSON")
            self.credits += int(body.get("credits_used") or 0)
            if not body.get("success", r.is_success):
                err = body.get("error") or {}
                raise SocialCrawlError(f"{path}: {err.get('type') or r.status_code}: {err.get('message') or ''}".strip())
            return body
        raise SocialCrawlError(f"{path}: still rate limited")

    def to_item(self, obj: dict, platform: str, kind: str, parent: Optional[dict] = None) -> Optional[dict]:
        text = _text(obj)
        if not text or (obj.get("flags") or {}).get("deleted"):
            return None
        key = f"{platform}:{obj.get('url') or obj.get('id') or text[:80]}"
        if key in self.keys or self.is_seen(key):
            return None
        self.keys.add(key)
        return {
            "platform": platform,
            "author": _author(obj),
            "followers": int((obj.get("ext") or {}).get("author_followers") or 0),
            "text": text,
            "external_id": None,  # read-only source: nothing is ever posted back
            "live": False,
            "source": "socialcrawl",
            "source_key": key,
            "source_kind": kind,
            "source_url": obj.get("url") or (parent or {}).get("url"),
            "published_at": obj.get("published_at"),
            "in_reply_to": _text(parent)[:300] if parent else None,
        }

    async def comments_under(self, platform, posts_path, posts_params, comments_path, comments_params) -> list[dict]:
        posts = _rows(await self.get(posts_path, **posts_params), "post")[:POSTS_PER_ACCOUNT]
        out: list[dict] = []
        for p in posts:
            if not p.get("url"):
                continue
            for cm in _rows(await self.get(comments_path, url=p["url"], **comments_params), "comment"):
                item = self.to_item(cm, platform, "comment", parent=p)
                if item:
                    out.append(item)
                if len(out) >= MAX_ITEMS_PER_SOURCE:
                    return out
        return out

    async def mentions(self, platform, path, **params) -> list[dict]:
        out = []
        for p in _rows(await self.get(path, **params), "post"):
            item = self.to_item(p, platform, "mention")
            if item:
                out.append(item)
            if len(out) >= MAX_ITEMS_PER_SOURCE:
                break
        return out

    async def linkedin_company_id(self, ref: str) -> str:
        """Company posts take only a numeric id; resolve a slug or Page URL (costs a lookup)."""
        ref = ref.strip()
        if ref.isdigit():
            return ref
        url = ref if ref.startswith("http") else f"https://www.linkedin.com/company/{ref.strip('/')}/"
        author = ((await self.get("/linkedin/company", url=url)).get("data") or {}).get("author") or {}
        if not author.get("id"):
            raise SocialCrawlError(f"LinkedIn company {ref!r} not found")
        return str(author["id"])


async def pull(cfg: dict, platforms: Optional[list[str]] = None,
               is_seen: Callable[[str], bool] = lambda key: False, api_key: Optional[str] = None) -> dict:
    """Fetch new public posts/comments for one tenant's accounts.

    Returns {"items", "notes" (one line per source), "credits", "config" (cfg with any
    resolved ids filled in, to save back so the next pull skips the lookup)}.
    """
    api_key = api_key or API_KEY
    if not api_key:
        raise SocialCrawlError("No SocialCrawl API key: set SOCIALCRAWL_API_KEY or the tenant's own key")
    accounts = configured(cfg)
    want = [p for p in (platforms or list(ACCOUNT_FIELDS)) if p in accounts]
    if not want:
        raise SocialCrawlError("No accounts configured for the requested platforms")
    cfg = {k: v for k, v in cfg.items() if k != "api_key_enc"}

    async with httpx.AsyncClient(timeout=60, headers={"x-api-key": api_key}) as c:
        run = _Pull(c, is_seen)

        async def linkedin() -> list[dict]:
            cid = await run.linkedin_company_id(cfg["linkedin_company"])
            cfg["linkedin_company"] = cid
            return await run.comments_under("linkedin", "/linkedin/company/posts", {"company_id": cid, "sort_by": "recent"},
                                            "/linkedin/post/comments", {"sort_order": "recent"})

        jobs: dict[str, Any] = {}
        if "x" in want:
            h = cfg["x_handle"].lstrip("@")
            jobs["X mentions"] = run.mentions("x", "/twitter/search/mentions", handle=h)
            jobs["X replies"] = run.comments_under("x", "/twitter/user/tweets", {"handle": h},
                                                   "/twitter/tweet/replies", {"sort": "latest"})
        if "facebook" in want:
            page = cfg["facebook_page"]
            page_url = page if page.startswith("http") else f"https://www.facebook.com/{page}"
            jobs["Facebook mentions"] = run.mentions("facebook", "/facebook/search/mentions", handle=page)
            jobs["Facebook comments"] = run.comments_under("facebook", "/facebook/profile/posts", {"url": page_url},
                                                           "/facebook/post/comments", {})
        if "linkedin" in want:
            jobs["LinkedIn comments"] = linkedin()
        results = await asyncio.gather(*jobs.values(), return_exceptions=True)

    items, notes = [], []
    for name, res in zip(jobs, results):
        if isinstance(res, Exception):
            notes.append(f"{name}: failed ({res})")
        else:
            items.extend(res)
            notes.append(f"{name}: {len(res)} new")
    return {"items": items, "notes": notes, "credits": run.credits, "config": cfg}


def failed_everywhere(notes: list[str]) -> bool:
    return bool(notes) and all(": failed (" in n for n in notes)
