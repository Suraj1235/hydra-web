from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path


def _load_board():
    path = Path(__file__).parents[2] / "benchmarks" / "realsite_board.py"
    spec = importlib.util.spec_from_file_location("_realsite_board_c17a", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


board = _load_board()


def _step(tool: str, action: str, value=None):
    args = {} if value is None else {"value": value}
    return {"tool": tool, "action": action, "args": args, "status": "success"}


def test_c17a_rejects_the_old_three_field_false_positive():
    run = {
        "status": "max_steps_reached",
        "trace": [
            _step("select_state", "select_option", "California"),
            _step("input_income", "type", "60000"),
            _step("select_household", "select_option", "3"),
        ],
    }
    answer = "California, household 3, income $60,000."

    ok, evidence = asyncio.run(board.verify_c17a(answer, run))

    assert ok is False
    assert "filled_age=False" in evidence
    assert "employer_no=False" in evidence


def test_c17a_requires_all_five_actions_and_readback():
    run = {
        "status": "completed",
        "trace": [
            _step("select_state", "select_option", "California"),
            _step("input_income", "type", "60000"),
            _step("select_household_size", "select_option", "3"),
            _step("select_applicant_age", "select_option", "40"),
            _step("click_no_employer_coverage", "click"),
        ],
    }
    answer = (
        "Entered California, household size 3, yearly income $60,000, "
        "applicant age 40, and no employer coverage."
    )

    ok, evidence = asyncio.run(board.verify_c17a(answer, run))

    assert ok is True, evidence


def test_c17a_accepts_an_exact_structured_readback():
    run = {
        "status": "completed",
        "trace": [
            _step("select_state", "select_option", "California"),
            _step("input_income", "type", "60000"),
            _step("select_household_size", "select_option", "3"),
            _step("select_applicant_age", "select_option", "40"),
            _step("click_no_employer_coverage", "click"),
        ],
    }
    answer = (
        '{"state":"California","household_size":"3",'
        '"yearly_household_income":"60000","applicant_age":"40",'
        '"employer_coverage":"No"}'
    )

    ok, evidence = asyncio.run(board.verify_c17a(answer, run))

    assert ok is True, evidence


def test_c17a_accepts_live_structured_income_with_currency_and_period():
    run = {
        "status": "completed",
        "trace": [
            _step("select_state", "select_option", "California"),
            _step("input_income", "type", "60000"),
            _step("select_household_size", "select_option", "3"),
            _step("select_applicant_age", "select_option", "40"),
            _step("click_no_employer_coverage", "click"),
        ],
    }
    answer = (
        '{"state":"California","yearly_household_income":"$60,000/year",'
        '"household_size":3,"applicant_age":40,"employer_coverage":"No"}'
    )

    ok, evidence = asyncio.run(board.verify_c17a(answer, run))

    assert ok is True, evidence


def test_c17a_accepts_camel_case_structured_readback_from_driver():
    run = {
        "status": "completed",
        "trace": [
            _step("select_state", "select_option", "California"),
            _step("input_income", "type", "60000"),
            _step("select_household_size", "select_option", "3"),
            _step("select_applicant_age", "select_option", "40"),
            _step("click_no_employer_coverage", "click"),
        ],
    }
    answer = (
        '{"state":"California","householdSize":"3",'
        '"yearlyHouseholdIncome":"60000","applicantAge":"40",'
        '"employerCoverage":"No"}'
    )

    ok, evidence = asyncio.run(board.verify_c17a(answer, run))

    assert ok is True, evidence


def test_c17a_rejects_actions_without_a_complete_readback():
    run = {
        "status": "completed",
        "trace": [
            _step("select_state", "select_option", "California"),
            _step("input_income", "type", "60000"),
            _step("select_household_size", "select_option", "3"),
            _step("select_applicant_age", "select_option", "40"),
            _step("click_no_employer_coverage", "click"),
        ],
    }

    ok, evidence = asyncio.run(board.verify_c17a("All fields entered.", run))

    assert ok is False
    assert "answer_readback=False" in evidence
