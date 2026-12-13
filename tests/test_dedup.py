"""Rule-level proof for the three-tier company dedup rule (ticket S2-IMP-014)."""

from __future__ import annotations

import csv
import time
from datetime import date
from pathlib import Path

import pytest

from app.dedup import (
    MAX_CONTACT_BUCKET,
    CompanyRow,
    find_company_duplicates,
    match_key,
    normalize_phone,
    normalize_unit_code,
    similarity,
    uscc_valid,
)

USCC_A = "91310115MA1K35Q232"
USCC_B = "91110108MA01ABCD2H"
USCC_C = "91320594MA1XY7K411"
USCC_D = "91440300MA5F8N2Q6T"
USCC_E = "91330106MA2AB9T03C"
DATA = Path(__file__).resolve().parent.parent / "data"


def row(n: int, name: str, **kwargs: object) -> CompanyRow:
    return CompanyRow(row_no=n, name=name, **kwargs)  # type: ignore[arg-type]


def crm(ref: str, name: str, **kwargs: object) -> CompanyRow:
    return CompanyRow(row_no=0, name=name, system_id=ref, **kwargs)  # type: ignore[arg-type]


# AC1 -----------------------------------------------------------------------
def test_ac1_same_uscc_different_names_share_a_group_and_raise_uscc_name_conflict() -> None:
    rows = [
        row(1, "晨星科技有限公司", uscc=USCC_A, phone="13800001111"),
        row(2, "晨星数字科技有限公司", uscc=USCC_A, phone="13800002222"),
    ]
    result = find_company_duplicates(rows)
    assert len(result.groups) == 1
    group = result.groups[0]
    assert group.tier == 1
    assert group.score == 1.0
    assert set(group.members) == {"row:1", "row:2"}
    assert group.action == "update"
    assert "USCC_NAME_CONFLICT" in group.codes
    assert {issue.code for issue in result.issues} == {"USCC_NAME_CONFLICT"}
    assert {issue.row_no for issue in result.issues} == {1, 2}
    assert all(issue.group_id == group.group_id for issue in result.issues)
    assert all(issue.severity == "warning" for issue in result.issues)


def test_ac1_conflict_is_not_raised_when_the_names_normalize_to_the_same_key() -> None:
    rows = [
        row(1, "晨星科技有限公司", uscc=USCC_A),
        row(2, "晨星科技（北京）有限公司", uscc=f"  {USCC_A.lower()} "),
    ]
    result = find_company_duplicates(rows)
    assert result.groups[0].tier == 1
    assert result.groups[0].codes == ()
    assert result.issues == []


# AC2 -----------------------------------------------------------------------
def test_ac2_tier3_suspects_are_never_linked_as_update() -> None:
    rows = [
        row(1, "海川商务咨询有限公司", phone="13800003333", unit_code=None),
        row(2, "海川商务咨询中心有限公司", phone="13800003333", unit_code=None),
    ]
    result = find_company_duplicates(rows)
    assert len(result.groups) == 1
    group = result.groups[0]
    assert group.tier == 3
    assert group.action == "manual"
    assert group.requires_manual_review is True
    assert group.action_of("row:1") == "manual"
    assert group.action_of("row:2") == "manual"
    assert "DUP_SUSPECT" in group.codes
    assert {issue.code for issue in result.issues} == {"DUP_SUSPECT"}
    assert {issue.row_no for issue in result.issues} == {1, 2}
    assert all(issue.group_id == group.group_id for issue in result.issues)


def test_ac2_tier3_still_manual_when_auto_tier2_is_enabled() -> None:
    rows = [
        row(1, "远山数据分析有限公司", phone="13800004444"),
        row(2, "远山数据分析服务有限公司", phone="13800004444"),
    ]
    result = find_company_duplicates(rows, auto_tier2=True)
    assert result.groups[0].tier == 3
    assert result.groups[0].action == "manual"


def test_ac2_tier3_member_is_not_pulled_into_an_update_by_transitive_grouping() -> None:
    """A USCC-confirmed pair plus a tier-3 neighbour must not auto-link the neighbour."""
    rows = [
        row(1, "海川商务咨询有限公司", uscc=USCC_A, phone="13800001111"),
        row(2, "海川商务咨询有限公司", uscc=USCC_A, phone="13800002222"),
        row(3, "海川商务咨询中心有限公司", phone="13800002222"),
    ]
    result = find_company_duplicates(rows)
    assert len(result.groups) == 1
    group = result.groups[0]
    assert set(group.members) == {"row:1", "row:2", "row:3"}
    assert group.action_of("row:3") == "manual"
    assert group.action == "manual"  # the group is not fully auto-linkable
    assert group.tier == 1  # the strongest evidence in the group is still the USCC match
    assert [issue.row_no for issue in result.issues] == [3]
    assert result.issues[0].code == "DUP_SUSPECT"


def test_tier3_with_a_shared_unit_code_only() -> None:
    rows = [
        row(1, "远山数据分析有限公司", unit_code="F01-A001"),
        row(2, "远山数据分析服务有限公司", unit_code="F01-A001"),
    ]
    result = find_company_duplicates(rows)
    assert result.groups[0].tier == 3
    assert result.groups[0].action == "manual"


# AC3 -----------------------------------------------------------------------
def test_ac3_master_prefers_a_valid_uscc_over_a_richer_row() -> None:
    rows = [
        row(1, "青禾文化传媒有限公司", phone="13800005555", unit_code="F02-A001", industry="R",
            headcount="11-50", address="虚构路 1 号"),
        row(2, "青禾文化传媒有限公司", uscc=USCC_B, phone="13800005555"),
    ]
    result = find_company_duplicates(rows)
    assert result.groups[0].suggested_master == "row:2"


def test_ac3_master_prefers_the_row_with_more_non_empty_fields() -> None:
    rows = [
        row(1, "云岭教育科技有限公司", uscc=USCC_A, phone="13800006666"),
        row(2, "云岭教育科技有限公司", uscc=USCC_A, phone="13800006666", industry="P", headcount="51-200",
            address="虚构路 2 号", unit_code="F01-A002"),
    ]
    result = find_company_duplicates(rows)
    assert result.groups[0].suggested_master == "row:2"


def test_ac3_master_falls_back_to_the_earlier_joined_on() -> None:
    rows = [
        row(1, "松林医疗器械有限公司", uscc=USCC_A, phone="13800007777", joined_on=date(2022, 4, 1)),
        row(2, "松林医疗器械有限公司", uscc=USCC_A, phone="13800007777", joined_on=date(2020, 4, 1)),
    ]
    result = find_company_duplicates(rows)
    assert result.groups[0].suggested_master == "row:2"


def test_ac3_master_prefers_the_crm_record_on_a_full_tie() -> None:
    existing = [crm("sys-1", "松林医疗器械有限公司", uscc=USCC_C, phone="13800007777",
                    joined_on=date(2020, 4, 1))]
    source = [row(1, "松林医疗器械有限公司", uscc=USCC_C, phone="13800007777",
                  joined_on=date(2020, 4, 1))]
    result = find_company_duplicates(source, existing)
    assert result.groups[0].suggested_master == "sys-1"
    assert result.groups[0].action == "update"


# AC4 -----------------------------------------------------------------------
def _synthetic(index: int) -> CompanyRow:
    first = "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥天地人和"
    second = "山川江河湖海云岭松柏梅兰竹菊星辰日月风雨雷电霜雪"
    name = "".join([first[index % len(first)], second[(index // 3) % len(second)], f"{index % 997:03d}",
                    "商务咨询有限公司"])
    phone = f"139{index % 100000000:08d}"
    return CompanyRow(row_no=index, name=name, phone=phone, uscc=None,
                      joined_on=date(2020, 1, 1 + index % 27))


def test_ac4_ten_thousand_companies_complete_within_thirty_seconds() -> None:
    rows = [_synthetic(i) for i in range(1, 10001)]
    started = time.perf_counter()
    result = find_company_duplicates(rows)
    elapsed = time.perf_counter() - started
    assert result.rows == 10000
    assert elapsed < 30.0
    # blocking, not n^2: 10k rows must stay far below 49.99M pair comparisons
    assert result.pairs_compared < 100_000
    print(f"dedup 10000 rows: {elapsed:.2f}s, {len(result.groups)} groups, "
          f"{result.pairs_compared} pairs compared")


# Rule details --------------------------------------------------------------
def test_uscc_check_digit_validation() -> None:
    assert uscc_valid(USCC_A)
    assert uscc_valid(USCC_B)
    assert uscc_valid(f"  {USCC_C.lower()} ")
    assert not uscc_valid(USCC_A[:-1] + ("0" if USCC_A[-1] != "0" else "1"))
    assert not uscc_valid("91310115MA1K35Q2")  # 17 chars
    assert not uscc_valid("91310115MA1K35Q23I")  # I is not in the charset
    assert not uscc_valid(None)


def test_match_key_removes_suffix_brackets_and_case() -> None:
    assert match_key("晨星科技有限公司") == "晨星科技"
    assert match_key("ACME Trading Co., Ltd.") == match_key("acme trading co ltd")
    assert match_key(" 星海\u3000（北京） 咨询有限公司 ") == match_key("星海咨询有限公司")
    assert match_key("海川商务咨询有限公司") != match_key("海川商务咨询中心有限公司")


def test_match_key_normalizes_group_suffix_consistently() -> None:
    assert match_key("北辰集团有限公司") == match_key("北辰集团") == "北辰"
    assert match_key("北辰有限公司") == "北辰"
    assert match_key("北辰股份有限公司") == "北辰"
    assert match_key("北辰分公司") == "北辰"
    assert match_key("有限公司") == ""  # a name that is only a legal suffix carries no signal
    assert match_key("") == ""


def test_phone_and_unit_code_normalization() -> None:
    assert normalize_phone("138-0000-3333") == normalize_phone("+86 138 0000 3333")
    assert normalize_phone("013800003333") == normalize_phone("13800003333")
    assert normalize_phone(None) == ""
    assert normalize_unit_code("f03-a005") == normalize_unit_code("F03 A005") == "F03A005"


def test_tier3_matches_formatted_phone_numbers() -> None:
    rows = [
        row(1, "海川商务咨询有限公司", phone="138-0000-3333"),
        row(2, "海川商务咨询中心有限公司", phone="+86 13800003333"),
    ]
    result = find_company_duplicates(rows)
    assert result.groups[0].tier == 3


def test_similarity_threshold_boundary() -> None:
    base = "".join(chr(0x4E00 + i) for i in range(20))
    tail = "".join(chr(0x6000 + i) for i in range(4))
    exactly_85 = base[:17] + tail[:3]
    exactly_80 = base[:16] + tail
    assert similarity(base, exactly_85) == pytest.approx(85.0)
    assert similarity(base, exactly_80) == pytest.approx(80.0)

    included = find_company_duplicates(
        [row(1, base, phone="13800000001"), row(2, exactly_85, phone="13800000001")]
    )
    excluded = find_company_duplicates(
        [row(1, base, phone="13800000001"), row(2, exactly_80, phone="13800000001")]
    )
    assert included.groups and included.groups[0].tier == 3
    assert excluded.groups == []


def test_similarity_does_not_treat_two_empty_names_as_identical() -> None:
    assert similarity("", "") == 0.0
    assert similarity("", "海川") == 0.0
    assert similarity("海川", "海川") == 100.0


def test_similarity_matches_rapidfuzz_when_it_is_installed() -> None:
    rapidfuzz = pytest.importorskip("rapidfuzz")
    from rapidfuzz.fuzz import ratio as rf_ratio

    pairs = [
        ("海川商务咨询", "海川商务咨询中心"),
        ("晨星科技有限公司", "晨星科技"),
        ("ACME Trading", "Acme Trade"),
        ("", "x"),
    ]
    for left, right in pairs:
        if not left or not right:
            continue
        assert similarity(left, right) == pytest.approx(float(rf_ratio(left, right)))
    assert rapidfuzz.__version__


def test_tier2_honours_the_auto_link_switch() -> None:
    rows = [row(1, "云图供应链有限公司", phone="13800008888"), row(2, "云图供应链有限公司", phone="13800009999")]
    manual = find_company_duplicates(rows, auto_tier2=False)
    assert manual.groups[0].tier == 2
    assert manual.groups[0].action == "manual"
    assert {issue.code for issue in manual.issues} == {"DUP_TIER2"}
    assert {issue.row_no for issue in manual.issues} == {1, 2}
    auto = find_company_duplicates(rows, auto_tier2=True)
    assert auto.groups[0].action == "update"
    assert auto.issues == []


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_tier2_switch_reads_the_documented_env_values(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMPORT_DEDUP_AUTO_TIER2", value)
    result = find_company_duplicates([row(1, "云图供应链有限公司"), row(2, "云图供应链有限公司")])
    assert result.groups[0].action == "update"


def test_tier2_switch_defaults_to_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IMPORT_DEDUP_AUTO_TIER2", raising=False)
    result = find_company_duplicates([row(1, "云图供应链有限公司"), row(2, "云图供应链有限公司")])
    assert result.groups[0].action == "manual"
    monkeypatch.setenv("IMPORT_DEDUP_AUTO_TIER2", "0")
    assert find_company_duplicates([row(1, "云图供应链有限公司"), row(2, "云图供应链有限公司")]).groups[
        0
    ].action == "manual"


def test_same_key_but_both_valid_uscc_different_is_not_tier2() -> None:
    rows = [
        row(1, "同名牌有限公司", uscc=USCC_A, phone="13800001111"),
        row(2, "同名牌有限公司", uscc=USCC_B, phone="13800001111"),
    ]
    result = find_company_duplicates(rows)
    # same name + same phone is a tier-3 suspicion, but the two valid codes forbid auto-link
    assert len(result.groups) == 1
    group = result.groups[0]
    assert group.tier == 3
    assert group.action == "manual"
    assert {issue.code for issue in result.issues} == {"DUP_SUSPECT"}


def test_two_valid_codes_with_different_names_and_no_contact_are_left_alone() -> None:
    rows = [row(1, "同名牌有限公司", uscc=USCC_A), row(2, "同名牌有限公司", uscc=USCC_B)]
    assert find_company_duplicates(rows).groups == []


def test_crm_internal_duplicates_never_produce_an_update() -> None:
    existing = [
        crm("sys-1", "晨星科技有限公司", uscc=USCC_A),
        crm("sys-2", "晨星科技（北京）有限公司", uscc=USCC_A),
    ]
    result = find_company_duplicates([], existing)
    assert result.groups == []
    assert result.issues == []


def test_existing_company_is_matched_through_the_crm_port_and_gets_no_issue() -> None:
    existing = [crm("sys-1", "晨星科技有限公司", uscc=USCC_A, phone="13800001111")]
    source = [row(1, "晨星数字科技有限公司", uscc=USCC_A, phone="13800001111")]
    result = find_company_duplicates(source, existing)
    group = result.groups[0]
    assert group.tier == 1
    assert group.action == "update"
    assert "sys-1" in group.members
    assert [issue.row_no for issue in result.issues] == [1]


def test_distinct_companies_produce_no_group() -> None:
    rows = [row(1, "甲辰贸易有限公司", phone="13800001212"), row(2, "乙巳物流有限公司", phone="13800001313")]
    result = find_company_duplicates(rows)
    assert result.groups == []


def test_blank_names_are_never_grouped() -> None:
    rows = [row(1, "  ", phone="13800001212"), row(2, "", phone="13800001212")]
    assert find_company_duplicates(rows).groups == []


def test_duplicate_member_references_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate member reference"):
        find_company_duplicates([row(1, "甲辰贸易有限公司"), row(1, "乙巳物流有限公司")])


def test_one_row_and_no_rows_are_safe() -> None:
    assert find_company_duplicates([]).groups == []
    assert find_company_duplicates([row(1, "甲辰贸易有限公司")]).groups == []


def test_oversized_contact_bucket_is_bounded() -> None:
    """A phone shared by more rows than the cap cannot blow the tier-3 pass up."""
    rows = [
        row(i, f"{chr(0x4E00 + i)}{chr(0x5000 + i * 2)}企业{i:05d}有限公司", phone="13800001212")
        for i in range(1, MAX_CONTACT_BUCKET + 2)
    ]
    started = time.perf_counter()
    result = find_company_duplicates(rows)
    assert time.perf_counter() - started < 10
    # distinct name prefixes and a contact bucket over the cap: no pairing, no blow-up
    assert result.groups == []
    assert result.pairs_compared == 0


# Deliverable dataset -------------------------------------------------------
def _load_csv(path: Path) -> list[CompanyRow]:
    with path.open(encoding="utf-8", newline="") as handle:
        return [
            CompanyRow(
                row_no=int(record["row_no"]) if record.get("row_no") else 0,
                name=record["name"],
                uscc=record.get("uscc") or None,
                phone=record.get("phone") or None,
                unit_code=record.get("unit_code") or None,
                industry=record.get("industry") or None,
                headcount=record.get("headcount") or None,
                address=record.get("address") or None,
                joined_on=date.fromisoformat(record["joined_on"]) if record.get("joined_on") else None,
                system_id=record.get("id") or None,
            )
            for record in csv.DictReader(handle)
        ]


def test_fictional_dataset_covers_every_tier() -> None:
    source = _load_csv(DATA / "import_companies.csv")
    existing = _load_csv(DATA / "crm_companies.csv")
    assert len(source) == 15
    assert len(existing) == 3
    result = find_company_duplicates(source, existing)

    tier1 = next(group for group in result.groups if group.tier == 1 and "USCC_NAME_CONFLICT" in group.codes)
    assert {"row:1", "row:2"} <= set(tier1.members)
    assert "USCC_NAME_CONFLICT" in tier1.codes

    tier2 = next(group for group in result.groups if group.tier == 2)
    assert {"row:3", "row:4"} <= set(tier2.members)
    assert tier2.action == "manual"

    tier3 = [group for group in result.groups if group.tier == 3]
    tier3_members = {member for group in tier3 for member in group.members}
    assert {"row:5", "row:6"} <= tier3_members  # shared phone
    assert {"row:7", "row:8"} <= tier3_members  # shared unit code
    assert all(group.action == "manual" for group in tier3)

    grouped = {member for group in result.groups for member in group.members}
    assert "row:9" not in grouped and "row:10" not in grouped and "row:15" not in grouped

    master_11 = next(group for group in result.groups if "row:11" in group.members)
    assert master_11.suggested_master == "row:12"  # earlier joined_on
    master_13 = next(group for group in result.groups if "row:13" in group.members)
    assert master_13.suggested_master == "row:14"  # valid credit code wins
