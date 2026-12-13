# S2-IMP-014 · 会员企业三级查重与疑似重复分组 (find_company_duplicates)

Member-company deduplication for the import pipeline of the member-space platform:
within-file dedup **and** dedup against the companies already in the CRM. Tier 1/2 groups
can be linked as `update`; every tier-3 group is a human decision and is never auto-merged.
The rule runs on real PostgreSQL 16 and the CRM side is a port with a DB-backed stub.

> 【概要】`find_company_duplicates` 同时对导入文件内部以及导入数据与 CRM 已有企业做查重：
> 信用代码相同 → 同一企业（confidence 1.0，update，名称 match_key 不同记 warning
> `USCC_NAME_CONFLICT`）；match_key 相同且至少一方无信用代码 → 很可能重复（0.9，是否自动
> 关联由 `IMPORT_DEDUP_AUTO_TIER2` 决定，默认 false=人工）；match_key 相似度 ≥0.85 且电话或
> 工位号相同 → 疑似重复（必须人工裁决，绝不自动合并）。结果写入 `import_issue`
> （warning `DUP_SUSPECT`，带 `group_id`）供人工裁决页使用。

## Acceptance criteria → mechanism → test

| # | 验收标准 (原文) | 机制 | 测试函数 |
|---|---|---|---|
| 1 | 信用代码相同但名称不同的两行被分到同一组且出现 USCC_NAME_CONFLICT | `uscc_key()` 归一化后同桶成对；`match_key` 不同则给该对加 `USCC_NAME_CONFLICT`，按成员写入 `import_issue` | `test_ac1_same_uscc_different_names_share_a_group_and_raise_uscc_name_conflict`, `test_api_matches_the_seeded_crm_company_and_persists_the_conflict` |
| 2 | 第三级疑似重复不会被自动关联为 update | 每个成员按到 master 的 minimax 路径定 action；tier 3 恒为 `manual`，并带 `DUP_SUSPECT`（含传递合并场景） | `test_ac2_tier3_suspects_are_never_linked_as_update`, `test_ac2_tier3_member_is_not_pulled_into_an_update_by_transitive_grouping`, `test_api_persists_tier3_issues_with_group_id` |
| 3 | suggested_master 选择顺序符合三条规则 | 有效信用代码 → 非空字段数多 → 入会日期早（并列时 CRM 企业优先，再按行号） | `test_ac3_master_prefers_a_valid_uscc_over_a_richer_row`, `test_ac3_master_prefers_the_row_with_more_non_empty_fields`, `test_ac3_master_falls_back_to_the_earlier_joined_on`, `test_ac3_master_prefers_the_crm_record_on_a_full_tie` |
| 4 | 10000 家虚构企业查重耗时不超过 30 秒（README 附耗时记录） | `match_key` 前 2 字 + 信用代码 + 联系方式分桶，不做两两全量比较 | `test_ac4_ten_thousand_companies_complete_within_thirty_seconds`, `scripts/perf_dedup.py` → `docs/perf-record.txt` |

## Quickstart

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt

# full gate: PostgreSQL 16.4 (TCP + SCRAM) → ruff → pytest → mypy → stop
sh scripts/test.sh

# API (needs a running PostgreSQL; DATABASE_URL from the environment)
uvicorn app.main:app --port 8000
curl -s localhost:8000/healthz
python3 scripts/perf_dedup.py          # writes docs/perf-record.txt
```

With an existing PostgreSQL 16 (the CI path):

```sh
export DATABASE_URL=postgresql+psycopg://postgres:poc_local_pw@127.0.0.1:5432/qa_3067_gate_d
SKIP_PG=1 sh scripts/test.sh
```

`scripts/pg_start.sh` boots a throwaway cluster under `.pg/` (port 55802, SCRAM password
auth). It uses `pg_config` to find the binaries, or `PG_BIN`/`PG_HOME`; `PG_TEMPLATE` can
point at an already initialised 16.x data directory to skip `initdb`.

## How the rule works

```
        same valid GB 32100 code? ──yes──▶ tier 1  score 1.0  action update  (+USCC_NAME_CONFLICT if keys differ)
                 │no
        same match_key, ≥1 side uncoded? ──yes──▶ tier 2  score 0.9  update if IMPORT_DEDUP_AUTO_TIER2 else manual
                 │no
        key similarity ≥85 and same phone/unit code? ──yes──▶ tier 3  manual only  DUP_SUSPECT
```

* `match_key`: brackets (`（北京）`), punctuation, whitespace, case and one legal-entity
  suffix removed, longest suffix first (`集团有限公司` before `有限公司`).
* `similarity`: `2*M/T` (rapidfuzz `fuzz.ratio` when installed, stdlib `difflib` fallback).
  Two empty keys score 0 — an empty name is no evidence.
* Contact values are normalized before comparison: phone → digits (country code / trunk
  zero removed), unit code → upper-case alphanumerics.
* **Per-member decisions.** A group is a review unit; each member carries its own action,
  computed as the minimax path from `suggested_master` (the weakest tier on the best route).
  A tier-3 suspect that hangs off a USCC-confirmed pair stays `manual`; the group's `action`
  is `update` only when every member is `update`.
* Issues are written per affected import row only (`USCC_NAME_CONFLICT` for both sides of a
  conflicting pair, `DUP_SUSPECT` for the suspect member, `DUP_TIER2` when the switch is off).
* Pairs need at least one import row: CRM-internal duplicates never produce an `update`.
* Blocking: `match_key[:2]`, credit code, and the normalized phone/unit code (contact
  buckets above `MAX_CONTACT_BUCKET = 500` rows are skipped; the prefix window still applies).

## Data model (PostgreSQL 16)

`import_batch` (source_type/status/row_count) · `crm_company` (name, uscc, match_key, phone,
unit_code, industry, headcount, address, joined_on) · `import_issue` (batch_id, row_no,
severity, code, message, group_id, JSONB payload). Every table follows the project
convention: `id` UUID, `org_id`, `site_id`, `created_at`, `created_by`, `updated_at`,
`deleted_at` (soft delete). Indexes: `ix_crm_company_org_match_key`, `ix_import_issue_batch_code`.

## API

`POST /api/v1/import/company-duplicates`

```json
{"batch_id": null, "source_type": "member_roster",
 "rows": [{"row_no": 1, "name": "海川商务咨询有限公司", "phone": "13800003333"}]}
```

Response: `batch_id`, `rows`, `group_count`, `issue_count`, `pairs_compared`, `auto_tier2`
and `groups[]` with `group_id, tier, score, reason, members, suggested_master, action,
codes, member_actions[]`. Re-posting an existing `batch_id` is idempotent: the batch row is
locked, its previous issues are soft-deleted, the new ones are written in the same
transaction. A batch of another org is `404`.

`GET /api/v1/import/batches/{batch_id}/issues?limit=200&offset=0` — stored issues with
`group_id` for the review page (`total`, `limit`, `offset`, `items`), org-scoped,
soft-deleted rows excluded.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://postgres:poc_local_pw@127.0.0.1:55802/qa_3067_gate_d` | PostgreSQL 16 DSN (dev default) |
| `IMPORT_DEDUP_AUTO_TIER2` | `false` | tier-2 auto link: `1/true/yes/on` |
| `DEFAULT_ORG_ID` / `DEFAULT_SITE_ID` | demo UUIDs | tenant scope of the PoC |

## Performance

`docs/perf-record.txt` (regenerated by `scripts/perf_dedup.py`): 10000 fictional companies
with 1000 near-duplicate pairs, every row carrying a phone, in well under the 30 s budget.
CI re-runs it and fails if `verdict=PASS` is absent.

## Integration points

* `CrmCompanyQuery` protocol — `InMemoryCompanyQuery` (tests) and `DbCompanyQuery`
  (SQLAlchemy). Replace `DbCompanyQuery` with the S2-CRM client when it exposes
  `GET /companies?org_id=…`; the query must stay org-scoped and exclude soft-deleted rows.
* Membership UI: render one card per `group_id`, show `tier/score/reason`, let the reviewer
  pick the master; `member_actions` already carries the per-row proposal.
* Import writer: `action=update` members link to `suggested_master`; `manual` members wait.

## Deliverables

* `app/dedup.py` — the rule, grouping, per-member decisions, issue records
* `app/crm_stub.py` — CRM query port + DB stub
* `data/import_companies.csv`, `data/crm_companies.csv` — fictional dataset with tier 1/2/3 samples
* `tests/` — 53 pytest tests on real PostgreSQL 16.4 (see `docs/test-results.txt`)
* `scripts/perf_dedup.py` + `docs/perf-record.txt` — performance test and record
* `docs/QA-REPORT.md` — adversarial QA: defects found, fixes, tests
* `.github/workflows/ci.yml` — GitHub Actions, `postgres:16.4` service, Python 3.11 + 3.12

## Notes and limits

* Fictional data only; no client name appears in the repository.
* Tier-3 recall is bounded by the blocking window the ticket prescribes: two names whose
  keys differ inside the first two characters can only be paired through a shared contact
  bucket (prefix blocking alone would miss them).
* The review page groups by `group_id`; a member whose own action is `manual` must not be
  auto-linked even when the rest of the group is `update`.
