"""A term that scores must bring its definition with it.

INVESTIGATED on R06 -- "the pattern-error exception has `lineno` and `colno`
attributes. What exactly does each one hold?" MEASURED across runs:

    "The `lineno` attribute holds the line number ... The `colno` attribute is
     not explicitly mentioned in the provided documentation."

Reference docs use a definition-list shape:

    colno
    The column corresponding to pos (may be None).

`rank_lines` scores each line INDEPENDENTLY by IDF-weighted token overlap with
the goal. The term line "colno" is a rare token and scores high. Its definition
line shares no token with the question at all -- "The column corresponding to
pos" contains none of "colno", "attribute", "hold" -- so it scores exactly 0 and
is invisible to the top-N cut. Nothing anywhere stitches a kept line to its
neighbour: grepped, no adjacency logic exists in either call site.

Value-kind retention cannot rescue it either, because a prose definition is not a
version, price, date, time, percent, quantity or count. `goal_value_types` for
this goal is [].

The class is every glossary, API reference, FAQ, `<dt>/<dd>` pair and spec
document where the answer sentence does not restate the question's keywords --
which is most reference material on the web. The term is findable; the answer
beside it is not.

Bounded to avoid doubling every excerpt: only a LABEL-shaped kept line pulls its
neighbour -- short, no sentence-ending punctuation, the shape of a heading or a
definition term. A kept line that is already a sentence is its own answer and
pulls nothing.
"""
from __future__ import annotations

import pytest

from hydra_aci.text_scoring import stitch_definition_neighbours

DOCS = [
    "re.PatternError",
    "Exception raised when a string passed to one of the functions here is not",
    "a valid regular expression.",
    "msg",
    "The unformatted error message.",
    "pattern",
    "The regular expression pattern.",
    "pos",
    "The index in pattern where compilation failed (may be None).",
    "lineno",
    "The line corresponding to pos (may be None).",
    "colno",
    "The column corresponding to pos (may be None).",
]


def test_a_matched_term_brings_its_definition():
    kept = stitch_definition_neighbours(DOCS, [11])  # index of "colno"
    body = " ".join(DOCS[i] for i in kept)
    assert "The column corresponding to pos" in body, kept


def test_the_term_itself_is_kept_too():
    kept = stitch_definition_neighbours(DOCS, [11])
    assert 11 in kept


def test_both_terms_bring_both_definitions():
    kept = stitch_definition_neighbours(DOCS, [9, 11])
    body = " ".join(DOCS[i] for i in kept)
    assert "The line corresponding to pos" in body
    assert "The column corresponding to pos" in body


def test_a_sentence_line_pulls_nothing():
    """A kept line that is already a sentence is its own answer. Pulling its
    neighbour would double every excerpt for no gain."""
    kept = stitch_definition_neighbours(DOCS, [1])
    assert kept == [1], kept


def test_indices_come_back_in_reading_order_without_duplicates():
    kept = stitch_definition_neighbours(DOCS, [11, 9])
    assert kept == sorted(set(kept))


def test_a_term_at_the_very_end_does_not_crash():
    assert stitch_definition_neighbours(["alpha"], [0]) == [0]


def test_nothing_kept_means_nothing_stitched():
    assert stitch_definition_neighbours(DOCS, []) == []


@pytest.mark.parametrize(
    "lines,idx,expected",
    [
        # a glossary
        (["Idempotent", "A method is idempotent if repeating it has no further effect."],
         0, "no further effect"),
        # an <dt>/<dd> pair
        (["max_retries", "How many times a failed request is retried."],
         0, "failed request is retried"),
    ],
)
def test_it_generalises_to_any_reference_shape(lines, idx, expected):
    kept = stitch_definition_neighbours(lines, [idx])
    assert expected in " ".join(lines[i] for i in kept)


def test_a_long_label_is_not_treated_as_a_term():
    """The guard against doubling everything: only a SHORT, punctuation-free line
    looks like a definition term."""
    lines = [
        "This paragraph runs on at some length and clearly is not a term label",
        "and this is the line after it",
    ]
    assert stitch_definition_neighbours(lines, [0]) == [0]
