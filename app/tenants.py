"""Tenant profiles: seeding from tenants/<id>/ and validation.

A tenant folder holds tenant.json (brand settings and connected accounts), policy.md,
knowledge_base.md and, optionally, replay.json (sample posts for a demo replay).
Seeding only adds tenants that are not in the database yet, so edits made through the
API are kept across restarts. Set SEED_OVERWRITE=1 to reload them from the files.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from . import db
from .presets import PRESETS

TENANTS_DIR = db.ROOT / "tenants"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")


class TenantProfile(BaseModel):
    id: str
    name: str = Field(min_length=1, max_length=80)
    short_name: str = Field(default="", max_length=3)
    industry: str = "generic"
    description: str = ""
    languages: str = "English"
    sign_off: str = ""
    sign_off_urdu: str = ""
    color: str = "#0b5d4b"
    ticket_prefix: str = Field(default="TK", max_length=6)
    high_reach_followers: int = 20000
    placeholder: str = ""
    examples: list[tuple[str, str]] = []
    policy: str = ""
    knowledge_base: str = ""
    has_replay: bool = False
    plan: str = "trial"
    daily_claude_calls_limit: int = Field(default=0, ge=0)
    daily_socialcrawl_credits_limit: int = Field(default=0, ge=0)

    @field_validator("plan")
    @classmethod
    def _plan(cls, v: str) -> str:
        from .plans import PLANS
        if v not in PLANS:
            raise ValueError(f"plan must be one of {', '.join(PLANS)}")
        return v

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError("id must be 2-40 lowercase letters, digits or dashes")
        return v

    @field_validator("industry")
    @classmethod
    def _industry(cls, v: str) -> str:
        if v not in PRESETS:
            raise ValueError(f"industry must be one of {', '.join(PRESETS)}")
        return v

    @field_validator("color")
    @classmethod
    def _color(cls, v: str) -> str:
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", v):
            raise ValueError("color must be a hex colour like #0b5d4b")
        return v


def replay_path(tenant_id: str) -> Optional[Path]:
    p = TENANTS_DIR / tenant_id / "replay.json"
    return p if ID_RE.match(tenant_id) and p.is_file() else None


def _load_folder(folder: Path) -> tuple[TenantProfile, dict]:
    raw = json.loads((folder / "tenant.json").read_text(encoding="utf-8"))
    sources = raw.pop("sources", {}) or {}
    for field, fname in (("policy", "policy.md"), ("knowledge_base", "knowledge_base.md")):
        f = folder / fname
        if f.is_file():
            raw[field] = f.read_text(encoding="utf-8")
    raw["has_replay"] = (folder / "replay.json").is_file()
    return TenantProfile(**raw), sources


def seed() -> list[str]:
    overwrite = os.getenv("SEED_OVERWRITE", "0") == "1"
    added = []
    if not TENANTS_DIR.is_dir():
        return added
    for folder in sorted(p for p in TENANTS_DIR.iterdir() if (p / "tenant.json").is_file()):
        profile, sources = _load_folder(folder)
        if db.get_tenant(profile.id) and not overwrite:
            continue
        db.save_tenant(profile.model_dump())
        for kind, cfg in sources.items():
            db.save_source(profile.id, kind, cfg)
        db.audit(profile.id, "system", "tenant_seeded", f"Loaded from tenants/{folder.name}")
        added.append(profile.id)
    return added
