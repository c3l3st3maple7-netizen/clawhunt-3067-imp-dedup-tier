"""HTTP surface for the company dedup run (ticket S2-IMP-014).

`POST /api/v1/import/company-duplicates` runs the three-tier rule over the posted
rows plus the org's CRM companies and writes the review rows in the same
transaction. Re-posting the same batch id is idempotent: the previous issue rows
of that batch are soft-deleted and replaced.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.crm_stub import DbCompanyQuery
from app.dedup import (
    CompanyRow,
    DuplicateGroup,
    auto_tier2_from_env,
    find_company_duplicates,
    persist_issues,
)
from app.models import ORG_ID, SITE_ID, ImportBatch, ImportIssue, SessionLocal

MAX_ROWS = 20000
MAX_PAGE = 1000
DEFAULT_PAGE = 200


class CompanyIn(BaseModel):
    row_no: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=200)
    uscc: str | None = Field(default=None, max_length=18)
    phone: str | None = Field(default=None, max_length=20)
    unit_code: str | None = Field(default=None, max_length=20)
    industry: str | None = Field(default=None, max_length=60)
    headcount: str | None = Field(default=None, max_length=20)
    address: str | None = Field(default=None, max_length=300)
    joined_on: date | None = None

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned

    @field_validator("uscc", "phone", "unit_code", "industry", "headcount", "address", mode="before")
    @classmethod
    def _trim_optional_text(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class DedupIn(BaseModel):
    batch_id: uuid.UUID | None = None
    source_type: str = Field(default="member_roster", max_length=40)
    rows: list[CompanyIn] = Field(default_factory=list, max_length=MAX_ROWS)

    @model_validator(mode="after")
    def _row_numbers_unique(self) -> DedupIn:
        seen: set[int] = set()
        for row in self.rows:
            if row.row_no in seen:
                raise ValueError(f"duplicate row_no: {row.row_no}")
            seen.add(row.row_no)
        return self


def get_session() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _group_body(group: DuplicateGroup) -> dict[str, Any]:
    return {
        "group_id": group.group_id,
        "tier": group.tier,
        "score": group.score,
        "reason": group.reason,
        "members": list(group.members),
        "suggested_master": group.suggested_master,
        "action": group.action,
        "codes": list(group.codes),
        "member_actions": [
            {"member": member, "action": action} for member, action in group.member_actions
        ],
    }


def create_app() -> FastAPI:
    app = FastAPI(
        title="S2-IMP-014 company dedup",
        version="1.0.0",
        description="Three-tier member-company dedup with human-review groups (ticket S2-IMP-014).",
    )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "ticket": "S2-IMP-014"}

    @app.post("/api/v1/import/company-duplicates")
    def dedup(payload: DedupIn, session: Session = Depends(get_session)) -> dict[str, Any]:
        auto_tier2 = auto_tier2_from_env()
        try:
            batch = None
            if payload.batch_id is not None:
                # Row lock: two retries of the same batch serialise instead of
                # interleaving their issue rows.
                batch = session.get(ImportBatch, payload.batch_id, with_for_update=True)
                if batch is None or batch.org_id != ORG_ID or batch.deleted_at is not None:
                    raise HTTPException(status_code=404, detail="batch_not_found")
                # Idempotent re-run: retire the previous findings of this batch.
                session.execute(
                    update(ImportIssue)
                    .where(ImportIssue.batch_id == batch.id, ImportIssue.deleted_at.is_(None))
                    .values(deleted_at=func.now())
                )
                batch.row_count = len(payload.rows)
                batch.source_type = payload.source_type
            else:
                batch = ImportBatch(
                    org_id=ORG_ID,
                    site_id=SITE_ID,
                    source_type=payload.source_type,
                    status="committed",
                    row_count=len(payload.rows),
                )
                session.add(batch)
            session.flush()

            source = [CompanyRow(**row.model_dump()) for row in payload.rows]
            existing = DbCompanyQuery(session, ORG_ID).list_companies(str(ORG_ID))
            result = find_company_duplicates(source, existing, auto_tier2=auto_tier2)
            persist_issues(
                session,
                batch.id,
                batch.org_id,
                result.issues,
                site_id=batch.site_id,
                created_by=None,
            )
            session.commit()
        except HTTPException:
            session.rollback()
            raise
        except Exception:
            session.rollback()
            raise
        return {
            "batch_id": str(batch.id),
            "rows": result.rows,
            "group_count": len(result.groups),
            "groups": [_group_body(group) for group in result.groups],
            "issue_count": len(result.issues),
            "pairs_compared": result.pairs_compared,
            "auto_tier2": auto_tier2,
        }

    @app.get("/api/v1/import/batches/{batch_id}/issues")
    def list_issues(
        batch_id: uuid.UUID,
        limit: int = Query(default=DEFAULT_PAGE, ge=1, le=MAX_PAGE),
        offset: int = Query(default=0, ge=0),
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        batch = session.get(ImportBatch, batch_id)
        if batch is None or batch.org_id != ORG_ID or batch.deleted_at is not None:
            raise HTTPException(status_code=404, detail="batch_not_found")
        conditions = (
            ImportIssue.batch_id == batch_id,
            ImportIssue.org_id == ORG_ID,
            ImportIssue.deleted_at.is_(None),
        )
        total = session.scalar(select(func.count()).select_from(ImportIssue).where(*conditions)) or 0
        rows = session.scalars(
            select(ImportIssue)
            .where(*conditions)
            .order_by(ImportIssue.row_no, ImportIssue.id)
            .limit(limit)
            .offset(offset)
        ).all()
        return {
            "batch_id": str(batch_id),
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [
                {
                    "row_no": row.row_no,
                    "code": row.code,
                    "group_id": row.group_id,
                    "severity": row.severity,
                    "message": row.message,
                }
                for row in rows
            ],
        }

    return app


app = create_app()
