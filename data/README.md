# Fictional dataset (no real company or person data)

`import_companies.csv` — 15 rows of an import file, including every tier:

| rows | what it demonstrates |
|---|---|
| 1, 2 | tier 1: same credit code, different names → one group + `USCC_NAME_CONFLICT` |
| 3, 4 | tier 2: same `match_key`, no credit code → manual unless `IMPORT_DEDUP_AUTO_TIER2` |
| 5, 6 | tier 3: similar names + the same phone |
| 7, 8 | tier 3: similar names + the same unit code |
| 9, 10, 15 | distinct companies, never grouped |
| 11, 12 | master order: the earlier `joined_on` wins |
| 13, 14 | master order: the valid credit code wins |

`crm_companies.csv` — 3 companies already in the CRM; row 1 shares its credit code with
import rows 1 and 2, so the import is matched against the CRM side.

`tests/test_dedup.py::test_fictional_dataset_covers_every_tier` loads both files and asserts
the groups above. Columns map 1:1 to `CompanyRow` (`id` → `system_id` for CRM rows).
