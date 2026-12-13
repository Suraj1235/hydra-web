"""P2.1: a page that HAS form inputs must always expose some, whatever the budget.

Live proof this is needed: across both 28-class live boards, for C17d (Guardian
newsletter) and C10 (kayak flight search), EVERY executed tool was ``click_*`` --
not one ``input_*``/``type``/``submit_form`` call appears in any trace. C17d walked
to the newsletters page in 4 clicks and quit without ever typing an email.

Two compounding causes, both reproduced here:
  * ``MAX_TOKENS_DEFAULT = 4000`` is a hard module constant, and the live kayak
    compile logged "Token budget (4000) reached after 54 dynamic tools ... Dropping
    78 tool(s)" -- 59% of candidates discarded, on every compile.
  * With a goal supplied, ranking is purely lexical (``_ranking_tuple``); the
    interactive-action priority is applied ONLY in the ``goal is None`` branch. A
    promo link literally named "Search for flights" therefore outranks the real
    search input, and ``_tokenise_goal`` strips "to" so a destination field named
    "To" scores zero on "New York (JFK) to Los Angeles (LAX)".

Ranking alone can never fix this: a page may legitimately carry 100 links that all
match the goal better than a field labelled "To". Exposing inputs is a capability
INVARIANT, not a ranking preference -- without an input tool the driver cannot fill
a form at all, no matter how good the model is.
"""
from __future__ import annotations

from hydra_aci.heads.head4_schema import SchemaEngine


def _kayak_like_tree():
    """Many high-relevance promo LINKS plus a few low-relevance form INPUTS --
    the live kayak/Guardian shape."""
    children = []
    for i in range(120):
        children.append({
            "role": "link",
            "name": f"Search for flights deal {i} cheap flights New York Los Angeles",
            "children": [],
        })
    # The fields that actually matter, named the way real flight forms name them.
    for label in ("From", "To", "Depart", "Return"):
        children.append({"role": "textbox", "name": label, "children": []})
    return {"role": "document", "name": "", "children": children}


def test_form_inputs_survive_the_token_budget_alongside_many_links():
    engine = SchemaEngine()
    goal = "one-way flight from New York (JFK) to Los Angeles (LAX), cheapest fare"

    tools = engine.compile_schema(_kayak_like_tree(), goal=goal)

    def _action(t):
        return (t.get("meta") or {}).get("action", "")

    type_tools = [t for t in tools if _action(t) == "type"]
    assert type_tools, (
        "no `type` tool survived the token budget -- the driver cannot fill any "
        f"field (selected {len(tools)} tools, all non-input)"
    )
    # The destination field is the one _tokenise_goal's "to" stopword erased.
    names = " | ".join(t.get("name", "") for t in type_tools).lower()
    assert "to" in names, f"destination field missing from surfaced inputs: {names}"


def test_native_selects_share_the_form_control_floor_under_tight_budget():
    children = [
        {
            "role": "link",
            "name": f"Highly relevant calculator household age income result {i}",
            "children": [],
        }
        for i in range(120)
    ]
    select_names = [
        "State",
        "Household members",
        "Adults",
        "Children",
        "Applicant age",
        "Coverage year",
        "County",
        "Plan tier",
    ]
    children.extend(
        {
            "role": "combobox",
            "name": name,
            "dom_tag": "select",
            "dom_id": f"field-{index}",
            "children": [],
        }
        for index, name in enumerate(select_names)
    )
    tree = {"role": "document", "name": "", "children": children}

    tools = SchemaEngine().compile_schema(
        tree,
        goal="calculate household income and applicant age",
        max_tokens=500,
    )

    surfaced = {
        (tool.get("meta") or {}).get("target_name")
        for tool in tools
        if (tool.get("meta") or {}).get("action") == "select_option"
    }
    assert surfaced == set(select_names)


# ---------------------------------------------------------------------------
# Goal tokenisation must not erase directional field labels
# ---------------------------------------------------------------------------


def _field(name: str):
    return {
        "name": "input_" + name.lower().replace(" ", "_"),
        "description": name,
        "parameters": {},
        "meta": {"action": "type", "target_name": name},
    }


def test_destination_field_scores_like_the_origin_field():
    """`from`/`to` asymmetry: "from" was scorable but "to" was a stopword, so on
    "New York (JFK) to Los Angeles (LAX)" the DESTINATION field scored 0.00 while the
    origin field scored 4.00 -- and every promo link outranked both (a link named
    "Los Angeles Flights" scored 12.00).

    Both are directional labels in exactly the same role, so they must score the
    same. This matters on any form with MORE inputs than the reserved floor, where
    ranking -- not the floor -- decides which fields the driver ever sees.
    """
    from hydra_aci.heads.head4_schema import _relevance_score, _tokenise_goal

    goal = ("one-way flight from New York (JFK) to Los Angeles (LAX) on 2026-07-27, "
            "sort by price, cheapest fare")
    tokens = _tokenise_goal(goal)

    to_score = _relevance_score(_field("To"), tokens)
    from_score = _relevance_score(_field("From"), tokens)

    assert to_score > 0, (
        "the destination field scored ZERO -- 'to' is being stripped from the goal "
        "tokens, so a form's To field is indistinguishable from an irrelevant one"
    )
    assert to_score == from_score, (
        f"from/to asymmetry persists: From={from_score} To={to_score}"
    )
