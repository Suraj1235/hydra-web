"""A control cut by the HARD CEILING vanished without a word to the driver.

Head 4 bounds the catalog twice. The token sweep is inert in production
(`74d1893` made `token_budget = max_tokens`, and no production caller passes
one), so the cut that actually lands is the HARD CEILING at
`head4_schema.py:954`: `MAX_TOOLS_HARD = 100`, minus the helpers.

MEASURED SHAPE: a real page compiles past that -- the BBC catalog was recorded
at 108 dynamic tools. Above the ceiling the surplus is sliced off with nothing
but `logger.warning("Head 4: Hard ceiling hit -- truncating dynamic tools from
N to M")`, and boards run at WARNING, so the driver is never told.

WHY THE EXISTING NOTICE CANNOT COVER IT. The planner already owns a withheld
announcement (`_announce_withheld`, planner.py:510) that names what IT cut from
the menu and is rendered by `llm_policy._build_prompt`. But a tool the ceiling
removed never reaches the planner at all -- it is gone from the CATALOG, which
is also the orchestrator's allowlist -- so the planner cannot name what it never
saw. Two cut sites, one of them announced.

AND THE NOTICE SKIPS ENTIRELY WHEN THE PLANNER CUT NOTHING. `_announce_withheld`
returns early on `if not names`, so a page where the ceiling dropped 8 and the
planner dropped 0 produced NO notice whatsoever.

THE SEAM. `_announce_withheld` stays the SINGLE producer of the notice and
`llm_policy` the single reader -- Head 4 hands its count to that owner rather
than stamping a competing one. Two producers writing one key is exactly the
defect still open as item 73 (`registry.py:330` overwrites `meta["side_effect"]`
and silently wins), and this must not become a second instance of it.
"""

from __future__ import annotations

from hydra_aci.runtime.planner import _announce_withheld

CEILING_KEY = "ceiling_withheld"
CEILING_TOTAL_KEY = "ceiling_withheld_total"


def _helper(**meta) -> dict:
    return {"name": "recompile_page", "meta": {"always_available": True, **meta}}


def _site(name: str) -> dict:
    return {"name": name, "meta": {"action": "click"}}


def _stamped_meta(result: list[dict]) -> dict:
    for tool in result:
        meta = tool.get("meta") or {}
        if meta.get("withheld_controls"):
            return meta
    return {}


def test_a_ceiling_cut_is_announced_even_when_the_planner_cut_nothing() -> None:
    """THE MEASURED CASE: ceiling dropped 8, planner dropped 0, driver told
    nothing at all because the notice early-returns on an empty planner cut."""
    shown = [
        _helper(**{CEILING_KEY: ["btn_a", "btn_b"], CEILING_TOTAL_KEY: 8}),
        _site("search"),
    ]

    result = _announce_withheld(shown, [])

    meta = _stamped_meta(result)
    assert meta, "the ceiling cut 8 controls and the menu says nothing"
    assert meta["withheld_total"] == 8, meta["withheld_total"]
    assert "btn_a" in meta["withheld_controls"], meta["withheld_controls"]


def test_both_cut_sites_are_counted_together() -> None:
    """A page can lose tools at BOTH sites; the driver needs one honest total."""
    shown = [_helper(**{CEILING_KEY: ["ceiling_one"], CEILING_TOTAL_KEY: 5}), _site("x")]
    planner_withheld = [_site("planner_one"), _site("planner_two")]

    result = _announce_withheld(shown, planner_withheld)

    meta = _stamped_meta(result)
    assert meta["withheld_total"] == 7, f"5 + 2 != {meta['withheld_total']}"
    names = meta["withheld_controls"]
    assert "planner_one" in names and "ceiling_one" in names, names


def test_nothing_changes_when_the_ceiling_cut_nothing() -> None:
    """THE CONTROL. Without a ceiling cut the behaviour must be byte-identical
    to before, or this trades a new signal for a changed one."""
    shown = [_helper(), _site("x")]
    planner_withheld = [_site("planner_one")]

    result = _announce_withheld(shown, planner_withheld)

    meta = _stamped_meta(result)
    assert meta["withheld_total"] == 1
    assert meta["withheld_controls"] == ["planner_one"]


def test_an_untouched_menu_is_still_left_alone() -> None:
    """No cut at either site: no notice, and the exact objects are returned.

    Callers compare site controls BY VALUE, so a stamp that rewrites them makes
    a legitimately selected control read as missing.
    """
    site = _site("search")
    shown = [_helper(), site]

    result = _announce_withheld(shown, [])

    assert result == shown
    assert any(tool is site for tool in result), "a site control was copied"


def test_the_names_stay_bounded() -> None:
    """Naming everything re-spends the very budget the cut exists to protect."""
    shown = [
        _helper(**{CEILING_KEY: [f"c{i}" for i in range(40)], CEILING_TOTAL_KEY: 40}),
        _site("x"),
    ]

    result = _announce_withheld(shown, [_site(f"p{i}") for i in range(40)])

    meta = _stamped_meta(result)
    assert len(meta["withheld_controls"]) <= 12, len(meta["withheld_controls"])
    assert meta["withheld_total"] == 80, meta["withheld_total"]


def test_the_driver_actually_reads_the_merged_count() -> None:
    """Computing the number is not delivering it. `_build_prompt` is the channel
    a driver reads, and it has been the place evidence went to die three times."""
    from hydra_aci.llm_policy import _build_prompt

    shown = [_helper(**{CEILING_KEY: ["ceiling_one"], CEILING_TOTAL_KEY: 6}), _site("x")]
    menu = _announce_withheld(shown, [])

    prompt = _build_prompt("click something", menu, [])

    notice = next((ln for ln in prompt.splitlines() if "WITHHELD" in ln), "")
    assert notice, "the merged count never reached the driver's prompt"
    assert "6" in notice, notice[:200]


def test_head4_stamps_what_its_own_ceiling_removed() -> None:
    """THE OTHER HALF. The planner can only merge a count something handed it.

    MEASURED end-to-end on a synthetic page of 140 controls: Head 4 truncates the
    dynamic tools from 140 to 92 and, before this, said so only through
    `logger.warning` -- and boards run at WARNING. 48 real controls stopped
    existing, silently.
    """
    from hydra_aci.heads.head4_schema import MAX_TOOLS_HARD, SchemaEngine

    offered = MAX_TOOLS_HARD + 40
    axtree = {
        "role": "WebArea",
        "name": "Busy page",
        "children": [
            {"role": "button", "name": f"Action {i}", "nodeId": str(i)}
            for i in range(offered)
        ],
    }

    tools = SchemaEngine().compile_schema(axtree)

    carriers = [
        t for t in tools
        if isinstance(t.get("meta"), dict) and t["meta"].get("ceiling_withheld")
    ]
    assert len(carriers) == 1, (
        f"{len(carriers)} carriers stamped -- exactly one owner must carry the count"
    )
    meta = carriers[0]["meta"]
    assert carriers[0]["name"] == "recompile_page", carriers[0]["name"]
    assert meta["ceiling_withheld_total"] > 0, meta
    assert len(meta["ceiling_withheld"]) <= 12, len(meta["ceiling_withheld"])

    # And it survives the merge into the notice the driver actually reads.
    merged = _announce_withheld(tools, [])
    stamped = _stamped_meta(merged)
    assert stamped["withheld_total"] == meta["ceiling_withheld_total"], stamped


def test_a_page_under_the_ceiling_is_stamped_with_nothing() -> None:
    """THE BOUND: an ordinary page must not gain a notice it does not need."""
    from hydra_aci.heads.head4_schema import SchemaEngine

    axtree = {
        "role": "WebArea",
        "name": "Small page",
        "children": [
            {"role": "button", "name": f"Action {i}", "nodeId": str(i)}
            for i in range(5)
        ],
    }

    tools = SchemaEngine().compile_schema(axtree)

    assert not [
        t for t in tools
        if isinstance(t.get("meta"), dict) and t["meta"].get("ceiling_withheld")
    ], "a page well under the ceiling was stamped as truncated"
