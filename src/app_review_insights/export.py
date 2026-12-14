import csv
import io
import json
from typing import Any

from app_review_insights.models import Finding, Requirement, TestCase


def build_traceability_rows(
    findings: list[Finding],
    requirements: list[Requirement],
    test_cases: list[TestCase],
) -> list[dict[str, str]]:
    finding_index = {item.finding_id: item for item in findings}
    requirement_index = {item.requirement_id: item for item in requirements}
    rows: list[dict[str, str]] = []

    for test_case in test_cases:
        requirement = requirement_index.get(test_case.requirement_id)
        if requirement is None:
            continue
        for finding_id in requirement.finding_ids:
            finding = finding_index.get(finding_id)
            if finding is None:
                continue
            rows.append(
                {
                    "review_ids": ",".join(finding.supporting_review_ids),
                    "finding_id": finding.finding_id,
                    "requirement_id": requirement.requirement_id,
                    "test_case_id": test_case.test_case_id,
                }
            )
    return rows


def to_json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_csv_cell(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + value
    return value


def rows_to_csv_bytes(rows: list[dict[str, Any]]) -> bytes:
    if not rows:
        return b""

    fieldnames = list(rows[0])
    safe_rows = [{key: _safe_csv_cell(row.get(key)) for key in fieldnames} for row in rows]
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(safe_rows)
    return buffer.getvalue().encode("utf-8-sig")
