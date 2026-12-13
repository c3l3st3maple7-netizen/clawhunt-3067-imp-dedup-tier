# Adversarial QA — S2-IMP-014 (third-party review pass)

Scope: `app/`, `tests/`, `scripts/`, `data/` reviewed as an outside reviewer against the
ticket text, then executed on a dedicated PostgreSQL 16.4 cluster (TCP + SCRAM, port 55802).
Every defect below was reproduced before the fix and is covered by a regression test after it.

Legend — Critical: wrong import decision or AC violation · High: data loss/isolation/wrong
output · Medium: robustness/spec deviation · Low: delivery/ops.

| # | Sev | Defect found | Reproduction | Fix | Regression test |
|---|---|---|---|---|---|
| D01 | Critical | A tier-3 suspect attached to a USCC-confirmed pair was merged into one cluster whose group `action` was `update`, so the suspect would have been auto-linked — AC2 violated through transitive union-find. | rows (1,2) same USCC + row 3 similar name sharing row 2's phone → group tier 1, action `update`, all three members. | Per-member decision: minimax tier from `suggested_master`; tier-3-only members are `manual`; group action is `update` only if every member is `update`. | `test_ac2_tier3_member_is_not_pulled_into_an_update_by_transitive_grouping` |
| D02 | High | `DUP_SUSPECT` issues were written for **every** source member of a group, so a row confirmed by credit code was flagged "tier-3 suspect". | same repro as D01: issues on rows 1 and 2. | Issues come from each member's own decision path codes; only the suspect row gets `DUP_SUSPECT`. | same test (`[3]` is the only issue row) |
| D03 | High | Two CRM companies that duplicate each other produced a group with `action=update` and no import row. | `find_company_duplicates([], [crm A, crm B with same USCC])` → tier 1, update. | An edge requires at least one import row; CRM-internal duplicates stay the CRM's concern. | `test_crm_internal_duplicates_never_produce_an_update` |
| D04 | High | Same `match_key`, two different **valid** codes and a shared phone produced no group at all, although the ticket's tier-3 rule (similarity ≥0.85 + same phone/unit) applies. | rows "同名牌有限公司" ×2 with two valid USCCs and one phone → `groups: []`. | Tier 3 no longer requires the keys to differ; pairs already resolved as tier 1/2 are skipped, everything else is a human conflict. | `test_same_key_but_both_valid_uscc_different_is_not_tier2` |
| D05 | High | Persistence deviated from the ticket: table named `imp_issue` instead of `import_issue`, and `import_issue` lacked `site_id`/`created_by` required by the project convention. | inspect schema. | Renamed to `import_batch`/`import_issue`, added `site_id`, `created_by`, `onupdate` timestamps. | `test_schema_follows_the_project_convention` |
| D06 | High | Tenant isolation gaps: a batch id of another org could be reused by `POST`, another org's issues could be listed by `GET`, and `DbCompanyQuery` filtered by its constructor org instead of the `org_id` it was asked for. | insert a batch with a foreign `org_id` → `POST` 200, `GET` returned items. | Org check on batch read/write (404), `org_id` argument drives the CRM query, non-UUID rejected. | `test_api_cannot_touch_another_orgs_batch`, `test_crm_port_is_org_scoped`, `test_crm_port_rejects_a_non_uuid_org` |
| D07 | Medium | Re-posting the same `batch_id` appended a second set of issues; the review page would show duplicated findings. | post the same batch twice → 4 active issue rows. | Batch row is locked (`FOR UPDATE`), previous issues are soft-deleted before the new ones are written in the same transaction. | `test_api_reposting_a_batch_replaces_its_issues` |
| D08 | Medium | The API read `IMPORT_DEDUP_AUTO_TIER2` with `== "true"` only, while the rule accepted `1/yes/on`; the same import could be auto-linked in one entry point and not the other. | set the variable to `1` via the API → manual. | One shared `auto_tier2_from_env()` used by both, read once per request. | `test_tier2_switch_reads_the_documented_env_values` (5 values), `test_tier2_switch_defaults_to_off` |
| D09 | Medium | Tier 3 missed the same phone written with different formatting (spaces, `+86`, dashes), so real suspects were dropped. | `138-0000-3333` vs `+86 138 00003333` → no group. | `normalize_phone` (digits, country code/trunk zero) and `normalize_unit_code` (upper-case alphanumerics) before matching. | `test_tier3_matches_formatted_phone_numbers`, `test_phone_and_unit_code_normalization` |
| D10 | Medium | `match_key` suffix stripping depended on tuple order: `XX集团有限公司` → `xx集团` while `XX集团` → `xx`, so the same company normalized to two keys. | `match_key("北辰集团有限公司") != match_key("北辰集团")`. | Suffixes are applied longest-first; a name that is only a legal suffix normalizes to an empty key (no evidence). | `test_match_key_normalizes_group_suffix_consistently` |
| D11 | Medium | Two empty names scored `similarity = 100`, i.e. "identical", and could be grouped through a shared phone. | `similarity("", "")` → 100.0. | Empty key scores 0. | `test_similarity_does_not_treat_two_empty_names_as_identical`, `test_blank_names_are_never_grouped` |
| D12 | Medium | Request validation did not match the columns (`uscc` accepted 32 chars into `String(18)`, i.e. a 500 on insert), blank names and duplicate `row_no` were accepted. | POST 19-char USCC → 500; POST blank name → 200; two rows with `row_no=1` → one member lost. | Field lengths aligned with the schema, `mode="before"` trimming, blank-name validator, unique `row_no` model validator, all → 422. | `test_api_rejects_an_overlong_uscc`, `test_api_rejects_blank_names`, `test_api_rejects_duplicate_row_numbers`, `test_api_trims_optional_fields_before_validation` |
| D13 | Low | `scripts/test.sh` started PostgreSQL only when the script was executable (`-x`); after a checkout that lost the mode the DB gate was silently skipped. | `chmod -x scripts/pg_start.sh && sh scripts/test.sh`. | `-f` check and `sh scripts/pg_start.sh`. | manual rerun |
| D14 | Low | `scripts/pg_start.sh` required an absolute workspace path for its template cluster, so the public repo could not reproduce the gate. | run outside that path → fail. | `initdb` by default, `PG_TEMPLATE` optional, cluster under `.pg/`, binaries from `pg_config`/`PG_BIN`. | manual rerun |
| D15 | Low | No CI workflow and no pinned dependency set; the gate existed only on the author's machine. | — | `.github/workflows/ci.yml` with a `postgres:16.4` service on Python 3.11 and 3.12, `requirements*.txt`. | CI run (see README/commit) |
| D16 | Low | The issue listing had no bound: a 20 000-row batch could return every row in one response. | — | `limit` (default 200, max 1000) + `offset` + `total`. | `test_api_issue_listing_is_paginated` |
| D17 | Low | `mypy` targeted Python 3.12 while the ticket's floor is 3.11. | — | `python_version = "3.11"`, CI runs both. | CI matrix |
| D18 | Low | The deliverable "虚构测试数据集（含各级重复样例）" was missing (empty `data/`). | `ls data/` → empty. | `data/import_companies.csv` (15 rows) and `data/crm_companies.csv` (3 rows) with tier 1/2/3 samples, loaded by a test. | `test_fictional_dataset_covers_every_tier` |

## Additional checks performed

* Real PostgreSQL 16.4 (`select version()` printed by the gate), TCP + SCRAM, not SQLite.
* Clean virtualenv from `requirements-dev.txt`; ruff, mypy, pytest.
* Boundary cases: similarity exactly 85.0 (included) and 80.0 (rejected); USCC check digit
  and character set; lowercase/whitespace-padded codes; full-width spaces; empty names;
  one-row and zero-row imports; 20 001 rows rejected; 501 rows sharing one phone
  (`MAX_CONTACT_BUCKET`) bounded and fast.
* Idempotency and soft delete: re-run, listing, `deleted_at` filter.
* Perf: 10 000 rows with 1 000 near-duplicate pairs — see `docs/perf-record.txt`.
* `rapidfuzz` parity test (skipped where the wheel is unavailable; the stdlib fallback is
  then used and documented).
