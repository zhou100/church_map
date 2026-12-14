"""
After-visit check-ins (#160 part 1): anonymous yes/no answers about the facts
a profile lists. No login and no personal data. Kept apart from signed-in
ratings (/api/reviews) in storage, API and UI, and from verified facts: a
check-in never edits a church or its Verified badge.
"""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from backend.db import pool
from backend.db.repository import CHECKIN_FACTS, VisitCheckinRepository
from backend.ratelimit import SlidingWindowLimiter, client_key

router = APIRouter()

# Per church, across all visitors: a durable cap counted in the database.
CHURCH_DAILY_CAP = 20
# Per connection, in memory only (backend.ratelimit).
client_limiter = SlidingWindowLimiter(limit=5, window_seconds=3600)

Answer = Optional[Literal["yes", "no"]]


class CheckinCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_time: Answer = None
    address: Answer = None
    kids_program: Answer = None
    language: Answer = None
    # Honeypot: a field people never see. A bot that fills it gets a 201 and
    # nothing is stored.
    website: Optional[str] = Field(None, max_length=200)


async def _claims(con, church_id: int) -> dict:
    claims = await VisitCheckinRepository(con).claims(church_id)
    if claims is None:
        raise HTTPException(404, "Church not found")
    return claims


@router.get("/churches/{church_id}/checkins")
async def get_checkins(church_id: int, response: Response):
    async with pool.acquire() as con:
        claims = await _claims(con, church_id)
        facts = await VisitCheckinRepository(con).summary(church_id, claims)
    response.headers["Cache-Control"] = "no-store"
    return {"facts": facts}


@router.post("/churches/{church_id}/checkins", status_code=201)
async def submit_checkin(church_id: int, payload: CheckinCreate, request: Request):
    if payload.website:
        return {"recorded": True}
    answers = {f: getattr(payload, f) == "yes" for f in CHECKIN_FACTS if getattr(payload, f)}
    if not answers:
        raise HTTPException(422, "Answer at least one question.")
    async with pool.acquire() as con:
        claims = await _claims(con, church_id)
        unlisted = [f for f in answers if claims.get(f) is None]
        if unlisted:
            raise HTTPException(422, f"Not listed for this church: {', '.join(unlisted)}")
        client_limiter.check(client_key(request))
        async with con.transaction():
            repo = VisitCheckinRepository(con)
            if await repo.count_since(church_id, 86400) >= CHURCH_DAILY_CAP:
                raise HTTPException(429, "This church has had many check-ins today. Try again tomorrow.",
                                    headers={"Retry-After": "3600"})
            await repo.insert(church_id, answers, claims)
            facts = await repo.summary(church_id, claims)
    return {"recorded": True, "facts": facts}
