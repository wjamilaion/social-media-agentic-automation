"""A local stand-in for the SocialCrawl API, for testing pulls without spending credits.

Run:  uvicorn scripts.fake_socialcrawl:app --port 8001
Then: SOCIALCRAWL_BASE=http://127.0.0.1:8001/v1 SOCIALCRAWL_API_KEY=anything

It answers the endpoints the connector uses with canned data in SocialCrawl's shape. Each
comments call adds one new comment, so repeated (or scheduled) pulls find something new.
"""
from __future__ import annotations

import itertools
import time

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="Fake SocialCrawl")
_calls = itertools.count(1)
_balance = {"credits": 1000}
COMMENTS = [
    ("Ayesha K.", "My internet has been down since yesterday in DHA Lahore. Complaint number given but no one came."),
    ("Bilal R.", "Great initiative, proud of the team!"),
    ("Hina S.", "Someone called from a WhatsApp number asking me to pay 3,000 for a new connection. Is this real?"),
    ("Usman T.", "Paid for a connection 3 weeks ago, still nothing. Refund my money or I go to PTA. My CNIC is 35202-1234567-1"),
    ("Sara M.", "Shukriya, technician ne aaj hi line theek kar di"),
    ("Kamran A.", "When will fibre reach Bahria Town phase 8?"),
]


def _ok(request: Request, data: dict, credits: int = 5):
    _balance["credits"] -= credits
    return {"success": True, "platform": request.url.path.split("/")[2], "endpoint": request.url.path, "data": data,
            "credits_used": credits, "credits_remaining": _balance["credits"], "request_id": f"fake-{next(_calls)}"}


def _bad_key():
    return JSONResponse({"success": False, "error": {"type": "UNAUTHORIZED", "message": "Missing API key"}}, 401)


def _post(i: int, base: str) -> dict:
    return {"post": {"id": f"p{i}", "url": f"{base}/post/{i}", "published_at": time.time() - i * 3600,
                     "content": {"text": f"Brand announcement #{i}: we are expanding our network."},
                     "author": {"display_name": "Brand"}}}


def _comments(post_url: str) -> list[dict]:
    n = next(_calls)
    out = []
    for k in range(min(n, len(COMMENTS))):
        name, text = COMMENTS[(k + n) % len(COMMENTS)]
        out.append({"comment": {"id": f"{post_url}#c{n}-{k}" if k == 0 else f"{post_url}#c{k}",
                                "text": text, "published_at": time.time(), "flags": {"deleted": False},
                                "author": {"display_name": name}, "ext": {"author_followers": 100 * (k + 1)}}})
    return out


@app.get("/v1/linkedin/company")
def li_company(request: Request, url: str, x_api_key: str = Header("")):
    if not x_api_key:
        return _bad_key()
    if "missing" in url:
        return JSONResponse({"success": False, "error": {"type": "RESOURCE_NOT_FOUND", "message": "Not found"}}, 404)
    return _ok(request, {"author": {"id": "2879538", "display_name": "Fake Company"}})


@app.get("/v1/linkedin/company/posts")
def li_posts(request: Request, company_id: str, x_api_key: str = Header("")):
    if not x_api_key:
        return _bad_key()
    return _ok(request, {"items": [_post(i, "https://www.linkedin.com/feed/update/fake") for i in (1, 2)]})


@app.get("/v1/linkedin/post/comments")
def li_comments(request: Request, url: str, x_api_key: str = Header("")):
    if not x_api_key:
        return _bad_key()
    return _ok(request, {"items": _comments(url)})


@app.get("/v1/twitter/search/mentions")
@app.get("/v1/facebook/search/mentions")
def mentions(request: Request, handle: str, x_api_key: str = Header("")):
    if not x_api_key:
        return _bad_key()
    return _ok(request, {"items": [{"post": {"id": f"m{next(_calls)}", "url": f"https://example.test/m/{next(_calls)}",
                                             "content": {"text": f"@{handle} is the service down in Karachi right now?"},
                                             "author": {"username": "karachi_user"}}}]})


@app.get("/v1/twitter/user/tweets")
@app.get("/v1/facebook/profile/posts")
def own_posts(request: Request, x_api_key: str = Header("")):
    if not x_api_key:
        return _bad_key()
    return _ok(request, {"items": [_post(1, "https://example.test")]})


@app.get("/v1/twitter/tweet/replies")
@app.get("/v1/facebook/post/comments")
def replies(request: Request, url: str, x_api_key: str = Header("")):
    if not x_api_key:
        return _bad_key()
    return _ok(request, {"items": _comments(url)})
