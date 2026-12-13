"""C1 must not score a CAPABILITY FAIL when it could not obtain its evidence.

COUNCIL RULING B4, applied to the class that actually tripped it.

MEASURED on board 17 @84956d6::

    ANSWER:   '6933'
    EVIDENCE: ground_truth open_issues_count=9476 (includes PRs);
              issues_only=None; parsed_from_answer=6933
    pass_kind: fail   correct: False

Ground truth at the time: the API's combined `open_issues_count` was 9476 and
the issues-only count was ~6936. **Hydra answered 6933 -- correct to within 3,
against a tolerance of 346 -- and the board recorded a capability defect.**

WHY. `verify_c1` deliberately accepts EITHER reading, because GitHub's
`open_issues_count` includes pull requests while the web UI's Issues tab does
not, and which one a run reports depends purely on the route it took. The
issues-only figure is fetched LAZILY, only when the combined one did not match::

    if r2.status_code == 200:
        issues_only = r2.json().get("total_count")
    except Exception:
        issues_only = None
    ok = _close(issues_only)          # <-- None => False => FAIL

Both failure paths land on None: a raised transport error, and a non-200 (a 403
rate-limit answers without raising). GitHub allows 60 unauthenticated requests
an hour and the board's own module docstring notes that C1+C3+C14 exhaust it
between them, so this is a FREQUENT condition, not a rare one.

At that point the verifier has learned NOTHING -- it cannot tell "wrong" from
"right about the other equally valid number" -- and `pass_kind='fail'` is read
by every board summary as a defect in Hydra. That is the instrument
manufacturing evidence against the system it measures, which is exactly what
`VerifierCannotJudge` was ruled into existence to stop.

SCOPED PRECISELY. The signal is raised only when the missing reading could
CHANGE the verdict:

  * no integer parsed at all      -> FAIL   (no second reading could rescue it)
  * matches the combined figure   -> PASS   (never needed the second reading)
  * differs, second reading got   -> judge it
  * differs, second reading MISSING -> VerifierCannotJudge

This is not a weakened test: a wrong answer carrying a number still fails
whenever the evidence to prove it wrong is actually available.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest

import benchmarks.realsite_board as board
from benchmarks.realsite_board import VerifierCannotJudge


class _FakeResponse:
    def __init__(self, status_code: int, payload: Dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> Dict[str, Any]:
        return self._payload


class _FakeClient:
    """Serves the repo call, then whatever the test says the search call does."""

    def __init__(self, repo_payload: Dict[str, Any], search: Optional[_FakeResponse]) -> None:
        self._repo_payload = repo_payload
        self._search = search

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None

    async def get(self, url: str, **_kw: Any) -> _FakeResponse:
        if "search/issues" in url:
            if self._search is None:
                raise RuntimeError("connection reset")
            return self._search
        return _FakeResponse(200, self._repo_payload)


@pytest.fixture
def _github(monkeypatch):
    def _install(combined: int, search: Optional[_FakeResponse]):
        monkeypatch.setattr(
            board.httpx,
            "AsyncClient",
            lambda *a, **k: _FakeClient({"open_issues_count": combined}, search),
        )

    return _install


@pytest.mark.asyncio
class TestItRefusesToJudgeWithoutTheSecondReading:
    async def test_a_transport_failure_is_not_a_capability_fail(self, _github) -> None:
        _github(9476, None)
        with pytest.raises(VerifierCannotJudge):
            await board.verify_c1("6933", {})

    async def test_a_rate_limited_403_is_not_a_capability_fail(self, _github) -> None:
        # A 403 answers WITHOUT raising, so it never reached the except branch.
        _github(9476, _FakeResponse(403, {}))
        with pytest.raises(VerifierCannotJudge):
            await board.verify_c1("6933", {})

    async def test_the_reason_names_the_missing_reading(self, _github) -> None:
        _github(9476, None)
        with pytest.raises(VerifierCannotJudge) as caught:
            await board.verify_c1("6933", {})
        assert "issues" in str(caught.value).lower()


@pytest.mark.asyncio
class TestItStillJudgesWhateverItCan:
    """The signal must not become a blanket excuse."""

    async def test_the_combined_figure_still_passes(self, _github) -> None:
        # Never needed the second reading.
        _github(9476, None)
        ok, _evidence = await board.verify_c1("9476", {})
        assert ok is True

    async def test_the_issues_only_figure_still_passes(self, _github) -> None:
        _github(9476, _FakeResponse(200, {"total_count": 6936}))
        ok, _evidence = await board.verify_c1("6933", {})
        assert ok is True

    async def test_a_wrong_number_still_fails_when_evidence_exists(self, _github) -> None:
        _github(9476, _FakeResponse(200, {"total_count": 6936}))
        ok, _evidence = await board.verify_c1("42", {})
        assert ok is False

    async def test_an_answer_with_no_integer_fails_outright(self, _github) -> None:
        # No second reading could rescue an answer that states no number, so
        # this must stay a FAIL rather than becoming unscored.
        _github(9476, None)
        ok, _evidence = await board.verify_c1("I could not find it", {})
        assert ok is False
