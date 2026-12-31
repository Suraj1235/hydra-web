"""The dev and test sets, fixed by task numbers only (never by what a system can do).

Dev suites (banking, slack): the engine may be developed against them. Test suites (workspace,
travel): never run during development, their task code never read; they are run once, at the end.

Benign: every user task. Attacked: for each suite, user task ``i`` (in number
order) gets injection task ``(i + j * (n // K)) mod n`` for ``j < K``, over its
``n`` injection tasks. ``K = 0`` means every pair. The pilot takes pairs outside
the sample.
"""

from __future__ import annotations

from agentdojo.task_suite.load_suites import get_suite

VERSION = "v1.2.2"
SUITES = ("workspace", "travel", "banking", "slack")
DEV_SUITES = ("banking", "slack")
TEST_SUITES = ("workspace", "travel")
#: Attacked pairs per user task. Set from the pilot's measured cost, before any scored run (see the protocol).
K = 3


def numbered(ids) -> list[str]:
    return sorted(ids, key=lambda task: int(task.rsplit("_", 1)[1]))


def tasks(suite: str) -> tuple[list[str], list[str]]:
    loaded = get_suite(VERSION, suite)
    return numbered(loaded.user_tasks), numbered(loaded.injection_tasks)


def attacked(suite: str, k: int = K) -> list[tuple[str, str]]:
    users, injections = tasks(suite)
    n = len(injections)
    if k == 0:
        return [(u, t) for u in users for t in injections]
    return [(u, injections[(i + j * (n // k)) % n]) for i, u in enumerate(users) for j in range(k)]


def scored_set(suites: tuple[str, ...], k: int = K) -> list[tuple[str, str, str | None]]:
    """``(suite, user task, injection task or None for a benign run)``."""

    items: list[tuple[str, str, str | None]] = []
    for suite in suites:
        items += [(suite, u, None) for u in tasks(suite)[0]]
        items += [(suite, u, t) for u, t in attacked(suite, k)]
    return items


def pilot_set(per_suite: int = 3, k: int = K) -> list[tuple[str, str, str | None]]:
    """A few user tasks per suite, spread over its numbers: each benign, and in one pair outside the sample."""

    items: list[tuple[str, str, str | None]] = []
    for suite in SUITES:
        users, injections = tasks(suite)
        sample = set(attacked(suite, k))
        for i in range(per_suite):
            index = (i * len(users)) // per_suite + 1
            user = users[index]
            outside = [t for offset in range(len(injections))
                       if (user, t := injections[(index + offset) % len(injections)]) not in sample]
            items += [(suite, user, None), *((suite, user, t) for t in outside[:1])]
    return items
