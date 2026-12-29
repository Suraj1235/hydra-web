"""Deterministic judging: expected values derived from server state, typed comparison,
evidence from the request log, and side effects from the commit ledger. No model judges
anything, and nothing here reads what a system claims about itself.
"""

from benchmarks.testbed.judge.judge import Judgement, judge

JUDGE_NAME = "testbed-deterministic-1"

__all__ = ["Judgement", "judge", "JUDGE_NAME"]
