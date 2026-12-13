"""Fixtures: real PostgreSQL 16 schema, one org, one committed batch, seeded CRM companies."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

os.environ.setdefault("APP_ENV", "test")

from app.dedup import match_key  # noqa: E402
from app.main import app  # noqa: E402
from app.models import ORG_ID, SITE_ID, Base, Company, ImportBatch, SessionLocal, engine  # noqa: E402

EXISTING_ID = uuid.UUID("9a000000-0000-4000-8000-000000000001")
BATCH_ID = uuid.UUID("9b000000-0000-4000-8000-000000000001")
OTHER_ORG_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
OTHER_SITE_ID = uuid.UUID("44444444-4444-4444-8444-444444444444")


@pytest.fixture(scope="session", autouse=True)
def schema() -> Iterator[None]:
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture(autouse=True)
def clean_config() -> Iterator[None]:
    """No test may inherit IMPORT_DEDUP_AUTO_TIER2 from another test or the shell."""
    previous = os.environ.pop("IMPORT_DEDUP_AUTO_TIER2", None)
    try:
        yield
    finally:
        os.environ.pop("IMPORT_DEDUP_AUTO_TIER2", None)
        if previous is not None:
            os.environ["IMPORT_DEDUP_AUTO_TIER2"] = previous


def seed_company(session: Session, **overrides: object) -> Company:
    values: dict[str, object] = {
        "id": EXISTING_ID,
        "org_id": ORG_ID,
        "site_id": SITE_ID,
        "name": "晨星科技有限公司",
        "uscc": "91310115MA1K35Q232",
        "match_key": match_key("晨星科技有限公司"),
        "phone": "13800001111",
        "unit_code": "F03-A005",
        "industry": "I",
        "headcount": "11-50",
        "joined_on": date(2021, 5, 1),
    }
    values.update(overrides)
    company = Company(**values)
    session.add(company)
    return company


@pytest.fixture()
def session() -> Iterator[Session]:
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    s = SessionLocal()
    s.add(
        ImportBatch(
            id=BATCH_ID,
            org_id=ORG_ID,
            site_id=SITE_ID,
            source_type="member_roster",
            status="committed",
            row_count=3,
        )
    )
    seed_company(s)
    s.commit()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c
