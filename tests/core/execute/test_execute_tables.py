"""Typed tables (§14.6.3): types per column, locale numbers refused when ambiguous, counted in code."""

from __future__ import annotations

from datetime import date

import pytest

from hydra_aci.core.execute import ColumnType, digest, from_records, typed_table
from hydra_aci.core.execute.tables import parse_date, parse_number


@pytest.mark.parametrize(("text", "mark", "value"), [
    ("1,234.50", None, 1234.5), ("1.234,50", None, 1234.5), ("1.234.567", None, 1234567.0),
    ("1,23,456", None, 123456.0), ("12,5", None, 12.5), ("$2,307,162", ".", 2307162.0), ("(1,200)", ".", -1200.0),
    ("12.3k", None, 12300.0), ("1 234 567", None, 1234567.0), ("12 34", None, None),
    ("1.234", None, None), ("1.234", ",", 1234.0), ("1.234", ".", 1.234), ("2 stops", None, None),
    ("CHF 12'500.-", None, 12500.0), ("-3%", None, -3.0),
])
def test_a_number_is_read_one_way_or_refused(text: str, mark: str | None, value: float | None) -> None:
    """EXE-64: resolved from the column or the page language, else refused."""

    assert parse_number(text, mark).value == value


def test_the_column_decides_an_ambiguous_number_else_the_page_language() -> None:
    german = typed_table(["Preis"], [["1.234"], ["12,50"]])
    assert german.column("Preis").values == (1234.0, 12.5)
    unknown = typed_table(["Amount"], [["1.234"], ["5.678"]])
    assert unknown.column("Amount").values == (None, None) and unknown.column("Amount").refused == 2
    assert unknown.sum("Amount").value is None and "could not be read" in unknown.sum("Amount").reason
    by_language = typed_table(["Amount"], [["1.234"]], lang="de-DE")
    assert by_language.column("Amount").values == (1234.0,)


def test_columns_are_typed_and_aggregated_in_code() -> None:
    """EXE-62/64/65."""

    table = typed_table(["Flight ID", "Price", "Date", "Load", "Note"], [
        ["007", "€ 120,00", "13/03/2027", "81%", "direct"],
        ["019", "€ 95,50", "02/04/2027", "77%", "one stop"],
        ["020", "-", "05/04/2027", "12%", ""],
    ], lang="de-DE")
    kinds = [c.type for c in table.columns]
    assert kinds == [ColumnType.IDENTIFIER, ColumnType.MONEY, ColumnType.DATE, ColumnType.PERCENTAGE,
                     ColumnType.TEXT]
    assert table.column("flight id").values == ("007", "019", "020")
    assert table.column("Price").unit == "EUR"
    total = table.sum("Price")
    assert (total.value, total.used, total.missing) == (215.5, 2, 1)
    assert table.column("Date").values[0] == date(2027, 3, 13)
    assert table.order_by("Price") == (1, 0, 2)
    assert table.where("Load", "gt", "50") == (0, 1)


def test_mixed_currencies_are_not_added() -> None:
    table = typed_table(["Fare"], [["$10"], ["€10"]])
    assert table.column("Fare").mixed_units and table.sum("Fare").value is None


def test_an_ambiguous_date_order_is_refused() -> None:
    assert parse_date("01/02/2027") is None
    assert parse_date("01/02/2027", "dmy") == date(2027, 2, 1)
    assert parse_date("Mon, 12 Jan 2027") == date(2027, 1, 12)
    assert parse_date("January 12, 2027") == date(2027, 1, 12)


def test_a_table_is_cut_at_20000_rows_and_says_so() -> None:
    """EXE-63: beyond the cap, the count read is reported and totals are refused."""

    table = typed_table(["n"], [[str(i)] for i in range(20_001)])
    assert table.n_rows == 20_000 and table.total_rows == 20_001 and table.cut
    assert table.sum("n").value is None and "cut" in table.sum("n").reason


def test_the_digest_is_bounded_labelled_and_keeps_header_edges_and_matches() -> None:
    """EXE-66."""

    records = [{"country": f"Country {i}", "gdp": str(i * 1000)} for i in range(400)]
    records[217]["country"] = "Brazil"
    text = digest([from_records(records)], goal="GDP of Brazil")
    assert len(text) <= 6_000 and text.startswith("DIGEST")
    assert "country | gdp" in text and "Brazil" in text and "Country 0 " in text and "Country 399" in text
    assert "400 rows" in text and "not shown" in text
