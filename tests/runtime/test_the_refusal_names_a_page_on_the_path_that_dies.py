"""`a081cbd` shipped as a no-op. This is what it needed to fire.

That commit made the repeated-read refusal name a concrete unread page, reading
it out of `entry["links"]` in the run history. Its docstring claimed "reads now
carry their page's own links". Only ONE read does: `_read_web_page_browserless`
attaches them. The runs that actually die do not take that path -- they die on
`direct_fetch_data`, i.e. `static_data_query` over a Head-1 `app_data` payload,
whose result has no `links` key at all. So `_unread_link_from_history` returned
None every time and the suggestion was never emitted. A later comment in
`orchestrator.py` even records the observation "NO `links` key anywhere" without
connecting it back.

MEASURED before writing this, against the live fetch ladder rather than a
fixture, because the earlier no-op was shipped on an assumption:

    payload type: str
    payload chars: 133038
    markdown links found in payload: 651      <- the addresses exist
    result keys: ['content', 'details', 'matches', 'query', 'success']
    HAS 'links' KEY: False                    <- and are thrown away

651 candidates on the exact path the dying runs take, dropped one function
before the code that needed one. So this is fixable, not dead: the address was
always there.

The fix gives `static_data_query` the same treatment `_read_web_page_browserless`
already had, through the same `_goal_relevant_links` filter -- same-site only,
ranked by goal-token overlap, capped at 12. That helps twice: the DRIVER sees
the candidates in the tool result (it has `read_web_page` and only ever lacked
an address), and the refusal can name one when the driver ignores them.
"""
from __future__ import annotations

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.runtime.orchestrator import _unread_link_from_history

BASE = "https://en.wikipedia.org/wiki/List_of_HTTP_status_codes"
PAGE = f"""# List of HTTP status codes

See [Jump to content]({BASE}#bodyContent) or the [Main page](https://en.wikipedia.org/wiki/Main_Page).

Status codes are registered by the [IANA registry](https://en.wikipedia.org/wiki/IANA).
The nginx server defines [status code 499](https://en.wikipedia.org/wiki/Nginx) itself.
Unrelated: [Contact us](https://en.wikipedia.org/wiki/Wikipedia:Contact_us).
Off-site: [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html) and
[mailto](mailto:someone@example.com).
"""


def _query(payload, query="status code 499", *, app_data_type="direct_fetch"):
    executor = ActionExecutor.__new__(ActionExecutor)
    meta = {
        "action": "static_data_query",
        "app_data_type": app_data_type,
        "app_data_url": BASE,
        "app_data": payload,
    }
    return ActionExecutor._static_data_query(executor, meta, {"query": query})


def test_a_direct_fetch_read_now_carries_the_page_s_links():
    """THE REGRESSION -- 651 addresses were available and none was kept."""
    result = _query(PAGE)
    assert result["success"] is True
    assert result.get("links"), "the payload's own links are still being dropped"


def test_the_refusal_can_now_name_a_page_on_this_path():
    """The end-to-end premise: this is the path the dying runs take, and this is
    the function `a081cbd` added. Together they must produce an address."""
    result = _query(PAGE)
    history = [{"tool": "direct_fetch_data", "args": {}, **result}]
    assert _unread_link_from_history(history) is not None


def test_the_page_the_run_just_read_is_never_suggested():
    """Re-reading the same page IS the loop being broken."""
    links = _query(PAGE).get("links") or []
    assert all(not link.startswith(BASE) for link in links), links


def test_an_off_site_link_is_not_offered():
    """A different host is a different SOURCE -- the substitution defect."""
    links = _query(PAGE).get("links") or []
    assert all("rfc-editor.org" not in link for link in links), links
    assert all(not link.startswith("mailto:") for link in links), links


def test_the_goal_s_own_word_ranks_first():
    """`_goal_relevant_links` ranks over the URL; the nginx page is the one that
    defines 499."""
    links = _query(PAGE, "nginx 499 client closed request").get("links") or []
    assert links and "Nginx" in links[0], links


def test_a_page_with_nothing_to_offer_says_nothing():
    """An empty list would read as a feature that had no candidates. Absent is
    honest."""
    result = _query("# A page\n\nPlain prose with no links at all.\n")
    assert "links" not in result


def test_embedded_json_app_data_is_untouched():
    """H1's embedded app-data is JSON, not a page -- there is nothing to link to
    and the structured projection must not grow a key."""
    result = _query({"status": {"499": "client closed request"}}, app_data_type="json_ld")
    assert "links" not in result


def test_a_small_page_returned_in_full_also_carries_them():
    """The full-return branch is a SEPARATE early return; a fix on only the
    grep branch would miss the common small-page case."""
    result = _query(PAGE, "499")
    assert result.get("links"), "the full-page return path still drops them"


def test_the_suggestion_count_stays_bounded():
    many = "\n".join(
        f"[link {i}](https://en.wikipedia.org/wiki/Page_{i})" for i in range(60)
    )
    links = _query(f"# Index\n\n{many}\n").get("links") or []
    assert 0 < len(links) <= ActionExecutor._MAX_SUGGESTED_LINKS


def test_the_answer_content_is_not_replaced_by_links():
    """The read must still be a read."""
    result = _query(PAGE)
    blob = str(result.get("data") or result.get("content") or result.get("matches") or "")
    assert "499" in blob


# ---------------------------------------------------------------------------
# Making it fire was not enough -- it fired with the WRONG address.
#
# MEASURED live the moment the links started flowing, on the same Wikipedia
# payload, goal "what does nginx status code 499 mean":
#
#     REFUSAL WOULD SAY: Read this page next:
#       https://en.wikipedia.org/wiki/Special:WhatLinksHere/List_of_HTTP_status_codes
#     ... then Talk:List_of..., action=edit, action=info, printable=yes
#
# Every one of them is a VIEW OF THE PAGE JUST READ. They win because ranking
# scores goal tokens found in the URL, and the goal's tokens ("status", "code",
# "list") are the page's own title -- which every self-referential URL repeats.
# So the ranking systematically prefers going nowhere, on any CMS that puts a
# title in its meta URLs, not just this one.
#
# The mechanism, not a chrome blocklist: a goal token that ALREADY appears in
# the url of the page being read carries no information about where to go next.
# Score only the tokens the current url LACKS. This is the same principle
# `_hop_url_for_missing_term` applies to page text, reused.
# ---------------------------------------------------------------------------

_LINKS = ActionExecutor._goal_relevant_links
_WIKI = "https://en.wikipedia.org/wiki/List_of_HTTP_status_codes"


def test_a_self_referential_view_never_outranks_a_real_destination():
    """THE SECOND REGRESSION -- measured live."""
    ranked = _LINKS(
        [
            "https://en.wikipedia.org/wiki/Special:WhatLinksHere/List_of_HTTP_status_codes",
            "https://en.wikipedia.org/wiki/Talk:List_of_HTTP_status_codes",
            "https://en.wikipedia.org/w/index.php?title=List_of_HTTP_status_codes&action=edit",
            "https://en.wikipedia.org/wiki/Nginx",
        ],
        _WIKI,
        "what does nginx status code 499 mean",
    )
    assert ranked[0].endswith("/Nginx"), ranked


def test_a_token_the_current_url_lacks_is_what_ranks():
    """`releases` is in the base url and tells the driver nothing; `changelog`
    is new information."""
    ranked = _LINKS(
        [
            "https://example.com/docs/releases/archive",
            "https://example.com/docs/changelog",
        ],
        "https://example.com/docs/releases",
        "find the releases changelog",
    )
    assert ranked[0].endswith("/changelog"), ranked


def test_when_every_token_is_already_in_the_url_it_still_returns_candidates():
    """Nothing to discriminate on is not a reason to offer nothing."""
    ranked = _LINKS(
        ["https://example.com/a", "https://example.com/b"],
        "https://example.com/status/codes",
        "status codes",
    )
    assert len(ranked) == 2


def test_ranking_is_unchanged_when_the_base_url_shares_no_goal_word():
    """The common case must not move: a bare host tells you nothing either way."""
    ranked = _LINKS(
        ["https://example.com/about", "https://example.com/serendipity"],
        "https://example.com",
        "define serendipity",
    )
    assert ranked[0].endswith("/serendipity"), ranked
