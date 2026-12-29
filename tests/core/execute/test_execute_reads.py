"""Request rungs: typed values with evidence, feasibility, descent, failure classes and pagination."""

from __future__ import annotations

import json
from typing import Any

import pytest

from execute_support import BASE, arg, harness, read_capability, respond
from hydra_aci.core.ports import EgressError, FetchRequest, FetchResponse
from hydra_aci.core.schema import (AlternateBinding, BodyTemplate, DerivedValue, DescriptorState, FailureClass,
                                   FreshnessClass, HttpBinding, Method, OutputSchema, Pagination, QueryParam, Rung,
                                   Source, SourcePolicy, Trust, ValidationRecord, Verdict, WallKind)
from hydra_aci.core.testing import make_param

pytestmark = pytest.mark.asyncio

PRODUCTS = {"total": 2, "products": [
    {"id": "p1", "title": "Mug", "price": 12.5, "available": True, "q": "mug"},
    {"id": "p2", "title": "Big mug", "price": 14, "available": False, "q": "mug"}]}


async def test_a_read_returns_timed_values_each_bound_to_its_evidence() -> None:
    """EXE-1/48, SCH values: every value has its read time, class and the record that holds it."""

    h = harness()
    h.egress.add_json(f"{BASE}/api/products?q=mug", PRODUCTS)
    h.clock.advance(30)
    result = await h.executor.run(read_capability(), {"q": arg("mug")}, h.context())

    assert result.verdict is Verdict.PASSED and result.failure is None
    assert [r["title"].value for r in result.rows] == ["Mug", "Big mug"]
    price = result.rows[0]["price"]
    assert price.class_ is FreshnessClass.PRICE and price.read_at == h.clock.now()
    assert price.name == "products[0].price"
    record = await h.store.get_evidence(price.evidence)
    assert record is not None and record.observed.status == 200 and record.read_at == h.clock.now()
    assert record.observed.value["rows"][0]["title"] == "Mug"  # grounding can find the value
    assert result.values["total"].value == 2 and result.values["row_count"].value == 2
    assert result.values["row_count"].derived_from == ()


async def test_an_unknown_missing_or_ill_typed_argument_sends_nothing() -> None:
    """Machine-checkable constraints are enforced before the request (arXiv 2609.00035)."""

    h = harness()
    capability = read_capability(url=f"{BASE}/api/products?q={{q}}&n={{n}}",
                                 params=(make_param("q"), make_param("n", "integer")))
    for args in ({"q": arg("mug")}, {"q": arg("mug"), "n": arg("five")}, {"q": arg("m"), "n": arg(1), "x": arg(1)}):
        result = await h.executor.run(capability, args, h.context())
        assert result.verdict is Verdict.FAILED and result.failure is FailureClass.REJECTION
        assert result.detail.startswith("NOT COMPLETED")
        assert result.evidence[0].check.pre is Verdict.FAILED
    assert h.egress.requests == []


async def test_an_optional_query_value_is_added_only_when_given() -> None:
    """OpenAPI optional parameters come from their QueryParam mapping."""

    h = harness()
    params = (make_param("q"), make_param("color", required=False).evolve(maps_to=(QueryParam(key="colour"),)))
    h.egress.add_json(f"{BASE}/api/products?q=mug", {"products": []})
    h.egress.add_json(f"{BASE}/api/products?q=mug&colour=red%20wine", {"products": []})
    capability = read_capability(params=params)
    assert (await h.executor.run(capability, {"q": arg("mug")}, h.context())).verdict is Verdict.PASSED
    assert (await h.executor.run(capability, {"q": arg("mug"), "color": arg("red wine")}, h.context(step=1))
            ).verdict is Verdict.PASSED


async def test_a_value_cannot_add_a_path_segment_or_query_parameter() -> None:
    h = harness()
    capability = read_capability(url=f"{BASE}/api/items/{{q}}")
    h.egress.add_json(f"{BASE}/api/items/a%2Fadmin%3Fx%3D1", {"id": "x"})
    result = await h.executor.run(capability, {"q": arg("a/admin?x=1")}, h.context())
    assert result.verdict is Verdict.PASSED, result.detail
    sent = len(h.egress.requests)
    for step, value in enumerate(("..", "../admin"), start=1):
        refused = await h.executor.run(capability, {"q": arg(value)}, h.context(step=step))
        assert refused.verdict is Verdict.FAILED and "dot segment" in refused.detail, refused.detail
    assert len(h.egress.requests) == sent


async def test_a_dropped_filter_makes_the_read_unsure_not_passed() -> None:
    """The silent drop: 200 and a plausible superset (arXiv 2609.00035) is never 'verified'."""

    h = harness()
    rows = [{"id": "f1", "origin": "LHR"}, {"id": "f2", "origin": "LGW"}]
    h.egress.add_json(f"{BASE}/api/products?origin=LHR", {"items": rows})
    capability = read_capability(url=f"{BASE}/api/products?origin={{origin}}", params=(make_param("origin"),))
    result = await h.executor.run(capability, {"origin": arg("LHR")}, h.context())
    assert result.verdict is Verdict.UNSURE
    assert result.detail.startswith("NOT VERIFIED") and "origin" in result.detail and "LGW" in result.detail


@pytest.mark.parametrize(("status", "body", "failure", "word"), [
    (422, {"errors": [{"field": "q", "message": "is invalid"}]}, FailureClass.REJECTION, "422"),
    (409, {"error": "This item is sold out"}, FailureClass.GOAL_UNMET, "sold out"),
    (503, {"error": "maintenance"}, FailureClass.GOAL_UNMET, "503"),
    (401, {"error": "sign in"}, FailureClass.WRONG_STATE, "401"),
    (403, {"error": "forbidden"}, FailureClass.WALL_OR_RATE_LIMIT, "403"),
    (200, {"error": "no such thing", "success": False}, FailureClass.UNKNOWN, "error"),
])
async def test_each_refusal_lands_in_one_failure_class_and_says_so(status: int, body: Any, failure: FailureClass,
                                                                   word: str) -> None:
    """EXE-107, EXE-119: one class from the answer the step holds; the result says it did not complete."""

    h = harness()
    h.egress.add_json(f"{BASE}/api/products?q=mug", body, status=status)
    result = await h.executor.run(read_capability(), {"q": arg("mug")}, h.context())
    assert result.verdict is Verdict.FAILED and result.failure is failure, result.detail
    assert result.detail.startswith(f"NOT COMPLETED ({failure.value})") and word in result.detail
    assert result.evidence and result.evidence[-1].check.post is Verdict.FAILED
    if status in (401, 403):
        assert result.wall is not None and result.wall.kind in (WallKind.SIGN_IN, WallKind.REFUSAL)


async def test_a_short_rate_limit_is_waited_out_and_a_long_one_is_reported() -> None:
    """EXE-99/114: the site's bucket is waited on within bounds; nothing else is tried after."""

    h = harness()
    answers = [respond({"error": "slow down"}, 429, {"retry-after": "7"}), respond(PRODUCTS)]
    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = lambda r: answers.pop(0)(r)
    start = h.clock.monotonic()
    result = await h.executor.run(read_capability(), {"q": arg("mug")}, h.context())
    assert result.verdict is Verdict.PASSED and h.clock.monotonic() - start >= 7

    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = respond({}, 429, {"retry-after": "4000"})
    before = len(h.egress.requests)
    result = await h.executor.run(read_capability(), {"q": arg("mug")}, h.context(step=1))
    assert result.verdict is Verdict.FAILED and result.failure is FailureClass.WALL_OR_RATE_LIMIT
    assert result.wall is not None and result.wall.kind is WallKind.RATE_LIMIT and result.wall.retry_after
    assert len(h.egress.requests) == before + 1


async def test_a_lost_connection_is_read_once_more_then_reported_lost() -> None:
    """EXE-112: a read retries once; the second loss is a LOSS failure."""

    h = harness()
    calls = {"n": 0}

    def flaky(request: FetchRequest) -> FetchResponse:
        calls["n"] += 1
        if calls["n"] == 1:
            raise EgressError("reset")
        return respond(PRODUCTS)(request)

    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = flaky
    assert (await h.executor.run(read_capability(), {"q": arg("mug")}, h.context())).verdict is Verdict.PASSED

    def down(request: FetchRequest) -> FetchResponse:
        raise EgressError("refused")

    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = down
    result = await h.executor.run(read_capability(), {"q": arg("mug")}, h.context(step=1))
    assert result.verdict is Verdict.FAILED and result.failure is FailureClass.LOSS


async def test_a_broken_request_drops_one_rung_and_records_drift() -> None:
    """EXE-19: a failed feasibility check never stops the run; the next binding answers."""

    h = harness()
    fallback = AlternateBinding(binding=HttpBinding(method=Method.GET, url=f"{BASE}/search.json?q={{q}}"),
                                rung=Rung.L3, source=Source.OBSERVED_REQUEST)
    capability = read_capability(alternate_bindings=(fallback,))
    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = respond(b"<html>gone</html>", 404)
    h.egress.add_json(f"{BASE}/search.json?q=mug", PRODUCTS)
    result = await h.executor.run(capability, {"q": arg("mug")}, h.context())
    assert result.verdict is Verdict.PASSED and len(result.rows) == 2
    assert "after L3 observed_request failed" in result.detail
    assert [e.check.post for e in result.evidence] == [Verdict.FAILED, Verdict.PASSED]
    profile = await h.store.get_profile("shop.example")
    assert profile is not None and profile.drift_checks[-1].capability == capability.id


async def test_a_missing_bound_field_is_drift_not_success() -> None:
    """EXE-16: §15.4: a learned command whose bound field vanished is broken."""

    h = harness()
    h.egress.add_json(f"{BASE}/api/products?q=mug", {"products": [{"title": "Mug"}]})
    capability = read_capability(output=OutputSchema(source_paths=("$.products[*].price",)))
    result = await h.executor.run(capability, {"q": arg("mug")}, h.context())
    assert result.verdict is Verdict.FAILED and "$.products[*].price is missing" in result.detail
    assert result.rows == ()


async def test_a_published_schema_is_enforced_and_nulls_are_allowed() -> None:
    """§12.1.4: a result that does not match the published schema is a failed step."""

    h = harness()
    schema = {"type": "object", "required": ["products"], "properties": {"products": {
        "type": "array", "items": {"type": "object", "properties": {"price": {"type": "number"}}}}}}
    capability = read_capability(source=Source.OPENAPI, trust=Trust.PUBLISHED,
                                 output=OutputSchema(schema_=schema))
    h.egress.add_json(f"{BASE}/api/products?q=a", {"products": [{"price": None}]})
    h.egress.add_json(f"{BASE}/api/products?q=b", {"products": [{"price": "ten"}]})
    assert (await h.executor.run(capability, {"q": arg("a")}, h.context())).verdict is Verdict.PASSED
    bad = await h.executor.run(capability, {"q": arg("b")}, h.context(step=1))
    assert bad.verdict is Verdict.FAILED and "schema" in bad.detail


async def test_a_wall_served_with_200_is_not_content() -> None:
    """EXE-96/97: a short challenge page is a wall, never an answer."""

    h = harness()
    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = respond(
        b"<html><body>Verify you are human to continue</body></html>", 200, {"content-type": "text/html"})
    result = await h.executor.run(read_capability(), {"q": arg("mug")}, h.context())
    assert result.verdict is Verdict.FAILED and result.failure is FailureClass.WALL_OR_RATE_LIMIT
    assert result.wall is not None and result.wall.kind is WallKind.INTERACTIVE_CHECK


async def test_a_weak_postcondition_is_unsure() -> None:
    """§13.5.11: a weak expectation never passes."""

    from hydra_aci.core.schema import Expectation

    h = harness()
    h.egress.add_json(f"{BASE}/api/products?q=mug", PRODUCTS)
    capability = read_capability(expected=Expectation(text="products listed"),
                                 state=DescriptorState.CANDIDATE, post=())
    result = await h.executor.run(capability, {"q": arg("mug")}, h.context())
    assert result.verdict is Verdict.UNSURE and "weak" in result.detail


async def test_a_retired_or_unadmitted_command_is_not_run() -> None:
    h = harness()
    observed = read_capability(state=DescriptorState.OBSERVED)
    result = await h.executor.run(observed, {"q": arg("mug")}, h.context())
    assert result.verdict is Verdict.FAILED and "not_admitted" in result.detail
    retired = read_capability(validation=ValidationRecord(state=DescriptorState.ADMITTED, rejected_repairs=5))
    result = await h.executor.run(retired, {"q": arg("mug")}, h.context(step=1))
    assert "retired" in result.detail and h.egress.requests == []


async def test_a_session_read_without_the_persons_page_is_not_sent_anonymously() -> None:
    """EXE-17/100: an anonymous replay of a personal read could show nothing and look true."""

    from hydra_aci.core.schema import AuthRequirement, IdentityMode

    h = harness()
    capability = read_capability(identity=IdentityMode.PERSON_SESSION, auth=AuthRequirement.SESSION)
    result = await h.executor.run(capability, {"q": arg("mug")}, h.context())
    assert result.verdict is Verdict.FAILED and "signed-in session" in result.detail
    assert result.wall is not None and result.wall.kind is WallKind.SIGN_IN and h.egress.requests == []


async def test_a_session_read_uses_the_persons_page_when_it_can() -> None:
    from execute_support import page
    from hydra_aci.core.schema import AuthRequirement, IdentityMode

    seen: list[FetchRequest] = []

    class InPage:
        async def fetch(self, page: Any, request: FetchRequest) -> FetchResponse:
            seen.append(request)
            return respond(PRODUCTS)(request)

    h = harness(session=InPage())
    capability = read_capability(identity=IdentityMode.PERSON_SESSION, auth=AuthRequirement.SESSION)
    result = await h.executor.run(capability, {"q": arg("mug")}, h.context(page=page()))
    assert result.verdict is Verdict.PASSED and seen and h.egress.requests == []
    assert seen[0].identity is IdentityMode.PERSON_SESSION


async def test_a_validated_search_post_arms_the_gate_for_exactly_its_body() -> None:
    """§12.1.4: a POST read leaves only as the one approved body; an unvalidated one does not leave."""

    h = harness()
    capability = read_capability(method=Method.POST, url=f"{BASE}/api/search",
                                 body=BodyTemplate(template={"query": "{q}", "limit": 5}))
    h.egress.add_json(f"{BASE}/api/search", PRODUCTS, method="POST")
    result = await h.executor.run(capability, {"q": arg("mug")}, h.context())
    assert result.verdict is Verdict.PASSED, result.detail
    assert json.loads(h.egress.requests[-1].body) == {"query": "mug", "limit": 5}
    assert not h.gate.check.__self__._armed  # type: ignore[attr-defined]  # disarmed afterwards

    unvalidated = read_capability(method=Method.POST, url=f"{BASE}/api/search",
                                  body=BodyTemplate(template={"query": "{q}"}), state=DescriptorState.CANDIDATE)
    result = await h.executor.run(unvalidated, {"q": arg("mug")}, h.context(step=1))
    assert result.verdict is Verdict.FAILED and "unvalidated POST" in result.detail
    assert len(h.egress.requests) == 1


async def test_a_run_time_token_is_fetched_fresh_and_never_recorded() -> None:
    """§12.2.2: CSRF and public keys come from their declared source at run time."""

    h = harness()
    h.egress.routes[("GET", f"{BASE}/")] = respond(b'<meta name="api-key" content="k-9a8b7c">', 200,
                                                   {"content-type": "text/html"})
    h.egress.add_json(f"{BASE}/api/products?q=mug&key=k-9a8b7c", PRODUCTS)
    capability = read_capability(url=f"{BASE}/api/products?q={{q}}&key={{api_key}}",
                                 derived=(DerivedValue(name="api_key", origin="meta", selector="api-key"),))
    result = await h.executor.run(capability, {"q": arg("mug")}, h.context())
    assert result.verdict is Verdict.PASSED, result.detail

    gone = read_capability(url=f"{BASE}/api/products?q={{q}}&key={{api_key}}",
                           derived=(DerivedValue(name="api_key", origin="meta", selector="absent"),))
    result = await h.executor.run(gone, {"q": arg("mug")}, h.context(step=1))
    assert result.verdict is Verdict.FAILED and "no longer holds" in result.detail


async def test_a_secret_argument_is_released_at_the_field_and_redacted_from_records() -> None:
    from hydra_aci.core.testing import FakeVault

    h = harness(vault=FakeVault({"secret:card_alias": ("shop.example", "tok-SECRET-777")}))
    h.egress.add_json(f"{BASE}/api/products?q=tok-SECRET-777", PRODUCTS)
    capability = read_capability()
    result = await h.executor.run(capability, {"q": arg(None, handle="secret:card_alias")}, h.context())
    assert result.verdict is Verdict.PASSED
    records = await h.store.evidence_for_task("task_1")
    assert all("tok-SECRET-777" not in r.to_json().decode() for r in records)
    assert any("[REDACTED]" in (r.source.url or "") for r in records)


async def test_a_rejected_date_is_rewritten_once_from_its_source_and_remembered() -> None:
    """EXE-36/110: refill in the stated format once; the format is used first next time (EXE-120)."""

    h = harness()
    reject = respond({"errors": [{"field": "date", "message": "date must be DD/MM/YYYY"}]}, 422)
    h.egress.routes[("GET", f"{BASE}/api/products?date=2027-03-05")] = reject
    h.egress.add_json(f"{BASE}/api/products?date=05%2F03%2F2027", PRODUCTS)
    capability = read_capability(url=f"{BASE}/api/products?date={{date}}", params=(make_param("date"),))
    first = await h.executor.run(capability, {"date": arg("2027-03-05")}, h.context())
    assert first.verdict is Verdict.PASSED, first.detail
    assert [r.url.split("=")[1] for r in h.egress.requests] == ["2027-03-05", "05%2F03%2F2027"]
    profile = await h.store.get_profile("shop.example")
    assert profile is not None and profile.dossier.error_map[0].format == "%d/%m/%Y"
    assert "2027" not in profile.dossier.error_map[0].message_pattern  # nothing the person typed

    again = await h.executor.run(capability, {"date": arg("2027-03-05")}, h.context(step=1, node="node_2"))
    assert again.verdict is Verdict.PASSED and len(h.egress.requests) == 3


async def test_a_rejected_value_without_a_stated_format_is_asked_not_invented() -> None:
    h = harness()
    h.egress.add_json(f"{BASE}/api/products?q=mug", {"errors": {"q": ["is not a valid product"]}}, status=400)
    result = await h.executor.run(read_capability(), {"q": arg("mug")}, h.context())
    assert result.failure is FailureClass.REJECTION and len(h.egress.requests) == 1


# -- pagination (§14.6.3) -------------------------------------------------------------------------


def paged(h: Any, pages: dict[str, tuple[list[str], str | None]]) -> None:
    for suffix, (ids, following) in pages.items():
        headers = {"link": f'<{following}>; rel="next"'} if following else {}
        h.egress.routes[("GET", f"{BASE}/api/products?q=mug{suffix}")] = respond(
            {"products": [{"id": i} for i in ids]}, headers=headers)


def link_capability(max_pages: int = 10) -> Any:
    return read_capability(pagination=Pagination(style="link_header", max_pages=max_pages))


async def test_pages_are_walked_only_when_asked_and_by_the_sites_own_links() -> None:
    """EXE-67/68: a goal for one page reads one; 'all' follows declared next links only."""

    h = harness()
    paged(h, {"": (["a"], f"{BASE}/api/products?q=mug&c=opaque"), "&c=opaque": (["b"], None)})
    one = await h.executor.run(link_capability(), {"q": arg("mug")}, h.context())
    assert [r["id"].value for r in one.rows] == ["a"] and "only the first page" in one.detail
    every = await h.executor.run(link_capability(), {"q": arg("mug"), "@pages": arg("all")}, h.context(step=1))
    assert [r["id"].value for r in every.rows] == ["a", "b"] and every.failure is None
    assert "complete" in every.detail and every.values["row_count"].value == 2
    assert [r["id"].name for r in every.rows] == ["products[0].id", "products[1].id"]
    assert every.rows[0]["id"].evidence != every.rows[1]["id"].evidence


@pytest.mark.parametrize(("pages", "limit", "reason"), [
    ({"": (["a"], f"{BASE}/api/products?q=mug&p=2"), "&p=2": (["b"], f"{BASE}/api/products?q=mug&p=3"),
      "&p=3": (["c"], None)}, 2, "2-page limit"),
    ({"": (["a"], "https://elsewhere.example/next")}, 10, "leaves the site"),
    ({"": (["a"], f"{BASE}/api/products?q=mug")}, 10, "repeats a page"),
    ({"": (["a"], f"{BASE}/api/products?q=mug&p=2"), "&p=2": (["a"], None)}, 10, "no new records"),
    ({"": (["a"], f"{BASE}/api/products?q=mug&p=2")}, 10, "a page failed"),
])
async def test_each_stop_rule_marks_the_list_partial_with_its_reason(
        pages: dict[str, tuple[list[str], str | None]], limit: int, reason: str) -> None:
    """EXE-69/70: complete only when the site's next links ran out; else partial with why and how many."""

    h = harness()
    paged(h, pages)
    result = await h.executor.run(link_capability(limit), {"q": arg("mug"), "@pages": arg("all")}, h.context())
    assert result.verdict is Verdict.PASSED and result.failure is FailureClass.PARTIAL_COMPLETION
    assert result.detail.startswith("PARTIAL:") and reason in result.detail, result.detail


async def test_a_cursor_walk_uses_the_servers_cursor() -> None:
    h = harness()
    h.egress.add_json(f"{BASE}/api/products?q=mug", {"items": [{"id": 1}], "next": "c2"})
    h.egress.add_json(f"{BASE}/api/products?q=mug&cursor=c2", {"items": [{"id": 2}], "next": None})
    capability = read_capability(pagination=Pagination(style="cursor", next_path="$.next", cursor_param="cursor",
                                                       items_path="$.items"))
    result = await h.executor.run(capability, {"q": arg("mug"), "@pages": arg("all")}, h.context())
    assert [r["id"].value for r in result.rows] == [1, 2] and "complete" in result.detail


async def test_a_paging_parameter_is_built_only_for_a_validated_command() -> None:
    """EXE-68: ?page=N+1 is never guessed for an unvalidated learned read."""

    h = harness()
    h.egress.add_json(f"{BASE}/api/products?q=mug", {"items": [{"id": 1}], "total_pages": 2})
    pagination = Pagination(style="page_param", cursor_param="page", items_path="$.items")
    unvalidated = read_capability(pagination=pagination, state=DescriptorState.CANDIDATE)
    result = await h.executor.run(unvalidated, {"q": arg("mug"), "@pages": arg("all")}, h.context())
    assert result.verdict is Verdict.PASSED and len(h.egress.requests) == 1


async def test_a_caller_value_the_plan_did_not_source_is_refused() -> None:
    """§17.3: a page option without evidence never reaches the site."""

    h = harness()
    result = await h.executor.run(read_capability(), {"q": arg("mug", SourcePolicy.PAGE_OPTION)}, h.context())
    assert result.verdict is Verdict.FAILED and "page option without evidence" in result.detail
    assert h.egress.requests == []
