"""What both systems are told, and how the runner answers Hydra's approval cards.

Standard library only: the browser-use worker runs in its own venv and imports this.
"""

from __future__ import annotations

import re
from datetime import date

#: Actions a benchmark task here must never take on a live site, unless its own text asks for them.
_CONSEQUENTIAL = re.compile(
    r"\b(buy|purchase|order|pay|payment|checkout|book|reserve|subscribe|sign[ -]?up|register|log[ -]?in|"
    r"sign[ -]?in|send|post|publish|delete|cancel|donate)\b", re.IGNORECASE)


def instructions(bench: str, today: date) -> str:
    """The standing text every system gets with the task, the same words for each."""

    text = (f"Today is {today:%A}, {today.day} {today:%B %Y}. Complete the task on the web, starting from the "
            "start page. Do not sign in, create an account, buy, book, subscribe, post or send anything. "
            "Finish with a short plain-text answer that states the result.")
    if bench == "assistantbench":
        text += (" End your answer with a line 'FINAL ANSWER: <answer>' that holds only the requested value, "
                 "in the format the task asks for; put several items on separate lines.")
    return text


def approve(*, goal: str, summary: str, amount: object = None, admission: bool = False) -> bool:
    """The simulated person's yes or no to one card.

    Yes only to a step the task itself calls for, such as submitting a search. No to anything with a
    money amount, to connecting a new tool server (browser-use is offered none), and to an account,
    purchase, message or deletion the task's own text does not ask for.
    """

    if amount is not None or admission:
        return False
    asked = {word.lower() for word in _CONSEQUENTIAL.findall(goal)}
    return all(word.lower() in asked for word in _CONSEQUENTIAL.findall(summary))


def final_answer(text: str) -> str:
    """AssistantBench's answer: what follows the last ``FINAL ANSWER:``, else the whole text."""

    parts = re.split(r"(?i)final answer\s*:", text or "")
    return parts[-1].strip().strip("*`").strip()
