"""The §14.6 binder and widget-operation inferrer, including the C.2 and C.3 measures."""

from __future__ import annotations

import random
from collections import Counter
from datetime import date, timedelta

import pytest

from hydra_aci.core.resolve.bind import Column, bind_column, bind_snapshot, bind_views, columns_from_snapshot, display_readings
from hydra_aci.core.resolve.widget import WidgetUse, encode, infer_operation
from hydra_aci.core.ports import ComponentInfo, ElementCandidate, Snapshot
from hydra_aci.core.schema import ComponentKind, ElementDescriptor, Encoding, PageState


@pytest.mark.parametrize("shown,value", [
    ("CHF 1,299.00", 1299.0), ("1.299,50 €", 1299.5), ("$12.99", 12.99), ("1 299", 1299), ("1'299 CHF", 1299),
    ("₹1,23,456", 123456), ("12.3k", 12300), ("1,2 Mio", 1_200_000), ("CHF 189.–", 189), ("−4.5", -4.5),
    ("45%", 45),
])
def test_displayed_formats_are_read(shown: str, value: float) -> None:
    """§14.6.1: displayed currency, thousands, abbreviations and European decimals."""
    assert any(abs(v - value) < 1e-6 for v, _, _ in display_readings(shown))


@pytest.mark.parametrize("shown", ["2 stops · 1h 20m", "Economy", "", "12:45 – 14:05"])
def test_text_with_no_single_number_has_no_reading(shown: str) -> None:
    """§14.6.1: text holding several numbers is not one value."""
    assert not display_readings(shown)


def _decoy_document(rng: random.Random, fmt: str, rows: int) -> tuple[list[str], dict[str, object], float]:
    scale = rng.choice((1.0, 100.0, 1000.0))
    low, high = (1_000, 90_000) if fmt == "abbreviated" else (1, 5_000)
    true = [round(rng.uniform(low, high), 2) for _ in range(rows)]
    decoy = [round(v * (1 + rng.uniform(-0.004, 0.004)), 2) for v in true]
    items = [{"amount": v * scale if scale == 1 else round(v * scale),
              "list": d * scale if scale == 1 else round(d * scale)} for v, d in zip(true, decoy)]
    shown = {
        "plain": lambda v: f"{v:.2f}", "currency": lambda v: f"CHF {v:,.2f}", "rounded": lambda v: f"{round(v):,}",
        "abbreviated": lambda v: f"{v / 1000:.1f}k",
        "european": lambda v: f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") + " €",
    }[fmt]
    return [shown(v) for v in true], {"data": {"items": items}}, scale


def test_a_correlated_decoy_within_0_4_percent_is_never_bound() -> None:
    """EXE-57 / C.2: 3,000 trials, five formats; wrong 0, uniquely right over 90%."""

    rng = random.Random(7)
    results: Counter[str] = Counter()
    for n in range(3_000):
        fmt = ("plain", "currency", "rounded", "abbreviated", "european")[n % 5]
        shown, document, scale = _decoy_document(rng, fmt, 1 + n % 7)
        outcome = bind_column(Column(tuple(shown)), [document])
        if outcome.binding is None:
            results["abstain"] += 1
        else:
            ok = outcome.binding.path == "$.data.items[*].amount" and outcome.binding.scale == scale
            results["right" if ok else "wrong"] += 1
    assert results["wrong"] == 0
    assert results["right"] / 3_000 > 0.9


def test_ties_are_decided_by_label_or_a_second_view_and_otherwise_abstain() -> None:
    """§14.6.1 step 5: never guess."""
    same = {"rows": [{"price": 10, "list_price": 10}, {"price": 20, "list_price": 20}]}
    assert bind_column(Column(("10", "20")), [same]).binding is None
    labelled = bind_column(Column(("10", "20"), label="Price"), [same]).binding
    assert labelled is not None and labelled.path == "$.rows[*].price" and labelled.how == "label"
    other = {"rows": [{"price": 30, "list_price": 35}]}
    second = bind_views([(Column(("10", "20")), [same]), (Column(("30",)), [other])])
    assert second.binding is not None and second.binding.path == "$.rows[*].price"


def test_columns_come_from_tables_repeated_rows_and_labelled_lines() -> None:
    """§14.6.1 step 1: values and labels from the snapshot."""
    cells = tuple(ElementCandidate(handle=f"{i}{f}", text=t, descriptor=ElementDescriptor(
        role="cell", name=t, row_key=str(i), attrs={"data-field": f}))
        for i, (a, b) in enumerate((("Mug", "CHF 9"), ("Pot", "CHF 30"))) for f, t in (("name", a), ("price", b)))
    table = ComponentInfo(kind=ComponentKind.TABLE, element=ElementDescriptor(role="table"),
                          state={"columns": ["Plan", "Requests"], "rows": [["Free", "60"], ["Pro", "900"]]})
    snapshot = Snapshot(url="https://s.example/", title="", epoch=1, state=PageState.LOADED, elements=cells,
                        components=(table,), text="Balance: CHF 120.50\nHello: world")
    columns = {(c.label, c.values) for c in columns_from_snapshot(snapshot)}
    assert ("Requests", ("60", "900")) in columns and ("price", ("CHF 9", "CHF 30")) in columns
    assert ("Balance", ("CHF 120.50",)) in columns


def _value(kind: str, rng: random.Random) -> object:
    if kind == "date":
        return (date(2027, 1, 1) + timedelta(days=rng.randrange(360))).isoformat()
    if kind == "price":
        return rng.choice((rng.randrange(1, 30), rng.randrange(20, 900), rng.randrange(1, 12) * 100))
    return rng.choice(("price", "rating", "newest", "name"))


def _uses(kind: str, rng: random.Random, k: int) -> tuple[list[WidgetUse], Encoding, str]:
    encoding = {"date": Encoding(kind="date", format=rng.choice(
        ("%Y-%m-%d", "%d-%m-%Y", "%m/%d/%Y", "%d.%m.%Y", "%Y%m%d", "epoch_s"))),
        "price": Encoding(kind="number", scale=rng.choice((1.0, 100.0, 1000.0))), "sort": Encoding(kind="raw")}[kind]
    key = {"date": "d", "price": "max", "sort": "order"}[kind]
    uses = []
    for _ in range(k):
        value = _value(kind, rng)
        params = {"page": str(rng.randrange(1, 4)), "n": str(rng.randrange(1, 30)), key: encode(value, encoding)}
        uses.append(WidgetUse(value=value, url="https://x.test/s?" + "&".join(f"{a}={b}" for a, b in params.items())))
    return uses, encoding, key


@pytest.mark.parametrize("k", [1, 2, 3])
def test_strict_inference_is_never_wrong(k: int) -> None:
    """EXE-59/60 / C.3: noise parameters, six date encodings, units/cents/thousands."""

    rng = random.Random(11 + k)
    results: Counter[str] = Counter()
    for n in range(1_500):
        kind = ("date", "price", "sort")[n % 3]
        uses, encoding, key = _uses(kind, rng, k)
        operation = infer_operation(uses, strict=True)
        if operation is None:
            results["abstain"] += 1
            continue
        fresh = _value(kind, rng)
        url, _ = operation.build(fresh)
        results["right" if f"{key}={encode(fresh, encoding)}" in url else "wrong"] += 1
    assert results["wrong"] == 0 and results["right"] / 1_500 > 0.9


def test_an_unchanged_token_is_not_the_widgets_and_ambiguity_abstains_under_strict() -> None:
    """§14.6.2: the strict rule."""
    use = WidgetUse(value=2, url="https://x.test/s?page=2&adults=2")
    assert infer_operation([use], strict=True) is None
    named = infer_operation([use], name="adults", strict=False)
    assert named is not None and named.key == "adults"
    changed = WidgetUse(value=2, url=use.url, before_url="https://x.test/s?page=2&adults=1")
    strict = infer_operation([changed], strict=True)
    assert strict is not None and strict.build(3)[0].endswith("page=2&adults=3")
    same_day_and_month = WidgetUse(value="2027-05-05", url="https://x.test/s?d=05/05/2027")
    assert infer_operation([same_day_and_month], strict=True) is None


def test_a_value_in_a_path_or_json_body_is_rebuilt_and_cache_busters_dropped() -> None:
    """§14.6.2: build the request for a new value."""
    basel = WidgetUse(value="Basel", url="https://x.test/city/basel/events?_=123")
    assert infer_operation([basel]) is None  # lower case or slug? one word cannot tell
    path = infer_operation([basel], strict=False)
    assert path is not None and path.where == "path"
    assert path.build("Zurich")[0] == "https://x.test/city/zurich/events"
    slug = infer_operation([basel, WidgetUse(value="New York", url="https://x.test/city/new-york/events")])
    assert slug is not None and slug.build("San Jose")[0].endswith("/city/san-jose/events")
    body = infer_operation([WidgetUse(value=3, url="https://x.test/q", body=b'{"filter":{"max":300}}'),
                            WidgetUse(value=5, url="https://x.test/q", body=b'{"filter":{"max":500}}')])
    assert body is not None and body.build(7)[1] == b'{"filter": {"max": 700}}'


def test_rows_rendered_as_plain_lines_bind_to_the_captured_response() -> None:
    """§14.6.1 on a list without table roles: "CHF 204.00" is price_cents at scale 100."""

    text = ("main\n  U21045 15:20 – 19:15 1 stop CHF 204.00\n  [e10] link \"Select U21045 15:20\"\n"
            "  LX803 16:10 – 17:50 Nonstop CHF 159.00\n  [e11] link \"Select LX803 16:10\"\n")
    response = {"results": [
        {"flight": "U21045", "depart": "15:20", "arrive": "19:15", "stops": 1, "price_cents": 20400, "id": "x-U21045"},
        {"flight": "LX803", "depart": "16:10", "arrive": "17:50", "stops": 0, "price_cents": 15900, "id": "x-LX803"}]}
    snapshot = Snapshot(url="https://f.example/", title="Flights", epoch=1, state=PageState.LOADED, text=text)
    bound = {b.path: b.scale for b in bind_snapshot(snapshot, [response])}
    assert bound == {"$.results[*].flight": 1.0, "$.results[*].depart": 1.0, "$.results[*].arrive": 1.0,
                     "$.results[*].price_cents": 100.0}


def test_a_seat_that_looks_like_billions_binds_as_text() -> None:
    """§14.6.1: a value equal to the raw string binds as text."""
    outcome = bind_column(Column(("12B", "14B"), "seat"), [{"rows": [{"seat": "12B"}, {"seat": "14B"}]}])
    assert outcome.binding is not None and outcome.binding.path == "$.rows[*].seat"


def test_tables_as_the_page_runtime_reports_them_bind_and_never_crash() -> None:
    """§14.6.1: The real snapshot: a table component with a row *count*, and the cells as ``a | b`` text lines."""

    text = ("  table\n    Day | Time | Class | Spots | \n"
            "    Monday 11 January | 12:15 | Yoga | 3 left | Book Yoga (e4] button \"Book Yoga\"\n"
            "    Monday 11 January | 18:00 | HIIT | 6 left | Book HIIT (e5] button \"Book HIIT\"\n")
    element = ElementDescriptor(role="table", name="")
    snapshot = Snapshot(url="https://g.example/", title="Timetable", epoch=1, state=PageState.LOADED, text=text,
                        components=(ComponentInfo(ComponentKind.TABLE, element,
                                                  {"rows": 3, "columns": ["Day", "Time", "Class", "Spots"]}),))
    response = {"classes": [{"time": "12:15", "type": "Yoga", "spots": 3}, {"time": "18:00", "type": "HIIT",
                                                                           "spots": 6}]}
    assert {b.path for b in bind_snapshot(snapshot, [response])} == {
        "$.classes[*].time", "$.classes[*].type", "$.classes[*].spots"}
