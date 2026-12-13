"""Three-tier company dedup with human-review grouping (ticket S2-IMP-014).

The rules are pure functions over rows; reading the CRM and writing issues are
ports so the same logic runs in a batch, in a unit test, and behind the API.

Tier 1  same valid GB 32100 code                  -> update, confidence 1.0
Tier 2  same match_key, at least one side uncoded -> update only when
        IMPORT_DEDUP_AUTO_TIER2 is on, otherwise manual, confidence 0.9
Tier 3  match_key similarity >= 0.85 (rapidfuzz formula) and a shared phone or
        unit code -> always manual, never linked as update, DUP_SUSPECT
"""

from __future__ import annotations

import heapq
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from typing import Protocol

from sqlalchemy.orm import Session

_rapidfuzz_ratio: Callable[[str, str], float] | None = None
try:  # the ticket names rapidfuzz; keep a stdlib fallback for bare environments
    from rapidfuzz.fuzz import ratio as _rapidfuzz_impl
except ImportError:  # pragma: no cover - only where rapidfuzz is not installed
    pass
else:
    _rapidfuzz_ratio = _rapidfuzz_impl

USCC_CHARSET = "0123456789ABCDEFGHJKLMNPQRTUWXY"
USCC_WEIGHTS = (1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28)
TIER3_THRESHOLD = 85.0
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
# A contact shared by more rows than this is a data-quality problem of its own;
# falling back to the name-prefix window keeps the tier-3 pass quadratic-bounded.
MAX_CONTACT_BUCKET = 500
# Longest first: "集团有限公司" must win over "有限公司", else the same company
# normalizes to two different keys.
LEGAL_SUFFIXES = tuple(
    sorted(
        (
            "股份有限公司",
            "有限责任公司",
            "集团有限公司",
            "有限公司",
            "分公司",
            "工作室",
            "集团",
            "公司",
            "中心",
            "厂",
        ),
        key=len,
        reverse=True,
    )
)
BRACKETS = re.compile(r"[()（）\[\]【】{}·•\-—_.,，。、;；:：/\\\s\u00a0\u3000]")
BRACKET_GROUP = re.compile(r"[()（）\[\]【】{}][^()（）\[\]【】{}]*[()（）\[\]【】{}]")
KEY_FIELDS = ("name", "uscc", "phone", "unit_code", "industry", "headcount", "address", "joined_on")
PHONE_DIGITS = re.compile(r"\D")
UNIT_CHARS = re.compile(r"[^0-9A-Z]")


# --- normalization ---------------------------------------------------------


def uscc_valid(code: str | None) -> bool:
    """GB 32100 check digit; a mistyped code must not merge two companies."""
    if code is None:
        return False
    value = code.strip().upper()
    if len(value) != 18 or any(ch not in USCC_CHARSET for ch in value):
        return False
    total = sum(
        USCC_CHARSET.index(ch) * weight
        for ch, weight in zip(value[:17], USCC_WEIGHTS, strict=True)
    )
    remainder = total % 31
    check = USCC_CHARSET[(31 - remainder) % 31]
    return value[17] == check


def normalize_uscc(code: str | None) -> str | None:
    """The comparison form of a credit code: trimmed, upper case, or None."""
    if code is None:
        return None
    value = code.strip().upper()
    return value or None


def uscc_key(row: CompanyRow) -> str | None:
    """The row's credit code only when it passes the check digit."""
    return normalize_uscc(row.uscc) if row.has_valid_uscc else None


def match_key(name: str) -> str:
    """Normalize a company name into the comparison key.

    Removes bracketed qualifiers ("(北京)"), punctuation/whitespace, case, and one
    legal-entity suffix, longest suffix first.
    """
    text = str(name or "")
    for _ in range(3):
        text = BRACKET_GROUP.sub("", text)
    text = BRACKETS.sub("", text).casefold()
    for suffix in LEGAL_SUFFIXES:
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    return text


def normalize_phone(phone: str | None) -> str:
    """Digits only, with the country code and the trunk zero of a mobile removed.

    138-0000-3333, +86 13800003333 and 013800003333 are the same line.
    """
    digits = PHONE_DIGITS.sub("", str(phone or ""))
    if len(digits) == 15 and digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 13 and digits.startswith("86") and digits[2] == "1":
        digits = digits[2:]
    if len(digits) == 12 and digits.startswith("01"):
        digits = digits[1:]
    return digits


def normalize_unit_code(unit_code: str | None) -> str:
    """Upper-case alphanumerics only: f03-a005 and F03 A005 are the same desk."""
    return UNIT_CHARS.sub("", str(unit_code or "").upper())


def similarity(left: str, right: str) -> float:
    """0..100 ratio using rapidfuzz's formula (2*M/T), stdlib fallback.

    Two empty keys are not "identical" for dedup purposes: an empty name carries
    no evidence, so it scores 0.
    """
    if not left or not right:
        return 0.0
    if _rapidfuzz_ratio is not None:
        return float(_rapidfuzz_ratio(left, right))
    return SequenceMatcher(None, left, right).ratio() * 100.0


def auto_tier2_from_env() -> bool:
    """IMPORT_DEDUP_AUTO_TIER2 is off unless it is set to 1/true/yes/on."""
    return os.environ.get("IMPORT_DEDUP_AUTO_TIER2", "false").strip().lower() in TRUE_VALUES


# --- data types ------------------------------------------------------------


@dataclass(frozen=True)
class CompanyRow:
    row_no: int
    name: str
    uscc: str | None = None
    phone: str | None = None
    unit_code: str | None = None
    industry: str | None = None
    headcount: str | None = None
    address: str | None = None
    joined_on: date | None = None
    system_id: str | None = None

    @property
    def key(self) -> str:
        return match_key(self.name)

    @property
    def has_valid_uscc(self) -> bool:
        return uscc_valid(self.uscc)

    @property
    def is_source(self) -> bool:
        """A row of the import file (as opposed to a company already in the CRM)."""
        return self.system_id is None

    @property
    def member_ref(self) -> str:
        return self.system_id or f"row:{self.row_no}"

    def filled_fields(self) -> int:
        return sum(
            1
            for name in KEY_FIELDS
            if (value := getattr(self, name)) not in (None, "") and str(value).strip() != ""
        )


@dataclass(frozen=True)
class DuplicateGroup:
    group_id: str
    tier: int
    score: float
    reason: str
    members: tuple[str, ...]
    suggested_master: str
    action: str  # update | manual, for the whole group
    codes: tuple[str, ...] = ()
    member_actions: tuple[tuple[str, str], ...] = ()

    @property
    def requires_manual_review(self) -> bool:
        return self.action == "manual"

    def action_of(self, member: str) -> str:
        return dict(self.member_actions)[member]


@dataclass(frozen=True)
class ImportIssueRecord:
    row_no: int | None
    code: str
    message: str
    group_id: str | None = None
    severity: str = "warning"


@dataclass
class DedupResult:
    groups: list[DuplicateGroup] = field(default_factory=list)
    issues: list[ImportIssueRecord] = field(default_factory=list)
    pairs_compared: int = 0
    rows: int = 0

    def by_member(self) -> dict[str, DuplicateGroup]:
        return {member: group for group in self.groups for member in group.members}


class CrmCompanyQuery(Protocol):
    """Port implemented by S2-CRM; the PoC ships an in-memory and a DB stub."""

    def list_companies(self, org_id: str) -> list[CompanyRow]: ...


class InMemoryCompanyQuery:
    def __init__(self, rows: list[CompanyRow] | None = None) -> None:
        self._rows = list(rows or [])

    def list_companies(self, org_id: str) -> list[CompanyRow]:
        return list(self._rows)


# --- graph helpers ---------------------------------------------------------


@dataclass(frozen=True)
class _Edge:
    left: str
    right: str
    tier: int
    score: float
    reason: str
    codes: tuple[str, ...] = ()


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, item: str) -> str:
        self.parent.setdefault(item, item)
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, left: str, right: str) -> None:
        a, b = self.find(left), self.find(right)
        if a != b:
            self.parent[b] = a


def _prefix_buckets(rows: list[CompanyRow]) -> dict[str, list[CompanyRow]]:
    """The ticket's blocking rule: the first two characters of match_key."""
    buckets: dict[str, list[CompanyRow]] = {}
    for row in rows:
        key = row.key
        buckets.setdefault(key[:2] if key else "\x00", []).append(row)
    return buckets


def _contact_buckets(rows: list[CompanyRow]) -> dict[tuple[str, str], list[CompanyRow]]:
    """Second blocking key: tier 3 needs a shared phone or unit code anyway."""
    buckets: dict[tuple[str, str], list[CompanyRow]] = {}
    for row in rows:
        phone = normalize_phone(row.phone)
        if phone:
            buckets.setdefault(("phone", phone), []).append(row)
        unit = normalize_unit_code(row.unit_code)
        if unit:
            buckets.setdefault(("unit", unit), []).append(row)
    return buckets


def _pair_refs(left: str, right: str) -> tuple[str, str]:
    return (left, right) if left < right else (right, left)


def _candidate_pairs(bucket: list[CompanyRow], out: set[tuple[str, str]]) -> None:
    for index, left in enumerate(bucket):
        for right in bucket[index + 1 :]:
            if left.member_ref != right.member_ref:
                out.add(_pair_refs(left.member_ref, right.member_ref))


def _contact_signal(left: CompanyRow, right: CompanyRow) -> bool:
    phone = normalize_phone(left.phone)
    unit = normalize_unit_code(left.unit_code)
    return bool(phone) and phone == normalize_phone(right.phone) or bool(unit) and unit == normalize_unit_code(
        right.unit_code
    )


def _suggest_master(members: list[CompanyRow]) -> CompanyRow:
    """Valid code first, then more non-empty fields, then earlier joined_on.

    Remaining ties prefer the company already in the CRM (an update must target
    the existing record) and then the lower row number, so the choice is stable.
    """
    return sorted(
        members,
        key=lambda r: (
            0 if r.has_valid_uscc else 1,
            -r.filled_fields(),
            r.joined_on or date.max,
            0 if not r.is_source else 1,
            r.row_no,
            r.member_ref,
        ),
    )[0]


def _bottlenecks(
    start: str, adjacency: dict[str, list[tuple[str, _Edge]]]
) -> dict[str, tuple[int, tuple[str, ...]]]:
    """Minimax path from the master: the weakest tier on the best route to each member.

    A member reachable only through a tier-3 edge stays a tier-3 decision even when
    another member of the same group is a confirmed USCC match.
    """
    best: dict[str, tuple[int, tuple[str, ...]]] = {start: (0, ())}
    hops: dict[str, int] = {start: 0}
    heap: list[tuple[int, int, str, tuple[str, ...]]] = [(0, 0, start, ())]
    while heap:
        cost, depth, ref, codes = heapq.heappop(heap)
        if (cost, depth) > (best[ref][0], hops[ref]):
            continue
        for neighbour, edge in adjacency.get(ref, ()):
            new_cost = max(cost, edge.tier)
            new_depth = depth + 1
            new_codes = tuple(sorted(set(codes) | set(edge.codes)))
            current = best.get(neighbour)
            if current is None or (new_cost, new_depth) < (current[0], hops[neighbour]):
                best[neighbour] = (new_cost, new_codes)
                hops[neighbour] = new_depth
                heapq.heappush(heap, (new_cost, new_depth, neighbour, new_codes))
    return best


def _action_for(tier: int, auto_tier2: bool) -> str:
    if tier <= 1:
        return "update"
    if tier == 2:
        return "update" if auto_tier2 else "manual"
    return "manual"


def _issue_message(code: str, group_id: str, auto_tier2: bool) -> str:
    if code == "USCC_NAME_CONFLICT":
        return f"same credit code, different names in group {group_id}"
    if code == "DUP_SUSPECT":
        return f"tier-3 suspect duplicate; human decision required in group {group_id}"
    if code == "DUP_TIER2":
        state = "on" if auto_tier2 else "off"
        return f"match_key equal; IMPORT_DEDUP_AUTO_TIER2 is {state} in group {group_id}"
    return f"{code} in group {group_id}"


# --- main rule -------------------------------------------------------------


def find_company_duplicates(
    source_rows: list[CompanyRow],
    existing_rows: list[CompanyRow] | None = None,
    auto_tier2: bool | None = None,
) -> DedupResult:
    """Group duplicates across the file and against the CRM, never auto-merging tier 3."""
    if auto_tier2 is None:
        auto_tier2 = auto_tier2_from_env()

    source = list(source_rows)
    existing = list(existing_rows or [])
    rows = source + existing
    result = DedupResult(rows=len(source))

    by_ref: dict[str, CompanyRow] = {}
    for row in rows:
        if row.member_ref in by_ref:
            raise ValueError(f"duplicate member reference: {row.member_ref}")
        by_ref[row.member_ref] = row
    if len(rows) < 2:
        return result

    edges: dict[tuple[str, str], _Edge] = {}

    def add_edge(
        left: CompanyRow,
        right: CompanyRow,
        tier: int,
        score: float,
        reason: str,
        codes: tuple[str, ...] = (),
    ) -> None:
        # Dedup answers what the import does; a pair of CRM-only companies is the
        # CRM's own data-quality problem and must not produce an "update".
        if left.member_ref == right.member_ref or not (left.is_source or right.is_source):
            return
        pair = _pair_refs(left.member_ref, right.member_ref)
        current = edges.get(pair)
        if current is None:
            edges[pair] = _Edge(pair[0], pair[1], tier, score, reason, codes)
            return
        merged_codes = tuple(sorted(set(current.codes) | set(codes)))
        if tier < current.tier or (tier == current.tier and score > current.score):
            edges[pair] = _Edge(pair[0], pair[1], tier, score, reason, merged_codes)
        elif merged_codes != current.codes:
            edges[pair] = _Edge(
                current.left, current.right, current.tier, current.score, current.reason, merged_codes
            )

    # Tier 1 -- the same valid credit code.
    by_uscc: dict[str, list[CompanyRow]] = {}
    for row in rows:
        code = uscc_key(row)
        if code:
            by_uscc.setdefault(code, []).append(row)
    for members in by_uscc.values():
        for index, left in enumerate(members):
            for right in members[index + 1 :]:
                edge_codes = ("USCC_NAME_CONFLICT",) if left.key != right.key else ()
                add_edge(left, right, 1, 1.0, "USCC_MATCH", edge_codes)

    # Tier 2 -- the same match_key with at least one side uncoded.
    by_key: dict[str, list[CompanyRow]] = {}
    for row in rows:
        if row.key:
            by_key.setdefault(row.key, []).append(row)
    for members in by_key.values():
        for index, left in enumerate(members):
            for right in members[index + 1 :]:
                if uscc_key(left) is not None and uscc_key(right) is not None:
                    continue  # both coded: tier 1 when equal, a human conflict when not
                add_edge(left, right, 2, 0.9, "MATCH_KEY_EQUAL", ("DUP_TIER2",))

    # Tier 3 -- near-identical keys that share a phone or a unit code.
    candidates: set[tuple[str, str]] = set()
    for bucket in _prefix_buckets(rows).values():
        if len(bucket) > 1:
            _candidate_pairs(bucket, candidates)
    for bucket in _contact_buckets(rows).values():
        if 1 < len(bucket) <= MAX_CONTACT_BUCKET:
            _candidate_pairs(bucket, candidates)
    for pair in sorted(candidates):
        if pair in edges:
            continue
        left, right = by_ref[pair[0]], by_ref[pair[1]]
        if not (left.is_source or right.is_source) or not _contact_signal(left, right):
            continue
        score = similarity(left.key, right.key)
        result.pairs_compared += 1
        if score >= TIER3_THRESHOLD:
            add_edge(left, right, 3, round(score / 100, 3), "FUZZY_WITH_CONTACT", ("DUP_SUSPECT",))

    # Clusters -> review groups.
    uf = _UnionFind()
    adjacency: dict[str, list[tuple[str, _Edge]]] = {}
    for edge in edges.values():
        uf.union(edge.left, edge.right)
        adjacency.setdefault(edge.left, []).append((edge.right, edge))
        adjacency.setdefault(edge.right, []).append((edge.left, edge))
    for neighbours in adjacency.values():
        neighbours.sort(key=lambda item: (item[1].tier, item[0]))

    clusters: dict[str, list[str]] = {}
    for ref in uf.parent:
        clusters.setdefault(uf.find(ref), []).append(ref)

    ordered = sorted(
        clusters.values(),
        key=lambda refs: min((by_ref[ref].is_source, by_ref[ref].row_no, ref) for ref in refs),
    )
    for index, member_refs in enumerate(ordered, start=1):
        group_id = f"G{index:04d}"
        member_refs = sorted(
            member_refs,
            key=lambda ref: (0 if not by_ref[ref].is_source else 1, by_ref[ref].row_no, ref),
        )
        member_rows = [by_ref[ref] for ref in member_refs]
        master = _suggest_master(member_rows)
        best = _bottlenecks(master.member_ref, adjacency)
        master_tier = min(
            (best[ref][0] for ref in member_refs if ref != master.member_ref), default=1
        )
        member_actions: list[tuple[str, str]] = []
        member_codes: dict[str, tuple[str, ...]] = {}
        for ref in member_refs:
            row = by_ref[ref]
            if ref == master.member_ref:
                master_codes = tuple(
                    sorted(
                        {
                            code
                            for neighbour, edge in adjacency.get(ref, ())
                            if edge.tier == master_tier and best[neighbour][0] == master_tier
                            for code in edge.codes
                        }
                    )
                )
                member_actions.append((ref, _action_for(master_tier, auto_tier2)))
                member_codes[ref] = master_codes
            else:
                tier_here, path_codes = best[ref]
                member_actions.append((ref, _action_for(tier_here, auto_tier2)))
                member_codes[ref] = path_codes

        group_edges = [
            edge
            for pair, edge in edges.items()
            if pair[0] in member_refs and pair[1] in member_refs
        ]
        tier = min(edge.tier for edge in group_edges)
        score = max(edge.score for edge in group_edges if edge.tier == tier)
        group_codes = tuple(sorted({code for edge in group_edges for code in edge.codes}))
        reason = "+".join(sorted({edge.reason for edge in group_edges}))
        action = "update" if all(value == "update" for _, value in member_actions) else "manual"
        result.groups.append(
            DuplicateGroup(
                group_id=group_id,
                tier=tier,
                score=round(score, 3),
                reason=reason,
                members=tuple(member_refs),
                suggested_master=master.member_ref,
                action=action,
                codes=group_codes,
                member_actions=tuple(member_actions),
            )
        )
        for ref in member_refs:
            row = by_ref[ref]
            if not row.is_source:
                continue  # issues point at import rows; the CRM row is only referenced
            for code in member_codes.get(ref, ()):
                if code == "DUP_TIER2" and auto_tier2:
                    continue  # auto-linked by configuration: nothing for a human to review
                result.issues.append(
                    ImportIssueRecord(
                        row_no=row.row_no,
                        code=code,
                        group_id=group_id,
                        message=_issue_message(code, group_id, auto_tier2),
                    )
                )
    result.issues.sort(key=lambda issue: (issue.row_no if issue.row_no is not None else -1, issue.code))
    return result


def persist_issues(
    session: Session,
    batch_id: object,
    org_id: object,
    issues: list[ImportIssueRecord],
    site_id: object | None = None,
    created_by: object | None = None,
) -> int:
    """Write import_issue rows in the caller's transaction; returns rows written."""
    from app.models import ImportIssue

    written = 0
    for issue in issues:
        session.add(
            ImportIssue(
                org_id=org_id,
                site_id=site_id,
                batch_id=batch_id,
                row_no=issue.row_no,
                severity=issue.severity,
                code=issue.code,
                message=issue.message,
                group_id=issue.group_id,
                payload={"group_id": issue.group_id, "code": issue.code},
                created_by=created_by,
            )
        )
        written += 1
    session.flush()
    return written
