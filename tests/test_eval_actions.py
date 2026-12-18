import json
from pathlib import Path

from app.rag.tools import TOOLS
from eval.actions import check

QUESTIONS = Path(__file__).parent.parent / "eval" / "action_questions.jsonl"


def test_check_matches_tool_and_input_subset():
    calls = [("navigate", {"screen": "history"}), ("list_warehouses", {})]
    assert check({"tool": "navigate", "input": {"screen": "history"}}, calls) is None
    assert check({"tool": "navigate", "input": {"screen": "storage"}}, calls)
    assert check({"tool": "apply_filter"}, calls)


def test_check_any_of_and_none_of():
    calls = [("list_warehouses", {})]
    assert check({"any_of": ["list_warehouses", "find_material"]}, calls) is None
    assert check({"any_of": ["find_material"]}, calls)
    assert check({"none_of": ["navigate"]}, calls) is None
    assert check({"none_of": ["list_warehouses"]}, calls)
    assert check({"none_of": ["navigate"]}, []) is None


def test_question_file_is_well_formed():
    cases = [json.loads(line) for line in QUESTIONS.read_text("utf-8").splitlines() if line.strip()]
    assert len(cases) >= 10
    for case in cases:
        assert case["question"].strip() and case["roles"] and case["expect"]
        named = [case["expect"].get("tool"), *case["expect"].get("any_of", [])]
        named += case["expect"].get("none_of", [])
        assert all(name in TOOLS for name in named if name), case["question"]
        assert set(case["expect"]) <= {"tool", "input", "any_of", "none_of"}
