"""The ONE bounded pagination walk, and the ONE budget it shares with scroll.

WHY THIS MODULE EXISTS. `FetchLadder` parses `Link: <...>; rel="next"` into
`FetchResult.metadata["next_url"]` and `read_web_page` says so in words
(8187861). Measured live against
`https://api.github.com/repos/python/cpython/issues?per_page=2` the read still
returns exactly ONE page plus a sentence -- so "list all open issues" is
answered from two rows, and every further page costs a whole driver round trip
(~85% of wall). Telling a model to paginate does not make it paginate; the same
lesson the orchestrator's one-hop follow already paid for.

WHY IT IS NOT IN THE LADDER, AND NOT A SECOND LOOP. The ladder stays
annotate-only (`_with_next_page`, `_link_header_rel`). This module owns the walk
and the bound constants; `action_executor._web_read` calls it, and
`action_executor._scroll` reads its `ScrollProgress` so an operator looking at a
trace sees one budget and not two. Nothing here fetches: the caller passes the
fetch in, which is what keeps this testable without egress and keeps the ladder
the only thing that talks to the network.

THE RULE THAT KEEPS IT HONEST: FOLLOW ONLY SERVER-DECLARED LINKS. Never
synthesize `?page=N+1`. Measured on the live axis above -- the real `rel="next"`
target is an opaque cursor on a DIFFERENT path
(`/repositories/81598961/issues?...&after=<cursor>`), so pattern-guessing would
fabricate URLs that either 404 or, worse, return a plausible wrong page.

THE NAMED BOUNDS, first to fire wins, because this runs unattended:

  * ``max_pages``            -- 10 by default, caller-overridable up to 20.
  * ``max_total_bytes``      -- 8 MiB of accumulated page text.
  * ``max_wall_seconds``     -- 60 s of wall clock across the whole walk.
  * visited-URL set          -- a next link pointing at a page already held stops
                                on the FIRST repeat, before the fetch, so a
                                self-referential pager costs zero extra egress.
  * zero-new-records         -- a page whose text is empty, or identical to one
                                already held, stops the walk.
  * same-origin only         -- a cross-origin "next" is not this list's next
                                page; it stops and is reported.

COMPLETENESS IS CLAIMED ONLY ON THE SERVER'S OWN SAY-SO. ``complete`` is True in
exactly one case: the walk ran out of `next` links with no bound firing. Every
other stop -- including "the last page came back empty", which usually *is* the
end -- reports ``complete=False``. Under-claiming is the safe direction: a
truncated result set presented as a whole one is the wrong answer that looks
exactly like a right one, and this module exists to kill it.
"""
from __future__ import annotations

import logging
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Awaitable, Callable, NamedTuple, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_PAGES_DEFAULT",
    "MAX_PAGES_CEILING",
    "MAX_TOTAL_BYTES",
    "MAX_WALL_SECONDS",
    "SCROLL_MAX_ROUNDS",
    "SCROLL_MAX_SECONDS",
    "SCROLL_STABLE_ROUNDS",
    "LOAD_MORE_MARK",
    "LOAD_MORE_SELECTOR",
    "LOAD_MORE_PROBE_JS",
    "STOP_SCROLL_EXHAUSTED",
    "STOP_SCROLL_LOAD_MORE_STALLED",
    "FetchedPage",
    "HarvestedPages",
    "PaginationBounds",
    "ScrollProgress",
    "goal_wants_every_page",
    "harvest_pages",
]

#: Pages, including the one the caller already has. 10 is the default because a
#: 100-per-page API answers most "how many" goals inside it; 20 is the hard
#: ceiling because the live axis (unauthenticated GitHub) allows 60 requests an
#: hour and a single greedy harvest must not spend a run's whole quota.
MAX_PAGES_DEFAULT = 10
MAX_PAGES_CEILING = 20
#: Accumulated page text. Well under the process's headroom, and far past any
#: result set a driver prompt can carry.
MAX_TOTAL_BYTES = 8 * 1024 * 1024
#: Wall clock for the entire walk. A harvest is one tool call; a tool call that
#: outlives a driver round trip has stopped being a saving.
MAX_WALL_SECONDS = 60.0

#: The infinite-scroll half of the same budget (NAV-27/28, READ-39).
#:
#: THE WALL CLOCK IS THE BINDING BOUND; the round count is a backstop against a
#: pathological zero-cost round. It was first written as 15 rounds, and MEASURED
#: on quotes.toscrape.com/scroll (ground truth 100 items, 10 per batch) that
#: fires BEFORE the list ends: 11 growth rounds are needed to load 100 items and
#: two more to confirm the list stopped growing, and a batch that lands across a
#: round boundary pushes it past 15. The loop then reported
#: `scroll_max_rounds` -- honest, but under-claiming a list it had actually
#: finished. Widening the backstop cannot widen the loop: at 40 rounds the 20 s
#: wall still fires first on anything slow (40 x the 3 s settle is 120 s), so
#: the guarantee an operator relies on is unchanged.
SCROLL_MAX_ROUNDS = 40
#: RE-CALIBRATED (REG-NAV28) when the loop learned to CLICK a load-more control.
#: 20 s was measured against a round that costs one wheel event (0.02 s) plus a
#: settle. A round that must work a button costs a real gesture, and the batch is
#: whatever the site hands out: MEASURED on
#: webscraper.io/test-sites/e-commerce/more/computers/laptops the whole 117-item
#: list is 19 batches of 6 and takes 21.9 s -- so at 20 s EVERY real button-paged
#: list ended on the wall, reporting a list it had actually finished as
#: incomplete. The invariant did not weaken: the wall is still the binding bound
#: (40 rounds x the 3 s settle is 120 s, so it still fires first on anything
#: slow), and 45 s remains under the 60 s of wall this module already grants ONE
#: `harvest_pages` call -- one budget, not two. Against 19 driver round trips at
#: ~85% of wall each, which is what this call replaces, it is still the saving.
SCROLL_MAX_SECONDS = 45.0
#: How long ONE round waits for a lazy loader to answer before it is entitled to
#: call that round flat. Without it "no growth" means "no growth yet", and the
#: loop declares a list exhausted while a fetch is still in flight -- MEASURED:
#: the same page that reached 100/100 unloaded reported `scroll_exhausted` at
#: 60/100 under load. A stall is only evidence after the wait.
SCROLL_SETTLE_SECONDS = 3.0
#: Two consecutive rounds with growth in NEITHER document height NOR item count.
#: One flat round is not enough: a lazy loader that has fired its request but not
#: yet painted looks exactly like an exhausted list for one round.
SCROLL_STABLE_ROUNDS = 2

# Stop reasons. Named constants rather than prose, because they are asserted on
# in tests and surfaced verbatim in the tool result an operator reads.
STOP_EXHAUSTED = "pagination_server_offered_no_next_page"
STOP_MAX_PAGES = "pagination_max_pages"
STOP_MAX_BYTES = "pagination_max_total_bytes"
STOP_MAX_WALL = "pagination_max_wall_seconds"
STOP_REPEATED_URL = "pagination_repeated_url"
STOP_NO_NEW_RECORDS = "pagination_no_new_records"
STOP_CROSS_ORIGIN = "pagination_cross_origin_stop"
STOP_FETCH_FAILED = "pagination_fetch_failed"

#: The scroll loop reached the end of the list: it stopped growing AND no
#: load-more control remained to work. The ONLY stop that is a completeness
#: claim.
STOP_SCROLL_EXHAUSTED = "scroll_exhausted"
#: The list stopped growing but a load-more control IS STILL THERE -- we could
#: not work it, or working it loaded nothing. MEASURED on
#: webscraper.io/test-sites/e-commerce/more/computers/laptops: 6 of 117 items
#: were reported as `scroll_exhausted` because the loop only wheeled, and a
#: button-paged list does not grow when you wheel it. "I could not open the rest"
#: is not "there is no rest": this reports `complete=False` and names the
#: control, because a false end is the wrong answer that looks like a right one.
STOP_SCROLL_LOAD_MORE_STALLED = "scroll_load_more_stalled"

#: The attribute the probe stamps on the control it picked, so a Playwright
#: locator can resolve the exact element the DOM scan chose. Same idempotent
#: mark-then-locate shape Head 2 uses for editable/input controls.
LOAD_MORE_MARK = "data-hydra-more"
LOAD_MORE_SELECTOR = f'[{LOAD_MORE_MARK}="1"]'

#: Find the one control that loads MORE OF THIS LIST, and stamp it.
#:
#: WHY A TEXT/ATTRIBUTE SCAN AND NOT A SITE TABLE: the mechanism has to work on
#: a list nobody wrote a selector for. Two independent signals, either of which
#: qualifies a candidate, so a non-English button with `class="load-more"` and an
#: English one with a bare `More` label are both reachable:
#:
#:   * the accessible label reads like a load-more phrase, or
#:   * class/id/data-* carry a load-more hint.
#:
#: THE RULE THAT KEEPS IT FROM WANDERING OFF: an anchor with a real `href`
#: NAVIGATES. That is a different page, not this list growing, so it is never a
#: candidate -- which is also what keeps a nav bar's "More" dropdown link and a
#: footer's "View all" out of the harvest. A `<button>`, or an anchor whose href
#: is absent/`#`/`javascript:`, acts on the page it is on.
#:
#: Invisible, `aria-hidden` and disabled controls are skipped: a site that has
#: run out of items usually leaves a hidden or disabled button behind, and that
#: really is the end of the list.
LOAD_MORE_PROBE_JS = """
() => {
  const MARK = 'data-hydra-more';
  for (const el of document.querySelectorAll('[' + MARK + ']')) {
    el.removeAttribute(MARK);
  }
  const PHRASE = [
    /^(?:(?:load|show|view|see|display|fetch|get)\\s+)?(?:\\d[\\d,.]*\\s+)?more\\b(?:\\s+\\S+){0,3}$/i,
    /^(?:load|show|view|see|display)\\s+all\\b(?:\\s+\\S+){0,3}$/i,
    /^(?:load|show|view|see|display)\\s+(?:\\d[\\d,.]*\\s+)?(?:older|earlier|previous|remaining)\\b(?:\\s+\\S+){0,3}$/i
  ];
  const HINT = /(?:^|[^a-z])(?:load|show|view|see|fetch|get|scroll|items)[-_ ]?more|more[-_ ]?(?:items|results|posts|products|comments|button|link|btn)|infinite[-_ ]?scroll/i;
  const SELECTOR =
    'button, a, [role="button"], input[type="button"], input[type="submit"]';
  let best = null;
  let bestScore = 0;
  let bestTop = -1;
  for (const el of document.querySelectorAll(SELECTOR)) {
    if (el.disabled === true) continue;
    if (el.getAttribute('aria-hidden') === 'true') continue;
    if (el.getAttribute('aria-disabled') === 'true') continue;
    if (el.tagName === 'A') {
      const href = (el.getAttribute('href') || '').trim();
      const inert = !href || href === '#' ||
        href.toLowerCase().indexOf('javascript:') === 0;
      if (!inert) continue;
    }
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none') continue;
    if (Number(style.opacity) === 0) continue;
    const labels = [
      (el.innerText || el.textContent || ''),
      el.getAttribute('aria-label') || '',
      el.getAttribute('title') || '',
      el.value || ''
    ].map(s => String(s).replace(/\\s+/g, ' ').trim());
    let score = 0;
    for (const label of labels) {
      if (!label || label.length > 60) continue;
      if (PHRASE.some(re => re.test(label))) { score += 2; break; }
    }
    let attrs = el.className + ' ' + el.id;
    for (const attr of el.attributes) {
      if (attr.name.indexOf('data-') === 0) attrs += ' ' + attr.name + ' ' + attr.value;
    }
    if (HINT.test(String(attrs))) score += 2;
    if (score < 2) continue;
    const top = rect.top + window.scrollY;
    // Ties go to the LOWEST control on the page: the one that follows the list.
    if (score > bestScore || (score === bestScore && top > bestTop)) {
      best = el;
      bestScore = score;
      bestTop = top;
    }
  }
  if (!best) return {found: false};
  best.setAttribute(MARK, '1');
  const text = String(best.innerText || best.textContent || '')
    .replace(/\\s+/g, ' ').trim().slice(0, 60);
  return {found: true, text: text, tag: best.tagName, score: bestScore};
}
"""


class FetchedPage(NamedTuple):
    """One page of a result set: its text, and where the SERVER says the next
    one is (``None`` when the server named none)."""

    text: str
    next_url: Optional[str]


#: Word-boundary matching, deliberately. Keyword tables that match SUBSTRINGS
#: are this repository's most-measured defect class (compare/comparison,
#: order/author-order, version/conversion, "fee" matching "feedback"), and here
#: a false positive is not a wrong answer but a burst of extra egress against
#: someone else's server. `\ball\b` must not fire on "call sign", `\btotal\b`
#: must not fire on "totally", `\blist\b` must not fire on "listing".
_QUANTIFIED_GOAL_RE = re.compile(
    r"(?<![a-z])(?:all|every|each|total|list|lists|listing\s+of|count|counts|"
    r"complete\s+set|full\s+set|whole\s+set|entire\s+set|how\s+many|"
    r"how\s+much\s+of\s+the\s+list)(?![a-z])",
    re.IGNORECASE,
)


def goal_wants_every_page(goal: object) -> bool:
    """True when the goal asks for a WHOLE set rather than one fact.

    Opt-in, never automatic. An always-on harvest multiplies every read's
    egress and shows up as rate limiting on real sites, which is a capability
    LOSS dressed as a feature: the run that gets 429'd answers nothing at all.
    """
    text = str(goal or "").strip()
    if not text:
        return False
    return bool(_QUANTIFIED_GOAL_RE.search(text))


@dataclass(frozen=True)
class PaginationBounds:
    """Every bound in one place, so a trace names one budget."""

    max_pages: int = MAX_PAGES_DEFAULT
    max_total_bytes: int = MAX_TOTAL_BYTES
    max_wall_seconds: float = MAX_WALL_SECONDS

    @classmethod
    def for_request(cls, max_pages: object = None) -> "PaginationBounds":
        """Caller-overridable page bound, clamped to ``[1, MAX_PAGES_CEILING]``.

        A caller asking for 500 pages gets 20 -- the ceiling is Hydra's, not the
        caller's, because the caller is a language model and the server on the
        other end is somebody else's.
        """
        if max_pages is None:
            return cls()
        if not isinstance(max_pages, (int, float, str)) or isinstance(max_pages, bool):
            return cls()
        try:
            wanted = int(max_pages)
        except (TypeError, ValueError):
            return cls()
        return cls(max_pages=max(1, min(MAX_PAGES_CEILING, wanted)))


@dataclass
class HarvestedPages:
    """What the walk actually got, and whether it is the whole set."""

    urls: list[str] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    complete: bool = False
    stop_reason: str = STOP_EXHAUSTED
    total_bytes: int = 0
    #: The next page that was NOT fetched, when a bound stopped the walk. Handed
    #: back so an incomplete harvest stays followable rather than a dead end.
    next_url: Optional[str] = None

    @property
    def pages_fetched(self) -> int:
        return len(self.urls)

    def combined_text(self, separator: str = "\n\n") -> str:
        """The pages in order, each headed by its own URL so a downstream
        extraction can still say which page a row came from."""
        blocks = []
        for index, (url, text) in enumerate(zip(self.urls, self.texts), start=1):
            blocks.append(f"[page {index} of {len(self.urls)} -- {url}]\n{text}")
        return separator.join(blocks)


def _same_origin(a: str, b: str) -> bool:
    """Host-and-port equality, matching `_next_page_url`'s existing same-origin
    test in the orchestrator so the two agree about what "this list" means."""
    try:
        left = urllib.parse.urlsplit(a)
        right = urllib.parse.urlsplit(b)
    except Exception:  # noqa: BLE001 - a URL we cannot parse is not same-origin
        return False
    if left.scheme.lower() not in {"http", "https"}:
        return False
    if right.scheme.lower() not in {"http", "https"}:
        return False
    return bool(left.netloc) and left.netloc.lower() == right.netloc.lower()


def _visit_key(url: str) -> str:
    """The identity a repeat is judged by. Falls back to the raw string when
    normalization refuses the URL -- an unparseable next link must still be
    de-duplicated, never treated as a fresh page."""
    try:
        from ..egress import normalize_url

        return normalize_url(url)
    except Exception:  # noqa: BLE001
        return url.strip()


async def harvest_pages(
    *,
    first_url: str,
    first_text: str,
    next_url: Optional[str],
    fetch_page: Callable[[str], Awaitable[Optional[FetchedPage]]],
    bounds: Optional[PaginationBounds] = None,
    clock: Callable[[], float] = time.monotonic,
) -> HarvestedPages:
    """Walk a server-declared page chain under `bounds`, starting from a page
    the caller already has.

    *fetch_page* returns the next page's text and ITS server-declared next link,
    or ``None`` when the fetch failed. It is injected rather than imported so
    the ladder stays the only thing that touches the network and so every bound
    below is provable without egress.

    Terminates. Every iteration either appends a page (bounded by ``max_pages``)
    or breaks; the visited set makes a cycle impossible independently of that.
    """
    bounds = bounds or PaginationBounds()
    started = clock()
    out = HarvestedPages(
        urls=[first_url],
        texts=[first_text or ""],
        total_bytes=len(first_text or ""),
    )
    seen = {_visit_key(first_url)}
    seen_text = {(first_text or "").strip()}

    frontier = (next_url or "").strip() or None
    while frontier:
        out.next_url = frontier
        if len(out.urls) >= bounds.max_pages:
            return _stop(out, STOP_MAX_PAGES)
        if out.total_bytes >= bounds.max_total_bytes:
            return _stop(out, STOP_MAX_BYTES)
        if (clock() - started) >= bounds.max_wall_seconds:
            return _stop(out, STOP_MAX_WALL)
        if not _same_origin(frontier, first_url):
            # Not this list's next page. Following it would hand navigation to
            # page content, which is how a harvest becomes a crawl of the web.
            return _stop(out, STOP_CROSS_ORIGIN)
        key = _visit_key(frontier)
        if key in seen:
            # Checked BEFORE the fetch: a self-referential pager costs zero
            # extra egress and cannot hang.
            return _stop(out, STOP_REPEATED_URL)
        seen.add(key)

        page = await fetch_page(frontier)
        if page is None:
            # A page we could not read means we do not know what is past it.
            return _stop(out, STOP_FETCH_FAILED)
        text = (page.text or "").strip()
        if not text or text in seen_text:
            # A server that keeps offering `next` and returns nothing more is
            # the unbounded case. Reported incomplete: usually this IS the end
            # of the set, but "usually" is not a bound and not a claim.
            return _stop(out, STOP_NO_NEW_RECORDS)
        seen_text.add(text)
        out.urls.append(frontier)
        out.texts.append(page.text or "")
        out.total_bytes += len(page.text or "")
        frontier = (page.next_url or "").strip() or None

    # The server itself ran out of next links with no bound firing: this, and
    # only this, is a whole result set.
    out.next_url = None
    out.complete = True
    out.stop_reason = STOP_EXHAUSTED
    return out


def _stop(out: HarvestedPages, reason: str) -> HarvestedPages:
    out.complete = False
    out.stop_reason = reason
    logger.info(
        "pagination: stopped after %d page(s) -- %s", out.pages_fetched, reason
    )
    return out


@dataclass
class ScrollProgress:
    """The infinite-scroll half of the same budget (NAV-27/28, DATA-34,
    READ-39): a bounded loop inside the EXISTING `scroll` action, not a new
    tool and not a second set of constants.

    The caller scrolls, measures document height and item count from the DOM,
    and calls `observe`. It returns a stop reason, or ``None`` to keep going.
    Whatever was collected is always returned by the caller -- a scroll that hit
    its bound reports the bound rather than pretending it saw the end.

    EXHAUSTION IS A CLAIM, AND IT NEEDS TWO FACTS, NOT ONE. "It stopped growing"
    alone is not the end of a list: on a button-paged list nothing grows until
    the control is clicked, so a wheel-only loop watched a static page and called
    it finished (6 of 117 items, live). The caller therefore passes
    ``more_control`` -- whether a load-more control is STILL on the page after the
    round -- and a flat round with a control left on it reports
    `scroll_load_more_stalled`, which is not a completeness claim.
    """

    rounds: int = 0
    stable_rounds: int = 0
    last_height: int = -1
    last_items: int = -1

    def observe(
        self,
        *,
        height: int,
        items: int,
        elapsed: float,
        more_control: bool = False,
    ) -> Optional[str]:
        self.rounds += 1
        if elapsed >= SCROLL_MAX_SECONDS:
            return "scroll_max_seconds"
        grew = height > self.last_height or items > self.last_items
        self.last_height = max(height, self.last_height)
        self.last_items = max(items, self.last_items)
        if grew:
            self.stable_rounds = 0
        else:
            self.stable_rounds += 1
            if self.stable_rounds >= SCROLL_STABLE_ROUNDS:
                return (
                    STOP_SCROLL_LOAD_MORE_STALLED
                    if more_control
                    else STOP_SCROLL_EXHAUSTED
                )
        if self.rounds >= SCROLL_MAX_ROUNDS:
            return "scroll_max_rounds"
        return None
