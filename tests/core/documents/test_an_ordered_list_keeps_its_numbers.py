"""An HTML ordered list must keep its numbers in the captured markdown.

COUNCIL RULING B5, and the council was explicit that this is a PRODUCT defect,
not an instrument one: "Bigger than C2, on the answer path, and must NOT be fixed
as a side effect of an instrument change."

MEASURED at ba607c6 against the real `_HTMLToMarkdown`::

    <ol><li>Frankenstein</li><li>Moby Dick</li><li>Romeo and Juliet</li></ol>
    <ul><li>apples</li><li>pears</li></ul>

  ->  - Frankenstein      - apples
      - Moby Dick         - pears
      - Romeo and Juliet

    contains "3.": False    contains "3": False

`fetch_ladder.py` emitted `"\\n- "` for EVERY `<li>` regardless of parent, and
`"ol"` appeared only in a block-tag list -- no ordinal was tracked anywhere. So
an ordered list and an unordered list are byte-identical in the capture, and
**no HTML ordered list has ever yielded a numeral in any Hydra read, on any
site.**

The consequence is a whole question shape Hydra cannot answer browserlessly:
"what is #3 on the Gutenberg Top 100", "which is the 5th result", "name the
runner-up" -- the run never sees a 3 to reason about. Worse than not knowing:
the driver sees a plausible flat list and can confidently miscount it, which is
the standing order's worst outcome.

Numbering must come from the DOCUMENT, never from position in the parse: a list
can declare `<ol start="31">` (page 2 of a ranking) or `<li value="7">`, and a
capture that renumbers from 1 would state a rank the page never made.
"""

from __future__ import annotations

from hydra_aci.core.documents.html import _HTMLToMarkdown


def _render(html: str) -> str:
    parser = _HTMLToMarkdown("https://example.com")
    parser.feed(html)
    return "".join(parser._parts)


class TestOrderedListsAreNumbered:
    def test_an_ordered_list_states_its_ordinals(self) -> None:
        out = _render("<ol><li>Frankenstein</li><li>Moby Dick</li><li>Romeo and Juliet</li></ol>")
        assert "1." in out and "2." in out and "3." in out, out

    def test_the_third_item_is_identifiable_as_third(self) -> None:
        out = _render("<ol><li>Frankenstein</li><li>Moby Dick</li><li>Romeo and Juliet</li></ol>")
        third = [ln for ln in out.splitlines() if "Romeo" in ln]
        assert third and third[0].strip().startswith("3."), third

    def test_an_unordered_list_is_still_a_bullet(self) -> None:
        out = _render("<ul><li>apples</li><li>pears</li></ul>")
        assert "- apples" in out
        assert "1." not in out


class TestTheDocumentDeclaresTheNumbers:
    """Rank must never be invented from parse position."""

    def test_an_ol_start_attribute_is_honoured(self) -> None:
        # Page 2 of a ranking. Renumbering from 1 would state a rank the page
        # never made -- exactly the confident-wrong-answer failure mode.
        out = _render("<ol start='31'><li>Thirty-first thing</li><li>Next thing</li></ol>")
        assert "31." in out and "32." in out, out
        # Check the LINE START, not a substring: "31. Thirty-first" trivially
        # contains "1. Thirty-first", so a naive `not in` assertion fails
        # against correct output.
        first = [ln.strip() for ln in out.splitlines() if "Thirty-first" in ln]
        assert first and first[0].startswith("31."), first

    def test_an_li_value_attribute_is_honoured(self) -> None:
        out = _render("<ol><li>first</li><li value='7'>seventh</li><li>eighth</li></ol>")
        assert "7." in out and "8." in out, out

    def test_a_non_numeric_start_does_not_crash_or_renumber(self) -> None:
        out = _render("<ol start='oops'><li>alpha</li></ol>")
        assert "alpha" in out


class TestNesting:
    def test_a_nested_unordered_list_inside_an_ordered_one_stays_bulleted(self) -> None:
        out = _render("<ol><li>one<ul><li>sub</li></ul></li><li>two</li></ol>")
        assert "1." in out and "2." in out
        sub = [ln for ln in out.splitlines() if "sub" in ln]
        assert sub and sub[0].strip().startswith("-"), sub

    def test_two_sibling_ordered_lists_each_restart(self) -> None:
        out = _render("<ol><li>a</li><li>b</li></ol><ol><li>c</li></ol>")
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        assert any(ln.startswith("1.") and "c" in ln for ln in lines), lines

    def test_a_bare_li_with_no_list_parent_is_a_bullet(self) -> None:
        # Malformed markup is normal on the real web; it must not crash or
        # acquire a number it was never given.
        out = _render("<li>orphan item</li>")
        assert "orphan item" in out
        assert "1." not in out
