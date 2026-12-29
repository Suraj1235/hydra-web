"""Plan paths into a result, named the way the executor names them."""

from __future__ import annotations

import pytest


from hydra_aci.core.spine.values import Result, Unbound, lookup
from hydra_aci.core.testing.factories import make_timed


def books() -> Result:
    rows = [{"title": make_timed("books[0].title", "Dune"), "available": make_timed("books[0].available", 2)}]
    return Result(values={"row_count": make_timed("row_count", 1)}, rows=rows)


def test_a_list_is_reachable_by_the_name_the_response_gives_it() -> None:
    assert lookup(books(), ("books", 0, "available")).value == 2
    assert lookup(books(), ("items", 0, "title")).value == "Dune"


def test_another_name_is_still_unbound() -> None:
    with pytest.raises(Unbound):
        lookup(Result(rows=[*books().rows, *books().rows]), ("films", 0, "title"))
