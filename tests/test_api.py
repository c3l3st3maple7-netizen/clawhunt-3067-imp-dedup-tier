"""API and persistence proof on real PostgreSQL (ticket S2-IMP-014)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session

from app.crm_stub import DbCompanyQuery
from app.models import ORG_ID, SITE_ID, ImportBatch, ImportIssue, engine
from tests.conftest import BATCH_ID, EXISTING_ID, OTHER_ORG_ID, OTHER_SITE_ID, seed_company

USCC_A = "91310115MA1K35Q232"
USCC_B = "91110108MA01ABCD2H"
ENDPOINT = "/api/v1/import/company-duplicates"


def post_rows(client: TestClient, rows: list[dict[str, Any]], **extra: object) -> dict[str, Any]:
    response = client.post(ENDPOINT, json={"source_type": "member_roster", "rows": rows, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def test_healthz(client: TestClient) -> None:
    body = client.get("/healthz").json()
    assert body == {"status": "ok", "ticket": "S2-IMP-014"}


def test_api_matches_the_seeded_crm_company_and_persists_the_conflict(
    session: Session, client: TestClient
) -> None:
    body = post_rows(
        client,
        [{"row_no": 1, "name": "晨星数字科技有限公司", "uscc": USCC_A, "phone": "13800001111"}],
    )
    assert body["group_count"] == 1
    group = body["groups"][0]
    assert group["tier"] == 1
    assert group["action"] == "update"
    assert str(EXISTING_ID) in group["members"]
    assert group["member_actions"] == [
        {"member": str(EXISTING_ID), "action": "update"},
        {"member": "row:1", "action": "update"},
    ]
    assert body["issue_count"] == 1

    stored = session.scalars(select(ImportIssue).where(ImportIssue.batch_id == body["batch_id"])).all()
    assert [(issue.row_no, issue.code) for issue in stored] == [(1, "USCC_NAME_CONFLICT")]
    assert stored[0].group_id == group["group_id"]
    assert stored[0].severity == "warning"
    assert stored[0].payload == {"group_id": group["group_id"], "code": "USCC_NAME_CONFLICT"}
    assert stored[0].site_id == SITE_ID


def test_api_persists_tier3_issues_with_group_id(session: Session, client: TestClient) -> None:
    payload = [
        {"row_no": 1, "name": "海川商务咨询有限公司", "phone": "13800003333"},
        {"row_no": 2, "name": "海川商务咨询中心有限公司", "phone": "138-0000-3333"},
    ]
    body = post_rows(client, payload)
    assert body["group_count"] == 1
    group = body["groups"][0]
    batch_id = body["batch_id"]
    stored = session.scalars(select(ImportIssue).where(ImportIssue.batch_id == batch_id)).all()
    assert {issue.code for issue in stored} == {"DUP_SUSPECT"}
    assert {issue.group_id for issue in stored} == {group["group_id"]}
    assert {issue.row_no for issue in stored} == {1, 2}
    assert session.scalar(select(func.count()).select_from(ImportIssue)) == len(stored)
    listing = client.get(f"/api/v1/import/batches/{batch_id}/issues").json()
    assert [item["code"] for item in listing["items"]] == ["DUP_SUSPECT", "DUP_SUSPECT"]
    assert [item["row_no"] for item in listing["items"]] == [1, 2]


def test_api_reposting_a_batch_replaces_its_issues(session: Session, client: TestClient) -> None:
    payload = [
        {"row_no": 1, "name": "海川商务咨询有限公司", "phone": "13800003333"},
        {"row_no": 2, "name": "海川商务咨询中心有限公司", "phone": "13800003333"},
    ]
    first = post_rows(client, payload, batch_id=str(BATCH_ID))
    assert first["batch_id"] == str(BATCH_ID)
    second = post_rows(client, payload, batch_id=str(BATCH_ID))
    assert second["batch_id"] == str(BATCH_ID)

    active = session.scalars(
        select(ImportIssue).where(ImportIssue.batch_id == BATCH_ID, ImportIssue.deleted_at.is_(None))
    ).all()
    assert len(active) == 2  # not 4: the first run's rows were retired
    total = session.scalar(
        select(func.count()).select_from(ImportIssue).where(ImportIssue.batch_id == BATCH_ID)
    )
    assert total == 4
    listing = client.get(f"/api/v1/import/batches/{BATCH_ID}/issues").json()
    assert len(listing["items"]) == 2
    batch = session.get(ImportBatch, BATCH_ID)
    assert batch is not None and batch.row_count == 2


def test_api_unknown_batch_is_404(client: TestClient) -> None:
    response = client.post(
        ENDPOINT,
        json={"batch_id": "00000000-0000-4000-8000-000000000000", "rows": []},
    )
    assert response.status_code == 404


def test_api_cannot_touch_another_orgs_batch(session: Session, client: TestClient) -> None:
    foreign = ImportBatch(
        id=uuid.uuid4(),
        org_id=OTHER_ORG_ID,
        site_id=OTHER_SITE_ID,
        source_type="member_roster",
        status="committed",
        row_count=0,
    )
    session.add(foreign)
    session.commit()

    posted = client.post(ENDPOINT, json={"batch_id": str(foreign.id), "rows": []})
    assert posted.status_code == 404
    listed = client.get(f"/api/v1/import/batches/{foreign.id}/issues")
    assert listed.status_code == 404


def test_api_unknown_batch_issues_is_404(client: TestClient) -> None:
    response = client.get("/api/v1/import/batches/00000000-0000-4000-8000-000000000000/issues")
    assert response.status_code == 404


def test_api_rejects_blank_names(client: TestClient) -> None:
    response = client.post(ENDPOINT, json={"rows": [{"row_no": 1, "name": "   "}]})
    assert response.status_code == 422
    response = client.post(ENDPOINT, json={"rows": [{"row_no": 1, "name": ""}]})
    assert response.status_code == 422


def test_api_rejects_more_rows_than_the_cap(client: TestClient) -> None:
    rows = [{"row_no": index + 1, "name": "虚构企业"} for index in range(20001)]
    response = client.post(ENDPOINT, json={"rows": rows})
    assert response.status_code == 422


def test_api_accepts_an_empty_batch(client: TestClient) -> None:
    body = post_rows(client, [])
    assert body["rows"] == 0
    assert body["group_count"] == 0
    assert body["issue_count"] == 0


def test_crm_port_is_org_scoped(session: Session) -> None:
    seed_company(
        session,
        id=uuid.uuid4(),
        org_id=OTHER_ORG_ID,
        site_id=OTHER_SITE_ID,
        name="另一个租户有限公司",
        uscc=None,
        match_key="另一个租户",
        phone=None,
        unit_code=None,
    )
    session.commit()
    own = DbCompanyQuery(session, ORG_ID).list_companies(str(ORG_ID))
    other = DbCompanyQuery(session, OTHER_ORG_ID).list_companies(str(OTHER_ORG_ID))
    assert [row.name for row in own] == ["晨星科技有限公司"]
    assert [row.name for row in other] == ["另一个租户有限公司"]
    # asking for another org through the same instance still reads only that org
    assert [row.name for row in DbCompanyQuery(session, ORG_ID).list_companies(str(OTHER_ORG_ID))] == [
        "另一个租户有限公司"
    ]


def test_crm_port_rejects_a_non_uuid_org(session: Session) -> None:
    with pytest.raises(ValueError, match="org_id must be a UUID"):
        DbCompanyQuery(session, ORG_ID).list_companies("not-a-uuid")


def test_schema_follows_the_project_convention(session: Session) -> None:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {"import_batch", "import_issue", "crm_company"} <= tables
    standard = {"id", "org_id", "site_id", "created_at", "created_by", "updated_at", "deleted_at"}
    for table in ("import_batch", "import_issue", "crm_company"):
        columns = {column["name"] for column in inspector.get_columns(table)}
        assert standard <= columns, f"{table} misses {standard - columns}"
    issue_columns = {column["name"] for column in inspector.get_columns("import_issue")}
    assert {"batch_id", "row_no", "severity", "code", "group_id", "payload", "message"} <= issue_columns


def test_api_trims_optional_fields_before_validation(client: TestClient) -> None:
    body = post_rows(
        client,
        [{"row_no": 1, "name": "  甲辰贸易有限公司  ", "uscc": f"  {USCC_A}  ", "phone": " 13800001212 "}],
    )
    assert body["group_count"] == 1  # matches the seeded CRM company through the trimmed code


def test_api_rejects_an_overlong_uscc(client: TestClient) -> None:
    response = client.post(ENDPOINT, json={"rows": [{"row_no": 1, "name": "甲辰贸易有限公司", "uscc": "9" * 19}]})
    assert response.status_code == 422


def test_api_rejects_duplicate_row_numbers(client: TestClient) -> None:
    rows = [
        {"row_no": 1, "name": "甲辰贸易有限公司"},
        {"row_no": 1, "name": "乙巳物流有限公司"},
    ]
    response = client.post(ENDPOINT, json={"rows": rows})
    assert response.status_code == 422


def test_api_issue_listing_is_paginated(client: TestClient) -> None:
    pairs: list[dict[str, object]] = []
    for index in range(3):
        pairs.append({"row_no": 2 * index + 1, "name": f"海川商务咨询{index}有限公司", "phone": f"1380000{index}333"})
        pairs.append({"row_no": 2 * index + 2, "name": f"海川商务咨询{index}中心有限公司", "phone": f"1380000{index}333"})
    body = post_rows(client, pairs)
    assert body["issue_count"] == 6
    batch_id = body["batch_id"]

    first = client.get(f"/api/v1/import/batches/{batch_id}/issues", params={"limit": 2}).json()
    assert first["total"] == 6
    assert len(first["items"]) == 2
    second = client.get(
        f"/api/v1/import/batches/{batch_id}/issues", params={"limit": 2, "offset": 2}
    ).json()
    assert len(second["items"]) == 2
    assert first["items"][0] != second["items"][0]
    capped = client.get(f"/api/v1/import/batches/{batch_id}/issues", params={"limit": 5000})
    assert capped.status_code == 422
