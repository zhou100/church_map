"""
Wrong-info reports (#160): a visitor flags a listed fact or the listing
itself. No login and no personal data; a report never edits a church and is
not shown publicly. The owner reads the queue at GET /api/admin/reports and
closes a report with PATCH /api/admin/reports/{id}, both with the crawl admin
token (X-Crawl-Token), never a user token. Closing a report records the
decision only; it does not edit the church either.
"""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.db import pool
from backend.db.repository import REPORT_STATUSES, ChurchReportRepository
from backend.ratelimit import SlidingWindowLimiter, client_key
from backend.routers.admin import require_crawl_token

router = APIRouter()

# Per church, across all visitors: a durable cap counted in the database.
CHURCH_DAILY_CAP = 10
# Per connection, in memory only (backend.ratelimit).
client_limiter = SlidingWindowLimiter(limit=5, window_seconds=3600)

Field_ = Literal["service_time", "address", "phone", "website", "kids_program",
                 "language", "denomination", "listing", "other"]
Reason = Literal["wrong", "out_of_date", "closed_or_moved", "not_a_church", "duplicate", "other"]


class ReportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: Field_
    reason: Reason
    note: Optional[str] = Field(None, max_length=280)
    # Honeypot: a field people never see. A bot that fills it gets a 201 and
    # nothing is stored.
    website: Optional[str] = Field(None, max_length=200)

    @field_validator("note")
    @classmethod
    def _strip(cls, value: Optional[str]) -> Optional[str]:
        return _blank_to_none(value)


def _blank_to_none(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    return value or None


class ReportClose(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["resolved", "dismissed"]
    note: Optional[str] = Field(None, max_length=280)

    @field_validator("note")
    @classmethod
    def _strip(cls, value: Optional[str]) -> Optional[str]:
        return _blank_to_none(value)


def _report_json(row: dict) -> dict:
    closed = row["closed_at"]
    return {**row, "created_at": row["created_at"].isoformat(),
            "closed_at": closed.isoformat() if closed else None}


@router.post("/churches/{church_id}/reports", status_code=201)
async def submit_report(church_id: int, payload: ReportCreate, request: Request):
    if payload.website:
        return {"recorded": True}
    if payload.reason == "other" and payload.field == "other" and not payload.note:
        raise HTTPException(422, "Tell us briefly what is wrong.")
    async with pool.acquire() as con:
        repo = ChurchReportRepository(con)
        if not await repo.church_visible(church_id):
            raise HTTPException(404, "Church not found")
        client_limiter.check(client_key(request))
        async with con.transaction():
            if await repo.count_since(church_id, 86400) >= CHURCH_DAILY_CAP:
                raise HTTPException(429, "This church has had many reports today. Try again tomorrow.",
                                    headers={"Retry-After": "3600"})
            await repo.insert(church_id, payload.field, payload.reason, payload.note)
    return {"recorded": True}


@router.get("/admin/reports", dependencies=[Depends(require_crawl_token)])
async def list_reports(
    status: str = Query("open"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    if status not in REPORT_STATUSES:
        raise HTTPException(400, f"status must be one of {', '.join(REPORT_STATUSES)}")
    async with pool.acquire() as con:
        repo = ChurchReportRepository(con)
        rows = await repo.list_by_status(status, limit, offset)
        total = await repo.count(status)
    return {
        "status": status,
        "total": total,
        "reports": [_report_json(r) for r in rows],
    }


@router.patch("/admin/reports/{report_id}", dependencies=[Depends(require_crawl_token)])
async def close_report(report_id: int, payload: ReportClose):
    """Mark one open report resolved or dismissed, with an optional short
    reviewer note. A report that is already closed keeps its first decision
    (409) rather than being overwritten."""
    async with pool.acquire() as con:
        repo = ChurchReportRepository(con)
        row = await repo.close(report_id, payload.status, payload.note)
        if row is None:
            current = await repo.status_of(report_id)
            if current is None:
                raise HTTPException(404, "Report not found")
            raise HTTPException(409, f"Report is already {current}")
    return _report_json(row)
