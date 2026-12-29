"""Cancel terms found before anything is sent, the order they give, and pages behind a self-clearing check."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from hydra_aci.core.decide.intent import goal_intent
from hydra_aci.core.ports import ExecutionContext, FetchRequest, FetchResponse
from hydra_aci.core.schema import PERSON
from hydra_aci.core.testing import FakeClock, SequentialIds
from hydra_aci.core.write import FormDriver, Undo
from hydra_aci.core.write.inverse import cancel_terms, undo_order

DEADLINE = datetime(2027, 3, 10, 23, 59, 59, tzinfo=timezone.utc)


@pytest.mark.parametrize(("line", "possible", "fee", "until"), [
    ("Total CHF 354.00, paid with Visa. Free cancellation until 2027-03-10.", True, 0.0, DEADLINE),
    ("Free cancellation until 10 March 2027.", True, 0.0, DEADLINE),
    ("Free cancellation.", True, 0.0, None),
    ("Refundable until departure", True, None, None),
    ("Basic fare: non-refundable", False, None, None),
])
def test_the_prepared_page_states_the_cancel_terms(line: str, possible: bool, fee: float | None,
                                                   until: datetime | None) -> None:
    terms = cancel_terms([line])
    assert terms is not None and (terms.possible, terms.fee, terms.free_until) == (possible, fee, until)


def test_a_page_that_says_nothing_gives_no_terms() -> None:
    assert cancel_terms(["Total CHF 160.00", "Payment: Visa ending 4242"]) is None


def test_the_easiest_to_cancel_commits_first_and_the_irreversible_last() -> None:
    any_time = Undo(None, fee=0.0, page="https://cars.example/bookings")
    until_march = Undo(None, fee=0.0, free_until=DEADLINE, page="https://hotel.example/bookings")
    never = Undo(None, note="cannot be undone")
    assert sorted([never, until_march, any_time], key=undo_order) == [any_time, until_march, never]


@pytest.mark.parametrize(("goal", "together"), [
    ("Book a flight and a hotel, all of it or none of it.", True),
    ("Buy both or neither: the tent and the mat.", True),
    ("Book the room. Say whether everything is booked.", False),
    ('Save a note titled "all or nothing at all".', False),
])
def test_the_goal_says_whether_its_writes_stand_together(goal: str, together: bool) -> None:
    assert goal_intent(goal).all_or_none is together


CHECK = ("<title>Just a moment...</title><h1>Checking your browser before accessing the site</h1>"
         "<p>This check is automatic. Please wait.</p>")


@pytest.mark.asyncio
async def test_a_form_read_waits_out_a_self_clearing_check_once() -> None:
    """A process started again has not passed the check yet: it waits it out, then reads (§14.8)."""

    class Egress:
        cleared = False

        async def fetch(self, request: FetchRequest) -> FetchResponse:
            body = b"<ul><li>H-1234 confirmed</li></ul>" if self.cleared else CHECK.encode()
            return FetchResponse(url=request.url, status=200 if self.cleared else 503,
                                 headers={"content-type": "text/html"}, body=body)

    egress, waited = Egress(), []

    class Waiter:
        async def wait_out(self, url: str) -> bool:
            waited.append(url)
            egress.cleared = True
            return True

    driver = FormDriver(egress, clock=FakeClock(), ids=SequentialIds(), waiter=Waiter())  # type: ignore[arg-type]
    context = ExecutionContext(task_id="task_1", node_id="node_1", step=1, asked_by=PERSON, attended=True)
    response = await driver._get("https://hotel.example/bookings", context)
    assert response.status == 200 and waited == ["https://hotel.example/bookings"]
