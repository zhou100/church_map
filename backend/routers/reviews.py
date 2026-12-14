"""
Reviews router: signed-in visitor ratings (#160 part 2). Google sign-in is
required to rate (backend.auth). Anonymous after-visit fact check-ins are a
separate table and endpoint; nothing here reads or writes them.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.auth import get_current_user
from backend.db import pool
from backend.db.repository import ChurchRepository, ReviewRepository, UserRepository
from backend.routers.churches import MIN_VISITORS_FOR_AVERAGE

router = APIRouter()

DIM_KEYS = (
    "worship_energy",
    "community_warmth",
    "sermon_depth",
    "childrens_programs",
    "theological_openness",
    "facilities",
)
# One rating per visit: a signed-in visitor rates a church at most once a day.
RATING_INTERVAL_SECONDS = 86400


class ReviewCreate(BaseModel):
    church_id: int
    rating: float = Field(..., ge=1, le=5)
    comment: Optional[str] = Field(None, max_length=1000)
    worship_energy: Optional[float] = Field(None, ge=1, le=5)
    community_warmth: Optional[float] = Field(None, ge=1, le=5)
    sermon_depth: Optional[float] = Field(None, ge=1, le=5)
    childrens_programs: Optional[float] = Field(None, ge=1, le=5)
    theological_openness: Optional[float] = Field(None, ge=1, le=5)
    facilities: Optional[float] = Field(None, ge=1, le=5)


def summarize(reviews: list[dict]) -> dict:
    """Per dimension: how many distinct visitors rated it, and an average only
    from three of them. Below three, each visitor's newest non-null answer is
    returned for the page to show instead; missing dimensions stay missing.
    A review with no user_id is a legacy row and counts as its own visitor."""
    visitors: dict[tuple, dict] = {}
    order: list[tuple] = []
    for index, review in enumerate(reviews):
        user_id = review.get("user_id")
        if user_id is not None:
            key = ("user", user_id)
        else:
            rid = review.get("review_id", review.get("id"))
            key = ("legacy", rid if rid is not None else index)
        values = visitors.get(key)
        if values is None:
            values = {dim: None for dim in DIM_KEYS}
            visitors[key] = values
            order.append(key)
        for dim in DIM_KEYS:
            if values[dim] is None and review.get(dim) is not None:
                values[dim] = review[dim]

    counts, dims, dimension_values = {}, {}, {}
    for dim in DIM_KEYS:
        vals = [visitors[key][dim] for key in order if visitors[key][dim] is not None]
        counts[dim] = len(vals)
        dims[dim] = (
            round(sum(vals) / len(vals), 2)
            if len(vals) >= MIN_VISITORS_FOR_AVERAGE else None
        )
        dimension_values[dim] = vals
    return {
        "dimensions": dims,
        "dimension_counts": counts,
        "dimension_values": dimension_values,
        "visitor_count": len(order),
    }


@router.get("/reviews/{church_id}")
async def get_reviews(church_id: int):
    async with pool.acquire() as con:
        reviews = await ReviewRepository(con).list_by_church(church_id)
    public_reviews = [
        {key: value for key, value in review.items() if key != "user_id"}
        for review in reviews
    ]
    return {**summarize(reviews),
            "min_visitors_for_average": MIN_VISITORS_FOR_AVERAGE,
            "reviews": public_reviews}


@router.post("/reviews", status_code=201)
async def submit_review(
    payload: ReviewCreate,
    user: dict = Depends(get_current_user),
):
    async with pool.acquire() as con:
        if await ChurchRepository(con).get(payload.church_id) is None:
            raise HTTPException(404, "Church not found")
        async with con.transaction():
            user_row = await UserRepository(con).upsert(
                google_id=user["google_id"],
                email=user.get("email", ""),
                name=user["name"],
                avatar_url=user["avatar_url"],
            )
            reviews = ReviewRepository(con)
            if await reviews.rated_since(payload.church_id, user_row["user_id"], RATING_INTERVAL_SECONDS):
                raise HTTPException(429, "You already rated this church today. One rating per visit.")
            review_id = await reviews.insert(
                church_id=payload.church_id,
                rating=payload.rating,
                comment=(payload.comment or "").strip() or None,
                worship_energy=payload.worship_energy,
                community_warmth=payload.community_warmth,
                sermon_depth=payload.sermon_depth,
                childrens_programs=payload.childrens_programs,
                theological_openness=payload.theological_openness,
                facilities=payload.facilities,
                user_id=user_row["user_id"],
                reviewer_name=user["name"],
                reviewer_avatar=user["avatar_url"],
            )
    return {"review_id": review_id}
