import pytest

from oat.contract import (
    Contract,
    ContractError,
    Task,
    contract_path,
    from_plan,
    parse,
    render,
    render_task_prompt,
    set_approved,
    validate,
    write,
)

PLAN = {
    "issue": 7,
    "title": "Add multiply",
    "summary": "Add a validated multiply helper.",
    "acceptance_criteria": ["multiply works", "invalid input raises TypeError"],
    "shared_contracts": ["multiply(a, b) -> number"],
    "tasks": [
        {
            "id": "T1",
            "role": "backend-engineer",
            "title": "Implement multiply",
            "brief": "Add it to app/calc.py",
            "files": ["app/calc.py"],
            "depends_on": [],
            "checks": ["pytest -q"],
        },
        {
            "id": "T2",
            "role": "test-engineer",
            "title": "Test multiply",
            "brief": "Cover both paths",
            "files": ["tests/test_calc.py"],
            "depends_on": ["T1"],
        },
    ],
}


def test_from_plan_and_validate():
    contract = from_plan(PLAN, 7)
    assert [task.id for task in contract.tasks] == ["T1", "T2"]
    assert validate(contract) == []


def test_validate_rejects_missing_criteria():
    plan = dict(PLAN, acceptance_criteria=[])
    problems = validate(from_plan(plan, 7))
    assert any("acceptance criteria" in problem for problem in problems)


def test_validate_rejects_overlapping_ownership():
    plan = dict(PLAN)
    plan["tasks"] = [dict(task) for task in PLAN["tasks"]]
    plan["tasks"][1]["files"] = ["app/calc.py"]
    problems = validate(from_plan(plan, 7))
    assert any("claimed by both" in problem for problem in problems)


def test_validate_rejects_cycles_and_unknown_deps():
    plan = dict(PLAN)
    plan["tasks"] = [dict(task) for task in PLAN["tasks"]]
    plan["tasks"][0]["depends_on"] = ["T2"]
    problems = validate(from_plan(plan, 7))
    assert any("cycle" in problem for problem in problems)

    plan["tasks"][0]["depends_on"] = ["T9"]
    problems = validate(from_plan(plan, 7))
    assert any("unknown task" in problem for problem in problems)


def test_validate_rejects_non_implementation_roles():
    plan = dict(PLAN)
    plan["tasks"] = [dict(PLAN["tasks"][0], role="code-reviewer")]
    problems = validate(from_plan(plan, 7))
    assert any("cannot take an implementation assignment" in problem for problem in problems)


def test_validate_requires_owned_files():
    plan = dict(PLAN)
    plan["tasks"] = [dict(PLAN["tasks"][0], files=[])]
    problems = validate(from_plan(plan, 7))
    assert any("no owned files" in problem for problem in problems)


def test_render_parse_roundtrip_and_approval(tmp_path):
    contract = from_plan(PLAN, 7)
    path = write(contract, contract_path(tmp_path, 7))
    text = path.read_text(encoding="utf-8")
    assert "approved: false" in text
    assert "Machine-readable contract" in text

    parsed = parse(path)
    assert parsed.approved is False
    assert parsed.title == PLAN["title"]
    assert parsed.tasks[1].depends_on == ["T1"]

    set_approved(path, True)
    assert parse(path).approved is True


def test_parse_without_frontmatter_fails(tmp_path):
    path = tmp_path / "contract.md"
    path.write_text("# nothing structured\n", encoding="utf-8")
    with pytest.raises(ContractError, match="frontmatter"):
        parse(path)


def test_ordered_tasks_puts_dependencies_first():
    contract = from_plan(PLAN, 7)
    contract.tasks.reverse()
    assert [task.id for task in contract.ordered_tasks()] == ["T1", "T2"]


def test_owner_of_handles_globs_and_directories():
    contract = Contract(
        issue=1,
        title="t",
        tasks=[
            Task(id="T1", role="backend-engineer", title="api", brief="", files=["src/api/"]),
            Task(id="T2", role="frontend-engineer", title="ui", brief="", files=["src/ui/*.ts"]),
        ],
    )
    assert contract.owner_of("src/api/routes.py") == "backend-engineer"
    assert contract.owner_of("src/ui/button.ts") == "frontend-engineer"
    assert contract.owner_of("docs/readme.md") is None


def test_task_prompt_carries_ownership_and_contract():
    contract = from_plan(PLAN, 7)
    prompt = render_task_prompt(contract, contract.task("T2"), "docs/work-items/issue-7.md", "abc1234")
    assert "docs/work-items/issue-7.md" in prompt
    assert "tests/test_calc.py" in prompt
    assert "T1" in prompt  # dependency is named
    assert "abc1234" in prompt
