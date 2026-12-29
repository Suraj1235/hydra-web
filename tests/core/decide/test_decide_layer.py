"""Loop chooser, page state, done check, choose, rung choice, calibration and bindings."""

from __future__ import annotations

from datetime import timedelta

import pytest

from hydra_aci.core.decide.bindings import bind_value, field_source
from hydra_aci.core.decide.calibrate import (NEVER, Calibration, precision_lower_bound, softmax,
                                             threshold_for_precision)
from hydra_aci.core.decide.choose import rank_by_facts
from hydra_aci.core.decide.donecheck import judge
from hydra_aci.core.decide.inputs import extract_inputs
from hydra_aci.core.decide.layer import LocalDecisionLayer
from hydra_aci.core.decide.loops import choose_loop
from hydra_aci.core.decide.pagestate import classify_page
from hydra_aci.core.decide.rungs import choose_rung
from hydra_aci.core.ports import ElementCandidate, Option, Snapshot, WebMcpTool
from hydra_aci.core.schema import (AlternateBinding, DescriptorState, DriftCheck, DriftLevel, ElementDescriptor,
                                   Expectation, HttpBinding, IdentityMode, Loop, McpBinding, Method, Observation,
                                   OperationVerb, PageState, PredicateOp, Rung, ShapePredicate, SideEffect,
                                   SiteProfile, Source, SourcePolicy, Trust, ValidationRecord, ValuePredicate,
                                   Verdict, WebMcpBinding)
from hydra_aci.core.testing import RecordingSink, make_capability, make_key, make_param
from hydra_aci.core.testing.state import START

TODAY = START.date()


def command(site: str, verb: str, entity: str, effect: str = "read", **fields: object):  # type: ignore[no-untyped-def]
    key = make_key(OperationVerb(verb), entity, site, SideEffect(effect))
    fields.setdefault("params", (make_param("query", required=False),))
    return make_capability(key=key, name=f"{verb}_{entity.lower()}", **fields)


FLIGHTS = [command("skyhop.example", "search", "Flight"),
           command("skyhop.example", "create", "FlightReservation", "financial")]


# --- loop chooser -------------------------------------------------------------


@pytest.mark.parametrize(("goal", "known", "loop"), [
    ("Make a command that checks my data usage", True, Loop.BUILD),
    ("What is the cheapest flight to Lisbon next week?", False, Loop.RESEARCH),
    ("Compare prices on northwind.example and pantry.example", False, Loop.RESEARCH),
    ("Renew my library books", False, Loop.EXPLORE),
    ("Find flights from Zurich to Lisbon on SkyHop", True, Loop.PROCEDURE),
    ("How much is a flight to Rome on SkyHop?", True, Loop.PROBE),
    ("Book a flight to Rome on SkyHop", True, Loop.PROCEDURE),
    ("कल रोम की फ्लाइट कितने की है?", True, Loop.PROBE),
])
def test_the_loop_follows_the_goal_and_the_site(goal: str, known: bool, loop: Loop) -> None:
    """SPN-19/21: a local chooser picks the loop and may pick a harder one than implied."""

    choice = choose_loop(goal, profile=None, commands=FLIGHTS if known else [], now=START)
    assert choice.loop is loop and choice.reason


def test_an_unvalidated_payment_is_negotiated_step_by_step() -> None:
    """SPN-19: stakes matter; a payment with no saved routine goes form by form."""

    search = command("skyhop.example", "search", "Flight")
    assert choose_loop("Buy a flight to Rome", profile=None, commands=[search], now=START).loop is Loop.NEGOTIATE


def test_broken_commands_are_repaired_and_old_profiles_explored() -> None:
    """SPN-19: the site's familiarity (health, dossier age) changes the loop."""

    broken = command("skyhop.example", "search", "Flight", validation=ValidationRecord(
        state=DescriptorState.ADMITTED, health=0.3, demoted=True))
    assert choose_loop("Find flights to Rome", profile=None, commands=[broken], now=START).loop is Loop.REPAIR
    stale = SiteProfile(site="skyhop.example", last_explored=START - timedelta(days=30))
    unvalidated = command("skyhop.example", "search", "Flight",
                          validation=ValidationRecord(state=DescriptorState.VALIDATED, health=0.7))
    choice = choose_loop("Find flights to Rome", profile=stale, commands=[unvalidated], now=START)
    assert choice.loop is Loop.EXPLORE and "old" in choice.reason


# --- page state ---------------------------------------------------------------


def page(title: str = "Home", text: str = "Welcome", elements: tuple[tuple[str, str, dict[str, str]], ...] = (),
         state: PageState = PageState.LOADED) -> Snapshot:
    found = tuple(ElementCandidate(f"h{i}", ElementDescriptor(role=r, name=n, attrs=a))
                  for i, (r, n, a) in enumerate(elements))
    return Snapshot(url="https://x.example/", title=title, epoch=1, state=state, elements=found, text=text)


@pytest.mark.parametrize(("snapshot", "state"), [
    (page("Just a moment...", "Checking your browser"), PageState.WALL),
    (page("Verify", "Please verify you are a human"), PageState.WALL),
    (page("How CAPTCHAs work", "Many sites ask are you a robot. " * 80), PageState.LOADED),
    (page("Sign in", "Sign in to continue", (("textbox", "Email", {}),
                                             ("textbox", "Password", {"type": "password"}))), PageState.LOGIN),
    (page("Create your account", "Already a member? Sign in", (("textbox", "Password", {"type": "password"}),
                                                              ("textbox", "Repeat password", {"type": "password"}))),
     PageState.LOADED),
    (page("Your basket", "Total CHF 500"), PageState.LOADED),
    (page("Billing", "Balance due: CHF 404.00"), PageState.LOADED),
    (page("404 - Page not found", "Sorry"), PageState.ERROR),
    (page("Oops", "Something went wrong."), PageState.ERROR),
    (page("Shop", "We use cookies", (("dialog", "Cookies", {}),)), PageState.OVERLAY),
    (page("Order", "Thank you for your order. Your order is confirmed."), PageState.DONE),
    (page("Shop", "Loading", state=PageState.LOADING), PageState.LOADING),
])
def test_page_state_is_read_from_rules(snapshot: Snapshot, state: PageState) -> None:
    """SPN-36: walls, sign-in, overlays, errors and done are recognised without a model."""

    assert classify_page(snapshot) is state


# --- done check ---------------------------------------------------------------


def value_is(expected: object, op: PredicateOp = PredicateOp.EQUALS) -> Expectation:
    return Expectation(value=ValuePredicate(op=op, expected=expected))


@pytest.mark.parametrize(("expect", "seen", "verdict"), [
    (value_is(2), "2", Verdict.PASSED),
    (value_is(189), "CHF 189.00", Verdict.PASSED),
    (value_is(189), "CHF 198.00", Verdict.FAILED),
    (value_is("2027-01-20"), "20 January 2027", Verdict.PASSED),
    (value_is("2027-01-20"), "21/01/2027", Verdict.FAILED),
    (value_is("2027-03-05"), "03/05/2027", Verdict.UNSURE),
    (value_is("19:00"), "7:00 PM", Verdict.PASSED),
    (value_is("(a+)+$", PredicateOp.MATCHES), "aaaa!", Verdict.UNSURE),
])
def test_values_are_compared_as_values(expect: Expectation, seen: str, verdict: Verdict) -> None:
    """SPN-64: a field holding the value passes however the site writes it; doubt is unsure."""

    assert judge(expect, Observation(kind="value", value=seen)) is verdict


def test_a_weak_or_undecidable_step_is_never_passed() -> None:
    """SPN-48: no head is trained, so only an exact part passes a step."""

    weak = Expectation(text="the basket updates")
    assert judge(weak, Observation(kind="value", value="anything")) is Verdict.UNSURE
    gone = Expectation(element_gone=ElementDescriptor(role="dialog", name="Cookies"))
    assert judge(gone, Observation()) is Verdict.UNSURE
    rows = Expectation(response=ShapePredicate(status=(200,), path="$.items[0]"))
    assert judge(rows, Observation(kind="response", status=500)) is Verdict.FAILED


# --- choose -------------------------------------------------------------------


OFFERS = [Option("a", "LX 318", {"price": "CHF 189", "depart": "07:05", "stops": 0}),
          Option("b", "BA 711", {"price": "CHF 1,204", "depart": "2:10 PM", "stops": 0}),
          Option("c", "TP 939", {"price": "CHF 150", "depart": "09:40", "stops": 1})]


@pytest.mark.parametrize(("question", "chosen"), [
    ("the cheapest nonstop flight", "a"),
    ("the cheapest flight", "c"),
    ("the second cheapest", "a"),
    ("the most expensive", "b"),
    ("the earliest nonstop", "a"),
    ("the latest departure", "b"),
    ("a flight under CHF 160", "c"),
    ("BA 711", "b"),
    ("not the cheapest one", None),
    ("the fifth cheapest", None),
    ("the cheapest under $300", None),
])
def test_offers_are_ranked_from_typed_facts(question: str, chosen: str | None) -> None:
    """SPN-35/38: facts answer what they can; a negation, an odd ordinal or a currency clash defers."""

    assert rank_by_facts(question, OFFERS) == chosen


@pytest.mark.asyncio
async def test_a_choice_it_cannot_settle_defers_and_says_so() -> None:
    """SPN-38/62: tier 3 returns None, logs which part deferred and emits one event."""

    sink = RecordingSink()
    layer = LocalDecisionLayer(encoder=None, events=sink)
    layer.encoder = None
    fares = [Option("basic", "Basic fare"), Option("flex", "Flex fare")]
    assert await layer.choose("which fare suits me best", fares) is None
    assert await layer.choose("take the Flex fare", fares) == "flex"
    assert await layer.choose("anything but the Flex fare", fares) is None
    assert [e.data["decision"] for e in sink.events] == ["choose", "choose"]


@pytest.mark.asyncio
async def test_only_verified_outcomes_become_calibration_examples() -> None:
    """SPN-39: a model's choice is a label only when the web confirmed or refuted it."""

    layer = LocalDecisionLayer(encoder=None)
    layer.encoder = None
    await layer.choose("which one", [Option("x", "Alpha"), Option("y", "Beta")])
    assert layer.log.examples("choose") == []
    layer.log.chose(layer.last_decision or "", "y")
    layer.confirm(True)
    assert [answer for _, answer in layer.log.examples("choose")] == [1]


@pytest.mark.asyncio
async def test_grounding_deferrals_are_logged() -> None:
    """SPN-62: every run logs which part deferred, grounding included."""

    layer = LocalDecisionLayer(encoder=None)
    layer.encoder = None
    fields = [ElementCandidate("h0", ElementDescriptor(role="textbox", name="From")),
              ElementCandidate("h1", ElementDescriptor(role="textbox", name="To"))]
    found = await layer.ground("departure city", fields)
    assert found is not None and found.handle == "h0"
    assert await layer.ground("discount code", fields) is None
    kinds = [(r.kind, r.tier) for r in layer.log.records.values()]
    assert kinds == [("grounding", 2), ("grounding", 3)]


# --- calibration --------------------------------------------------------------


def test_no_threshold_is_certified_on_too_few_examples() -> None:
    """SPN-47/48: 99% precision at 95% confidence needs 299 error-free accepted answers."""

    probabilities = [0.99] * 298
    assert threshold_for_precision(probabilities, [True] * 298, 0.99) == NEVER
    assert threshold_for_precision([0.99] * 299, [True] * 299, 0.99) == 0.99
    assert precision_lower_bound(100, 100) == pytest.approx(0.05 ** 0.01)
    assert precision_lower_bound(99, 100) < 0.96


def test_the_threshold_stops_where_errors_start() -> None:
    probabilities = [0.9 + i / 10_000 for i in range(600)] + [0.5] * 400
    correct = [True] * 600 + [False] * 400
    assert threshold_for_precision(probabilities, correct, 0.99) == pytest.approx(0.9)
    fitted = Calibration.fit([((2.0, 1.0), 0)] * 400)
    assert fitted.fitted and softmax((2.0, 1.0), fitted.temperature)[0] >= fitted.threshold
    assert not Calibration.fit([((2.0, 1.0), 0)] * 40).fitted


# --- rung choice --------------------------------------------------------------


def test_the_highest_usable_rung_wins_and_failures_go_down() -> None:
    """§12.6: L4 before L3 before L1; a failed feasibility check drops one rung."""

    http = HttpBinding(method=Method.GET, url="https://skyhop.example/api/flights?q={query}")
    mcp = AlternateBinding(binding=McpBinding(server="skyhop-mcp", tool="search"), rung=Rung.L4, source=Source.MCP,
                           validation=ValidationRecord(state=DescriptorState.ADMITTED))
    cap = command("skyhop.example", "search", "Flight", binding=http, alternate_bindings=(mcp,))
    admitted = SiteProfile(site="skyhop.example", last_explored=START, admitted_mcp=("skyhop-mcp",))
    assert choose_rung(cap, now=START, profile=admitted).route == "mcp"
    assert choose_rung(cap, now=START).route == "command"  # not admitted: the saved request
    assert choose_rung(cap, now=START, failed={Rung.L3}).rung is None
    assert choose_rung(cap, now=START, failed={Rung.L3}, page=page()).rung is Rung.L1
    assert choose_rung(cap, now=START, failed={Rung.L3, Rung.L1}, page=page(), reads_images=True).route == "pixels"


def test_a_page_tool_counts_only_when_its_own_page_registered_it() -> None:
    """§12.6 rule 1 and BUILD 6: a WebMCP tool from another origin's script is not offered."""

    tool = WebMcpBinding(origin="https://skyhop.example", tool="search")
    cap = command("skyhop.example", "search", "Flight", source=Source.WEBMCP, rung=Rung.L4, binding=tool,
                  trust=Trust.PUBLISHED)
    here = Snapshot(url="https://skyhop.example/", title="", epoch=1, state=PageState.LOADED)
    own = [WebMcpTool("search", "", origin="https://skyhop.example")]
    assert choose_rung(cap, now=START, page=here, webmcp_tools=own).route == "webmcp"
    foreign = [WebMcpTool("search", "", origin="https://ads.example", third_party=True)]
    assert choose_rung(cap, now=START, page=here, webmcp_tools=foreign).route == "page"


def test_broken_and_unvalidated_bindings_are_not_used() -> None:
    cap = command("skyhop.example", "search", "Flight")
    drifted = SiteProfile(site="skyhop.example", last_explored=START, drift_checks=(
        DriftCheck(capability=cap.id, at=START, drift=0.5, level=DriftLevel.BROKEN),))
    assert choose_rung(cap, now=START, profile=drifted).rung is None
    candidate = command("skyhop.example", "search", "Flight", identity=IdentityMode.AGENT,
                        validation=ValidationRecord(state=DescriptorState.CANDIDATE))
    assert choose_rung(candidate, now=START).rung is None
    assert choose_rung(candidate, now=START, found_in_this_run=True).check_first


# --- bindings -----------------------------------------------------------------


def test_a_screen_value_binds_to_the_one_field_that_holds_it() -> None:
    """SPN-59: ambiguous bindings pause rather than guess."""

    body = {"items": [{"id": "f1", "price_cents": 18900, "date": "2027-01-20"}], "count": 1}
    assert bind_value("CHF 189.00", body) == "items[0].price_cents"
    assert bind_value("20 January 2027", body) == "items[0].date"
    assert bind_value("1", {"count": 1, "page": 1}) is None


def test_a_field_is_filled_from_one_traced_source() -> None:
    """§17.3: the goal's words, a saved value or one earlier result; never a guess."""

    inputs = extract_inputs("Fly to Rome on 20 January", TODAY)
    assert field_source(make_param("destination"), inputs=inputs).key == "destination"  # type: ignore[union-attr]
    saved = field_source(make_param("phone", policy=SourcePolicy.PERSON_SAVED), saved={"phone": "079 555 01 99"})
    assert saved is not None and saved.source is SourcePolicy.PERSON_SAVED
    two = {"r.items[0].order_id": "1", "r.items[1].order_id": "2"}
    assert field_source(make_param("order_id"), results=two) is None
    assert field_source(make_param("name", policy=SourcePolicy.PERSON_ASK), inputs=inputs) is None
