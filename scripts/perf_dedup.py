"""Performance probe for the 10000-company dedup requirement (ticket S2-IMP-014)."""

from __future__ import annotations

import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.dedup import CompanyRow, find_company_duplicates  # noqa: E402

FIRST = "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥天地人和"
SECOND = "山川江河湖海云岭松柏梅兰竹菊星辰日月风雨雷电霜雪"


def build(count: int = 10000) -> list[CompanyRow]:
    """10% of the rows are near-duplicates that share a phone, so the fuzzy path runs too."""
    rows = []
    base_names: list[tuple[str, str]] = []
    for index in range(1, count + 1):
        name = f"{FIRST[index % len(FIRST)]}{SECOND[(index // 3) % len(SECOND)]}{index % 997:03d}商务咨询有限公司"
        phone = f"139{index % 100000000:08d}"
        if index % 10 == 0 and base_names:
            base_name, base_phone = base_names[index // 10 - 1]
            rows.append(CompanyRow(row_no=index, name=f"{base_name[:-6]}咨询中心有限公司", phone=base_phone,
                                   joined_on=date(2020, 1, 1 + index % 27)))
            continue
        base_names.append((name, phone))
        rows.append(CompanyRow(row_no=index, name=name, phone=phone, joined_on=date(2020, 1, 1 + index % 27)))
    return rows


def main() -> None:
    rows = build()
    started = time.perf_counter()
    result = find_company_duplicates(rows)
    elapsed = time.perf_counter() - started
    line = (f"rows={result.rows} groups={len(result.groups)} pairs_compared={result.pairs_compared} "
            f"elapsed={elapsed:.2f}s threshold=30.00s verdict={'PASS' if elapsed < 30 else 'FAIL'}")
    print(line)
    Path(__file__).resolve().parent.parent.joinpath("docs", "perf-record.txt").write_text(
        "S2-IMP-014 dedup performance\n" + line + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
