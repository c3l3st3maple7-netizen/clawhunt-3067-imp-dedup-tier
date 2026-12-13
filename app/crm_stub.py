"""CRM ports used by the dedup rule: DB-backed query and issue writer."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.dedup import CompanyRow
from app.models import Company


class DbCompanyQuery:
    """Reads the CRM companies of one org; S2-CRM replaces this class with its client.

    Every read is scoped by the org passed in, never by the session's default, so
    one tenant's import can never see another tenant's companies.
    """

    def __init__(self, session: Session, org_id: uuid.UUID) -> None:
        self.session = session
        self.org_id = org_id

    def list_companies(self, org_id: str) -> list[CompanyRow]:
        try:
            scope = uuid.UUID(str(org_id))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"org_id must be a UUID, got {org_id!r}") from exc
        stmt = (
            select(Company)
            .where(Company.org_id == scope, Company.deleted_at.is_(None))
            .order_by(Company.created_at, Company.id)
        )
        return [
            CompanyRow(
                row_no=0,  # the CRM side has no import row number; the id identifies it
                system_id=str(company.id),
                name=company.name,
                uscc=company.uscc,
                phone=company.phone,
                unit_code=company.unit_code,
                industry=company.industry,
                headcount=company.headcount,
                address=company.address,
                joined_on=company.joined_on,
            )
            for company in self.session.scalars(stmt)
        ]
