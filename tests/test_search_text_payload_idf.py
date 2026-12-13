"""C6 read-path fix: _search_text_payload must IDF-weight its ranking so a
generic query token that floods most lines cannot crowd the one distinctive
numeric answer line out of the top-N cut, and a value-seeking query force-keeps
the best token-matched line carrying a multi-digit run. Raw token-hit counting
was the live C6 failure: a full-goal query flooded the ranking with 'python' and
the single 'first appeared 1991' / '3.13.x' line lost the cut, so it fell outside
the read window and the cross-reference answer missed the fact."""
from hydra_aci.action_executor import ActionExecutor


def test_search_text_payload_idf_retains_numeric_line_under_flood():
    flood = "\n".join(f"Python programming language link {i}" for i in range(50))
    answer = "First appeared 20 February 1991 ; 35 years ago"
    text = flood + "\n" + answer + "\n" + flood
    goal = ("Cross-reference python.org latest stable Python version and "
            "Wikipedia Python programming language article first-release year")
    hits = ActionExecutor._search_text_payload(text, goal, limit=15)
    values = [h["value"] for h in hits]
    assert any("1991" in v for v in values), "IDF+retention dropped the numeric answer line"


def test_search_text_payload_falls_back_to_head_when_no_tokens():
    text = "\n".join(f"line {i}" for i in range(30))
    hits = ActionExecutor._search_text_payload(text, "", limit=5)
    assert hits and len(hits) <= 5  # bounded head, never empty (no re-query loop)


def test_search_text_payload_ranks_distinctive_over_generic():
    text = (
        "the cat sat on the mat\n"
        "the cat and the dog\n"
        "quarterly revenue was 4200 dollars\n"
        "the cat again\n"
    )
    hits = ActionExecutor._search_text_payload(text, "revenue number", limit=2)
    values = [h["value"] for h in hits]
    assert any("4200" in v for v in values)
