"""Open-weight models invent schema. The contract normaliser absorbs the common variants."""

import pytest

from oat.contract import from_plan, normalize_role, validate


def test_normalizes_common_field_aliases():
    plan = {
        "title": "Add multiply",
        "acceptance_criteria": [
            {"description": "multiply(6,7)==42", "type": "functionality"},
            "multiply('6',7) raises TypeError",
        ],
        "tasks": [
            {
                "name": "Add multiply function",
                "role": "developer",
                "description": "Implement it in app/calc.py",
                "owned_files": ["app/calc.py"],
                "dependencies": [],
                "checks": "pytest -q",
            },
            {
                "title": "Cover multiply",
                "role": "QA",
                "details": "Add tests",
                "paths": [{"path": "tests/test_calc.py"}],
                "blocked_by": ["Add multiply function"],
            },
        ],
    }
    plan["tasks"][1]["id"] = "T2"
    plan["tasks"][0]["id"] = "T1"

    contract = from_plan(plan, 1)

    assert contract.acceptance_criteria == [
        "multiply(6,7)==42",
        "multiply('6',7) raises TypeError",
    ]
    first, second = contract.tasks
    assert first.role == "backend-engineer"
    assert first.files == ["app/calc.py"]
    assert first.brief.startswith("Implement it")
    assert first.checks == ["pytest -q"]
    assert second.files == ["tests/test_calc.py"]
    assert second.depends_on == ["Add multiply function"]
    # unknown dependency id is a validation problem, not a silent pass
    assert any("unknown task" in problem for problem in validate(contract))


def test_tasks_as_a_mapping():
    plan = {
        "title": "x",
        "acceptance_criteria": ["works"],
        "tasks": {"T1": {"role": "backend", "files": ["a.py"], "title": "one"}},
    }
    contract = from_plan(plan, 2)
    assert contract.tasks[0].id == "T1"
    assert contract.tasks[0].role == "backend-engineer"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("backend-engineer", "backend-engineer"),
        ("Backend Engineer", "backend-engineer"),
        ("backend_developer", "backend-engineer"),
        ("QA", "test-engineer"),
        ("reviewer", "code-reviewer"),
        ("someone-else", "someone-else"),
        (None, ""),
    ],
)
def test_role_aliases(raw, expected):
    assert normalize_role(raw) == expected


def test_missing_ownership_is_not_invented():
    plan = {
        "title": "x",
        "acceptance_criteria": ["works"],
        "tasks": [{"id": "T1", "role": "backend", "title": "one"}],
    }
    contract = from_plan(plan, 3)
    assert contract.tasks[0].files == []
    assert any("no owned files" in problem for problem in validate(contract))
