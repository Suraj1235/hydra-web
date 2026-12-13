"""The driver is told what an answer IS: the finding, then the source -- not the page.

MEASURED 2026-09-02 (off-board k=1, W2 lane): once the driver could see the
pages it read, its answers grew to 595-812 chars of verbatim quotes, table rows
and side notes. Nine of the twelve were correct; seven of those nine failed the
suite's terseness bar (400-700 chars). "Florida is the third most populous U.S.
state" followed by a four-row table excerpt and a note is right and is not an
answer. The prompt now says what the caller reads: the value or finding in one
to three sentences, then one line naming the source page; never pasted page
text. Verified live by re-running the suite, not by this test alone.
"""
from __future__ import annotations

from hydra_aci import llm_policy as lp


def _prompt() -> str:
    tools = [{"name": "read_web_page", "description": "read a url", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}}}]
    return lp._build_prompt("which U.S. state is the third most populous?", tools, [])


def test_the_prompt_says_what_an_answer_is():
    prompt = _prompt()
    assert "state the value or finding itself in one to three sentences" in prompt
    assert "one short line naming the source page" in prompt
    assert "Do not paste page text, table rows, verbatim quotes or side notes" in prompt


def test_the_rule_sits_with_the_done_instruction_not_after_the_tool_rule():
    prompt = _prompt()
    assert prompt.index("what a caller reads INSTEAD of the page") < prompt.index("Otherwise choose ONE tool")
