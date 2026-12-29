import asyncio
import hashlib
import inspect
import pathlib
import random
import importlib.metadata
import json
import logging
import re
import time
import unicodedata
import urllib.parse
from typing import TYPE_CHECKING, Dict, Any, Optional, List, Literal, Tuple, cast
from unittest.mock import Mock

from .audit.redaction import redact_sensitive
from .egress import EgressDenied, EgressPolicy, egress_denial_hint, is_person_only_url
from .heads.head5_camouflage import NATIVE_VALUE_INPUT_TYPES
from .heads.head2_compiler import STATE_CONTROL_ROLES
from .data.table_model import table_digest
from .text_scoring import PROMPT_RENDER_WINDOW as _STATIC_QUERY_FULL_RETURN_MAX
from .runtime.fsm import LifecycleEvent, LifecycleState
from .side_effects import (
    MutationAuthorizationStore,
    MutationDecision,
    MutationPolicy,
    ProviderIdempotencyRegistry,
    SideEffect,
    PendingHumanAction,
    PendingKind,
    argument_fingerprint,
    capability_fingerprint,
    classify_argument_payload,
    classify_http_operation,
    classify_tool_operation,
)

if TYPE_CHECKING:
    from playwright.async_api import Page

    from .data.pagination import HarvestedPages

logger = logging.getLogger("hydra_aci.action_executor")


class BrowserNavigationError(RuntimeError):
    """A governed browser navigation action failed with a typed result.

    Carries the FULL ``ActionExecutor.execute`` result dict (``status``,
    ``success``, ``error``, ``fallback_reason``, plus any ``pending_human`` /
    challenge payload) so the run contract can classify the failure into a
    typed blocked/failed result instead of crashing on a bare
    ``RuntimeError``. Subclasses ``RuntimeError`` so pre-existing
    ``except RuntimeError`` / ``pytest.raises(RuntimeError)`` seams that
    guarded the old ``raise RuntimeError(str(error))`` still hold.
    """

    def __init__(self, result: Dict[str, Any]) -> None:
        self.result: Dict[str, Any] = dict(result) if isinstance(result, dict) else {}
        message = (
            self.result.get("error")
            or self.result.get("details")
            or "browser navigation failed"
        )
        super().__init__(str(message))

    @property
    def fallback_reason(self) -> Optional[str]:
        reason = self.result.get("fallback_reason")
        return str(reason) if reason is not None else None


def _client_version() -> str:
    try:
        return importlib.metadata.version("hydra-aci")
    except importlib.metadata.PackageNotFoundError:
        return "0+unknown"


class UnsafePathArgument(ValueError):
    """A path parameter value that would make the request name something else."""

    def __init__(self, name: str) -> None:
        super().__init__(
            f"Path parameter {name!r} must be a single non-empty segment: not '.', "
            "not '..', and without slashes or control characters."
        )

# ── Shared JavaScript constants ──────────────────────────────────────────────

JS_EXTRACT_CONTENT = """
() => {
    const clone = document.body.cloneNode(true);
    const badTags = ['nav', 'footer', 'aside', 'header', 'script', 'style', 'noscript', 'iframe', 'svg'];
    badTags.forEach(tag => {
        Array.from(clone.getElementsByTagName(tag)).forEach(el => el.remove());
    });
    const badSelectors = ['.nav', '.footer', '.sidebar', '#sidebar', '.menu', '#menu', '.ad', '.ads',
                          '[role="navigation"]', '[role="banner"]', '[role="contentinfo"]'];
    badSelectors.forEach(sel => {
        try { Array.from(clone.querySelectorAll(sel)).forEach(el => el.remove()); } catch(e) {}
    });
    return clone.innerText.replace(/\\n{3,}/g, '\\n\\n').trim();
}
"""

#: Elements whose visible label may be elided while the whole string lives in an
#: attribute. Returns ``[{visible, full}]`` ONLY for genuine truncations, so a
#: page with none pays nothing: MEASURED, Wikipedia has 1,569 attribute-bearing
#: nodes and not one truncation, while books.toscrape.com has 10.
JS_EXTRACT_TRUNCATIONS = """
() => {
  const out = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('[title], [aria-label], img[alt]')) {
    const vis = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
    const full = (el.getAttribute('title') || el.getAttribute('aria-label')
                  || el.getAttribute('alt') || '').replace(/\\s+/g, ' ').trim();
    if (!vis || !full) continue;
    if (!/(\\.\\.\\.|\\u2026)$/.test(vis)) continue;
    const stem = vis.replace(/(\\.\\.\\.|\\u2026)$/, '').trim();
    if (!stem || full.length <= stem.length) continue;
    if (full.slice(0, stem.length) !== stem) continue;
    const key = vis + '\\u0000' + full;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({visible: vis, full: full});
  }
  return out;
}
"""


#: Page text AND its elided-label repairs in ONE evaluate. A page read is on the
#: hot path for every read goal, so recovering ~300 chars on the minority of
#: pages that truncate must not cost a second browser round trip on all of them.
#: Composed from the same two rules as JS_EXTRACT_CONTENT / JS_EXTRACT_TRUNCATIONS.
JS_EXTRACT_PAGE_TEXT = """
() => {
  const clone = document.body.cloneNode(true);
  const badTags = ['nav', 'footer', 'aside', 'header', 'script', 'style', 'noscript', 'iframe', 'svg'];
  badTags.forEach(tag => {
    Array.from(clone.getElementsByTagName(tag)).forEach(el => el.remove());
  });
  const badSelectors = ['.nav', '.footer', '.sidebar', '#sidebar', '.menu', '#menu', '.ad', '.ads',
                        '[role="navigation"]', '[role="banner"]', '[role="contentinfo"]'];
  badSelectors.forEach(sel => {
    try { Array.from(clone.querySelectorAll(sel)).forEach(el => el.remove()); } catch(e) {}
  });
  const text = clone.innerText.replace(/\\n{3,}/g, '\\n\\n').trim();

  const truncations = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('[title], [aria-label], img[alt]')) {
    const vis = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
    const full = (el.getAttribute('title') || el.getAttribute('aria-label')
                  || el.getAttribute('alt') || '').replace(/\\s+/g, ' ').trim();
    if (!vis || !full) continue;
    if (!/(\\.\\.\\.|\\u2026)$/.test(vis)) continue;
    const stem = vis.replace(/(\\.\\.\\.|\\u2026)$/, '').trim();
    if (!stem || full.length <= stem.length) continue;
    if (full.slice(0, stem.length) !== stem) continue;
    const key = vis + '\\u0000' + full;
    if (seen.has(key)) continue;
    seen.add(key);
    truncations.push({visible: vis, full: full});
  }
  return {text: text, truncations: truncations};
}
"""


def repair_truncations(text: str, pairs: Any) -> str:
    """Put back the part of a label the page elided for layout.

    A UI that shortens a label to fit ("A Light in the ...") keeps the whole
    string in `title`/`aria-label`/`alt`. `innerText` sees only the stub, so the
    value is ON the page and unreachable to every innerText-based path -- the
    page text, the quoting extractor, and anything built on either.

    MEASURED on https://books.toscrape.com/: the first book's anchor reads
    "A Light in the ..." while its `title` reads "A Light in the Attic". That is
    why the item-53 benchmark topped out at hit=2 of 6 -- for that case the
    answer was not hard to rank, it was ABSENT from the input.

    ⚠ REPAIRS AN ELISION; DOES NOT HARVEST ATTRIBUTES. Wikipedia has 1,569
    attribute-bearing nodes and zero truncations: folding attributes in would
    bloat it for nothing, while repairing costs it exactly zero. So a pair is
    used only when the visible text actually ends in an ellipsis AND the
    attribute CONTINUES it -- a `title` that says something different is a
    tooltip, and overwriting a label with it would put text on the page that the
    page does not show, which is the fabrication item 53 was ruled against.

    Each pair is consumed ONCE, in reading order: two rows can elide to the same
    stub ("The Great ..."), and replacing every occurrence with one row's full
    title would put the wrong title on the other row.
    """
    if not text or not isinstance(pairs, (list, tuple)):
        return text or ""
    out = text
    for pair in pairs:
        if not isinstance(pair, dict):
            continue
        visible = str(pair.get("visible") or "").strip()
        full = str(pair.get("full") or "").strip()
        if not visible or not full or visible not in out:
            continue
        # The label must actually BE elided. Checked here and not only in the JS
        # that supplies the pairs: an attribute longer than a COMPLETE label is
        # extra information (alt text, a tooltip), not the rest of the label, and
        # substituting it would put text on the page the page does not show.
        if not re.search(r"(\.\.\.|…)$", visible):
            continue
        stem = re.sub(r"(\.\.\.|…)$", "", visible).strip()
        if not stem or len(full) <= len(stem) or not full.startswith(stem):
            continue
        out = out.replace(visible, full, 1)
    return out


def normalize_page_text(text: Optional[str]) -> str:
    """Strip per-line indentation from extracted page text, keeping every line.

    THE DRIVER'S RENDER WINDOW IS 12,000 CHARS and `extract_page_content`'s
    `content` is the first key `_snippet_text` reads, so whatever this returns
    past that length is invisible to the run.

    `innerText` preserves the source's indentation, and MEASURED on real pages
    that is most of what the window was spent on:

        books.toscrape.com   13,899 -> 1,247   (91.0% whitespace)
        quotes.toscrape.com   4,070 -> 1,612   (60.4%)
        wikipedia/Python     82,746 -> 82,099  ( 0.8%)
        news.ycombinator      3,833 -> 3,833   ( 0.0%)

    The median page wastes almost nothing, so the average is not the argument.
    The argument is that where it bites it costs REACHABLE CONTENT: on
    books.toscrape.com the lines "Libertarianism for Beginners" and "£51.33"
    sat beyond char 12,000 in the raw string and were invisible; they are inside
    the window once the indentation is gone.

    NOT `text_scoring.split_lines`, deliberately. That drops blank lines as well,
    which would run every prose page's paragraphs together -- and Wikipedia, the
    page that would pay that cost, saves 0.8%. Indentation is noise; a paragraph
    break is structure.

    Re-applies the JS's own `\\n{3,}` collapse rather than assuming it: stripping
    indentation can turn a line of spaces into an empty one and create a run that
    was not there before. Idempotent, so a caller that evaluates the JS directly
    and one that comes through here agree on the shape.
    """
    if not text:
        return ""
    stripped = "\n".join(line.strip() for line in str(text).split("\n"))
    return re.sub(r"\n{3,}", "\n\n", stripped).strip()


JS_EXTRACT_LINKS = """
() => Array.from(document.querySelectorAll('a[href]'))
    .map(a => a.href)
    .filter(h => h.startsWith('http'))
"""

JS_VISUAL_MARK = """
() => {
    // Remove any previous Hydra marks
    document.querySelectorAll('[data-hydra-mark]').forEach(el => el.remove());
    
    let idCounter = 1;
    const mapping = {};
    const elements = document.querySelectorAll(
        'button, a, input, select, textarea, ' +
        '[role="button"], [role="link"], [role="checkbox"], [role="tab"], [role="menuitem"], ' +
        // APP-11/FORM-31: a custom picker's suggestions are role=option, and
        // the roving-tabindex pattern parks every non-active one at
        // tabindex="-1" -- precisely what the sweep below excludes. Without
        // these the numbered marks show the input and not the thing to pick.
        '[role="option"], [role="menuitemcheckbox"], [role="menuitemradio"], [role="treeitem"], ' +
        '[tabindex]:not([tabindex="-1"]), [onclick]'
    );
    
    elements.forEach(el => {
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0 || rect.top < 0 || rect.left < 0) return;
        // Skip elements that are not visible
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return;
        
        const labelId = idCounter++;
        const labelledText = el.labels && el.labels.length
          ? String(el.labels[0].innerText || el.labels[0].textContent || '')
          : '';
        const controlLabel = el.innerText || el.getAttribute('aria-label')
          || labelledText || el.placeholder || el.name || el.title || 'Unknown';
        mapping[labelId] = {
            label: String(controlLabel).replace(/\\s+/g, ' ').trim().slice(0, 160),
            tag: String(el.tagName || '').toLowerCase(),
            role: String(el.getAttribute('role') || '').toLowerCase(),
            type: String(el.getAttribute('type') || '').toLowerCase(),
            has_href: Boolean(el.getAttribute('href')),
            disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true')
        };
        
        const box = document.createElement('div');
        box.setAttribute('data-hydra-mark', labelId);
        box.style.cssText = `position:absolute;left:${rect.left+window.scrollX}px;top:${rect.top+window.scrollY}px;` +
            `width:${rect.width}px;height:${rect.height}px;border:2px solid red;pointer-events:none;z-index:999999;`;
        
        const label = document.createElement('div');
        label.style.cssText = 'position:absolute;left:-2px;top:-20px;background:red;color:white;font-size:12px;font-weight:bold;padding:2px 4px;';
        label.innerText = labelId;
        
        box.appendChild(label);
        document.body.appendChild(box);
    });
    
    return mapping;
}
"""

JS_VISIBLE_TEXT_SNAPSHOT = """
() => {
    const body = document.body;
    if (!body) return "";
    return (body.innerText || "").replace(/\\s+/g, " ").trim().slice(0, 12000);
}
"""

JS_SELECTOR_EXISTS = """
(selector) => Boolean(document.querySelector(selector))
"""

JS_ELEMENT_VALUE_EQUALS = """
({selector, expected}) => {
    const el = document.querySelector(selector);
    if (!el) return {found: false, matched: false, actual_length: 0};
    const value = String(('value' in el) ? el.value : (el.textContent || ''));
    return {found: true, matched: value === String(expected), actual_length: value.length};
}
"""

JS_ELEMENT_TEXT_CONTAINS = """
({selector, expected}) => {
    const el = document.querySelector(selector);
    if (!el) return {found: false, matched: false, actual_length: 0};
    // A <select>'s .value is the option's VALUE (a code like "CA"); the human
    // meaning is the selected option's TEXT ("California"). Read that for a
    // select. For other form fields read .value (the typed text lives there,
    // not in innerText); otherwise fall back to innerText/textContent.
    const tag = (el.tagName || '').toLowerCase();
    let value;
    if (tag === 'select') {
        const o = el.options && el.options[el.selectedIndex];
        value = String(((o && (o.text || o.label)) || el.value || ''));
    } else if ('value' in el && el.value != null) {
        value = String(el.value);
    } else {
        value = String(el.innerText || el.textContent || '');
    }
    return {found: true, matched: value.includes(String(expected)), actual_length: value.length};
}
"""

# Handle-scoped variants: verify against the EXACT element the action resolved
# (an ElementHandle from adaptive_locate), not a re-queried CSS selector. A
# type action that located its field by fuzzy accessible-name match has no
# CSS selector that document.querySelector can reproduce, so selector-based
# read-back is a false negative; reading back from the resolved handle is
# conclusive. Used only when a live handle exists; the selector variants above
# remain the fallback (replayed/archived actions with no fresh handle).
JS_HANDLE_VALUE_EQUALS = """
(el, expected) => {
    if (!el) return {found: false, matched: false, actual_length: 0};
    const value = String(('value' in el) ? el.value : (el.textContent || ''));
    return {found: true, matched: value === String(expected), actual_length: value.length};
}
"""

JS_HANDLE_TEXT_CONTAINS = """
(el, expected) => {
    if (!el) return {found: false, matched: false, actual_length: 0};
    // A <select> verifies against its selected option's TEXT, not its .value
    // code (see JS_ELEMENT_TEXT_CONTAINS rationale).
    const tag = (el.tagName || '').toLowerCase();
    let value;
    if (tag === 'select') {
        const o = el.options && el.options[el.selectedIndex];
        value = String(((o && (o.text || o.label)) || el.value || ''));
    } else if ('value' in el && el.value != null) {
        value = String(el.value);
    } else {
        value = String(el.innerText || el.textContent || '');
    }
    return {found: true, matched: value.includes(String(expected)), actual_length: value.length};
}
"""

JS_ELEMENT_CHECKED_EQUALS = """
({selector, expected}) => {
    const el = document.querySelector(selector);
    if (!el) return {found: false, matched: false, actual: null};
    let actual = null;
    if ('checked' in el) {
        actual = Boolean(el.checked);
    } else {
        const ariaChecked = el.getAttribute('aria-checked');
        if (ariaChecked === 'true') actual = true;
        else if (ariaChecked === 'false') actual = false;
        else if (ariaChecked === 'mixed') actual = 'mixed';
    }
    return {found: true, matched: actual === Boolean(expected), actual};
}
"""

#: Handle-scoped read of a checkable control's state, the same question
#: ``JS_ELEMENT_CHECKED_EQUALS`` asks of a selector: True / False, the string
#: "mixed" for an ARIA tristate or an indeterminate checkbox, and null when the
#: element cannot answer. A state we cannot read is INDETERMINATE, never False.
JS_HANDLE_CHECKED_STATE = """
(el) => {
    if (!el) return null;
    if (el.indeterminate === true) return 'mixed';
    if ('checked' in el) return Boolean(el.checked);
    const aria = el.getAttribute && el.getAttribute('aria-checked');
    if (aria === 'true') return true;
    if (aria === 'false') return false;
    if (aria === 'mixed') return 'mixed';
    return null;
}
"""

#: ``<input>`` types that hold a STATE, not text. You select or clear them --
#: typing at one writes nothing and (measured live on httpbin.org/forms/post)
#: leaves the control holding its own ``value`` attribute, which is what made
#: the compound ``submit_form`` report nine unresolved fields on a nine-field
#: form. The AX-role twin of this set is ``head2_compiler.STATE_CONTROL_ROLES``,
#: imported above and used to re-read the options once the whole form is filled.
CHECKABLE_INPUT_TYPES = frozenset({"checkbox", "radio"})

#: Values that mean "clear this option". Everything else non-empty means
#: "select it" -- including the option's own label ('small'), which is what a
#: driver naturally passes for a radio named "Small".
_UNCHECKED_TOKENS = frozenset({
    "false", "0", "no", "off", "none", "null", "unchecked", "unselected",
    "uncheck", "unset", "clear", "deselect", "deselected",
})

JS_ELEMENT_EXPANDED_EQUALS = """
({selector, expected}) => {
    const el = document.querySelector(selector);
    if (!el) return {found: false, matched: false, actual: null};
    let actual = null;
    const ariaExpanded = el.getAttribute('aria-expanded');
    if (ariaExpanded === 'true') actual = true;
    else if (ariaExpanded === 'false') actual = false;
    else if ('open' in el) actual = Boolean(el.open);
    return {found: true, matched: actual === Boolean(expected), actual};
}
"""

SENSITIVE_PATTERNS = frozenset([
    "password", "secret", "api_key", "apikey", "api-key",
    "token", "ssn", "social_security", "credit_card", "card_number", "cvv",
    "pin", "auth_code", "private_key", "access_key", "credentials",
    "reset_code", "verification_code", "otp", "mfa_code",
])

_BROWSER_ACTIONS = frozenset({
    "navigate",
    # A tool the page DECLARED via WebMCP runs in the page, so it is a browser
    # action for every checkpoint and every piece of evidence a click gets.
    "webmcp_tool",
    "click",
    "type",
    "evaluate_js",
    "scroll",
    "extract_content",
    # Accepted as a BrowserBinding by runtime/bindings.py, so it is offerable
    # -- and an offerable name with no branch is a tool that exists right up
    # until it is used. Routed to _extract_content below.
    "extract",
    "semantic_extract",
    "visual_mark",
    "id_click",
    "select_option",
    "set_input_files",
    "press_key",
    "hover",
    "screenshot",
    "pdf",
    "submit_form",
    # H2 mints one of these for every download link it discovers
    # (head2_compiler._h2_link_tool). Membership here is not cosmetic: the
    # "requires an active page" guard, the H7 challenge checkpoints and the
    # browser-download evidence attach all key off THIS set, so a download
    # action outside it would run without any of them.
    "download_file",
    # The gesture behind every slider, drag-and-drop list, map pan and price
    # filter. A custom (non-<input type=range>) slider has nothing to click and
    # nothing to type into, so without this action the control was unreachable
    # by construction whatever else was compiled.
    "drag",
    # "Follow the link, then keep working in the tab it opened" (FORM-22,
    # NAV-19). Head 3 already OBSERVES popups; without this the executor could
    # never act inside one, so a flow that opened a tab simply stopped there.
    "switch_page",
})

_H5_ENFORCED_ACTIONS = frozenset({
    "navigate",
    "click",
    "type",
    "scroll",
    "id_click",
    "select_option",
    "set_input_files",
    "press_key",
    "hover",
    # A drag is pointer work: press, path, release. It goes through H5's pointer
    # governance for exactly the reason a click does.
    "drag",
    # A download is ACTIVATED BY A CLICK on a real link, so it is the same
    # pointer work a click is and gets the same H5 governance. Listing it here
    # is also what puts `_camouflage` on the routed meta that _download_file
    # hands to _click.
    "download_file",
})

_URL_CHANGE_EVIDENCE_ACTIONS = frozenset({
    "navigate",
    "click",
    "type",
    "id_click",
    "select_option",
    "press_key",
    "hover",
    "submit_form",
})

_VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS = frozenset({
    "click",
    "type",
    "id_click",
    "select_option",
    "press_key",
    "hover",
    "drag",
    # THE MUTATING ACTION THAT MOST NEEDS IT. Without a before/after snapshot a
    # login the site REFUSED and one it ACCEPTED returned the same envelope
    # ("Filled 2 field(s) and submitted the form.", success: true, no evidence)
    # while the page was shouting "Your password is invalid!". It also starved
    # `_settle_after_server_work` of its baseline, so every submit polled to the
    # full 15s deadline and still reported `changed: false`.
    "submit_form",
    # AND THE ACTION THAT COMMENT DESCRIBES WORD FOR WORD, left out of the very
    # set that fixed it. `set_input_files` IS in `_SERVER_WORK_ACTIONS`, so every
    # upload runs the settle -- with no baseline, so `changed` could never be
    # set, so `settled` could never be set, so it always ran to the budget.
    # MEASURED:
    #     upload today (before_text=None) -> changed=False settled=False waited_s=2.0
    #     with a baseline                 -> changed=True  settled=True  waited_s=0.25
    # At the production 15s deadline that is a flat 15s per upload spent to learn
    # nothing, and C26's failing runs uploaded two and three times.
    #
    # Membership also makes `_attach_visible_text_change_evidence` run, so an
    # upload that visibly changed the page now carries `visible_text_changed` --
    # deterministic evidence to `TraceVerifier` (verifier.py:403). That is the
    # readback an upload should always have had, and the same argument that
    # earned `submit_form` its place; it is a semantic change, not only a faster
    # one, and the tests assert it rather than leave it implicit.
    "set_input_files",
})

_H5_ACTION_METHODS = {
    "navigate": "human_navigate",
    "click": "human_move_and_click",
    "type": "human_type",
    "scroll": "human_scroll",
    "id_click": "human_mouse_click_at",
    "select_option": "human_select_option",
    "set_input_files": "human_set_input_files",
    "press_key": "human_press_key",
    "hover": "human_hover",
    "drag": "human_drag",
    # Activating a download link IS a click.
    "download_file": "human_move_and_click",
}

_DYNAMIC_CONTEXT_REASONS = frozenset({
    "dynamic tools export",
    "navigate",
    "run loop",
})

# A direct-fetch page read (static_data_query over `app_data_type ==
# "direct_fetch"`) whose whole content FITS THE PROMPT RENDER WINDOW is returned
# IN FULL for a query, rather than grep-filtered to snippets: the tool's contract
# is "read the full content", and returning focused snippets made the model
# re-filter the same fixed bytes with query variations without ever concluding
# (the C4/C7/C8 live thrash). A small content page (docs, article, product) is
# served whole so the reasoner reads it and concludes in one call.
#
# The threshold is PROMPT_RENDER_WINDOW, NOT 40k: the driver prompt renders only
# the first PROMPT_RENDER_WINDOW chars of the latest output, so a >window full
# return is head-cut at render anyway and an answer past the window silently
# vanishes (a C6-class miss). Above the window we therefore run the IDF scorer,
# which surfaces the answer line INTO the window wherever it sits; the
# repeated-read guard caps residual re-filtering. (This is a strict improvement:
# for a >window page, full-return never showed the tail either.)

#: How much of a read's document `read_web_page` puts in its `content` field.
#: Named rather than inlined at the three cut sites so the honest-truncation
#: reporter below and the cuts themselves cannot drift apart (READ-15).
_READ_CONTENT_LIMIT = 20000


def _state_the_content_cut(
    out: Dict[str, Any], *, total_chars: int, subject: str
) -> None:
    """Say, in the words the driver reads, that the text below is NOT all of it.

    THE ONE truncation reporter for `read_web_page`. Both cuts route here --
    the pagination harvest (API-27) and the ordinary single-page cut -- so
    there is exactly one wording and one envelope contract to keep honest.

    READ-15, measured live on `en.wikipedia.org/wiki/Python_(programming_language)`:
    the ladder held 352,995 chars, the tool returned 20,000, `success` was
    True, `content_truncated` was None, no 'truncated' key existed and
    `details` said nothing. 94% of the document was dropped and the agent was
    told it had read the page -- so every count, and every "the article does
    not mention X", was confidently wrong.

    THE STATEMENT RIDES IN `content`, NOT ONLY IN `details`. Measured against
    the real `llm_policy._build_prompt`: `_snippet_text` ranks `content` FIRST
    and `details` LAST, and a successful read's `content` is never empty, so
    the `details` prose is never rendered into the driver prompt at all. The
    harvest path's warning has been inert on the prompt plane for exactly that
    reason. A warning the driver cannot read is not a warning.
    """
    banner = (
        f"[TRUNCATED: this is {{shown}} of {total_chars} characters -- "
        f"{subject}. The text below is NOT the whole document: do NOT state a "
        "total or a count from it, and do NOT conclude that something is "
        "absent merely because it is not below. Re-read this URL with a "
        "narrower `query` to bring the part you need into view.]\n\n"
    )
    body = str(out.get("content") or "")
    # The banner has to fit INSIDE the window it is describing, or it would
    # itself be cut away at render and push the document further out of view.
    room = max(0, _READ_CONTENT_LIMIT - len(banner.format(shown=str(_READ_CONTENT_LIMIT))))
    body = body[:room]
    out["content"] = banner.format(shown=str(len(body))) + body
    out["content_truncated"] = True
    out["content_chars"] = len(body)
    out["full_content_chars"] = total_chars
    out["details"] += (
        f" -- WARNING: {subject} is {total_chars} characters and only "
        f"{len(body)} of it fit below, so the text you can see is NOT all of "
        "what was fetched: do NOT state a total or a count from it, and do NOT "
        "say this page omits something merely because it is not below"
    )


#: Hrefs out of a tier-D markdown payload. The browserless read gets its links
#: parsed by the fetch ladder into `FetchResult.links`; a direct-fetch payload is
#: the rendered markdown itself, so its links have to be read back out of it.
_MARKDOWN_LINK_URL_RE = re.compile(r"\]\((https?://[^\s)]+)\)")


#: Total seconds the 5xx retry schedule may spend waiting. Bounded so a
#: genuinely dead endpoint fails fast instead of holding a run's step budget.
_API_RETRY_MAX_TOTAL_DELAY_S = 30.0
#: First retry delay. Kept short because most 5xx blips clear immediately and the
#: common case must not get slower.
_API_RETRY_BASE_DELAY_S = 1.0
#: Retries after the first attempt. Three sleeps of 1s/2s/4s span 7s of
#: coverage -- enough to outlast the measured Treasury blip that defeated the
#: old 3s budget, while staying well inside the total cap.
_API_RETRY_MAX_ATTEMPTS = 3


def _api_retry_delay_seconds(attempt: int, jitter: Optional[float] = None) -> float:
    """Seconds to wait before retry *attempt* (0-based) of a 5xx API call.

    MEASURED on OB10. The Treasury API holds exactly the answer the goal wants --
    `sort=-record_date` returns record_date 2026-08-06 with
    `tot_pub_debt_out_amt` 39,890,263,441,627.83, inside the expected range --
    but it intermittently 500s, and a live run logged:

        API call got 500, retrying (1/2)...
        API call got 500, retrying (2/2)...

    then gave up and answered from page chrome. Re-probed by hand minutes later
    the IDENTICAL query returned 200, so the outage was transient rather than a
    malformed request.

    The old schedule was `1.0 * (attempt + 1)`, so three attempts landed at t=0,
    t=1s and t=3s. Any wobble lasting more than about three seconds took all of
    them, and an API that recovers in five was missed -- a class failing for no
    capability reason.

    Exponential now, with jitter so two runs hitting one recovering endpoint do
    not re-collide on every attempt, and bounded by
    `_API_RETRY_MAX_TOTAL_DELAY_S` so a dead endpoint still fails fast.
    """
    step = _API_RETRY_BASE_DELAY_S * (2 ** max(0, int(attempt)))
    spread = random.random() if jitter is None else max(0.0, min(1.0, float(jitter)))
    return step * (1.0 + 0.5 * spread)


def _link_hint_suffix(extras: Dict[str, Any]) -> str:
    """Say out loud that a next hop exists -- the driver reads `details`.

    Wording matches the browserless read's, because it is the same offer.
    """
    links = extras.get("links") or []
    if not links:
        return ""
    return (
        f" -- {len(links)} same-site link(s) available if the answer is not here; "
        f"read the best match with read_web_page rather than re-querying this page"
    )


_CHALLENGE_RESUME_EVENTS = {
    LifecycleState.DISCOVERING: (LifecycleEvent.READY, LifecycleEvent.DISCOVER),
    LifecycleState.READY: (LifecycleEvent.READY,),
    LifecycleState.PROBING: (LifecycleEvent.PROBE,),
    LifecycleState.EXECUTING: (LifecycleEvent.EXECUTE,),
    LifecycleState.VERIFYING: (
        LifecycleEvent.READY,
        LifecycleEvent.EXECUTE,
        LifecycleEvent.VERIFY,
    ),
}


def _missing_page_result(action: str) -> Dict[str, Any]:
    """A page-requiring action refused, WITH the remedy that fixes it.

    The guard is right -- an action needing a live page must not run without one.
    What was wrong is that the refusal was a DEAD END: `{"success": False,
    "error": "Browser action 'x' requires an active page"}`, with no remedy named
    and no `retryable` flag. It reads as "impossible" when the truth is "not yet".

    MEASURED at d0c0524 on board classes C19/C20/C21: that envelope became the
    run's ENTIRE findings, the synthesizer correctly reported the answer absent,
    and the class failed. Intermittently, on code that passed hours earlier.

    THE REMEDY IS ONE STEP AWAY AND ALREADY COMPILED. `navigate` sits in the same
    `_helper_tools()` set and CREATES the page these actions require. A driver
    told that calls it; a driver handed a bare error stops.

    Same shape as `_challenge_block_result` (a5dae2b), which flipped C10: a
    refusal must carry its own way forward, and the driver already knows how to
    react to a failed action with an actionable error.

    WHY THE TOOL IS NOT SIMPLY WITHHELD instead: `_helper_tools()` offers 8 tools
    of which 7 are browser actions -- INCLUDING `navigate` itself. Filtering them
    when no page exists deletes the escalation path and turns an intermittent
    failure into a permanent one. `navigate` CREATES a page; `semantic_extract`,
    `visual_mark`, `evaluate_js`, `scroll` and `extract_content` REQUIRE one.
    """
    return {
        "success": False,
        "error": {
            "code": "no_active_page",
            "message": (
                f"Browser action {action!r} requires an active page and none is open "
                "yet. Call `navigate` with the target URL first to open one, then "
                "retry this action. This is not a wall -- the page simply does not "
                "exist yet."
            ),
            "retryable": True,
        },
        "details": f"{action} requires an active page; navigate first",
    }


def _challenge_block_result(action: str, detail: str) -> Dict[str, Any]:
    """An unsolved anti-bot challenge, as a FAILED ACTION the driver can route around.

    NOT a human pause. MEASURED live on board class C10 at 50eb555: `navigate`
    to skyscanner SUCCEEDED, the post_action H7 checkpoint then found
    `image_to_text`, and that success was discarded into `pending_human` with
    `retryable: False`. The run ended at 2 steps -- every step successful --
    holding a correct flight URL, waiting for someone to read a distorted image.

    Nobody is coming (consequence 1), and every solver in `head7_router` is a
    PAID service requiring an api_key, so unattended there is no path through the
    challenge itself. **A wall is a DEFECT WITH A PATH**, and the path here is
    another source: the same goal passed at 7bac5fa from a site that does not
    challenge.

    A failed action is the shape the driver already knows how to use -- the
    `_type` refusal returns exactly this ("try a different field/selector...")
    and the loop reacts to it. A pause has no affordance at all when there is no
    human to consume it.

    This does NOT touch `_pending_mfa`, which still serves the side-effect gate's
    FINANCIAL/DESTRUCTIVE confirmations. Those are deliberate holds before an
    irreversible act and must keep pausing -- C24's negative control depends on
    the run stopping at a checkout finalize rather than walking past it.
    """
    return {
        "success": False,
        "error": {
            "code": "challenge_unsolved",
            "message": (
                f"{detail}. The challenge could not be solved and no human will "
                "resolve it. Try another source for the same information, or a "
                "different route to this one."
            ),
            "retryable": True,
        },
        "details": detail,
        "challenge_blocked": True,
    }


class ActionExecutor:
    """Shared action execution engine used by all adapters (MCP, AntiGravity, LangChain, etc.).
    
    Eliminates code duplication by providing a single implementation of every action type.
    Adapters call execute() and format the result into their own response envelope.
    """

    def __init__(self, sdk):
        self.sdk = sdk
        self._http_client = None
        # session_id -> the url most recently verified CLEAR by an H7 checkpoint, so
        # the redundant pre_action check at an unchanged url can be skipped (see
        # _run_h7_checkpoint). Cleared whenever a challenge IS found there.
        self._h7_clear_urls: Dict[str, str] = {}
        configured_egress = getattr(sdk, "egress_policy", None)
        self.egress_policy = (
            configured_egress
            if isinstance(configured_egress, EgressPolicy)
            else EgressPolicy()
        )
        configured_mutation = getattr(sdk, "mutation_policy", None)
        self.mutation_policy = (
            configured_mutation
            if isinstance(configured_mutation, MutationPolicy)
            else MutationPolicy()
        )
        configured_approvals = getattr(sdk, "mutation_approvals", None)
        self.approvals = (
            configured_approvals
            if isinstance(configured_approvals, MutationAuthorizationStore)
            else MutationAuthorizationStore()
        )
        configured_idempotency = getattr(sdk, "idempotency_contracts", None)
        self.idempotency_contracts = (
            configured_idempotency
            if isinstance(configured_idempotency, ProviderIdempotencyRegistry)
            else ProviderIdempotencyRegistry()
        )

    @staticmethod
    def _domain_of(tool_meta: Dict[str, Any]) -> str:
        url = str(tool_meta.get("url") or "")
        if url:
            return urllib.parse.urlparse(url).hostname or ""
        app = tool_meta.get("mcp_app")
        if isinstance(app, dict) and app.get("server"):
            return f"mcp:{app.get('server')}"
        return ""

    @staticmethod
    def _safe_action_summary(tool_meta: Dict[str, Any], decision: MutationDecision) -> str:
        """A human-readable, value-free one-liner for a pending action.

        Deliberately excludes all argument values -- only the action/method,
        domain, and classification -- so it is safe to print/serialize.
        """
        action = str(tool_meta.get("action") or "")
        method = str(tool_meta.get("method") or "").upper()
        target = str(tool_meta.get("target_name") or "")
        domain = ActionExecutor._domain_of(tool_meta) or "the target"
        verb = f"{method} to " if method else (f"{action} " if action else "")
        button = f' "{target}"' if target else ""
        return (
            f"Confirm {verb}{domain}{button} "
            f"({decision.side_effect.value}) before the AI finalizes it."
        )

    def _pin_pending(
        self,
        session_id: str,
        pending: PendingHumanAction,
        tool_meta: Dict[str, Any],
        arguments: Dict[str, Any],
    ) -> None:
        """Store the full (un-redacted) pending call on the session so
        :meth:`HydraSDK.resume` can re-issue it, and mark the session pinned so
        the kernel does not reap it while a human decides."""
        sessions = getattr(getattr(self.sdk, "kernel", None), "sessions", None)
        if not isinstance(sessions, dict):
            return
        session = sessions.get(session_id)
        if session is None:
            return
        session["_pending_human"] = {
            "pending": pending,
            "tool_meta": dict(tool_meta),
            "arguments": dict(arguments),
        }
        session["_pinned"] = True

    def _pending_human(
        self,
        decision: MutationDecision,
        *,
        tool_meta: Dict[str, Any],
        arguments: Dict[str, Any],
        session_id: str,
    ) -> Dict[str, Any]:
        """Pause a financial/destructive action for human confirmation.

        Returns a typed ``pending_human`` result (keeping ``error.code ==
        'approval_required'`` for backward compatibility) and pins the session
        so :meth:`HydraSDK.resume` can complete it after a human approves.
        """
        kind = (
            PendingKind.FINANCIAL_CONFIRMATION
            if decision.side_effect is SideEffect.FINANCIAL
            else PendingKind.DESTRUCTIVE_CONFIRMATION
        )
        capability_id = capability_fingerprint(tool_meta)
        arg_hash = argument_fingerprint(arguments)
        ttl = float(getattr(getattr(self.sdk, "config", None), "human_pause_timeout_seconds", 3600.0))
        pending = PendingHumanAction(
            session_id=session_id,
            kind=kind,
            resume_id=f"{session_id}.{arg_hash[:16]}",
            tool_name=capability_id,
            arguments_hash=arg_hash,
            summary=self._safe_action_summary(tool_meta, decision),
            domain=self._domain_of(tool_meta),
            expires_at=time.monotonic() + ttl,
        )
        self._pin_pending(session_id, pending, tool_meta, arguments)
        return {
            "success": False,
            "status": "pending_human",
            "kind": kind.value,
            "error": {
                "code": "approval_required",
                "message": "This financial/destructive action needs human confirmation.",
                "retryable": False,
            },
            "policy": {"type": "mutation", **decision.to_dict()},
            "pending_action": pending.to_dict(),
        }

    def _pending_mfa(
        self,
        session_id: str,
        page: Any,
        action: str,
        detail: str,
    ) -> Dict[str, Any]:
        """Pause on an MFA/auth challenge the AI could not resolve."""
        domain = ""
        try:
            domain = urllib.parse.urlparse(str(getattr(page, "url", "") or "")).hostname or ""
        except Exception:
            domain = ""
        arg_hash = argument_fingerprint({"mfa": action, "domain": domain})
        pending = PendingHumanAction(
            session_id=session_id,
            kind=PendingKind.MFA,
            resume_id=f"{session_id}.{arg_hash[:16]}",
            tool_name=f"mfa:{action}",
            arguments_hash=arg_hash,
            summary=f"An authentication challenge on {domain or 'the page'} needs a human (MFA/CAPTCHA).",
            domain=domain,
            expires_at=time.monotonic()
            + float(getattr(getattr(self.sdk, "config", None), "human_pause_timeout_seconds", 3600.0)),
        )
        self._pin_pending(session_id, pending, {"action": action}, {})
        return {
            "success": False,
            "status": "pending_human",
            "kind": PendingKind.MFA.value,
            "error": {"code": "mfa_required", "message": str(detail), "retryable": False},
            "pending_action": pending.to_dict(),
        }

    @staticmethod
    def _indeterminate_transmission() -> Dict[str, Any]:
        return {
            "success": False,
            "error": {
                "code": "transmission_indeterminate",
                "message": "The request may have been committed; verify remote state before continuing.",
                "retryable": False,
                "requires_verification": True,
            },
        }

    def authorize(
        self,
        tool_meta: Dict[str, Any],
        arguments: Dict[str, Any],
        session_id: str,
        *,
        consume: bool = True,
    ) -> tuple[SideEffect, MutationDecision]:
        """Classify *tool_meta*'s side effect and decide auto-execute vs.
        human-gated, for THIS single call.

        Scope note (Task 4 review): ``ActionExecutor`` is deliberately a
        stateless per-call executor -- it has no memory of a PRIOR call in
        this run. Cross-turn "this exact mutation was already attempted"
        tracking is intentionally owned by the caller, not duplicated here:
        ``RuntimeOrchestrator._agent_loop``'s mutation-replay guard
        (``hydra_aci/runtime/orchestrator.py``'s
        ``_MUTATION_REPLAY_GUARD_EFFECTS`` / ``attempted_mutations``) is the
        single owner of that state, keyed off the SAME capability metadata
        this method reads (normalized through
        ``side_effects.normalize_side_effect_label`` at the orchestrator
        boundary so a catalog-level ``"browser_mutation"``/
        ``"remote_mutation"`` label -- not just the literal ``"mutating"``
        enum string -- is recognized). Adding a second, executor-local replay
        guard here would create a competing state store for the same
        invariant the plan's boundary rules forbid (one orchestrator owns
        retries/replay). What THIS method's ``mutation_policy``/
        ``idempotency_contracts`` DO own, and only for the transport-level
        ``_api_call`` path, is whether a single already-in-flight HTTP call
        may be retried after an ambiguous/failed transmission -- a distinct,
        narrower concern from "was this mutation already attempted earlier
        this run", which is why that path alone cannot cover the browser
        mutation-replay gap.
        """
        effect = classify_tool_operation(tool_meta)
        # Escalate to FINANCIAL when the runtime argument payload carries
        # money-movement fields even if the URL/label did not flag it (opaque
        # finalize endpoints) -- args are only known here, not at compile time.
        if effect not in (SideEffect.FINANCIAL, SideEffect.DESTRUCTIVE):
            if classify_argument_payload(arguments) is SideEffect.FINANCIAL:
                effect = SideEffect.FINANCIAL
        capability_id = capability_fingerprint(tool_meta)
        approved = False
        if effect is not SideEffect.READ_ONLY:
            approved = (
                self.approvals.consume(session_id, capability_id, arguments)
                if consume
                else self.approvals.is_approved(session_id, capability_id, arguments)
            )
        decision = self.mutation_policy.evaluate(effect, approved=approved)
        if not decision.allowed:
            logger.info(
                "authorize: HUMAN-GATED %s action target=%r (approved=%s) -> pending_human",
                effect.value, tool_meta.get("target_name") or tool_meta.get("action"), approved,
            )
        return effect, decision

    @staticmethod
    def _name_list(value: Any) -> list:
        if isinstance(value, list):
            return [str(item) for item in value if item is not None]
        return []

    @staticmethod
    def _query_defaults(value: Any) -> Dict[str, Any]:
        return dict(value) if isinstance(value, dict) else {}

    @classmethod
    def _apply_path_arguments(
        cls,
        url: str,
        arguments: Dict[str, Any],
        path_params: list,
    ) -> str:
        """Substitute path parameters, refusing values that would rename the resource.

        Percent-encoding is not enough: ``.`` and ``..`` are collapsed before the
        request is sent, so ``DELETE /projects/p1/items/..`` deletes the project,
        an empty value names the collection, and some servers decode ``%2F``.
        """
        for name in path_params:
            placeholder = "{" + name + "}"
            colon = rf":{re.escape(name)}(?=/|$)"
            if placeholder not in url and not re.search(colon, url):
                continue
            raw = arguments.get(name)
            text = "" if raw is None else str(raw)
            if text in {"", ".", ".."} or any(
                ch in "/\\" or unicodedata.category(ch) == "Cc" for ch in text
            ):
                raise UnsafePathArgument(name)
            value = urllib.parse.quote(text, safe="")
            url = url.replace(placeholder, value)
            url = re.sub(colon, value, url)
        return url

    @classmethod
    def _split_api_arguments(
        cls,
        meta: Dict[str, Any],
        arguments: Dict[str, Any],
        method: str,
    ) -> tuple:
        args = arguments if isinstance(arguments, dict) else {}
        path_names = set(cls._name_list(meta.get("path_params")))
        query_names = set(cls._name_list(meta.get("query_params")))
        header_names = set(cls._name_list(meta.get("header_params")))
        cookie_names = set(cls._name_list(meta.get("cookie_params")))
        body_names = set(cls._name_list(meta.get("body_params")))

        query_args = cls._query_defaults(meta.get("query_defaults"))
        if query_names:
            for name in query_names:
                if name in args:
                    query_args[name] = args[name]
        elif method == "GET":
            excluded = path_names | header_names | cookie_names | body_names
            query_args.update({k: v for k, v in args.items() if k not in excluded})

        header_args = {
            name: str(args[name])
            for name in header_names
            if name in args and args[name] is not None
        }
        cookie_values = [
            f"{name}={urllib.parse.quote(str(args[name]), safe='')}"
            for name in cookie_names
            if name in args and args[name] is not None
        ]
        if cookie_values:
            header_args["Cookie"] = "; ".join(cookie_values)

        body_args: Dict[str, Any] = {}
        if method in ("POST", "PUT", "PATCH"):
            body_root_param = meta.get("body_root_param")
            if isinstance(body_root_param, str) and body_root_param in args:
                body_args = args[body_root_param]
            elif body_names:
                body_args = {name: args[name] for name in body_names if name in args}
            else:
                excluded = path_names | query_names | header_names | cookie_names
                body_args = {k: v for k, v in args.items() if k not in excluded}

        return query_args, body_args, header_args

    @classmethod
    def _build_graphql_payload(
        cls,
        operation: Any,
        arguments: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(operation, dict):
            return None
        kind = str(operation.get("kind") or "query")
        if kind not in {"query", "mutation"}:
            kind = "query"
        field = operation.get("field")
        arg_types = operation.get("arg_types")
        if not isinstance(field, str) or not field:
            return None
        if not isinstance(arg_types, dict):
            arg_types = {}
        raw_selection_fields = operation.get("selection_fields")
        selection_fields: list = []
        if isinstance(raw_selection_fields, list):
            selection_fields = [
                str(name)
                for name in raw_selection_fields
                if name is not None and re.match(r"^[A-Za-z_][0-9A-Za-z_]*$", str(name))
            ]

        variables = {
            name: arguments[name]
            for name in arg_types
            if name in arguments
        }
        op_name = "Hydra_" + re.sub(r"[^0-9A-Za-z_]+", "_", field).strip("_")
        selection = ""
        if selection_fields:
            selection = " { " + " ".join(selection_fields[:8]) + " }"
        if variables:
            definitions = ", ".join(
                f"${name}: {arg_types.get(name) or 'String'}"
                for name in variables
            )
            uses = ", ".join(f"{name}: ${name}" for name in variables)
            query = f"{kind} {op_name}({definitions}) {{ {field}({uses}){selection} }}"
        else:
            query = f"{kind} {op_name} {{ {field}{selection} }}"
        return {"query": query, "variables": variables}

    async def _get_http_client(self):
        """Returns a shared httpx.AsyncClient for connection pooling.

        Pool settings are read from self.sdk.config (api_timeout, api_max_connections,
        api_max_keepalive) with hard-coded safe fallbacks in case config is unavailable.
        """
        if self._http_client is None or self._http_client.is_closed:
            try:
                import httpx
                cfg = getattr(self.sdk, "config", None)
                timeout = getattr(cfg, "api_timeout", 15.0)
                max_connections = getattr(cfg, "api_max_connections", 10)
                max_keepalive = getattr(cfg, "api_max_keepalive", 5)
                self._http_client = httpx.AsyncClient(
                    timeout=timeout,
                    trust_env=False,
                    limits=httpx.Limits(
                        max_connections=max_connections,
                        max_keepalive_connections=max_keepalive,
                    ),
                )
            except ImportError:
                return None
        return self._http_client

    async def close(self):
        """Closes the shared HTTP client."""
        if self._http_client and not self._http_client.is_closed:
            await self._http_client.aclose()

    @staticmethod
    def _is_sensitive_field(field_name: str) -> bool:
        normalized = field_name.lower().replace(" ", "_").replace("-", "_")
        return any(pattern in normalized for pattern in SENSITIVE_PATTERNS)

    def _get_session(self, session_id: str):
        try:
            sessions = getattr(getattr(self.sdk, "kernel", None), "sessions", {})
            return sessions.get(session_id) if isinstance(sessions, dict) else None
        except Exception:
            return None

    #: Extension -> the bytes a real file of that type begins with. Only
    #: unambiguous signatures are listed: an extension absent here is NOT judged,
    #: because failing what the check cannot understand is the keyword-proxy
    #: mistake this project has already made three times in its benchmark
    #: checkers.
    _DOWNLOAD_MAGIC: Dict[str, Tuple[bytes, ...]] = {
        ".pdf": (b"%PDF-",),
        ".zip": (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"),
        ".docx": (b"PK\x03\x04",),
        ".xlsx": (b"PK\x03\x04",),
        ".pptx": (b"PK\x03\x04",),
        ".png": (b"\x89PNG\r\n\x1a\n",),
        ".jpg": (b"\xff\xd8\xff",),
        ".jpeg": (b"\xff\xd8\xff",),
        ".gif": (b"GIF87a", b"GIF89a"),
        ".gz": (b"\x1f\x8b",),
    }

    @classmethod
    def _download_matches_expected_kind(
        cls, path: Any, expected: "set[str] | frozenset[str] | None"
    ) -> Tuple[Any, str]:
        """Whether a landed file is the KIND the goal asked for.

        `_download_bytes_match_extension` below asks "do these bytes match this
        FILENAME?" -- a self-consistency check. MEASURED on C26, that is not the
        question that matters:

            path: ...downloads/ilovepdf_compressed.zip   size_bytes: 1480
            goal: "...download the resulting compressed PDF..."

        The zip's bytes matched `.zip` perfectly, so the action stamped
        `verification: passed` and `success = True` over an artifact the goal
        never asked for. iLovePDF served a ZIP because the run had uploaded the
        file twice, so the job had two members. A file that is internally
        consistent and WRONG is the worst outcome available.

        Returns a THREE-VALUED verdict, and the abstention is the load-bearing
        part -- this is the item-53 ruling applied to downloads, A FILTER RATHER
        THAN A VETO:

            False -> exactly one kind was declared and these bytes are a
                     DIFFERENT KNOWN kind. Say so, by name.
            True  -> the declared kind is met.
            None  -> nothing declared, MORE than one kind declared, or an
                     extension this check cannot speak for. NOT a failure.

        Refusing a correct artifact is a false wall, which this project rates
        worse than the defect being fixed, so every ambiguous case abstains.
        """
        if not expected or len(expected) != 1:
            return None, ""
        if not isinstance(path, str) or not path.strip():
            return None, ""
        want = next(iter(expected)).strip().lstrip(".").lower()
        if not want:
            return None, ""
        suffix = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        if not suffix:
            return None, ""
        if suffix == want:
            return True, ""
        # Only speak about extensions this class can actually recognise --
        # abstaining on an unknown one is the same discipline as the magic-number
        # check, which refuses to fail what it cannot read.
        if f".{suffix}" not in cls._DOWNLOAD_MAGIC:
            return None, ""
        return False, (
            f"the goal asked for a {want} but a {suffix} arrived ({path})"
        )

    @classmethod
    def _download_bytes_match_extension(cls, path: Any) -> Tuple[bool, str]:
        """Whether a downloaded file actually IS what its name claims.

        MEASURED on board 13's C26: `download_is_not_pdf`. The click succeeded,
        the transfer reported completed, and the artifact was an HTML page. Hydra
        reported `verification: passed` for a corrupt result because nothing had
        opened the file -- an action's success taken to be that it DISPATCHED
        rather than the state it PRODUCED. Third instance of that class here.

        Reads a few bytes of a file already on disk, so the cost is negligible
        and a silent corruption becomes a failed action the run can retry.

        ABSTAINS on an unknown extension: not evidence of corruption, and
        failing it would punish something correct the check cannot understand.
        """
        text = str(path or "").strip()
        if not text:
            return False, "download has no path to verify"
        try:
            file_path = pathlib.Path(text)
            if not file_path.is_file():
                return False, f"downloaded file does not exist: {text}"
            head = file_path.open("rb").read(16)
        except Exception as exc:  # noqa: BLE001 - never raise into the pipeline
            return False, f"downloaded file unreadable ({type(exc).__name__})"
        if not head:
            return False, "downloaded file is empty"
        expected = cls._DOWNLOAD_MAGIC.get(file_path.suffix.lower())
        if not expected:
            return True, f"signature not checked (unknown extension {file_path.suffix!r})"
        if any(head.startswith(magic) for magic in expected):
            return True, f"bytes match {file_path.suffix.lower()}"
        return (
            False,
            f"downloaded file is not a real {file_path.suffix.lower().lstrip('.')} "
            f"-- it begins {head[:8]!r}",
        )

    @staticmethod
    def _state_download_outcome(result: Dict[str, Any], outcome: str, note: str) -> None:
        """Record a download outcome BOTH ways: machine-readable and driver-visible.

        `download_outcome` is for verifiers and traces. The sentence appended to
        ``details`` is the half that actually changes behaviour, because
        `llm_policy._snippet_text` renders the FIRST of ``content / text /
        extracted_data / markdown / data / answer / value / result / details`` --
        a new top-level key is in NONE of them. Stamping only the machine key
        would have left the driver exactly as blind as before, which is the
        "computed the evidence and hid it" defect this exists to fix.

        Appends rather than replaces: a click's ``details`` already carries the
        page's own reply, and that is the other half of what the driver needs.
        """
        result.setdefault("download_outcome", outcome)
        ActionExecutor._append_detail(result, note)

    @staticmethod
    def _append_detail(result: Dict[str, Any], note: str) -> None:
        """Add *note* to the one field the driver actually reads.

        `_snippet_text` (`llm_policy.py:393-395`) reads the first non-empty of
        content/text/extracted_data/markdown/data/answer/value/result/details.
        `details` is the last of those and the only one an action's own
        commentary can use, so every outcome a step wants the driver to know has
        to arrive here.

        APPENDS, because `details` already carries the page's own reply and that
        is the other half of what the driver needs.
        """
        if not isinstance(result, dict) or not note:
            return
        existing = str(result.get("details") or "").rstrip()
        result["details"] = f"{existing} {note}".strip() if existing else note

    @staticmethod
    def _state_settle_outcome(
        result: Dict[str, Any], settle: Any
    ) -> None:
        """Say whether the site finished the work this step started.

        MEASURED on the production shape -- the verdict existed and was invisible:

            {"success": True, "details": "Clicked 'Compress PDF'.",
             "post_action_evidence": {"settle": {"changed": False,
                                                 "settled": False,
                                                 "polls": 21,
                                                 "waited_s": 15.01}}}
            _snippet_text(...) -> "Clicked 'Compress PDF'."

        Fifteen seconds established that the page never moved, and the driver was
        told only that the click succeeded -- so it did the one thing "success"
        licenses and acted again. That is the C26 cycle at
        `step_success_rate = 1.0`.

        `post_action_evidence` is not in the snippet key list and never has been;
        it surfaces only through the whole-result JSON fallback, and a real click
        always has `details`, so in production it is never seen.

        Kept short DELIBERATELY: guidance renders as `err[:600]`, and this
        project has already shipped a refusal whose one actionable line fell past
        that cut.
        """
        if not isinstance(settle, dict):
            return
        waited = settle.get("waited_s")
        if not isinstance(waited, (int, float)):
            return
        if settle.get("settled") is True:
            note = f"The site finished this work after {waited:.0f}s."
        else:
            note = (
                f"The site had not finished this work after {waited:.0f}s. It may "
                "still be running -- read the page to see what changed rather "
                "than repeating this action."
            )
        ActionExecutor._append_detail(result, note)

    async def _attach_browser_download_evidence(
        self,
        result: Dict[str, Any],
        session_id: str,
        *,
        since: int = 0,
        require: bool = False,
    ) -> None:
        """Attach + byte-verify the downloads THIS action produced.

        ``since`` is the number of transfer records that already existed before
        the action ran. A `download_file` that started nothing would otherwise
        inherit an earlier step's completed file and report success over a
        download that never happened -- the silent-wrongness half of this defect.
        Defaults to 0 so the click/submit callers keep their existing behaviour.

        ``require`` says the action's WHOLE PURPOSE was to fetch a file, so a
        transfer that began and never finished is a FAILED action rather than a
        silent no-op. A click that happened to trigger a download keeps the
        permissive default: for it, the download is a bonus, not the contract.
        """
        session = self._get_session(session_id)
        transfer = session.get("file_transfer") if isinstance(session, dict) else None
        artifacts = getattr(transfer, "artifacts", None)
        drain = getattr(transfer, "drain", None)
        if not callable(artifacts) or not callable(drain):
            # SAY THE OUTCOME EVEN WHEN IT IS NOT A FAILURE. Every path below
            # used to `return` silently unless `require`, so an incidental click
            # reported success and said NOTHING about whether a file arrived.
            # MEASURED on board 21's ilovepdf class: the driver clicked the same
            # download control three times (steps 11, 12, 13) and ran out of
            # steps, because a result that is silent about its effect gives a
            # driver no reason to stop. Presence was visible
            # (`browser_downloads`); absence was not.
            self._state_download_outcome(
                result, "no_sink",
                "No file arrived: this run has no download sink, so clicking again cannot produce one.",
            )
            if require:
                result["success"] = False
                result.setdefault(
                    "error",
                    "download_file: this run has no download sink to verify the "
                    "file against.",
                )
            return

        initial = artifacts()
        downloads = initial.get("browser_downloads") if isinstance(initial, dict) else None
        if not isinstance(downloads, list) or len(downloads) <= max(0, since):
            # The common silent case: the control was clicked and no transfer
            # even began. Stated, not fatal -- an ordinary click that triggers
            # no download has not failed; it may not have been a download
            # control at all.
            self._state_download_outcome(
                result, "none",
                "No file arrived: no download was recorded for this action.",
            )
            if require:
                result["success"] = False
                result.setdefault(
                    "error",
                    "download_file: no download was recorded for this action, so "
                    "no file arrived.",
                )
            return
        try:
            timeout = max(
                0.0,
                float(
                    getattr(
                        getattr(self.sdk, "config", None),
                        "download_action_drain_timeout_seconds",
                        20.0,
                    )
                ),
            )
        except (TypeError, ValueError):
            timeout = 20.0
        await drain(timeout)

        final = artifacts()
        final_records = final.get("browser_downloads") if isinstance(final, dict) else None
        completed = [
            item
            for item in (
                final_records[max(0, since):] if isinstance(final_records, list) else []
            )
            if isinstance(item, dict)
            and item.get("browser_download") is True
            and item.get("completed") is True
            and isinstance(item.get("path"), str)
            and item["path"]
        ]
        if not completed:
            # The most misleading of the three: something visibly began and the
            # file still is not there. A driver told only "success" would
            # reasonably click again.
            self._state_download_outcome(
                result, "incomplete",
                "No file arrived: a download began but never finished.",
            )
            if require:
                result["success"] = False
                result.setdefault(
                    "error",
                    "download_file: the download started but never finished, so "
                    "there is no file to read.",
                )
            return
        result["artifacts"] = final
        result["browser_downloads"] = completed
        self._state_download_outcome(
            result, "landed",
            "File arrived: " + ", ".join(
                str(item.get("path", "")).rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
                for item in completed
            ) + ".",
        )

        # OPEN THE FILE. "Completed" only says the transfer finished; it says
        # nothing about WHAT arrived. C26 downloaded an HTML page named .pdf and
        # this function called it verified.
        # THE GOAL'S QUESTION, not just the file's own name. The bytes check
        # below is necessary and insufficient: a zip whose bytes are a valid zip
        # passed it while the goal had asked for a pdf. The expectation is
        # derived once per run by `_goal_expected_file_suffixes` and stashed on
        # the session by `_configure_file_transfers`.
        expected_kinds = None
        _sess = self._get_session(session_id)
        if isinstance(_sess, dict):
            expected_kinds = _sess.get("expected_download_suffixes")

        failures = []
        for item in completed:
            ok, reason = self._download_bytes_match_extension(item.get("path"))
            item["bytes_verified"] = ok
            item["bytes_reason"] = reason
            if not ok:
                failures.append(reason)
                continue
            kind_ok, kind_reason = self._download_matches_expected_kind(
                item.get("path"), expected_kinds
            )
            item["kind_verified"] = kind_ok
            if kind_ok is False:
                item["kind_reason"] = kind_reason
                failures.append(kind_reason)
        if failures:
            result["verification"] = {
                "status": "failed",
                "reason": "; ".join(failures[:3]),
            }
            # A corrupt artifact is not a successful action -- reporting success
            # here is what let the run continue and answer from a file it never
            # really had.
            result["success"] = False
            result.setdefault("error", failures[0])
            return
        result["verification"] = {
            "status": "passed",
            "reason": "browser download completed and its bytes match its type",
        }
        path = completed[0]["path"]
        details = str(result.get("details") or "Browser action completed.").rstrip()
        result["details"] = f"{details} Browser download completed: {path}"

    def _get_execution_context(self, session_id: str):
        session = self._get_session(session_id)
        if isinstance(session, dict):
            return session.get("execution_context")
        return None

    @staticmethod
    def _mock_attribute_was_explicitly_set(obj: Any, name: str) -> bool:
        try:
            from unittest.mock import Mock
        except Exception:
            return True
        if not isinstance(obj, Mock):
            return True
        return name in getattr(obj, "__dict__", {})

    def _get_camouflage(self, session_id: str, tool_meta: Dict[str, Any]) -> Any:
        if isinstance(tool_meta, dict) and tool_meta.get("_camouflage") is not None:
            return tool_meta["_camouflage"]

        session = self._get_session(session_id)
        if isinstance(session, dict) and session.get("camouflage") is not None:
            return session["camouflage"]

        getter = getattr(self.sdk, "_get_session_camouflage", None)
        if callable(getter) and not isinstance(getter, Mock):
            try:
                camouflage = getter(session_id)
                if camouflage is not None:
                    return camouflage
            except Exception:
                pass

        if self._mock_attribute_was_explicitly_set(self.sdk, "camouflage"):
            return getattr(self.sdk, "camouflage", None)
        return None

    @staticmethod
    def _has_h5_method(camouflage: Any, method_name: str) -> bool:
        if camouflage is None:
            return False
        if isinstance(camouflage, Mock):
            return True
        return callable(getattr(camouflage, method_name, None))

    def _prepare_h5(
        self,
        action: str,
        session_id: str,
        tool_meta: Dict[str, Any],
        context: Any,
    ) -> tuple:
        if action not in _H5_ENFORCED_ACTIONS:
            return True, tool_meta, None
        method_name = _H5_ACTION_METHODS.get(action)
        camouflage = self._get_camouflage(session_id, tool_meta)
        if not method_name or not self._has_h5_method(camouflage, method_name):
            if context is not None:
                context.mark_head("H5", "missing", detail=action)
            return False, tool_meta, f"H5 camouflage primitive unavailable for browser action: {action}"
        routed_meta = dict(tool_meta)
        routed_meta["_camouflage"] = camouflage
        if context is not None:
            context.mark_head("H5", "enforced", detail=action)
        return True, routed_meta, None

    @staticmethod
    def _page_url(page: Any) -> str:
        try:
            url = getattr(page, "url", "")
        except Exception:
            return ""
        return url if isinstance(url, str) else ""

    @classmethod
    def _attach_url_change_evidence(
        cls,
        result: Dict[str, Any],
        before_url: str,
        after_url: str,
    ) -> None:
        if not before_url or not after_url or before_url == after_url:
            return
        evidence = result.get("post_action_evidence")
        if not isinstance(evidence, dict):
            evidence = {}
        evidence.update({
            "url_changed": True,
            "before_url": before_url,
            "after_url": after_url,
        })
        result["post_action_evidence"] = evidence

    @staticmethod
    def _text_snapshot(text: str) -> Dict[str, Any]:
        normalized = " ".join(text.split()).strip()
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        # `text` is carried so a change can be DESCRIBED, not merely detected: a
        # hash proves the page moved, it cannot tell the agent that what the page
        # now says is "Your password is invalid!". Bounded by the 12k cap that
        # JS_VISIBLE_TEXT_SNAPSHOT already applies, and never emitted whole --
        # only `_changed_text_segment`'s bounded excerpt reaches an envelope.
        return {"hash": digest, "length": len(normalized), "text": normalized}

    #: Longest excerpt of newly-appeared page text put into an envelope. Long
    #: enough for a validation/error banner, short enough that a whole re-rendered
    #: page cannot flood the driver prompt.
    _CHANGED_TEXT_EXCERPT_CHARS = 240

    @classmethod
    def _changed_text_segment(
        cls,
        before_text: Optional[Dict[str, Any]],
        after_text: Optional[Dict[str, Any]],
    ) -> str:
        """The bounded run of text the page GAINED, by trimming the common head
        and tail of the two visible-text snapshots.

        A page that answers a submit almost always answers it by inserting a
        contiguous banner ("Your password is invalid!", "You logged into a secure
        area!", "Please enter a valid email"), so the trimmed middle is the
        site's own verdict on the submit -- the thing that must not be swallowed.
        Returns "" when there is nothing to say.
        """
        before = str((before_text or {}).get("text") or "")
        after = str((after_text or {}).get("text") or "")
        if not after or before == after:
            return ""
        head = 0
        limit = min(len(before), len(after))
        while head < limit and before[head] == after[head]:
            head += 1
        if head:
            # Never cut a word in half: back up to the last word boundary.
            boundary = after.rfind(" ", 0, head)
            head = boundary + 1 if boundary != -1 else 0
        tail = 0
        remaining = min(len(before), len(after)) - head
        while tail < remaining and before[-1 - tail] == after[-1 - tail]:
            tail += 1
        if tail:
            boundary = after.find(" ", len(after) - tail)
            tail = len(after) - boundary - 1 if boundary != -1 else 0
        segment = after[head: len(after) - tail].strip()
        return segment[: cls._CHANGED_TEXT_EXCERPT_CHARS].strip()

    @staticmethod
    def _safe_hash(value: Any) -> str:
        text = str(value or "")
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @staticmethod
    def _postcondition_checks(tool_meta: Dict[str, Any]) -> List[Dict[str, Any]]:
        raw = tool_meta.get("postconditions")
        if raw is None:
            raw = tool_meta.get("postcondition")
        if raw is None:
            return []
        if isinstance(raw, dict) and isinstance(raw.get("checks"), list):
            raw = raw["checks"]
        elif isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list):
            return [{"type": "unsupported"}]

        checks: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                checks.append({"type": "unsupported"})
                continue
            if "selector_exists" in item:
                checks.append({
                    "type": "selector_exists",
                    "selector": item.get("selector_exists"),
                })
            elif "selector_missing" in item:
                checks.append({
                    "type": "selector_missing",
                    "selector": item.get("selector_missing"),
                })
            elif "value_equals" in item and isinstance(item.get("value_equals"), dict):
                check = dict(item["value_equals"])
                check["type"] = "value_equals"
                checks.append(check)
            elif "text_contains" in item and isinstance(item.get("text_contains"), dict):
                check = dict(item["text_contains"])
                check["type"] = "text_contains"
                checks.append(check)
            elif "checked_equals" in item and isinstance(item.get("checked_equals"), dict):
                check = dict(item["checked_equals"])
                check["type"] = "checked_equals"
                checks.append(check)
            elif "expanded_equals" in item and isinstance(item.get("expanded_equals"), dict):
                check = dict(item["expanded_equals"])
                check["type"] = "expanded_equals"
                checks.append(check)
            elif "url_hash_equals" in item and isinstance(item.get("url_hash_equals"), dict):
                check = dict(item["url_hash_equals"])
                check["type"] = "url_hash_equals"
                checks.append(check)
            else:
                checks.append(dict(item))
        return checks

    @staticmethod
    def _expected_postcondition_value(check: Dict[str, Any], arguments: Dict[str, Any]) -> Any:
        if "expected" in check:
            return check.get("expected")
        if "expected_value" in check:
            return check.get("expected_value")
        arg_name = check.get("expected_arg") or check.get("value_arg")
        if isinstance(arg_name, str) and arg_name:
            return arguments.get(arg_name)
        return None

    @staticmethod
    def _postcondition_bool(value: Any) -> Optional[bool]:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1", "yes", "on", "checked"}:
                return True
            if normalized in {"false", "0", "no", "off", "unchecked"}:
                return False
        return None

    async def _evaluate_page(self, page: Any, expression: str, argument: Any = None) -> Any:
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate):
            raise RuntimeError("page.evaluate unavailable")
        if argument is None:
            value = evaluate(expression)
        else:
            value = evaluate(expression, argument)
        if inspect.isawaitable(value):
            value = await value
        return value

    async def _evaluate_postconditions(
        self,
        page: Any,
        tool_meta: Dict[str, Any],
        arguments: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        checks = self._postcondition_checks(tool_meta)
        if not checks:
            return None

        evidence_checks: List[Dict[str, Any]] = []
        all_passed = True
        for check in checks:
            check_type = str(check.get("type") or "")
            selector = check.get("selector")
            selector_text = str(selector or "")
            safe_check: Dict[str, Any] = {
                "type": check_type or "unsupported",
                "passed": False,
            }
            # A read-back/verification selector that cannot resolve its element
            # is INDETERMINATE, not a failure: the action it verifies has
            # already succeeded (a type/click/fill raises if its OWN adaptive
            # locator cannot find the target), so a mismatched verification
            # selector -- e.g. one derived from the accessible name
            # ("Message:") that does not match the DOM element
            # (<textarea name="message">) -- must never flip a succeeded action
            # to failed. Only a genuine mismatch (element FOUND, value wrong)
            # fails.
            indeterminate = False
            if selector_text:
                safe_check["selector_hash"] = self._safe_hash(selector_text)
                safe_check["selector_length"] = len(selector_text)

            try:
                if check_type == "selector_exists" and selector_text:
                    passed = bool(await self._evaluate_page(page, JS_SELECTOR_EXISTS, selector_text))
                elif check_type == "selector_missing" and selector_text:
                    exists = bool(await self._evaluate_page(page, JS_SELECTOR_EXISTS, selector_text))
                    passed = not exists
                elif check_type in {"value_equals", "text_contains"} and selector_text:
                    expected = self._expected_postcondition_value(check, arguments)
                    expected_text = str(expected or "")
                    safe_check["expected_length"] = len(expected_text)
                    resolved = tool_meta.get("_resolved_element")
                    outcome: Any
                    if resolved is not None:
                        # Conclusive: read back from the exact node the action
                        # typed into (see JS_HANDLE_* rationale).
                        js_handle = (
                            JS_HANDLE_VALUE_EQUALS
                            if check_type == "value_equals"
                            else JS_HANDLE_TEXT_CONTAINS
                        )
                        try:
                            outcome = await resolved.evaluate(js_handle, expected_text)
                            safe_check["verified_via"] = "resolved_element"
                        except Exception:
                            outcome = None
                    else:
                        js = (
                            JS_ELEMENT_VALUE_EQUALS
                            if check_type == "value_equals"
                            else JS_ELEMENT_TEXT_CONTAINS
                        )
                        outcome = await self._evaluate_page(
                            page,
                            js,
                            {"selector": selector_text, "expected": expected_text},
                        )
                    if isinstance(outcome, dict):
                        passed = bool(outcome.get("matched"))
                        safe_check["element_found"] = bool(outcome.get("found"))
                        actual_length = outcome.get("actual_length")
                        if isinstance(actual_length, int):
                            safe_check["actual_length"] = actual_length
                        if not outcome.get("found"):
                            indeterminate = True
                            safe_check["reason"] = (
                                "verification selector did not resolve element "
                                "(indeterminate; action success preserved)"
                            )
                    else:
                        passed = False
                elif check_type in {"checked_equals", "expanded_equals"} and selector_text:
                    expected = self._postcondition_bool(self._expected_postcondition_value(check, arguments))
                    if expected is None:
                        state_name = "checked" if check_type == "checked_equals" else "expanded"
                        safe_check["reason"] = f"expected {state_name} state missing"
                        passed = False
                    else:
                        safe_check["expected"] = expected
                        js = (
                            JS_ELEMENT_CHECKED_EQUALS
                            if check_type == "checked_equals"
                            else JS_ELEMENT_EXPANDED_EQUALS
                        )
                        outcome = await self._evaluate_page(
                            page,
                            js,
                            {"selector": selector_text, "expected": expected},
                        )
                        if isinstance(outcome, dict):
                            passed = bool(outcome.get("matched"))
                            safe_check["element_found"] = bool(outcome.get("found"))
                            actual = outcome.get("actual")
                            if isinstance(actual, bool):
                                safe_check["actual"] = actual
                            elif actual == "mixed":
                                safe_check["actual_state"] = "mixed"
                            if not outcome.get("found"):
                                indeterminate = True
                                safe_check["reason"] = (
                                    "verification selector did not resolve element "
                                    "(indeterminate; action success preserved)"
                                )
                        else:
                            passed = False
                elif check_type == "url_hash_equals":
                    expected_hash = str(check.get("expected_hash") or "")
                    expected_length = check.get("expected_length")
                    actual_url = self._page_url(page)
                    actual_hash = self._safe_hash(actual_url)
                    actual_length = len(actual_url)
                    safe_check["expected_hash"] = expected_hash
                    safe_check["actual_hash"] = actual_hash
                    if isinstance(expected_length, int):
                        safe_check["expected_length"] = expected_length
                    safe_check["actual_length"] = actual_length
                    passed = (
                        len(expected_hash) == 64
                        and actual_hash == expected_hash
                        and (not isinstance(expected_length, int) or actual_length == expected_length)
                    )
                else:
                    safe_check["reason"] = "unsupported postcondition"
                    passed = False
            except Exception:
                safe_check["reason"] = "postcondition evaluation error"
                passed = False

            safe_check["passed"] = bool(passed)
            if indeterminate:
                safe_check["indeterminate"] = True
            elif not passed:
                all_passed = False
            evidence_checks.append(safe_check)

        return {
            "status": "passed" if all_passed else "failed",
            "checks": evidence_checks,
        }

    #: The state postconditions whose reading a driver would otherwise pay a
    #: whole round trip to take for itself, and the words for each verdict.
    #: `url_hash_equals`/`selector_exists` are deliberately absent: nobody spends
    #: an `evaluate_js` re-reading the address bar, so rendering them would be
    #: prompt noise with no step saved.
    _RENDERED_STATE_CHECKS: Dict[str, tuple[str, str]] = {
        "checked_equals": ("it is now checked", "it is now NOT checked"),
        "expanded_equals": ("it is now expanded", "it is now collapsed"),
    }

    @staticmethod
    def _click_should_be_retried(
        action: Any,
        postconditions: Optional[Dict[str, Any]],
        tool_meta: Dict[str, Any],
    ) -> bool:
        """Did this click provably fail to change the state it was aimed at?

        MEASURED live on kff.org's ACA subsidy calculator (C17a r2), reading the
        driver's own prompts rather than the board envelope::

            step  4  click_no_employer_coverage -> success
            step  9  (driver's JS) employer-coverage 1:false 0:false
            step 10  click_no_employer_coverage -> success
            step 11  (driver's JS) employer=1:false,0:false
            step 14  click_no_employer_coverage -> success
            step 15  (driver's JS) employer-coverage-0 checked=TRUE

        The radio really did refuse two clicks Hydra called successful and take
        the third with nothing else changed. Six of that run's sixteen steps
        went on rediscovering, by hand, a fact the step itself had measured --
        and it died at its ceiling.

        REPORTING IT IS NOT ENOUGH, and this codebase has already paid to learn
        that: the gated-field rescue's own comment records that c4d4da5 told the
        driver a deterministic fix existed and C15 stayed at 1/3 because the
        driver never took it. A driver round trip is ~85% of wall.

        WHY THIS IS SAFE WHERE A BLANKET CLICK RETRY WOULD NOT BE. A click is
        not idempotent in general -- "Add to cart" twice adds two. So this is
        keyed on the STATE checks (`checked_equals`/`expanded_equals`) and not
        on "the postcondition failed": the control was FOUND and demonstrably did
        NOT reach the state the click was meant to produce, and a control that
        did not change cannot have had the side effect worth fearing. A link
        whose `url_hash_equals` failed has ALREADY navigated, so it is excluded.

        INDETERMINATE IS NOT FAILURE. A verification selector that would not
        resolve measured nothing, preserves the action's success upstream, and
        must not trigger a retry here either.

        Bounded to exactly one extra attempt by a flag on `tool_meta` -- the same
        mechanism and ceiling as `_field_rescue_tried` -- so there is no
        recursion beyond it, and a click that still does not land fails loudly.
        """
        if action != "click" or tool_meta.get("_click_retry_tried"):
            return False
        if not isinstance(postconditions, dict) or postconditions.get("status") == "passed":
            return False
        checks = postconditions.get("checks")
        if not isinstance(checks, list):
            return False
        for check in checks:
            if not isinstance(check, dict):
                continue
            if str(check.get("type") or "") not in ActionExecutor._RENDERED_STATE_CHECKS:
                continue
            if check.get("indeterminate") or check.get("passed"):
                continue
            if check.get("element_found"):
                return True
        return False

    @staticmethod
    def _attach_postcondition_evidence(
        result: Dict[str, Any],
        postconditions: Optional[Dict[str, Any]],
    ) -> None:
        """Record the postcondition evidence -- and SAY the part the driver needs.

        Hydra already reads a checkable control back, off its own postcondition,
        and used to throw the reading away: the evidence went to
        ``post_action_evidence`` and the click's ``details`` stayed the same six
        words it always was ("Clicked 'No'"). ``llm_policy._snippet_text``
        renders ``content``/``text``/.../``details`` and NOT
        ``post_action_evidence``, so the one field the driver reads said nothing
        about the state -- and the operator doctrine ("read back every requested
        value before finishing and repair any value that changed") left it no
        choice but to spend an ``evaluate_js`` round trip re-measuring what
        Hydra had just measured. MEASURED on C17a: 3 of the 10 steps of a
        PASSING run were readback-only, and 6 of the failing run's 16.

        A driver round trip is ~85% of wall, so moving the reading one field
        over is the cheapest step a form-fill class can buy. Same evidence, same
        honesty -- a rendering, not a replacement.

        CLAIMS NOTHING IT DID NOT MEASURE. Only a check that PASSED and
        genuinely resolved its element is rendered. An INDETERMINATE check (the
        verification selector did not resolve) already preserves the action's
        success upstream and stays silent here: "verified" over an element
        nobody found is precisely the confident wrongness this reports against.
        """
        if not isinstance(postconditions, dict):
            return
        evidence = result.get("post_action_evidence")
        if not isinstance(evidence, dict):
            evidence = {}
        evidence["postconditions"] = postconditions
        result["post_action_evidence"] = evidence

        if postconditions.get("status") != "passed":
            return
        checks = postconditions.get("checks")
        if not isinstance(checks, list):
            return
        verdicts: List[str] = []
        for check in checks:
            if not isinstance(check, dict):
                continue
            phrasing = ActionExecutor._RENDERED_STATE_CHECKS.get(
                str(check.get("type") or "")
            )
            if phrasing is None:
                continue
            # Passed AND conclusive. `indeterminate` rides alongside
            # `passed: False` for an unresolvable selector, so both are checked
            # rather than trusting either alone.
            if check.get("indeterminate") or not check.get("passed"):
                continue
            if not check.get("element_found"):
                continue
            state = check.get("actual")
            if not isinstance(state, bool):
                state = check.get("expected")
            if not isinstance(state, bool):
                continue
            verdicts.append(phrasing[0] if state else phrasing[1])
        if not verdicts:
            return
        detail = str(result.get("details") or "").rstrip()
        joined = "; ".join(dict.fromkeys(verdicts))
        note = f"verified on the page: {joined}"
        result["details"] = f"{detail} -- {note}" if detail else note

    #: Tool names whose click asks a SERVER to do something, rather than moving
    #: within a page already rendered. Deliberately narrow: a hover or a
    #: navigation link must not cost a settle window.
    _SERVER_WORK_NAME_RE = re.compile(
        r"compress|convert|submit|search|upload|download|process|generate|"
        r"create|checkout|pay|apply|continue|confirm|place[_ ]?order|book",
        re.IGNORECASE,
    )
    #: Actions that always start server work, whatever they are called.
    _SERVER_WORK_ACTIONS = frozenset({"upload_file", "submit_form", "set_input_files"})

    #: How long to let a site finish before reading its page, and how often to
    #: look. Exits as soon as the page has changed AND held still, so a fast page
    #: costs one interval rather than the deadline.
    _SETTLE_DEADLINE_SECONDS = 15.0
    _SETTLE_INTERVAL_SECONDS = 0.75

    @staticmethod
    def _server_work_tool_name(tool_meta: Any) -> Any:
        """The tool's real name, from the key production actually sets.

        `_action_starts_server_work` is called with `tool_meta.get("name")`, and
        a browser meta has no `name`: `binding_execution_metadata` copies the
        binding's fields and H2/H4 mint `target_name`. MEASURED -- the predicate
        is fine, its input was always None:

            _action_starts_server_work('click', None)                 -> False
            _action_starts_server_work('click','click_compress_pdf')  -> True

        So the settle mechanism has never fired on a click in production, while
        its unit test passed tool NAMES straight in and stayed green.

        `sdk.py:6417` already stamps `meta["_resume_tool_name"]` on the dict
        handed to `execute()`, so this is a lookup, not new plumbing. `name`
        stays first so every meta that waits today keeps waiting.
        """
        if not isinstance(tool_meta, dict):
            return None
        for key in ("name", "_resume_tool_name", "target_name"):
            value = tool_meta.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return None

    @classmethod
    def _action_starts_server_work(cls, action: Any, tool_name: Any) -> bool:
        """Whether this action plausibly asked a server to do work.

        MEASURED on board 13's C26: after `upload_file`, iLovePDF compresses for
        several seconds. The run found nothing actionable in that window and --
        under the progress guard added one commit earlier -- ESCALATED instead of
        waiting: scroll, recompile x3, mark, probe, RE-UPLOAD, then click
        download against a page that was never ready. The artifact was not a PDF.
        """
        if str(action or "") in cls._SERVER_WORK_ACTIONS:
            return True
        if str(action or "") not in ("click", "id_click", "press_key"):
            return False
        return bool(cls._SERVER_WORK_NAME_RE.search(str(tool_name or "")))

    async def _settle_after_server_work(
        self,
        page: Any,
        before_text: Optional[Dict[str, Any]],
        *,
        deadline: Optional[float] = None,
        interval: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Wait for the page to actually respond before anything reads it.

        "Do not re-read this page" and "do not act yet" are DIFFERENT RULES, and
        the progress guard conflated them: an agent stuck on an unfinished page
        had two options -- look again, or do something else -- when the right one
        was to wait. Every submit, upload, compress, search and checkout on the
        live web has a processing interval that is invisible in the DOM until it
        resolves.

        Polling through it is cheap. Escalating through it is expensive AND
        destructive: C26 did not merely waste steps, it re-uploaded a file and
        corrupted its own output, which is how an agent double-submits an order.

        Requires TWO matching samples before calling it settled -- a page
        mid-render changes between reads, and the first change is not the end of
        the work. Returns its evidence so a run can be audited rather than
        trusted.
        """
        budget = self._SETTLE_DEADLINE_SECONDS if deadline is None else float(deadline)
        gap = self._SETTLE_INTERVAL_SECONDS if interval is None else float(interval)
        evidence: Dict[str, Any] = {
            "changed": False, "settled": False, "polls": 0, "waited_s": 0.0,
        }
        started = time.monotonic()
        baseline = (before_text or {}).get("hash")
        previous: Optional[str] = None
        while True:
            snapshot = await self._visible_text_snapshot(page)
            evidence["polls"] += 1
            current = (snapshot or {}).get("hash")
            if current is not None:
                if baseline is not None and current != baseline:
                    evidence["changed"] = True
                # Settled means changed AND stable: two consecutive identical
                # reads after the page moved off its pre-action state.
                if evidence["changed"] and previous is not None and current == previous:
                    evidence["settled"] = True
                    break
                previous = current
            elapsed = time.monotonic() - started
            if elapsed >= budget:
                break
            if gap > 0:
                await asyncio.sleep(min(gap, max(0.0, budget - elapsed)))
        evidence["waited_s"] = round(time.monotonic() - started, 2)
        return evidence

    async def _visible_text_snapshot(self, page: Any) -> Optional[Dict[str, Any]]:
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate):
            return None
        try:
            value = evaluate(JS_VISIBLE_TEXT_SNAPSHOT)
            if inspect.isawaitable(value):
                value = await value
        except Exception:
            return None
        if not isinstance(value, str):
            return None
        return self._text_snapshot(value)

    @classmethod
    def _attach_visible_text_change_evidence(
        cls,
        result: Dict[str, Any],
        before_text: Optional[Dict[str, Any]],
        after_text: Optional[Dict[str, Any]],
    ) -> None:
        if not before_text or not after_text:
            return
        before_hash = before_text.get("hash")
        after_hash = after_text.get("hash")
        if not before_hash or not after_hash or before_hash == after_hash:
            return
        evidence = result.get("post_action_evidence")
        if not isinstance(evidence, dict):
            evidence = {}
        evidence.update({
            "visible_text_changed": True,
            "before_text_hash": before_hash,
            "after_text_hash": after_hash,
            "before_text_length": int(before_text.get("length") or 0),
            "after_text_length": int(after_text.get("length") or 0),
        })
        result["post_action_evidence"] = evidence

    @classmethod
    def _attach_action_effect_evidence(
        cls,
        result: Dict[str, Any],
        action: str,
        before_text: Optional[Dict[str, Any]],
        after_text: Optional[Dict[str, Any]],
    ) -> None:
        """Put the page's OWN answer to an actuator action into the envelope.

        MEASURED on board C17c: the driver clicks Save, the page answers in
        place, and the driver is handed ``"Clicked 'Save'"`` -- six words that
        say nothing about whether the save was accepted. It then reports
        completion having never learned the outcome.

        THE OBSERVATION IS ALREADY PAID FOR. A before/after visible-text
        snapshot is taken around every action in
        `_VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS`, and
        `_attach_visible_text_change_evidence` then keeps only the two HASHES.
        `_changed_text_segment` -- which trims the common head and tail to yield
        exactly the banner a page inserts in reply -- was reachable from
        `_attach_submit_effect_verdict` alone, i.e. for `submit_form` only. This
        renders the segment that is already computed; it costs nothing new.

        It lands in ``details`` because that is what the driver actually reads:
        `_snippet_text` renders `details` and does NOT render
        `post_action_evidence`.

        STRICTLY ADDITIVE, deliberately. `_attach_submit_effect_verdict` also
        flips success to FAILURE when nothing moved at all -- right for a submit,
        whose entire purpose is to change something, and wrong for a click: one
        that dismisses an already-dismissed banner or selects an already-active
        tab legitimately changes no visible text, and failing it would break
        flows that work today. Evidence is additive; a verdict is not. Adding
        the flip for clicks needs its own measurement and its own unit.

        `submit_form` is excluded so the two do not both append the same segment.
        """
        if action == "submit_form" or result.get("success") is not True:
            return
        if not before_text or not after_text:
            # Silence is not evidence: a page that could not be snapshotted must
            # not produce an invented verdict.
            return
        segment = cls._changed_text_segment(before_text, after_text)
        if not segment:
            return
        evidence = result.get("post_action_evidence")
        evidence = dict(evidence) if isinstance(evidence, dict) else {}
        evidence["page_says_after_action"] = segment
        result["post_action_evidence"] = evidence
        result["details"] = (
            f"{str(result.get('details') or '').rstrip()} The page now says: "
            f"{segment!r} -- READ THAT before assuming the action was accepted."
        ).strip()

    @classmethod
    def _attach_submit_effect_verdict(
        cls,
        result: Dict[str, Any],
        before_text: Optional[Dict[str, Any]],
        after_text: Optional[Dict[str, Any]],
    ) -> None:
        """Say what the submit actually DID, from the compared pages.

        Three outcomes, and they must not look alike:

        * it navigated -- the strongest signal, success stands;
        * it stayed put and the page answered -- success stands, but the page's
          OWN words go into the envelope. A refused login answers exactly here
          ("Your password is invalid!"), and before this it was reported as
          "Filled 2 field(s) and submitted the form." with no evidence at all;
        * nothing moved -- neither url nor a single visible character. There is
          no observable effect to report, so it is NOT reported as a success.

        Silence is not evidence: when the page could not be snapshotted at all
        (a non-browser page, a closing context) this abstains rather than
        inventing a failure.
        """
        if result.get("submitted") is not True:
            # `_submit_form` fills WITHOUT clicking when a form has several
            # submit buttons. Typed values are not innerText, so an unchanged
            # page is the expected outcome there and proves nothing.
            return
        evidence = result.get("post_action_evidence")
        evidence = dict(evidence) if isinstance(evidence, dict) else {}
        navigated = evidence.get("url_changed") is True
        text_changed = evidence.get("visible_text_changed") is True
        if not navigated and not (before_text and after_text):
            return
        evidence["submit_changed_page"] = bool(navigated or text_changed)
        segment = cls._changed_text_segment(before_text, after_text)
        if segment:
            evidence["page_says_after_submit"] = segment
        result["post_action_evidence"] = evidence
        if navigated or text_changed:
            if segment and not navigated:
                result["details"] = (
                    f"{str(result.get('details') or '').rstrip()} The page did not "
                    f"navigate. It now says: {segment!r} -- READ THAT before "
                    "assuming the submit was accepted; a rejected login answers "
                    "here."
                ).strip()
            return
        if result.get("success") is True:
            result["success"] = False
            result["error"] = (
                "submit_form: the form was submitted and NOTHING on the page "
                "changed -- same url, identical visible text. There is no "
                "evidence it was accepted, so this is not reported as a success. "
                "Read the page to find the validation error, or use the "
                "field-level tools and the specific submit button."
            )

    @staticmethod
    def _should_skip_challenge_check_for_mock_page(page: Any, detect_callable: Any) -> bool:
        """Avoid false challenge positives from unconfigured AsyncMock pages."""
        try:
            from unittest.mock import Mock
        except Exception:
            return False
        if isinstance(detect_callable, Mock):
            return False
        query_selector = getattr(page, "query_selector", None)
        if not isinstance(query_selector, Mock):
            return False
        return getattr(query_selector, "side_effect", None) is None and isinstance(
            getattr(query_selector, "return_value", None), Mock
        )

    def _runtime_state(self, session_id: str) -> Optional[LifecycleState]:
        session = self._get_session(session_id)
        runtime = session.get("runtime") if isinstance(session, dict) else None
        snapshot = getattr(runtime, "snapshot", None)
        if not callable(snapshot):
            return None
        try:
            state = snapshot().state
        except Exception:
            return None
        return state if isinstance(state, LifecycleState) else None

    async def _apply_runtime_event(
        self,
        session_id: str,
        event: LifecycleEvent,
    ) -> None:
        apply_event = getattr(getattr(self.sdk, "kernel", None), "apply_event", None)
        if not callable(apply_event):
            raise RuntimeError("session runtime has no kernel event API")
        result = apply_event(session_id, event)
        if inspect.isawaitable(result):
            await result

    async def _run_h7_checkpoint(
        self,
        stage: str,
        page: Any,
        action: str,
        session_id: str,
        context: Any,
    ) -> tuple:
        router = getattr(self.sdk, "router", None)
        detect = getattr(router, "detect_challenge", None)
        if page is None or detect is None:
            return True, None
        if self._should_skip_challenge_check_for_mock_page(page, detect):
            return True, None

        # Every browser action runs BOTH a pre_action and a post_action checkpoint,
        # each bounded at 8s -- up to 16s per step, unconditionally (~176s on an
        # 11-step class). When nothing navigated, step N's post_action check and step
        # N+1's pre_action check inspect the SAME url, so the latter is redundant.
        # Serve it from a per-url CLEAR cache instead.
        #
        # Only pre_action is ever cached: an in-place captcha appearing after a submit
        # (no url change) is exactly what post_action exists to catch, so every action
        # still gets one full detection, and any url change re-enables the pre check.
        # Per-step wall-clock is what decides the interaction classes -- the ones that
        # pass run ~29-42s/step, the ones that fail 127-149s/step.
        current_url = self._page_url(page)
        if stage == "pre_action" and current_url:
            if self._h7_clear_urls.get(session_id) == current_url:
                return True, None

        challenge = detect(page)
        if inspect.isawaitable(challenge):
            # Detection must never stall (or fail) the action pipeline. It
            # round-trips many selectors to the live browser; a page that is
            # closing, navigating, or unresponsive would otherwise turn a
            # single checkpoint into a long stall. Bound it and, on timeout or
            # any browser error, treat the page as clear (proceed) -- the same
            # conservative default used when no detector is wired at all.
            try:
                challenge = await asyncio.wait_for(challenge, timeout=8.0)
            except asyncio.TimeoutError:
                logger.debug("Head 7: challenge detection timed out at %s; treating as clear.", stage)
                return True, None
            except Exception as exc:  # noqa: BLE001 - browser teardown must not fail the action
                logger.debug(
                    "Head 7: challenge detection error at %s (%s); treating as clear.",
                    stage, type(exc).__name__,
                )
                return True, None

        if not challenge:
            # Remember that THIS url was verified clear, so the immediately-following
            # pre_action check can skip its own 8s round-trip. Recorded from both
            # stages: a clear pre_action is just as good evidence as a clear
            # post_action for the very next action at the same url.
            if current_url:
                self._h7_clear_urls[session_id] = current_url
            if context is not None:
                context.mark_head("H7", f"{stage}_clear", detail=action)
                context.record_challenge_event(
                    event="challenge_checkpoint",
                    stage=stage,
                    action=action,
                    outcome="clear",
                )
            return True, None

        # A challenge IS present here, so this url is definitively not clear -- drop
        # any cached clear verdict so a later pre_action can never be served a stale
        # all-clear for a page that is now walled.
        self._h7_clear_urls.pop(session_id, None)

        challenge_type = str(challenge)
        runtime_state = self._runtime_state(session_id)
        resume_events: tuple[LifecycleEvent, ...] = ()
        if runtime_state is not None:
            resume_events = _CHALLENGE_RESUME_EVENTS.get(runtime_state, ())
            if not resume_events:
                return (
                    False,
                    "Runtime FSM cannot enter a challenge from "
                    f"state '{runtime_state.value}'",
                )
            try:
                await self._apply_runtime_event(
                    session_id,
                    LifecycleEvent.CHALLENGE,
                )
            except Exception:
                logger.error(
                    "ActionExecutor: Runtime FSM rejected the H7 challenge transition."
                )
                return False, "Runtime FSM rejected the H7 challenge transition"

        if context is not None:
            context.mark_head("H7", "challenge_detected", detail=f"{stage}:{challenge_type}")
            context.record_challenge_event(
                event="challenge_detected",
                stage=stage,
                action=action,
                outcome="paused",
                challenge_type=challenge_type,
                blocking=True,
            )

        resolve = getattr(router, "resolve_challenge", None)
        resolved = False
        resolution_error: Optional[str] = None
        resolution_started = time.monotonic()
        if resolve is not None:
            if getattr(resolve, "__self__", None) is router:
                session = getattr(getattr(self.sdk, "kernel", None), "sessions", {}).get(session_id, {})
                enclave = session.get("enclave") if isinstance(session, dict) else None
                resolved_value = resolve(
                    page,
                    challenge_type,
                    getattr(self.sdk, "config", None),
                    vault=getattr(self.sdk, "vault", None),
                    camouflage=session.get("camouflage") if isinstance(session, dict) else None,
                    proxy=getattr(enclave, "active_proxy", None),
                )
            else:
                # Preserve the long-standing three-argument seam for injected
                # adapters and test doubles.
                resolved_value = resolve(page, challenge_type, getattr(self.sdk, "config", None))
            if inspect.isawaitable(resolved_value):
                resolved_value = await resolved_value
            resolved = bool(resolved_value)

        if resolved and stage == "post_action":
            try:
                wait_for_timeout = getattr(page, "wait_for_timeout", None)
                if callable(wait_for_timeout):
                    waited = wait_for_timeout(250)
                    if inspect.isawaitable(waited):
                        await waited
                remaining = detect(page)
                if inspect.isawaitable(remaining):
                    remaining = await remaining
                if remaining:
                    resolved = False
                    resolution_error = (
                        f"Challenge remained after resolution at {stage}: {remaining}"
                    )
            except Exception:
                resolved = False
                resolution_error = (
                    f"Challenge verification failed after resolution at {stage}"
                )
        elapsed_ms = int((time.monotonic() - resolution_started) * 1000)

        if resolved:
            try:
                for event in resume_events:
                    await self._apply_runtime_event(session_id, event)
            except Exception:
                logger.error(
                    "ActionExecutor: Runtime FSM rejected the H7 resume transition."
                )
                return False, "Runtime FSM rejected the H7 resume transition"
            if context is not None:
                context.mark_head("H7", "resolved", detail=f"{stage}:{challenge_type}")
                context.record_challenge_event(
                    event="challenge_resolution",
                    stage=stage,
                    action=action,
                    outcome="resolved",
                    challenge_type=challenge_type,
                    resolved=True,
                    resolver="head7.resolve_challenge",
                    elapsed_ms=elapsed_ms,
                )
            return True, None

        if context is not None:
            context.mark_head("H7", "blocked", detail=f"{stage}:{challenge_type}")
            context.record_challenge_event(
                event="challenge_resolution",
                stage=stage,
                action=action,
                outcome="blocked",
                challenge_type=challenge_type,
                resolved=False,
                resolver="head7.resolve_challenge",
                elapsed_ms=elapsed_ms,
            )
        return False, resolution_error or (
            f"Challenge blocked action '{action}' at {stage}: {challenge_type}"
        )

    async def execute(
        self,
        page: Optional["Page"],
        tool_meta: Dict[str, Any],
        arguments: Dict[str, Any],
        session_id: str,
    ) -> Dict[str, Any]:
        """Routes an action to the correct handler and returns a standardized result dict.
        
        Returns:
            {"success": bool, "details": str, ...additional keys depending on action}
        """
        action = tool_meta["action"]
        arguments = arguments if isinstance(arguments, dict) else {}
        if (
            action in _BROWSER_ACTIONS
            and action not in {"navigate", "switch_page"}  # leaving it is fine
            and is_person_only_url(getattr(page, "url", ""))
        ):
            # In CDP mode Hydra drives the person's browser, approval tab included.
            return {
                "success": False,
                "error": "This tab is Hydra's approval page; only the person may use it.",
            }
        _effect, mutation_decision = self.authorize(tool_meta, arguments, session_id)
        if not mutation_decision.allowed:
            return self._pending_human(
                mutation_decision,
                tool_meta=tool_meta,
                arguments=arguments,
                session_id=session_id,
            )
        if action in _BROWSER_ACTIONS and page is None:
            # Refuse WITH the remedy -- see _missing_page_result. A bare error
            # here became a run's entire findings on C19/C20/C21.
            return _missing_page_result(action)
        browser_page = cast("Page", page)
        context = self._get_execution_context(session_id)
        if context is not None:
            preserve_context_route = bool(tool_meta.get("_preserve_context_route"))
            if (
                not preserve_context_route
                and (context.fallback_reason in _DYNAMIC_CONTEXT_REASONS or context.route_selected is None)
            ):
                context.select_route(action, reason="dynamic tool call")

        h5_ready, tool_meta, h5_error = self._prepare_h5(
            action, session_id, tool_meta, context
        )
        if not h5_ready:
            return {"success": False, "error": h5_error}

        if action in _BROWSER_ACTIONS:
            ok, error = await self._run_h7_checkpoint(
                "pre_action", browser_page, action, session_id, context
            )
            if not ok:
                # An unsolved challenge is a WALL, not a pause -- see
                # _challenge_block_result. `_pending_mfa` still serves the
                # side-effect gate's financial/destructive holds.
                return _challenge_block_result(action, str(error))
        
        before_url = (
            self._page_url(browser_page)
            if action in _URL_CHANGE_EVIDENCE_ACTIONS
            else ""
        )
        before_text = (
            await self._visible_text_snapshot(browser_page)
            if action in _VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS else None
        )
        try:
            if action == "navigate":
                result = await self._navigate(browser_page, tool_meta, arguments)
            elif action == "click":
                result = await self._click(browser_page, tool_meta, session_id)
            elif action == "type":
                result = await self._type(browser_page, tool_meta, arguments, session_id)
            elif action == "evaluate_js":
                result = await self._evaluate_js(browser_page, arguments)
            elif action == "webmcp_tool":
                result = await self._webmcp_tool(browser_page, tool_meta, arguments)
            elif action == "scroll":
                result = await self._scroll(browser_page, tool_meta, arguments)
            elif action in ("extract_content", "extract"):
                result = await self._extract_content(browser_page)
            elif action == "semantic_extract":
                result = await self._semantic_extract(browser_page, arguments)
            elif action == "visual_mark":
                result = await self._visual_mark(browser_page)
                # WS4c: persist the numbered-mark element map on the session so
                # the synthesized click_marked_element tool (id_click) can be
                # surfaced+dispatched next turn. Marks live in the DOM as
                # [data-hydra-mark]; _id_click resolves via that attribute, so
                # this map is what makes the tool REACHABLE (the driver had no
                # way to click a mark before). Popped on any page rebuild/nav.
                if result.get("success"):
                    _sess = self._get_session(session_id)
                    if _sess is not None:
                        _sess["_last_element_map"] = result.get("element_map") or {}
                        # Record WHERE the boxes were drawn. The loop keeps the map
                        # across a non-navigating id_click by comparing this against the
                        # live URL; without it the map is popped after every id_click and
                        # the driver must re-mark before each click -- two steps per click,
                        # which walked live C24 into max_steps_reached (18 steps, 2/2).
                        _sess["_marks_url"] = self._page_url(browser_page)
            elif action == "id_click":
                result = await self._id_click(browser_page, tool_meta, arguments)
            elif action == "submit_form":
                result = await self._submit_form(
                    browser_page, tool_meta, arguments, session_id
                )
            elif action == "download_file":
                result = await self._download_file(
                    browser_page, tool_meta, arguments, session_id
                )
            elif action == "api_call":
                result = await self._api_call(
                    tool_meta,
                    arguments,
                    page=page,
                    session_id=session_id,
                    policy_checked=True,
                )
            elif action == "mcp_call":
                result = await self._mcp_call(tool_meta, arguments)
            elif action == "static_data_query":
                result = self._static_data_query(tool_meta, arguments)
            elif action == "web_read":
                result = await self._web_read(arguments, session_id)
            elif action == "select_option":
                result = await self._select_option(browser_page, tool_meta, arguments)
            elif action == "set_input_files":
                result = await self._set_input_files(
                    browser_page, tool_meta, arguments, session_id
                )
            elif action == "press_key":
                result = await self._press_key(browser_page, tool_meta, arguments)
            elif action == "hover":
                result = await self._hover(browser_page, tool_meta)
            elif action == "drag":
                result = await self._drag(browser_page, tool_meta, arguments)
            elif action == "switch_page":
                result = await self._switch_page(
                    browser_page, tool_meta, arguments, session_id
                )
            elif action == "screenshot":
                result = await self._screenshot(browser_page, arguments)
            elif action == "pdf":
                result = await self._pdf(browser_page, arguments)
            elif action == "go_back":
                result = await self._go_back(browser_page, arguments)
            elif action == "go_forward":
                result = await self._go_forward(browser_page, arguments)
            else:
                return {"success": False, "error": f"Unknown action: {action}"}

            # WAIT FOR WORK THIS ACTION STARTED, before anything reads the
            # page. Placed between the action and the after-snapshot so the
            # change evidence below describes a SETTLED page rather than a
            # half-rendered one.
            # ...and the name it decides on must be one production actually
            # sets. `tool_meta.get("name")` is None for every browser click, so
            # this gate has never once opened on one. MEASURED blast radius over
            # a full 29-class board's invoked tool names: 3 of 34 click steps
            # newly wait, in 2 classes (C26 x2, C17c x1).
            if result.get("success") and self._action_starts_server_work(
                action, self._server_work_tool_name(tool_meta)
            ):
                settle_evidence = await self._settle_after_server_work(
                    browser_page, before_text
                )
                # ...and SAY it. The block below reaches only
                # `post_action_evidence`, which the driver never reads.
                self._state_settle_outcome(result, settle_evidence)
                result.setdefault("post_action_evidence", {})
                if isinstance(result["post_action_evidence"], dict):
                    result["post_action_evidence"]["settle"] = settle_evidence

            if action in _BROWSER_ACTIONS and result.get("success"):
                ok, error = await self._run_h7_checkpoint(
                    "post_action", browser_page, action, session_id, context
                )
                if not ok:
                    # The action ALREADY SUCCEEDED and this discarded it into a
                    # human pause -- the measured C10 failure. Fail the action
                    # instead so the driver routes around it.
                    return _challenge_block_result(action, str(error))
                # The two evidence kinds are INDEPENDENT. Nesting the visible-text
                # attach inside the url branch made membership in
                # _VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS insufficient: `drag` is
                # in that set and not in the url set, so its before/after
                # snapshot was taken and then thrown away, every time.
                after_text = (
                    await self._visible_text_snapshot(browser_page)
                    if action in _VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS else None
                )
                if action in _URL_CHANGE_EVIDENCE_ACTIONS:
                    self._attach_url_change_evidence(
                        result,
                        before_url,
                        self._page_url(browser_page),
                    )
                if action in _VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS:
                    self._attach_visible_text_change_evidence(
                        result, before_text, after_text
                    )
                if action == "submit_form":
                    self._attach_submit_effect_verdict(
                        result, before_text, after_text
                    )
                else:
                    # The same observation, for the actions that were already
                    # snapshotted and then had their words thrown away. See
                    # `_attach_action_effect_evidence`: additive only, so a
                    # no-op click stays a success.
                    self._attach_action_effect_evidence(
                        result, action, before_text, after_text
                    )
                postconditions = await self._evaluate_postconditions(
                    browser_page,
                    tool_meta,
                    arguments,
                )
                self._attach_postcondition_evidence(result, postconditions)
                if isinstance(postconditions, dict) and postconditions.get("status") != "passed":
                    # A submit_form that NAVIGATED is conclusive success: its
                    # field_filled postcondition is evaluated on the page AFTER
                    # submit, so a successful login/submit that navigated away
                    # leaves no fields to re-verify and the check false-negatives.
                    # Navigation is the stronger signal -- don't flip it to failed
                    # (this false failure made the agent believe login failed and
                    # flail with evaluate_js after already reaching the next page).
                    navigated = (
                        action == "submit_form"
                        and before_url
                        and self._page_url(browser_page) != before_url
                    )
                    if not navigated:
                        # A CLICK THAT PROVABLY DID NOT LAND GETS ONE MORE GO.
                        # See `_click_should_be_retried` for why this is bounded,
                        # why it is keyed on the STATE checks rather than on
                        # "the postcondition failed", and the live kff.org
                        # measurement (the same radio refusing two reported-
                        # successful clicks and taking the third) that it comes
                        # from. Same mechanism and same ceiling as the gated-
                        # field rescue below.
                        if self._click_should_be_retried(
                            action, postconditions, tool_meta
                        ):
                            tool_meta["_click_retry_tried"] = True
                            logger.info(
                                "click retry: %r reported success but its checked "
                                "state did not change -- retrying once",
                                tool_meta.get("target_name"),
                            )
                            try:
                                return await self.execute(
                                    browser_page, tool_meta, arguments, session_id
                                )
                            finally:
                                # THE BOUND IS PER CALL, NOT PER TOOL LIFETIME.
                                # `tool_meta` is the compiled tool's own dict and
                                # the driver re-uses it on every step, so leaving
                                # the flag set would silently disarm the retry for
                                # the REST OF THE RUN after one use -- and C17a's
                                # radio took the click on a later attempt, which
                                # is exactly the case that needs it again. Two
                                # clicks per step is still the ceiling, and each
                                # one is gated on a postcondition that failed.
                                tool_meta.pop("_click_retry_tried", None)
                        retried = "_click_retry_tried" in tool_meta
                        result["success"] = False
                        result["error"] = "postcondition failed"
                        if action == "click":
                            # The bare string tells the driver nothing, and this
                            # is the branch a stuck form-fill actually takes: it
                            # would otherwise re-issue the identical click and
                            # spend the budget rediscovering this by hand.
                            # Only claim a retry happened when one did -- a
                            # non-state check (a link's url postcondition) lands
                            # here having never been retried.
                            result["error"] = (
                                "postcondition failed: the click was delivered but "
                                f"'{tool_meta.get('target_name')}' did not change "
                                "state -- it is still in the state it started in"
                                + (", after a retry" if retried else "")
                                + ". Clicking it again will not help: the control "
                                "is probably overlaid or driven by its label, so "
                                "try the label, or a different control."
                            )
                        # For a field WRITE the bare string tells the driver nothing, and
                        # this is the path the live symptom takes (live C15: "expected_length
                        # 370, actual_length 333, element_found true"). The value did not
                        # reach the field, and the usual reason is an onboarding control
                        # gating it -- so name the candidates.
                        if action in ("type", "submit_form"):
                            # PERFORM the recovery rather than describe it. c4d4da5 added
                            # the hint below; C15 then stayed at 1/3 with
                            # rescue_click=False in all three runs -- the driver was told
                            # a deterministic fix existed and never took it. So click the
                            # enabling control and retry the write ONCE. Bounded by a flag
                            # on tool_meta, so there is exactly one rescue per call and no
                            # recursion beyond it.
                            if action == "type" and not tool_meta.get("_field_rescue_tried"):
                                tool_meta["_field_rescue_tried"] = True
                                _enabler = await self._click_field_enabler(browser_page)
                                if _enabler:
                                    logger.info(
                                        "gated-field rescue: clicked %r, retrying the "
                                        "write once", _enabler,
                                    )
                                    return await self.execute(
                                        browser_page, tool_meta, arguments, session_id
                                    )
                            _hint = await self._field_enable_hint(browser_page)
                            if _hint:
                                result["error"] = (
                                    "postcondition failed: the value did not reach the "
                                    "field." + _hint
                                )
                if result.get("success"):
                    await self._attach_browser_download_evidence(
                        result,
                        session_id,
                        since=self._download_record_baseline(tool_meta),
                        # For download_file the file IS the contract, so a
                        # transfer that never lands must fail the action rather
                        # than pass silently as it does for an incidental click.
                        require=action == "download_file",
                    )
            return result
        except EgressDenied as exc:
            # Surface the real SSRF/egress cause + remediation instead of the
            # opaque "execution_failed" this used to be swallowed into.
            return {
                "success": False,
                "error": "Egress policy denied the request",
                "policy": {"type": "egress", **exc.decision.to_dict()},
                "hint": egress_denial_hint(exc.decision),
            }
        except Exception as exc:  # noqa: BLE001 - catch-all execution guard
            # Log the exception TYPE only (a class name -- never the message,
            # which can carry a secret/injected value; see the sanitization
            # invariant in test_executor_sanitizes_unexpected_driver_exception).
            # Enough to tell a navigation timeout from a challenge from a crash
            # without leaking the detail into the result (kept opaque below).
            logger.error(
                "ActionExecutor driver failed for action %r (%s)",
                action, type(exc).__name__,
            )
            return {
                "success": False,
                "error": {
                    "code": "execution_failed",
                    "message": "The action failed inside its execution driver.",
                    "retryable": False,
                },
            }

    @staticmethod
    def _static_data_path_lookup(data: Any, path: str) -> tuple:
        current = data
        for raw_part in path.split("."):
            part = raw_part.strip()
            if not part:
                continue
            if isinstance(current, dict):
                if part not in current:
                    return False, None
                current = current[part]
            elif isinstance(current, list):
                if not part.isdigit():
                    return False, None
                index = int(part)
                if index < 0 or index >= len(current):
                    return False, None
                current = current[index]
            else:
                return False, None
        return True, current

    @classmethod
    def _search_static_data(
        cls,
        value: Any,
        query: str,
        path: str = "",
        matches: Optional[List[Dict[str, Any]]] = None,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        top_level = matches is None
        if matches is None:
            matches = []
        if len(matches) >= limit:
            return matches

        query_lower = query.lower()
        if isinstance(value, dict):
            for key, child in value.items():
                if len(matches) >= limit:
                    break
                key_text = str(key)
                child_path = f"{path}.{key_text}" if path else key_text
                if query_lower in key_text.lower():
                    matches.append({"path": child_path, "key": key_text, "value": child})
                    if len(matches) >= limit:
                        break
                cls._search_static_data(child, query, child_path, matches, limit)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                if len(matches) >= limit:
                    break
                child_path = f"{path}.{index}" if path else str(index)
                cls._search_static_data(child, query, child_path, matches, limit)
        elif value is not None and query_lower in str(value).lower():
            key = path.rsplit(".", 1)[-1] if path else ""
            matches.append({"path": path, "key": key, "value": value})
        # Token-overlap fallback, top-level only and ONLY when the literal pass found
        # nothing -- so no query that already matches can change behaviour.
        #
        # The literal pass needs the WHOLE query string inside one key or value, and
        # drivers write natural language, so the common case returns nothing. Live C5
        # asked static_data_query{query: "current UTC time dateTime"} of a payload keyed
        # dateTime/timeZone/date/time and got matches=[] -- while 'dateTime', 'utc' and
        # 'time' each match on their own. The class then scored dump_grep with
        # derive_error "answer absent on both attempts", honestly: retrieval handed the
        # scorer nothing.
        #
        # This exact reasoning is already written for the STRING payload path 30 lines
        # above ("a natural-language query ... returns NOTHING ... Return the
        # best-matching lines (token overlap)"). It was never applied to this sibling.
        if top_level and not matches and query.strip():
            return cls._search_static_data_by_tokens(value, query, limit=limit)
        return matches

    @classmethod
    def _search_static_data_by_tokens(
        cls,
        value: Any,
        query: str,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        """Rank nodes by how many QUERY TOKENS appear in their key or value.

        Reuses ``text_scoring.tokenize_goal`` (which already drops
        ``GROUNDING_STOPWORDS``) rather than introducing a second tokenizer. Nodes
        matching more tokens sort first, so the answer survives the prompt's render
        window. Returns ``[]`` when no token matches, so an unrelated query still
        yields nothing instead of a manufactured match.
        """
        from .text_scoring import tokenize_goal

        tokens = {t for t in tokenize_goal(query) if len(t) >= 3}
        if not tokens:
            return []

        scored: List[Tuple[int, int, Dict[str, Any]]] = []
        order = 0

        def walk(node: Any, path: str) -> None:
            nonlocal order
            if isinstance(node, dict):
                for key, child in node.items():
                    child_path = f"{path}.{key}" if path else str(key)
                    hay = f"{key} {child}".lower() if not isinstance(
                        child, (dict, list)
                    ) else str(key).lower()
                    hits = sum(1 for t in tokens if t in hay)
                    if hits:
                        order += 1
                        scored.append(
                            (hits, -order, {"path": child_path, "key": str(key), "value": child})
                        )
                    walk(child, child_path)
            elif isinstance(node, list):
                for index, child in enumerate(node):
                    walk(child, f"{path}.{index}" if path else str(index))

        walk(value, "")
        scored.sort(reverse=True)
        return [m for _hits, _ord, m in scored[:limit]]

    async def _web_read(
        self, arguments: Dict[str, Any], session_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """``read_web_page``: read ANY URL's content as markdown via the
        browserless fetch ladder (cache -> static -> rendering-proxy), so the
        agent can gather a SECOND source or open a link's target WITHOUT
        navigating the browser. Respects robots.txt (a disallowed URL yields no
        content, same as the static rung). Bounded payload; never raises.

        On a FAILURE, if this session has a live browser enclave, the error
        suggests ``navigate`` (WS4b) -- a JS-only page the browserless ladder
        can't render is often reachable by rendering it in the browser, and
        without the hint the driver was left at a dead end."""
        url = str((arguments or {}).get("url") or "").strip()
        if not url:
            return {"success": False, "error": "read_web_page requires a 'url' argument"}
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        browser_hint = ""
        if session_id:
            _sess = self.sdk.kernel.sessions.get(session_id)
            if _sess is not None and getattr(_sess.get("enclave"), "page", None) is not None:
                browser_hint = (
                    " -- this session has a live browser: use navigate to render "
                    "this URL in the browser instead."
                )
        try:
            ladder = self.sdk._get_fetch_ladder()
            result = await ladder.fetch_document(url, sdk=self.sdk)
        except Exception as exc:  # noqa: BLE001 - surface as a failed step, never crash the loop
            return {"success": False, "error": f"read_web_page failed for {url}: {exc}{browser_hint}"}
        markdown = (getattr(result, "markdown", None) or "") if result is not None else ""
        # A WALLED page is not content, however much prose it carries. Measured:
        # g2.com answers 403 with 1,704 bytes and 43 visible chars -- enough that
        # `_looks_like_spa` says False, so the static rung serves it as a normal
        # result and this read used to hand back a "please verify you are human"
        # interstitial as `success: True`. The MOUNT path already refuses that,
        # via the very predicate reused here ("a *present* status must be 2xx, so
        # a rate-limit/error body never masquerades as a goal-sufficient
        # structured result"); the read path simply never asked. A missing status
        # stays servable -- the H8 cache rung carries none.
        from .data.provenance import status_is_servable

        servable = result is None or status_is_servable(
            getattr(result, "provenance", None)
        )
        if not markdown.strip() or not servable:
            return {
                "success": False,
                "error": (
                    f"read_web_page: no readable content for {url} (blocked, "
                    "robots-disallowed, or a JS-only page the browserless path could "
                    f"not render){browser_hint}"
                ),
            }
        method = getattr(getattr(result, "provenance", None), "method", "static")
        query = str((arguments or {}).get("query") or "").strip()
        # AUTO-PAGINATE THE WHOLE RESULT SET (API-27, DATA-34, READ-39). Saying
        # "the server names a next page" is not reading it: measured live on
        # `api.github.com/repos/python/cpython/issues?per_page=2`, this read
        # returned two rows and a sentence, so "list all open issues" was
        # answered from page one of a cursor-paginated set. Every further page
        # otherwise costs a whole driver round trip, which is ~85% of wall.
        harvest = await self._harvest_paginated(url, result, markdown, arguments)
        if harvest is not None:
            markdown = harvest.combined_text()
        if query:
            # The wanted fact can sit FAR past a raw-head truncation -- e.g.
            # Wikipedia's infobox first-release year is ~26k chars into the
            # Python article, well beyond a 20k head, so a plain head read
            # returns the page WITHOUT the answer and the agent loops. Surface
            # the query-relevant lines (token-overlap grep over the FULL page),
            # the same treatment static_data_query gives a string payload, so a
            # bounded window still contains the answer. Lead with the focused
            # lines, then a head for context.
            hits = self._search_text_payload(markdown, query, limit=25)
            focused = "\n".join(
                str(h.get("value", "")) for h in hits if isinstance(h, dict)
            ).strip()
            content = (
                (focused + "\n\n---\n\n" + markdown)[:_READ_CONTENT_LIMIT]
                if focused
                else markdown[:_READ_CONTENT_LIMIT]
            )
        else:
            content = markdown[:_READ_CONTENT_LIMIT]
        # THE HEADER-PRESERVING TABLE PROJECTION (C-TABLES). Measured on
        # `List_of_countries_by_GDP_(nominal)`: 157,384 chars of markdown whose
        # FIRST cell separator sits at char 26,298, against a 12,000-char prompt
        # window -- so no row on that page could ever reach a driver by
        # truncation, and the goal-focused grep above returns twenty lines of
        # the article's PROSE (verified: asking for Brazil's IMF estimate
        # surfaced the introduction and not one row). Worse, when focusing does
        # keep a row it keeps it WITHOUT the header, which is a join with the
        # key deleted -- the exact failure the "| " cell separator was added to
        # prevent, reintroduced one layer up.
        #
        # So the digest leads: exact dimensions counted in PYTHON (never asked
        # of a model -- counting over a list is a proven missing capability),
        # the header row, the edges, and the goal-matched rows. A pure addition:
        # `table_digest` returns "" when nothing was modelled, and the markdown
        # below it is byte-identical to what this read served before.
        tables = getattr(result, "tables", None) or []
        digest = table_digest(tables, query) if tables else ""
        if digest:
            content = (digest + "\n\n---\n\n" + content)[:_READ_CONTENT_LIMIT]
        out: Dict[str, Any] = {
            "success": True,
            "details": f"Read {url} browserlessly (via {method})",
            "content": content,
            "url": url,
        }
        # The rung that served this read, as DATA. `details` names it in prose,
        # which nothing downstream can read without parsing English; the same
        # `Provenance.as_dict()` `sdk.scrape` attaches. The driver never sees it
        # (`_snippet_text` reads a fixed key list without `provenance`).
        from .data.provenance import Provenance, attach_provenance

        if isinstance(getattr(result, "provenance", None), Provenance):
            attach_provenance(out, result.provenance)
        if tables:
            # A field the driver is never pointed at is not an offer (the same
            # lesson `next_url` below records). Naming the counts in `details`
            # is what stops a run from re-deriving a row count by eyeballing a
            # truncated markdown table -- the DATA-29/READ-36 failure.
            out["tables"] = [
                {
                    "index": i,
                    "columns": t.headers,
                    "n_rows": t.n_rows,
                    "n_cols": t.n_cols,
                }
                for i, t in enumerate(tables, start=1)
            ]
            shapes = ", ".join(f"{t.n_rows}x{t.n_cols}" for t in tables)
            out["details"] += (
                f" -- {len(tables)} structured table(s) parsed ({shapes}); the row/column "
                "counts above are EXACT (counted from the parsed table, not from the "
                "text below) and the digest carries each table's header row"
            )
        # OFFER THE PAGE'S OWN LINKS. Without this the read dropped them and a
        # run that landed on an index page had no next hop -- it re-proposed the
        # same fetch and died on the repeated-read guard (nine of twelve
        # off-board tasks), while the refusal told it to "read a different URL"
        # and named none. The driver already has `read_web_page`; it only ever
        # lacked a candidate.
        suggestions = self._goal_relevant_links(
            getattr(result, "links", None), url, query
        )
        if suggestions:
            out["links"] = suggestions
            out["details"] += (
                f" -- {len(suggestions)} same-site link(s) available if the answer "
                f"is not here; read the best match rather than re-reading this page"
            )
        # A PAGE 2 NOTHING TELLS THE AGENT ABOUT DOES NOT EXIST. The ladder now
        # parses `Link: rel="next"` into metadata, but this dict is what a driver
        # actually sees, and it was built from markdown and links alone -- so the
        # field was populated and read by nothing. The agent finished page 1 of a
        # result set and answered as though it were the whole set: a wrong answer
        # that looks exactly like a right one. Named in `details` too, because a
        # field the driver is never pointed at is not an offer.
        next_url = (getattr(result, "metadata", None) or {}).get("next_url")
        if harvest is not None:
            # THE WALK ALREADY RAN, so the advisory below would be telling the
            # driver to re-fetch pages it is holding -- a guaranteed wasted
            # round trip. Name what was harvested instead, and name the frontier
            # ONLY when a bound stopped the walk early.
            next_url = harvest.next_url
            out["pages_fetched"] = harvest.pages_fetched
            out["pagination_complete"] = harvest.complete
            out["pagination_stop_reason"] = harvest.stop_reason
            out["pages_read"] = list(harvest.urls)
            out["harvest_chars"] = len(markdown)
            # FETCHING ALL THE PAGES AND THEN TRUNCATING THEM IS THE SAME WRONG
            # ANSWER ONE LAYER DOWN. `content` is capped for the prompt, and ten
            # harvested pages do not fit -- so a driver counting rows out of a
            # silently cut window undercounts while `pagination_complete: True`
            # tells it the set is whole. Measured on the live axis: four pages
            # of `api.github.com/.../issues?per_page=2` are ~30k chars against a
            # 20k window. The statement itself is made ONCE, by
            # `_state_the_content_cut` below, which the single-page cut shares.
            if harvest.complete:
                out["details"] += (
                    f" -- followed the server's own next-page links and read ALL "
                    f"{harvest.pages_fetched} page(s) of this result set; the "
                    "content below is the WHOLE set (the server named no further "
                    "page), so do not re-read these pages"
                )
            else:
                # A TRUNCATED RESULT SET PRESENTED AS A WHOLE ONE is the wrong
                # answer that looks exactly like a right one. State the
                # incompleteness in the words the driver reads, not only in a
                # field, and say which bound fired.
                out["details"] += (
                    f" -- read {harvest.pages_fetched} page(s) of this result set "
                    f"and STOPPED at the bound `{harvest.stop_reason}`: this is "
                    "INCOMPLETE, it is NOT the whole set, and any total or count "
                    "you state from it must say so"
                )
        if next_url:
            out["next_url"] = str(next_url)
            out["details"] += (
                " -- this is one page of several; the server names the next page "
                f"as {next_url} (read it if this page does not hold the answer)"
            )
        # READ-15: SAY THE CUT, ONCE, LAST -- for the harvest and the ordinary
        # single-page read alike. Exact, not a length heuristic: `content` may
        # carry a table digest and a focused-grep block AHEAD of the document,
        # so it can be longer than the markdown while still having dropped the
        # document's tail. The document reached the driver whole iff it is
        # literally present in what we are handing back. (`in` short-circuits on
        # the length compare, so the 352,995-char case costs nothing.)
        if markdown not in content:
            _state_the_content_cut(
                out,
                total_chars=len(markdown),
                subject=(
                    "the harvested result set"
                    if harvest is not None
                    else "this document"
                ),
            )
        return out

    async def _harvest_paginated(
        self,
        url: str,
        result: Any,
        markdown: str,
        arguments: Dict[str, Any],
    ) -> Optional["HarvestedPages"]:
        """Walk the server-declared page chain from *url*, or return ``None``
        when this read is not a harvest.

        OPT-IN, NEVER AUTOMATIC. It runs only when the caller asked for a whole
        set -- explicitly (``all_pages``/``max_pages``) or in the goal's own
        words ("all", "every", "how many", "total"). An always-on harvest
        multiplies EVERY read's egress and shows up as rate limiting on real
        sites, which is a capability loss dressed as a feature.

        The walk itself, and every bound on it, lives in `data.pagination` --
        the single owner shared with the infinite-scroll loop, so an operator
        reading a trace sees one budget and not two. This method only supplies
        the fetch, through the same ladder the first page came from.
        """
        from .data.pagination import (
            FetchedPage,
            PaginationBounds,
            goal_wants_every_page,
            harvest_pages,
        )
        from .data.provenance import status_is_servable

        first_next = self._declared_next_page(url, markdown, getattr(result, "metadata", None))
        if not first_next:
            return None  # nothing the server declared to follow; never synthesize
        wants = bool((arguments or {}).get("all_pages")) or (
            (arguments or {}).get("max_pages") is not None
        )
        if not wants:
            wants = goal_wants_every_page((arguments or {}).get("query"))
        if not wants:
            return None

        bounds = PaginationBounds.for_request((arguments or {}).get("max_pages"))
        ladder = self.sdk._get_fetch_ladder()
        deadline = time.monotonic() + bounds.max_wall_seconds

        async def _fetch(page_url: str) -> Optional[FetchedPage]:
            # Bounded by what is LEFT of the walk's wall budget, so one hung
            # server cannot push the whole harvest past `max_wall_seconds`.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                page = await asyncio.wait_for(
                    ladder.fetch_document(page_url, sdk=self.sdk), timeout=remaining
                )
            except Exception:  # noqa: BLE001 - a page we cannot read stops the walk
                return None
            if page is None:
                return None
            # The SAME servability test the first page passed. A 429 or a
            # challenge body must stop the walk, not join the result set as
            # though it were rows -- which is also the honest stand-in until
            # rate-limit detection lands beyond robots.txt.
            if not status_is_servable(getattr(page, "provenance", None)):
                return None
            text = getattr(page, "markdown", None) or ""
            return FetchedPage(
                text=text,
                next_url=self._declared_next_page(
                    page_url, text, getattr(page, "metadata", None)
                ),
            )

        return await harvest_pages(
            first_url=url,
            first_text=markdown,
            next_url=first_next,
            fetch_page=_fetch,
            bounds=bounds,
        )

    @staticmethod
    def _declared_next_page(
        page_url: str, text: str, metadata: Any
    ) -> Optional[str]:
        """Where the SERVER says the next page is, or ``None``. Never guessed.

        Two declarations, one meaning. An API says it in
        `Link: <...>; rel="next"` (RFC 8288), which the ladder already parses
        into `metadata["next_url"]`; most of the web says it in a "Next" link on
        the page, which the orchestrator's `_next_page_url` already reads --
        same-origin, and only when the link really does advance. Reusing that
        function is the point: a second "find the next page" implementation is
        the failure mode this repository keeps repeating, and it is measured --
        FIVE zero-caller functions found so far.

        NEVER SYNTHESIZE `?page=N+1`. Measured on the live axis: GitHub's real
        `rel="next"` target is an opaque cursor on a DIFFERENT path
        (`/repositories/81598961/issues?...&after=<cursor>`), so a guessed URL
        is either a 404 or, worse, a plausible wrong page.
        """
        declared = str((metadata or {}).get("next_url") or "").strip()
        if declared:
            return declared
        # Deferred import: `runtime.orchestrator` imports this module at import
        # time, so this may only be resolved once both are loaded.
        from .runtime.orchestrator import _next_page_url

        return _next_page_url(text, page_url)

    #: Enough for a driver to choose a next hop; far short of flooding a prompt
    #: with a 69-link table of contents.
    _MAX_SUGGESTED_LINKS = 12

    @staticmethod
    def _goal_relevant_links(
        links: Any, base_url: str, query: str
    ) -> List[str]:
        """The page's own same-site links, best match to *query* first.

        `FetchLadder` parses every link into `FetchResult.links` and `_web_read`
        dropped them, so nothing downstream could ever follow one -- `.links` had
        no readers anywhere in the orchestrator or this file. Two separate
        investigations arrived here: the table-of-contents dead end (a run reads
        an index, finds nothing, re-proposes the same fetch and dies at ~4 of 26
        steps -- nine of twelve off-board tasks) and the walled-mount rescue,
        which reads a site's homepage and reports the answer is not on it.

        SHOWING is the whole fix. The driver already has `read_web_page`; it just
        never saw a candidate. No descent engine, no crawl -- the next hop is
        taken by the tool that already exists.

        Same-site only: an off-site link is a different SOURCE, and answering
        from one is the substitution defect fixed in 17b03cd. Ranking is over the
        URL itself, because the ladder records bare hrefs rather than anchor
        text -- which works because the answer-bearing slug usually carries the
        word ("/dictionary/english/serendipity").
        """
        from urllib.parse import urlparse

        try:
            base_host = (urlparse(base_url).hostname or "").lower()
        except Exception:  # noqa: BLE001
            return []
        base_clean = str(base_url or "").split("#", 1)[0].rstrip("/")

        candidates: List[str] = []
        seen: set[str] = set()
        for raw in list(links or [])[:400]:
            url = str(raw or "").strip()
            if not url or url.lower().startswith(("mailto:", "javascript:", "tel:")):
                continue
            url = url.split("#", 1)[0].rstrip("/")
            # A fragment of the page just read is that same page -- following it
            # is the re-read loop this exists to break.
            if not url or url == base_clean:
                continue
            try:
                host = (urlparse(url).hostname or "").lower()
            except Exception:  # noqa: BLE001
                continue
            if not host or host != base_host:
                continue
            if url in seen:
                continue
            seen.add(url)
            candidates.append(url)

        tokens = [t for t in re.split(r"\W+", str(query or "").lower()) if len(t) > 2]
        # A GOAL TOKEN ALREADY IN THIS URL SAYS NOTHING ABOUT WHERE TO GO NEXT.
        # MEASURED live on Wikipedia's status-code list, goal "what does nginx
        # status code 499 mean" -- the top four suggestions were
        # `Special:WhatLinksHere/List_of_HTTP_status_codes`,
        # `Talk:List_of_HTTP_status_codes`, `?...&action=edit` and
        # `?...&printable=yes`: every one a VIEW OF THE PAGE JUST READ, and the
        # refusal named the first. They won because the goal's tokens ("status",
        # "code", "list") are the page's own title, which every self-referential
        # url repeats -- so ranking systematically preferred going nowhere. That
        # holds for any CMS that puts a title in its meta urls, not just this one.
        #
        # Scoring only the tokens the current url LACKS is the same principle
        # `_hop_url_for_missing_term` already applies to page text: rank on what
        # is NEW. Not a chrome blocklist -- `Special:`/`Talk:`/`action=edit` are
        # this site's spelling of a problem every site has.
        #
        # If that leaves nothing to discriminate on, keep every candidate and let
        # the length tie-break stand: having no basis to rank is not a reason to
        # offer nothing.
        lowered_base = str(base_url or "").lower()
        discriminating = [t for t in tokens if t not in lowered_base]
        if discriminating:
            tokens = discriminating
        if tokens:
            def _score(url: str) -> tuple:
                lowered = url.lower()
                return (-sum(1 for t in tokens if t in lowered), len(url))

            candidates.sort(key=_score)
        return candidates[: ActionExecutor._MAX_SUGGESTED_LINKS]

    @staticmethod
    def _search_text_payload(
        text: str,
        query: str,
        *,
        limit: int = 15,
        allow_head_fallback: bool = True,
    ) -> List[Dict[str, Any]]:
        """Grep-like search of a plain-text/markdown payload: the lines that best
        match *query* by IDF-weighted content-word overlap (shared
        ``hydra_aci.text_scoring`` core), in reading order, as focused snippets.

        Falls back to a bounded head when the query has no usable tokens or
        nothing matches -- so the agent always gets SOMETHING to read instead of
        an empty result it would loop on. A value-seeking query additionally
        FORCE-KEEPS a value-shaped line VERBATIM (a TYPED version/price/date/count
        line the goal implies -- found anywhere, even with zero token overlap --
        else the best multi-digit line) so a numeric answer never drops out of
        the top-N cut.

        ``allow_head_fallback=False`` turns the bounded-head consolation OFF and
        returns ``[]`` instead. Callers that DUMP text for the agent to read want
        the head; a caller that reports "the page states X" must be able to tell a
        match from a consolation, because an unlabelled head is indistinguishable
        from an answer and would fabricate one. Default keeps every existing
        caller's behaviour byte-for-byte. IDF weighting means a token flooding most lines (e.g.
        "python") carries ~0 weight and cannot crowd out the distinctive answer
        line -- raw token-hit counting was the C6 live failure."""
        import re as _re
        from itertools import zip_longest

        from .text_scoring import (
            VALUE_PATTERNS,
            goal_seeks_a_value,
            goal_value_types,
            rank_lines,
            key_anchored_rows,
            stitch_definition_neighbours,
            retain_value_lines,
            split_lines,
            tokenize_goal,
        )

        lines = split_lines(text)
        if not lines:
            snippet = (text or "").strip()[:2000]
            return [{"path": "", "key": "", "value": snippet}] if snippet else []
        # The lines that CARRY the sought value type, computed BEFORE any exit.
        # Measured: "when was it released" tokenizes to {"released"}, no line on
        # the page contains that exact word, so `scored` came back empty and the
        # bounded-head fallback returned forty lines of filler while the one
        # line reading "14 March 2026" was never sent. Whether the question's
        # words happen to appear is unrelated to whether the answer is there, so
        # this cannot sit downstream of a token match.
        vtypes = [v for v in goal_value_types(query) if v in VALUE_PATTERNS]
        # PER TYPE, round-robin -- not "any pattern matched". A goal seeking a
        # date AND a count on a page where year-like numbers appear on every
        # other line would otherwise spend the whole reserve on dates and never
        # keep the count, which is the exact failure `retain_value_lines` was
        # built to stop ("a goal needing a version AND a date lost the date every
        # time"). Reintroducing it for the reserved half would have undone that
        # fix one function earlier.
        # Each line belongs to AT MOST ONE type, the first that matches it in
        # priority order -- the same `claimed` rule `retain_value_lines` uses so
        # that "Stable release 3.13.5 / 11 June 2025" cannot absorb the date slot.
        # Without it the lists are not disjoint and round-robin buys nothing:
        # measured, `count` also matches the year in "Indicator note for the year
        # 2010", so thirty prose lines led BOTH lists and the one line reading
        # "1,438,069,596" sat last in the count list, outside the reserve.
        per_type: List[List[int]] = [[] for _ in vtypes]
        for i, ln in enumerate(lines):
            for slot, v in enumerate(vtypes):
                if VALUE_PATTERNS[v].search(ln):
                    per_type[slot].append(i)
                    break
        value_idx: list[int] = []
        seen_idx: set[int] = set()
        for row in zip_longest(*per_type):
            for i in row:
                if i is not None and i not in seen_idx:
                    seen_idx.add(i)
                    value_idx.append(i)

        def _head_with_values() -> List[Dict[str, Any]]:
            """The bounded head, with value-carrying lines merged in by index."""
            # Same loop-invariant as the row anchor below: build the set ONCE,
            # not once per line of the document (PERF-READ36).
            reserve = value_idx[: max(1, limit // 2)]
            reserve_set = set(reserve)
            head = [i for i in range(len(lines)) if i not in reserve_set]
            picked = sorted(set(head[: max(0, limit - len(reserve))]) | reserve_set)
            return [{"path": f"line:{i}", "key": "", "value": lines[i]} for i in picked]

        tokens = tokenize_goal(query)
        if not tokens:
            return _head_with_values() if allow_head_fallback else []
        scored = rank_lines(lines, tokens)
        if not scored:
            # No line matched: bounded head so the agent can read on, never an
            # empty result (which triggers the re-query loop).
            return _head_with_values() if allow_head_fallback else []
        # RESERVE part of the budget for lines that CARRY the sought value type.
        # `rank_lines` scores token overlap with the query, and a value line
        # shares no words with the question that asks for it -- measured live on
        # go.dev, "go1.26.5 (released 2026-07-08)" scored ~0 against "latest
        # stable version" while "This page summarizes the changes between
        # official stable releases of Go." ranked first, so the driver was handed
        # prose about releases, re-queried, was refused, and answered "Go 1".
        # The single force-keep below could not cover it either: one slot on a
        # page listing a hundred releases cannot show which is latest.
        #
        # Half the budget, no more: a bare column of numbers with no headings is
        # its own failure, so the token ranking keeps the rest. Value lines that
        # ALSO match the query rank first among themselves, then document order --
        # which on a release page is newest-first, the thing usually asked for.
        if value_idx:
            score_by_idx = {row[1]: row[0] for row in scored}
            # Round-robin order is the allocation -- NOT re-sorted by query
            # score. Sorting by score put the abundant type back on top: the
            # answer line "1,438,069,596" carries no query word and scores 0,
            # while thirty prose lines mentioning the year score above it, so
            # the rare type lost its round-robin slot one line after winning it.
            reserved = [(i, lines[i]) for i in value_idx[: max(1, limit // 2)]]
            reserved_idx = {i for i, _ in reserved}
            kept = [(score_by_idx.get(i, 0.0), i, ln) for i, ln in reserved]
            kept += [row for row in scored if row[1] not in reserved_idx][
                : max(0, limit - len(kept))
            ]
        else:
            kept = scored[:limit]
        kept_idx = {row[1] for row in kept}
        # One retained line PER implied type -- the singular form kept only the
        # highest-priority type, so a goal needing a version AND a date lost the
        # date every time (live C6: 1991 was retrieved but never survived here).
        # THE ROW THE QUERY NAMES, first. A lookup is a join -- "the codename of
        # Node.js 22" means "the row whose version cell is 22" -- and neither
        # ranking nor value-shape retention can express that: every row of a
        # release table shares nearly all its tokens with every other row, so IDF
        # flattens them, and shape retention keeps a line for containing
        # something date-shaped, never for being the RIGHT row. Measured on R13:
        # once cells were delimited, every row survived and the answer was a
        # table dump.
        # Computed ONCE: which rows the query anchors is a property of the
        # (document, query) pair, not of the line being examined. Written inline
        # in the comprehension's condition it was re-evaluated per line -- a full
        # scan of every line, plus a fresh `set`, 1,604 times on IANA's root-zone
        # table. Measured live on https://www.iana.org/domains/root/db: the
        # driver-facing read_web_page took 96.5s against 6.1s after the hoist,
        # for a BYTE-IDENTICAL payload. The count it produced was EXACT; no step
        # budget survives waiting for it (PERF-READ36).
        anchored_rows = set(key_anchored_rows(lines, query))
        row_idx = {i for i, ln in enumerate(lines) if ln in anchored_rows}
        retains = [
            (i, lines[i]) for i in sorted(row_idx) if i not in kept_idx
        ]
        retains += [
            r for r in retain_value_lines(lines, query)
            if r[0] not in kept_idx and r[0] not in row_idx
        ]
        if not retains and (goal_seeks_a_value(query) or _re.search(r"\d{2,}", query)):
            numeric = next((row for row in scored if _re.search(r"\d{2,}", row[2])), None)
            if numeric is not None and numeric[1] not in kept_idx:
                retains = [(numeric[1], numeric[2])]
        if retains:
            kept = kept[: max(0, limit - len(retains))] + [
                (0.0, idx, line) for idx, line in retains
            ]
        # A TERM that scored must bring the sentence that defines it. Ranking is
        # line-atomic, so a reference doc's "colno" / "The column corresponding
        # to pos." pair keeps the rare term and drops the answer beside it --
        # measured on R06, where a run reported colno "is not explicitly
        # mentioned" while sitting one line above its own definition.
        stitched = stitch_definition_neighbours(lines, [row[1] for row in kept])
        have = {row[1] for row in kept}
        kept += [(0.0, i, lines[i]) for i in stitched if i not in have]
        kept = sorted(kept, key=lambda row: row[1])  # restore reading order
        return [{"path": f"line:{i}", "key": "", "value": ln} for _, i, ln in kept]

    @staticmethod
    def _static_data_overview(data: Any, *, limit: int = 15) -> List[Dict[str, Any]]:
        """What this payload actually CONTAINS, when a query matched nothing.

        Returned in the same {path, key, value} shape as a real match so every
        downstream evidence check (`_evidence_payload_text` reads `matches`)
        keeps working unchanged -- an empty `matches` list renders to None and
        makes a successful fetch look like no evidence at all.

        Scalars are shown with their keys so the next turn can use the real key
        name; containers are summarised rather than dumped.
        """
        out: List[Dict[str, Any]] = []

        def _walk(node: Any, path: str) -> None:
            if len(out) >= limit:
                return
            if isinstance(node, dict):
                for key, value in node.items():
                    _walk(value, f"{path}.{key}" if path else str(key))
            elif isinstance(node, list):
                for index, value in enumerate(node[:3]):
                    _walk(value, f"{path}[{index}]")
            else:
                out.append({
                    "path": path,
                    "key": path.rsplit(".", 1)[-1],
                    "value": node,
                })

        _walk(data, "")
        return out

    def _static_data_query(self, meta: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Query bounded app-data payloads discovered by Head 1."""
        data = meta.get("app_data")
        if data is None:
            return {"success": False, "error": "No app_data payload available"}

        # RECORD WHERE THIS READ CAME FROM. This tool takes `{path, query}` and
        # nothing else, so its history entry carried NO url -- and every recovery
        # mechanism keyed on one was therefore blind to the tool that browserless
        # runs actually use.
        #
        # MEASURED on OB10, 3 runs with a driver: the mount compiles exactly two
        # tools (`direct_fetch_data`, `read_web_page`, both reads),
        # `_visual_marking_available` is False, `_next_source_to_try` returns
        # None 14/14 and `_url_needing_a_browser` returns None 14/14 -- the last
        # because all three of its signals begin `url = entry["args"]["url"];
        # if not url: continue` and it was handed `tool=direct_fetch_data
        # has_url=False`. With every escape declining, the loop could only
        # restate advice, which is what `corrective_turn_budget_exhausted` is.
        #
        # Third time this shape has cost something: a mechanism keyed on
        # `args["url"]` while the dying path uses a url-less tool. `a081cbd`
        # shipped as a confirmed no-op for it, and this same method had to be
        # handed `links` off this same meta in 92d0ae3.
        source: Dict[str, Any] = {}
        source_url = str(meta.get("app_data_url") or "").strip()
        if source_url:
            source["url"] = source_url

        arguments = arguments if isinstance(arguments, dict) else {}
        path = str(arguments.get("path") or "").strip()
        query = str(arguments.get("query") or "").strip()

        if path:
            found, value = self._static_data_path_lookup(data, path)
            if not found:
                return {"success": False, "error": f"Path not found: {path}", "path": path}
            return {
                "success": True,
                "details": "Static app data path resolved",
                "path": path,
                "data": value,
                **source,
            }

        # OFFER THIS PAGE'S OWN LINKS, exactly as the browserless read already
        # does. `_read_web_page_browserless` was the ONLY read that kept them, so
        # a run dying here -- on `direct_fetch_data`, which is where the off-board
        # failures actually die -- had no next address, re-proposed the same call
        # and ended. The repeated-read refusal offered to "read a different URL"
        # and named none, and `a081cbd`'s fix for THAT reads `entry["links"]`,
        # a key this result never carried, so it shipped as a confirmed no-op.
        #
        # MEASURED against the live ladder before writing this: a direct_fetch of
        # Wikipedia's status-code list is a 133,038-char payload holding 651
        # markdown links, and the result kept none of them. The addresses were
        # always there.
        #
        # Same filter as the browserless read: same-site only (an off-site link is
        # a different SOURCE), the page just read excluded (following it IS the
        # loop), ranked by goal-token overlap, capped at 12.
        extras: Dict[str, Any] = {}
        if isinstance(data, str) and meta.get("app_data_type") == "direct_fetch":
            suggestions = self._goal_relevant_links(
                _MARKDOWN_LINK_URL_RE.findall(data),
                str(meta.get("app_data_url") or ""),
                query,
            )
            if suggestions:
                extras["links"] = suggestions

        if query:
            # A STRING payload (direct-fetch page markdown / tier-D prose) needs
            # a grep-like search: the recursive key/scalar walk only does a
            # whole-string literal-substring match, so a natural-language query
            # ("latest version", "first-release year") that is not a literal
            # substring returns NOTHING -- and the agent then re-queries and
            # LOOPS (observed identically with Kimi AND gemini-2.5-pro on C6).
            # Return the best-matching lines (token overlap) as focused snippets.
            if isinstance(data, str):
                # A direct-fetch page whose whole content FITS THE RENDER WINDOW
                # is returned IN FULL -- the tool's contract is "read the full
                # content", and grep snippets made the model re-filter the same
                # fixed bytes with query variations without ever concluding (the
                # C4/C7/C8 live thrash). Returning the full page lets it read once
                # and answer. A page LARGER than the render window is head-cut at
                # render regardless, so returning it whole hides the tail; above
                # the window we run the IDF scorer instead, surfacing the answer
                # line INTO the window. Gated to ``direct_fetch`` so H1 embedded
                # app-data (JSON) queries -- which want a filtered projection --
                # are untouched.
                if (
                    meta.get("app_data_type") == "direct_fetch"
                    and len(data) <= _STATIC_QUERY_FULL_RETURN_MAX
                ):
                    return {
                        "success": True,
                        "details": "Static app data returned (full page content)"
                        + _link_hint_suffix(extras),
                        "query": query,
                        "data": data,
                        **source,
                        **extras,
                    }
                matches = self._search_text_payload(data, query)
            else:
                matches = self._search_static_data(data, query)
                if not matches:
                    # A JSON query that matched NOTHING must still show what is
                    # there. The text path above already guarantees this ("never
                    # an empty result, which triggers the re-query loop") and the
                    # structured path did not, so a wrong key name returned
                    # silence.
                    #
                    # MEASURED on R09: the driver queried `currentDateTime`
                    # against timeapi.io's payload, which does not use that key.
                    # Two queries "completed" with zero matches, every downstream
                    # evidence check saw nothing (`matches: []` renders to None),
                    # and the run died at budget_exhausted with an EMPTY answer --
                    # holding a correct API response the whole time.
                    #
                    # Showing the payload's own shape lets the next turn use the
                    # real key instead of guessing again. Bounded, and only when
                    # there is nothing better to say.
                    matches = self._static_data_overview(data)
            result = {
                "success": True,
                "details": "Static app data query completed" + _link_hint_suffix(extras),
                "query": query,
                "matches": matches,
                **source,
                **extras,
            }
            # Render the matched excerpts as readable prose too. Without this the
            # reasoner only sees a JSON array of {path,key,value} objects (the
            # sole string field _snippet_text can fall back to is the whole
            # json.dumps of the result), which it re-queries around instead of
            # concluding from -- the C8 case (353KB Wikipedia, the "first
            # appeared ... 1991" answer line sits deep past the render window, so
            # full content is infeasible and grep is the right tool, but only if
            # its result reads as text). ``content`` is first in _snippet_text's
            # key priority, so the prompt (and the answer-derivation) render this
            # human-readable form; ``matches`` stays for verifier evidence paths.
            readable = "\n".join(
                str(m.get("value") or "") for m in matches if isinstance(m, dict)
            ).strip()
            if readable:
                result["content"] = readable
            return result

        return {
            "success": True,
            "details": "Static app data returned",
            "data": data,
        }

    @staticmethod
    def _parse_mcp_response(response: Any, expected_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Parse JSON-RPC from MCP Streamable HTTP JSON or SSE responses."""
        text = getattr(response, "text", "") or ""
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

        # Streamable HTTP may return text/event-stream. Each data line can carry
        # a JSON-RPC message; choose the expected id when one is requested.
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped.startswith("data:"):
                continue
            payload = stripped[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                parsed = json.loads(payload)
            except Exception:
                continue
            if not isinstance(parsed, dict):
                continue
            if expected_id is None or parsed.get("id") == expected_id:
                return parsed

        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    @staticmethod
    async def _next_sse_event(line_iter: Any) -> Optional[Dict[str, str]]:
        """Read one Server-Sent Event from an async line iterator."""
        event_name = ""
        data_lines: List[str] = []
        async for raw_line in line_iter:
            line = str(raw_line).rstrip("\r\n")
            if not line:
                if data_lines:
                    return {
                        "event": event_name or "message",
                        "data": "\n".join(data_lines),
                    }
                event_name = ""
                data_lines = []
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            return {
                "event": event_name or "message",
                "data": "\n".join(data_lines),
            }
        return None

    @staticmethod
    def _mcp_sse_endpoint_from_event(event: Optional[Dict[str, str]], stream_url: str) -> str:
        if not isinstance(event, dict):
            return ""
        data = str(event.get("data") or "").strip()
        if not data:
            return ""
        endpoint = data
        try:
            parsed = json.loads(data)
            if isinstance(parsed, dict):
                endpoint = str(parsed.get("endpoint") or parsed.get("url") or "").strip()
        except Exception:
            pass
        if not endpoint:
            return ""
        return urllib.parse.urljoin(stream_url, endpoint)

    @classmethod
    async def _read_mcp_sse_message(
        cls,
        line_iter: Any,
        expected_id: Optional[int] = None,
        max_events: int = 128,
    ) -> Optional[Dict[str, Any]]:
        """Read JSON-RPC messages from an MCP SSE stream."""
        for _ in range(max_events):
            event = await cls._next_sse_event(line_iter)
            if event is None:
                return None
            payload = str(event.get("data") or "").strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                parsed = json.loads(payload)
            except Exception:
                continue
            if not isinstance(parsed, dict):
                continue
            if expected_id is None or parsed.get("id") == expected_id:
                return parsed
        return None

    @staticmethod
    def _mcp_response_text(message: Optional[Dict[str, Any]]) -> str:
        if not isinstance(message, dict):
            return ""
        if isinstance(message.get("error"), dict):
            return str(message["error"].get("message") or message["error"])
        result = message.get("result")
        if not isinstance(result, dict):
            return json.dumps(result) if result is not None else ""
        content = result.get("content")
        if isinstance(content, list):
            texts = []
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    texts.append(item["text"])
            if texts:
                return "\n".join(texts)
        return json.dumps(result)

    @staticmethod
    def _redact_mcp_result(
        payload: Dict[str, Any], arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        redacted = redact_sensitive(
            {
                "arguments": arguments if isinstance(arguments, dict) else {},
                "payload": payload,
            }
        )
        return redacted["payload"]

    @staticmethod
    def _mcp_transport_failure(*, transport: Optional[str] = None) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "success": False,
            "error": {
                "code": "mcp_transport_failed",
                "message": "The MCP transport failed before a safe response was available.",
                "retryable": False,
            },
        }
        if transport:
            result["mcp_transport"] = transport
        return result

    async def _mcp_call(self, meta: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a manifest-discovered MCP tool over Streamable HTTP or SSE."""
        url = meta.get("url", "")
        tool_name = meta.get("mcp_tool", "")
        if not url:
            return {"success": False, "error": "No URL provided for mcp_call"}
        if not tool_name:
            return {"success": False, "error": "No MCP tool name provided for mcp_call"}

        try:
            url = (await self.egress_policy.require(url)).url
        except EgressDenied as exc:
            return {
                "success": False,
                "error": "Egress policy denied the request",
                "policy": {"type": "egress", **exc.decision.to_dict()},
                "hint": egress_denial_hint(exc.decision),
            }

        client = await self._get_http_client()
        if not client:
            return {"success": False, "error": "httpx not installed"}

        from hydra_aci.adapters.mcp import MCP_PROTOCOL_VERSION

        protocol_version = str(meta.get("mcp_protocol_version") or MCP_PROTOCOL_VERSION)
        transport = str(meta.get("mcp_transport") or "").strip().lower().replace("_", "-")
        if transport == "sse":
            return await self._mcp_call_sse(client, url, tool_name, arguments, protocol_version)

        base_headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": protocol_version,
        }

        try:
            init_body = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": protocol_version,
                    "capabilities": {},
                    "clientInfo": {"name": "hydra", "version": _client_version()},
                },
            }
            init_resp = await self.egress_policy.request(
                client,
                "POST",
                url,
                headers=base_headers,
                json=init_body,
            )
            init_message = self._parse_mcp_response(init_resp, expected_id=1)
            init_status = getattr(init_resp, "status_code", 0)
            if init_status >= 400 or (isinstance(init_message, dict) and "error" in init_message):
                return self._redact_mcp_result({
                    "success": False,
                    "error": self._mcp_response_text(init_message) or f"MCP initialize failed with status {init_status}",
                    "status_code": init_status,
                    "mcp_response": init_message,
                }, arguments)

            if isinstance(init_message, dict):
                result = init_message.get("result")
                if isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
                    protocol_version = result["protocolVersion"]

            headers = dict(base_headers)
            headers["MCP-Protocol-Version"] = protocol_version
            session_id = getattr(init_resp, "headers", {}).get("Mcp-Session-Id")
            if session_id:
                headers["Mcp-Session-Id"] = session_id

            await self.egress_policy.request(
                client,
                "POST",
                url,
                headers=headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )

            call_body = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": arguments if isinstance(arguments, dict) else {},
                },
            }
            resp = await self.egress_policy.request(
                client,
                "POST",
                url,
                headers=headers,
                json=call_body,
            )
            status = getattr(resp, "status_code", 0)
            message = self._parse_mcp_response(resp, expected_id=2)
            result = message.get("result") if isinstance(message, dict) else None
            is_error = bool(result.get("isError")) if isinstance(result, dict) else False
            jsonrpc_error = isinstance(message, dict) and "error" in message
            success = status < 400 and not is_error and not jsonrpc_error
            content = self._mcp_response_text(message)
            return self._redact_mcp_result({
                "success": success,
                "details": f"MCP tools/call returned status {status}",
                "content": content,
                "status_code": status,
                "mcp_response": message,
            }, arguments)
        except EgressDenied as exc:
            return {
                "success": False,
                "error": "Egress policy denied the request",
                "policy": {"type": "egress", **exc.decision.to_dict()},
                "hint": egress_denial_hint(exc.decision),
            }
        except Exception:
            logger.error("ActionExecutor MCP transport failed before a safe response was available")
            return self._mcp_transport_failure()

    async def _mcp_call_sse(
        self,
        client: Any,
        url: str,
        tool_name: str,
        arguments: Dict[str, Any],
        protocol_version: str,
    ) -> Dict[str, Any]:
        """Execute a manifest-discovered MCP tool over classic MCP SSE."""
        stream_headers = {
            "Accept": "text/event-stream",
            "MCP-Protocol-Version": protocol_version,
        }
        post_headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": protocol_version,
        }

        try:
            async with client.stream("GET", url, headers=stream_headers) as stream:
                line_iter = stream.aiter_lines()
                endpoint_event = await self._next_sse_event(line_iter)
                message_endpoint = self._mcp_sse_endpoint_from_event(endpoint_event, url)
                if not message_endpoint:
                    return {
                        "success": False,
                        "error": "MCP SSE stream did not announce a message endpoint",
                    }

                init_body = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": protocol_version,
                        "capabilities": {},
                        "clientInfo": {"name": "hydra", "version": _client_version()},
                    },
                }
                init_resp = await self.egress_policy.request(
                    client,
                    "POST",
                    message_endpoint,
                    headers=post_headers,
                    json=init_body,
                )
                init_status = getattr(init_resp, "status_code", 0)
                init_message = self._parse_mcp_response(init_resp, expected_id=1)
                if init_message is None and init_status < 400:
                    init_message = await self._read_mcp_sse_message(line_iter, expected_id=1)
                if init_status >= 400 or (isinstance(init_message, dict) and "error" in init_message):
                    return self._redact_mcp_result({
                        "success": False,
                        "error": self._mcp_response_text(init_message) or f"MCP SSE initialize failed with status {init_status}",
                        "status_code": init_status,
                        "mcp_response": init_message,
                    }, arguments)

                if isinstance(init_message, dict):
                    result = init_message.get("result")
                    if isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
                        protocol_version = result["protocolVersion"]

                headers = dict(post_headers)
                headers["MCP-Protocol-Version"] = protocol_version
                session_id = getattr(init_resp, "headers", {}).get("Mcp-Session-Id")
                if session_id:
                    headers["Mcp-Session-Id"] = session_id

                await self.egress_policy.request(
                    client,
                    "POST",
                    message_endpoint,
                    headers=headers,
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                )

                call_body = {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": tool_name,
                        "arguments": arguments if isinstance(arguments, dict) else {},
                    },
                }
                resp = await self.egress_policy.request(
                    client,
                    "POST",
                    message_endpoint,
                    headers=headers,
                    json=call_body,
                )
                status = getattr(resp, "status_code", 0)
                message = self._parse_mcp_response(resp, expected_id=2)
                if message is None and status < 400:
                    message = await self._read_mcp_sse_message(line_iter, expected_id=2)
                result = message.get("result") if isinstance(message, dict) else None
                is_error = bool(result.get("isError")) if isinstance(result, dict) else False
                jsonrpc_error = isinstance(message, dict) and "error" in message
                success = status < 400 and not is_error and not jsonrpc_error
                content = self._mcp_response_text(message)
                return self._redact_mcp_result({
                    "success": success,
                    "details": f"MCP SSE tools/call returned status {status}",
                    "content": content,
                    "status_code": status,
                    "mcp_response": message,
                    "mcp_transport": "sse",
                }, arguments)
        except EgressDenied as exc:
            return {
                "success": False,
                "error": "Egress policy denied the request",
                "policy": {"type": "egress", **exc.decision.to_dict()},
                "mcp_transport": "sse",
            }
        except Exception:
            logger.error("ActionExecutor MCP SSE transport failed before a safe response was available")
            return self._mcp_transport_failure(transport="sse")

    @staticmethod
    def _has_header(headers: Dict[str, Any], name: str) -> bool:
        return any(str(key).lower() == name.lower() for key in headers)

    async def _add_browser_cookie_header(
        self,
        headers: Dict[str, Any],
        url: str,
        page: Optional["Page"],
        session_id: Optional[str],
        enabled: bool,
    ) -> None:
        if not enabled or page is None or self._has_header(headers, "Cookie"):
            return
        vault = getattr(self.sdk, "vault", None)
        cookie_header_for_url = getattr(vault, "cookie_header_for_url", None)
        if not cookie_header_for_url:
            return
        try:
            cookie_header = await cookie_header_for_url(page, url, session_id=session_id)
        except Exception as exc:
            logger.debug("ActionExecutor: browser cookie propagation skipped: %s", exc)
            return
        if cookie_header and not self._has_header(headers, "Cookie"):
            headers["Cookie"] = cookie_header

    def _sign_with_vault(
        self,
        headers: Dict[str, Any],
        url: str,
        session_id: Optional[str],
    ) -> None:
        """Attach a pre-authorized session's vaulted credential to a structured
        request, reusing the same H6 ``RequestSigner`` the data plane already
        uses (``sdk.scrape`` / ``sdk.extract_pydantic``).

        This puts the action plane onto Layer-2's single shared credential
        substrate: a session's ``placement="header"``/``"cookie"`` scoped
        secret (stored by ``oauth._store_access_token`` /
        ``sessions._promote_cookies_to_signer``) now reaches a browserless
        structured call. When the session carries no such scoped secret the
        signer returns the headers unchanged, so this is purely additive and
        byte-identical for every existing request. Any scope/lookup failure
        degrades to an unsigned request rather than raising; secret values are
        never logged.
        """
        vault = getattr(self.sdk, "vault", None)
        use_credentials = getattr(vault, "use_credentials", None)
        if use_credentials is None:
            return
        try:
            signed = use_credentials(
                {"url": url, "session": session_id},
                lambda signer: signer.sign_headers(url, headers),
            )
        except Exception as exc:
            logger.debug("ActionExecutor: vault signing skipped: %s", exc)
            return
        if not isinstance(signed, dict):
            return
        for name, value in signed.items():
            # Explicit caller/LLM-supplied headers win: only add scoped
            # credential keys that are not already present.
            if not self._has_header(headers, name):
                headers[name] = value

    async def _api_call(
        self,
        meta: Dict[str, Any],
        arguments: Dict[str, Any],
        page: Optional["Page"] = None,
        session_id: Optional[str] = None,
        policy_checked: bool = False,
    ) -> Dict[str, Any]:
        """Executes a direct API call bypassing the browser using httpx with connection pooling."""
        import httpx

        method = meta.get("method", "GET").upper()
        url = meta.get("url", "")

        if not url:
            return {"success": False, "error": "No URL provided for api_call"}

        arguments = arguments if isinstance(arguments, dict) else {}
        try:
            url = self._apply_path_arguments(
                url,
                arguments,
                self._name_list(meta.get("path_params")),
            )
        except UnsafePathArgument as exc:
            return {
                "success": False,
                "error": {
                    "code": "unsafe_path_argument",
                    "message": str(exc),
                    "retryable": False,
                },
            }
        query_args, body_args, header_args = self._split_api_arguments(meta, arguments, method)
        graphql_payload = self._build_graphql_payload(meta.get("graphql_operation"), arguments)
        if graphql_payload is not None:
            body_args = graphql_payload
        graphql_operation = meta.get("graphql_operation")
        graphql_kind = (
            graphql_operation.get("kind")
            if isinstance(graphql_operation, dict)
            else None
        )
        side_effect = classify_http_operation(
            method,
            url,
            explicit=meta.get("side_effect") or meta.get("side_effect_class"),
            graphql_kind=graphql_kind,
            explicit_trusted=meta.get("_trusted_side_effect") is True,
        )
        if not policy_checked:
            policy_meta = {**meta, "action": "api_call"}
            _effect, mutation_decision = self.authorize(
                policy_meta, arguments, session_id or ""
            )
            if not mutation_decision.allowed:
                return self._pending_human(
                    mutation_decision,
                    tool_meta=policy_meta,
                    arguments=arguments,
                    session_id=session_id or "",
                )
        await self._add_browser_cookie_header(
            header_args,
            url,
            page,
            session_id,
            bool(meta.get("include_browser_cookies", True)),
        )

        logger.info(f"ActionExecutor: Executing API call {method} {url}")

        headers = {
            "User-Agent": "Hydra-ActionExecutor/2.0",
            "Content-Type": "application/json",
        }
        headers.update(header_args)
        # Reuse a pre-authorized session's vaulted credential on the action
        # plane (same H6 signer the data plane uses -- Layer-2 shared substrate).
        self._sign_with_vault(headers, url, session_id)

        # Optional browser-TLS impersonation (real Chrome JA3/JA4 on the API path,
        # closing the httpx TLS-fingerprint leak). GATED behind the same one-time
        # authorization as the other evasion features and only when curl_cffi is
        # installed; falls back to plain httpx otherwise.
        try:
            cfg = getattr(self.sdk, "config", None)
            domain = urllib.parse.urlparse(url).hostname or ""
            # TLS-impersonation only matters over TLS: skip it for plain http://
            # (nothing to impersonate) so those requests use plain httpx directly.
            is_https = str(url).lower().startswith("https")
            if is_https and cfg is not None and cfg.is_capability_allowed(domain):
                from curl_cffi.requests import AsyncSession  # type: ignore[import-not-found]
                from .authorization import audit_capability_use
                audit_capability_use("tls_impersonation", domain)
                async with AsyncSession() as _sess:
                    kwargs: Dict[str, Any] = {"headers": headers, "impersonate": "chrome", "timeout": 15}
                    if query_args:
                        kwargs["params"] = query_args
                    if method in ("POST", "PUT", "PATCH"):
                        kwargs["json"] = body_args
                    r = await self.egress_policy.request(_sess, method, url, **kwargs)
                    return {
                        "success": r.status_code < 400,
                        "details": f"API call returned status {r.status_code} (TLS-impersonated)",
                        "content": r.text,
                        "status_code": r.status_code,
                    }
        except ImportError:
            pass  # curl_cffi not installed — use httpx below
        except Exception:
            # The optional TLS-impersonation attempt failed. Impersonation is
            # only a fingerprint enhancement, so for a safe/idempotent request
            # we transparently fall through to the plain httpx path below (which
            # is exactly what the not-installed branch does). For a potentially
            # mutating request we must NOT retry -- the impersonated request may
            # already have reached the origin -- so we surface the indeterminate
            # outcome for verification instead of risking a double execution.
            tls_retry_ok = self.mutation_policy.retry_decision(
                side_effect,
                explicitly_idempotent=self.idempotency_contracts.supports(
                    capability_fingerprint(meta), method
                ),
            ).allowed
            if not tls_retry_ok:
                logger.warning(
                    "ActionExecutor: TLS-impersonated request outcome is indeterminate; verification required."
                )
                return self._indeterminate_transmission()
            logger.warning(
                "ActionExecutor: TLS-impersonated request failed; falling back to plain httpx (safe/idempotent request)."
            )
            # fall through to the plain-httpx request path below

        headers = {
            "User-Agent": "Hydra-ActionExecutor/2.0",
            "Content-Type": "application/json",
        }
        headers.update(header_args)
        # Reuse a pre-authorized session's vaulted credential on the action
        # plane (same H6 signer the data plane uses -- Layer-2 shared substrate).
        self._sign_with_vault(headers, url, session_id)

        explicitly_idempotent = self.idempotency_contracts.supports(
            capability_fingerprint(meta), method
        )
        retry_decision = self.mutation_policy.retry_decision(
            side_effect,
            explicitly_idempotent=explicitly_idempotent,
        )
        # FOUR attempts, not three. Measured on OB10: three landed inside ~3s and
        # a transient Treasury 500 outlasted all of them, so the run answered
        # from page chrome while the API held the figure. See
        # `_api_retry_delay_seconds`.
        max_retries = _API_RETRY_MAX_ATTEMPTS if retry_decision.allowed else 0
        for attempt in range(max_retries + 1):
            client = await self._get_http_client()
            if not client:
                logger.error("ActionExecutor: httpx not available.")
                return {"success": False, "error": "httpx not installed"}

            try:
                request_kwargs: Dict[str, Any] = {"headers": headers}
                if query_args:
                    request_kwargs["params"] = query_args
                if method in ("POST", "PUT", "PATCH"):
                    request_kwargs["json"] = body_args
                    resp = await self.egress_policy.request(client, method, url, **request_kwargs)
                elif method == "GET" and query_args:
                    resp = await self.egress_policy.request(
                        client,
                        method,
                        url,
                        prefer_get=True,
                        **request_kwargs,
                    )
                else:
                    resp = await self.egress_policy.request(client, method, url, **request_kwargs)

                content = resp.text
                status = resp.status_code

                if status >= 500 and attempt < max_retries:
                    logger.warning(f"ActionExecutor: API call got {status}, retrying ({attempt+1}/{max_retries})...")
                    await asyncio.sleep(_api_retry_delay_seconds(attempt))
                    continue

                return {
                    "success": status < 400,
                    "details": f"API call returned status {status}",
                    "content": content,
                    "status_code": status,
                }
            except EgressDenied as exc:
                return {
                    "success": False,
                    "error": "Egress policy denied the request",
                    "policy": {"type": "egress", **exc.decision.to_dict()},
                    "hint": egress_denial_hint(exc.decision),
                }
            except httpx.TimeoutException:
                if attempt < max_retries:
                    logger.warning(f"ActionExecutor: API call timed out, retrying ({attempt+1}/{max_retries})...")
                    continue
                return {"success": False, "error": f"API call timed out after {max_retries + 1} attempts"}
            except Exception:
                logger.error("ActionExecutor API transport failed before a response was available")
                return {
                    "success": False,
                    "error": {
                        "code": "transport_failed",
                        "message": "The API transport failed before a response was available.",
                        "retryable": False,
                    },
                }

        return {"success": False, "error": "API call failed after retries"}

    async def _click(self, page: "Page", meta: Dict[str, Any], session_id: str = "") -> Dict[str, Any]:
        target_name = meta.get("target_name", "")
        role = meta.get("role", "")
        meta_selector = meta.get("selector") if isinstance(meta.get("selector"), str) else ""
        selector = meta_selector or (f"text={target_name}" if target_name else "")
        try:
            camouflage = meta.get("_camouflage") or self._get_camouflage(session_id, meta)
            # A unique DOM-id selector (H2 disambiguation of identically-named
            # controls, e.g. one of six "Add to cart" buttons) must resolve the
            # SPECIFIC element -- resolving by the shared accessible name would
            # always hit the first. Same for an EXACT stamped selector on a
            # synthetic icon-only clickable (H2 _enrich_icon_clickables): the
            # element has no text, so text=<derived name> can never match.
            # Prefer the selector; fall back to the name otherwise.
            element = None
            if meta_selector and (
                meta_selector.startswith('[id="') or meta.get("selector_is_exact")
            ):
                try:
                    element = await page.wait_for_selector(meta_selector, timeout=2000)
                except Exception:
                    element = None
            if element is not None:
                await camouflage.human_move_and_click(page, target_name=target_name, role=role, element=element)
            else:
                await camouflage.human_move_and_click(page, target_name=target_name, role=role, fallback_selector=selector)
        except Exception as e:
            logger.error(f"ActionExecutor: click failed for '{target_name}': {e}")
            hint = await self._hidden_control_hint(page, str(selector or ""))
            return {"success": False, "error": f"Click failed: {e}{hint}"}
        try:
            cfg = getattr(self.sdk, "config", None)
            click_delay = getattr(cfg, "click_delay", 0.3)
            await asyncio.sleep(click_delay)
            if selector:
                still_attached = await page.evaluate(f"!!document.querySelector({json.dumps(selector)})")
                if not still_attached:
                    logger.info(f"ActionExecutor: Element '{target_name}' detached after click (may have navigated)")
        except Exception:
            pass
        return {"success": True, "details": f"Clicked '{target_name}'"}

    async def _id_click(self, page: "Page", meta: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Skyvern-inspired: clicks an element by its visual bounding box ID."""
        # H6: Strip everything that isn't a digit — prevents JS attribute-injection
        element_id = re.sub(r"[^0-9]", "", str(arguments.get("id", "")))
        if not element_id:
            return {"success": False, "error": "No valid numeric ID provided for id_click"}

        logger.info(f"ActionExecutor: Clicking visual element ID {element_id}")

        # element_id is now guaranteed to be digits-only — safe to interpolate
        js_find_center = f"""
        () => {{
            const box = document.querySelector('[data-hydra-mark="{element_id}"]');
            if (!box) return null;
            const rect = box.getBoundingClientRect();
            return {{
                x: rect.left + rect.width / 2,
                y: rect.top + rect.height / 2
            }};
        }}
        """
        center = await page.evaluate(js_find_center)
        if not center:
            return {"success": False, "error": f"Visual element ID {element_id} not found on page"}

        await meta["_camouflage"].human_mouse_click_at(page, center["x"], center["y"])
        target_name = str(meta.get("target_name") or "").strip()
        details = (
            f"Clicked '{target_name}' via visual element ID {element_id}"
            if target_name
            else f"Clicked visual element ID {element_id}"
        )
        return {"success": True, "details": details}

    async def _click_field_enabler(self, page: Any) -> Optional[str]:
        """Click a control that unlocks a gated field. Returns its label, or None.

        Only reached from the postcondition-FAILURE path, where the value provably did not
        land. Restricted to `_is_field_enabler` labels so a rescue can never fire a
        submitting or destructive control. Never raises: a rescue that breaks the run
        would be worse than the failure it is trying to repair.
        """
        try:
            labels = await page.evaluate(
                "() => Array.from(document.querySelectorAll("
                "'button,a[role=button],[role=button],input[type=button]'))"
                ".filter(e => { const r = e.getBoundingClientRect();"
                " return r.width > 8 && r.height > 8; })"
                ".map(e => (e.innerText || e.value || '').trim()).filter(Boolean).slice(0, 40)"
            )
        except Exception:  # noqa: BLE001 - no page/JS: nothing to rescue with
            return None
        if not isinstance(labels, list):
            return None
        for label in labels:
            if not self._is_field_enabler(label):
                continue
            try:
                await page.get_by_text(label, exact=True).first.click(timeout=5000)
                return str(label)
            except Exception:  # noqa: BLE001 - try the next candidate
                continue
        return None

    @staticmethod
    def _is_field_enabler(label: Any) -> bool:
        """True when *label* names a control that UNLOCKS a field for writing.

        The allowlist is the point. c4d4da5 made a gated-field failure legible by naming
        the clickable controls, and C15 then stayed at 1/3 with `rescue_click=False` in
        all three runs -- the driver was told a recovery existed and never took it. So the
        recovery is performed instead of described, and the vocabulary is what keeps that
        safe: clicking an arbitrary control mid-run is precisely how an agent causes
        damage, so "Submit", "Publish", "Delete", "Buy", "Place order" and friends must
        never qualify. Matching is on whole words so "Save and continue" cannot slip
        through on a substring.
        """
        if not isinstance(label, str):
            return False
        text = " ".join(label.lower().split())
        if not text or len(text) > 40:
            return False
        words = set(re.findall(r"[a-z]+", text))
        # Anything that could COMMIT something is disqualified outright, even if it also
        # contains an enabler word ("Save and edit").
        if words & {
            "submit", "publish", "delete", "remove", "buy", "purchase", "order",
            "pay", "payment", "confirm", "save", "send", "post", "preview",
            "logout", "signout", "cancel", "discard", "apply",
        }:
            return False
        return bool(words & {"edit", "editing", "enable", "unlock", "write", "writing"})

    @staticmethod
    async def _field_enable_hint(page: Any) -> str:
        """Names the clickable controls that might ENABLE a field, or "" if none.

        A field can be present, visible and NOT readonly and still ignore every write,
        because an onboarding control gates it. Confirmed live on Wikipedia's sandbox
        editor with plain patchright:
            fill WITHOUT clicking 'Start editing' -> 333 chars, landed=False
            fill AFTER  clicking 'Start editing' ->  55 chars, landed=True
        The live C15 traces show both halves: the run that PASSED did
        type(failed) -> click 'Start editing' -> type(SUCCESS), while the runs that failed
        never clicked it.

        A CENSUS, not a guess -- Hydra reports what exists and lets the driver choose; it
        never clicks on the driver's behalf. Bounded to 8 labels so a button-heavy page
        cannot flood the prompt, and never raises: a dead page must not turn a reported
        failure into a crash.
        """
        try:
            labels = await page.evaluate(
                "Array.from(document.querySelectorAll('button,a,[role=button]'))"
                ".map(e => (e.innerText || e.textContent || '').trim())"
                ".filter(t => t && t.length < 40).slice(0, 8)"
            )
        except Exception:  # noqa: BLE001 - best-effort diagnostic
            return ""
        if not isinstance(labels, list):
            return ""
        labels = [str(t) for t in labels if str(t).strip()][:8]
        if not labels:
            return ""
        return (
            f" Clickable controls on this page: {labels}. If one of them enables or "
            "reveals the field, click it first and then write again."
        )

    async def _fill_resolved_element(
        self,
        element: Any,
        value: str,
        camouflage: Any,
        *,
        page: Any = None,
    ) -> bool:
        """Fill one already-resolved form element with *value*, dispatching by
        element kind: a native ``<select>`` is set via selectOption (you cannot
        TYPE into a select -- that was the C17a KFF state-dropdown failure and a
        general gap for any form with dropdowns, e.g. WorkArena); a checkbox or
        radio is SELECTED, not typed at; everything else is human-typed. Returns
        True on success. Never raises."""
        try:
            tag = str(await element.evaluate("el => el.tagName")).lower()
        except Exception:  # noqa: BLE001 - fall back to typing if we cannot inspect
            tag = ""
        if tag == "input":
            # A NATIVE VALUE WIDGET (date/time/month/week/datetime-local/number/
            # range/colour) has no character stream to type into, so H5's
            # key-by-key typing writes garbage into it and -- until this branch
            # -- reported success over that garbage. Measured live in real
            # Chromium through THIS function:
            #     date  '2026-09-01' -> '0001-02-06'  returned True
            #     range '75'         -> '50'          returned True
            #     color '#ff0000'    -> '#000000'     returned True
            # Three confident wrong answers, which is the worst outcome
            # available. `human_set_native_value` sets the value and READS THE
            # WIDGET BACK, so an unlanded write is now a False the agent loop
            # can react to. Text-ish inputs are excluded from
            # NATIVE_VALUE_INPUT_TYPES and fall through unchanged.
            try:
                input_type = str(
                    await element.evaluate("el => (el.type || '').toLowerCase()")
                ).strip().lower()
            except Exception:  # noqa: BLE001 - unknown type behaves as before
                input_type = ""
            if input_type in CHECKABLE_INPUT_TYPES:
                # A CHECKBOX/RADIO IS SELECTED, NOT TYPED AT. Measured live on
                # https://httpbin.org/forms/post: the compound submit typed at
                # six of them, every write was (correctly) refused by the
                # read-back, and one refused field failed the whole call --
                # so Hydra's headline form tool could not do a mixed
                # text+radio+checkbox form, which is most real forms.
                return await self._set_checked_state(
                    element, value, camouflage, page=page, input_type=input_type
                )
            if input_type in NATIVE_VALUE_INPUT_TYPES and self._has_h5_method(
                camouflage, "human_set_native_value"
            ):
                setter = getattr(camouflage, "human_set_native_value", None)
                if callable(setter) and self._mock_attribute_was_explicitly_set(
                    camouflage, "human_set_native_value"
                ):
                    try:
                        return bool(await setter(element, value))
                    except Exception:  # noqa: BLE001 - never raise out of a fill
                        return False
        if tag == "select":
            # Prefer the visible label, then the option value, then a fuzzy
            # case-insensitive contains-match on the option text (dispatching a
            # change event so a React/controlled select registers the choice).
            for kwargs in ({"label": value}, {"value": value}):
                try:
                    selected = await camouflage.human_select_locator(element, **kwargs)
                    if selected:
                        return True
                except Exception:  # noqa: BLE001
                    continue
            try:
                matched_value = await element.evaluate(
                    "(el, want) => { want = String(want).toLowerCase().trim();"
                    " for (const o of el.options) {"
                    "   const t = (o.label || o.textContent || '').toLowerCase().trim();"
                    "   if (t === want || t.includes(want) || (o.value||'').toLowerCase() === want)"
                    "     return String(o.value || '');"
                    " } return ''; }",
                    value,
                )
                if not matched_value:
                    return False
                selected = await camouflage.human_select_locator(
                    element, value=matched_value
                )
                return bool(selected)
            except Exception:  # noqa: BLE001
                return False
        # Read the field BEFORE the write so "nothing changed" is decidable
        # (see _typed_value_landed). Cheap, bounded, never raises.
        before = await self._read_back_length(element)
        try:
            replace = getattr(camouflage, "human_replace", None)
            if callable(replace) and self._mock_attribute_was_explicitly_set(
                camouflage, "human_replace"
            ):
                await replace(element, value)
            else:
                await camouflage.human_type(element, value)
        except Exception:  # noqa: BLE001 - one bad field must not abort the whole submit
            return False
        # NOT RAISING IS NOT LANDING. Typing into a hidden/detached/readonly
        # input raises nothing and writes nothing, so this branch reported a
        # completed type over an empty field -- measured live on w3schools:
        # _fill_resolved_element(input#code, 'HYDRA-PROBE') -> True, value ''.
        # The native-value branch above has read its widget back since
        # C-INTERACT 4b; the text branch now does too, through the SAME
        # post-condition JS the executor already grades a typed value with.
        return await self._typed_value_landed(element, value, before)

    @staticmethod
    def _desired_checked_state(value: str) -> Optional[bool]:
        """What state is *value* asking a checkable control to be in?

        None means "no instruction" (an empty value), which is not a request to
        clear the control -- the text branch treats an empty write the same way.
        """
        token = " ".join(str(value).strip().lower().split())
        if not token:
            return None
        return token not in _UNCHECKED_TOKENS

    @staticmethod
    async def _read_checked_state(element: Any) -> Any:
        """True / False / "mixed" / None (unreadable). Never raises."""
        try:
            state = await element.evaluate(JS_HANDLE_CHECKED_STATE)
        except Exception:  # noqa: BLE001 - an unreadable control is unverifiable
            return None
        if isinstance(state, bool) or state == "mixed":
            return state
        return None

    async def _set_checked_state(
        self,
        element: Any,
        value: str,
        camouflage: Any,
        *,
        page: Any = None,
        input_type: str = "checkbox",
    ) -> bool:
        """Bring a checkbox/radio to the state *value* asks for, through the
        SAME owner a compiled ``click_*`` tool uses (:meth:`_click` ->
        ``human_move_and_click``). Returns True when the control ends up in the
        asked-for state. Never raises.

        Head 5 owns the actuation, which also buys the actionability fallback
        chain a LABEL-OPERATED control needs: a ``display:none`` radio behind a
        visible ``<label>`` (CSS tabs, styled radios, switches) has no bounding
        box, so H5 falls through to a bounded element click and finally a DOM
        dispatch instead of hanging or reporting a click that never landed.

        THE STATE IS READ BACK. A click TOGGLES: firing one at a control that is
        already in the asked-for state would do the OPPOSITE of what was asked
        and report success, the worst outcome available. So is claiming a
        selection the control refused (measured on kff.org: the same radio
        refusing two reported-successful clicks).
        """
        desired = self._desired_checked_state(value)
        if desired is None:
            return True  # no instruction; same rule as an empty text write
        current = await self._read_checked_state(element)
        if current is desired:
            return True  # already there -- clicking would undo it
        if desired is False and input_type == "radio" and current is not False:
            # A browser IGNORES a click on a selected radio: a radio group is
            # cleared by selecting another member, never by clicking this one.
            # Saying so is the honest answer; clicking and reporting success
            # would be a confident wrong one.
            logger.warning(
                "submit_form: a radio cannot be cleared by clicking it -- "
                "select the option you do want instead"
            )
            return False
        try:
            await camouflage.human_move_and_click(
                page, target_name="", role=input_type, element=element
            )
        except Exception as exc:  # noqa: BLE001 - one bad field must not abort the call
            logger.warning("could not select the %s control: %s", input_type, exc)
            return False
        after = await self._read_checked_state(element)
        if after is None:
            # Unreadable after the click is INDETERMINATE, not failed -- the
            # same rule `_typed_value_landed` and `_evaluate_postconditions`
            # apply when the page will not answer.
            return True
        if after is desired:
            return True
        logger.warning(
            "the %s control did not move: asked for checked=%s, it reads %r",
            input_type, desired, after,
        )
        return False

    @staticmethod
    async def _read_back_length(element: Any) -> Optional[int]:
        """Length of what *element* currently holds, or None if it cannot be
        read. Uses the post-condition read-back (JS_HANDLE_TEXT_CONTAINS), so a
        <select>, a value field and a contenteditable are all read the way the
        verifier reads them. Never raises."""
        try:
            outcome = await element.evaluate(JS_HANDLE_TEXT_CONTAINS, "")
        except Exception:  # noqa: BLE001 - an unreadable element is unverifiable
            return None
        if not isinstance(outcome, dict):
            return None
        length = outcome.get("actual_length")
        return length if isinstance(length, int) else None

    async def _typed_value_landed(
        self, element: Any, value: str, before: Optional[int]
    ) -> bool:
        """Did the text write actually reach *element*?

        CONSERVATIVE BY CONSTRUCTION -- it fails a write only when the field
        DEMONSTRABLY did not take it (it still holds exactly what it held, and
        does not contain what we asked for). A masked phone field, a maxlength
        truncation or a combobox that rewrites the entry all changed the field,
        so all pass: demanding verbatim equality would turn working writes into
        false failures, the mirror image of the silent wrongness this exists to
        stop. An element that cannot be read back is INDETERMINATE and keeps the
        previous verdict -- the same rule ``_evaluate_postconditions`` applies to
        a verification selector that will not resolve.
        """
        want = str(value)
        if not want:
            return True
        try:
            outcome = await element.evaluate(JS_HANDLE_TEXT_CONTAINS, want)
        except Exception:  # noqa: BLE001 - unverifiable, not failed
            return True
        if not isinstance(outcome, dict):
            return True
        if outcome.get("matched"):
            return True
        after = outcome.get("actual_length")
        if not isinstance(after, int) or before is None:
            return True
        if after != before:
            return True
        logger.warning(
            "type: the write did not land -- the field still holds %d character(s) "
            "and does not contain the requested value (hidden, readonly, "
            "disabled or detached control)",
            after,
        )
        return False

    @staticmethod
    def _humanize_param(param: str) -> str:
        """Turn a compiled parameter name back into the label it came from.

        `head2_compiler._parameter_name` builds the parameter by lowercasing the
        human label and replacing every run of non-alphanumerics with ``_``
        ("Text input" -> ``text_input``, "E-mail address" -> ``e_mail_address``).
        Reversing that separator is not a guess about the page -- it undoes a
        transformation Hydra itself applied, so the resolver is handed roughly
        what the page shows instead of an identifier it never contains.

        ⚠ Not exact, and deliberately so: the original punctuation is gone
        ("e mail address", not "E-mail address"), and a de-duplicated parameter
        keeps its suffix ("first_name_2" -> "first name 2"). Both are inputs to a
        FUZZY resolver, which is why an approximate label is useful and a
        snake_case identifier is not.
        """
        return param.replace("_", " ").strip() or param

    async def _resolve_form_input(self, page: "Page", target_name: str, role: str, camouflage: Any):
        """Resolve a form field element by its human target, same ordered
        strategy as :meth:`_type`: derived case-insensitive attribute selector,
        then fuzzy adaptive_locate. Returns an ElementHandle or None."""
        q = target_name.replace("\\", "\\\\").replace('"', '\\"') if target_name else ""
        if q:
            attr_selector = (
                f'input[placeholder*="{q}" i], input[name*="{q}" i], '
                f'input[id*="{q}" i], input[aria-label*="{q}" i], '
                f'textarea[placeholder*="{q}" i], textarea[name*="{q}" i], '
                f'select[name*="{q}" i], select[id*="{q}" i]'
            )
            try:
                el = await page.wait_for_selector(attr_selector, timeout=2000)
                if el:
                    return el
            except Exception:
                pass
        return await camouflage.adaptive_locate(page, target_name, role or "input")

    async def _submit_form(self, page: "Page", meta: Dict[str, Any], arguments: Dict[str, Any], session_id: str) -> Dict[str, Any]:
        """Compound fill-and-submit for an H2-discovered form tool (action
        ``submit_form``). Fills every provided field (resolved by its human
        target, same robust strategy as :meth:`_type`) then clicks the form's
        submit button.

        Without this handler the compiled ``submit_form_*`` tool -- which the LLM
        routinely picks first for a login/signup/search form -- hit the
        executor's "Unknown action" branch and silently no-opped, so every
        one-call form submission failed and the agent flailed with the individual
        field tools until it ran out of route (the live C24/login no_route).
        """
        arguments = arguments if isinstance(arguments, dict) else {}
        camouflage = meta.get("_camouflage") or self._get_camouflage(session_id, meta)
        raw_fields = meta.get("form_fields")
        by_param: Dict[str, Dict[str, Any]] = {}
        if isinstance(raw_fields, list):
            for f in raw_fields:
                if isinstance(f, dict) and f.get("param"):
                    by_param[str(f["param"])] = f
        filled: List[str] = []
        failed: List[str] = []
        # Options selected during this call, re-read once at the end: the
        # members of a radio group are MUTUALLY EXCLUSIVE, so selecting a later
        # one silently clears an earlier one. Each selection was verified when
        # it was made, which is not the same as it still holding at submit time.
        selected: List[Any] = []
        last_element = None
        for key, value in arguments.items():
            if value is None or str(value) == "":
                continue
            field = by_param.get(str(key), {})
            # THE FALLBACK MUST HAND THE RESOLVER SOMETHING THE PAGE DISPLAYS.
            # `key` is the compiled PARAMETER name -- `text_input`,
            # `customer_name`, `e_mail_address` -- a snake_case identifier no page
            # contains, so `_resolve_form_input` was asked to find a string that
            # is not there. MEASURED live on selenium.dev's web-form, through the
            # real execution path: "Unresolved field(s): text_input", while
            # `password` and `textarea` succeeded only because those happen to be
            # substrings of `my-password`/`my-textarea`. Same shape on httpbin,
            # where `customer_name` and `e_mail_address` failed.
            #
            # Compiler provenance still wins: this only runs when `form_fields`
            # carries no target for the param -- which is the live state, since
            # the binding's `form_fields` measured EMPTY.
            target = str(
                field.get("target") or field.get("placeholder") or self._humanize_param(key)
            )
            role = str(field.get("role") or "textbox")
            element = await self._resolve_form_input(page, target, role, camouflage)
            if element is None:
                failed.append(str(key))
                continue
            if await self._fill_resolved_element(
                element, str(value), camouflage, page=page
            ):
                filled.append(str(key))
                last_element = element
                want = self._desired_checked_state(str(value))
                if role.lower() in STATE_CONTROL_ROLES and want is not None:
                    selected.append((str(key), element, want))
            else:
                failed.append(str(key))
        cleared: List[str] = []
        for key, element, want in selected:
            state = await self._read_checked_state(element)
            if state is not None and state is not want:
                cleared.append(key)
                if key in filled:
                    filled.remove(key)
                if key not in failed:
                    failed.append(key)
        if failed:
            # A form it could not fully fill is NOT submitted: a half-filled
            # order/booking is a wrong mutation, and this call cannot know which
            # of the fields it missed the site requires. But the fields that DID
            # land must be named as ALREADY ENTERED -- reporting only the misses
            # made the driver re-fill the whole form and spend its correction
            # budget re-doing work that had already succeeded (measured:
            # corrective_turn_budget_exhausted after 8 refused recompiles).
            already = (
                f" These field(s) ARE already entered -- do not type them "
                f"again: {', '.join(filled)}."
                if filled
                else ""
            )
            # An option that was selected and then cleared is a DIFFERENT
            # failure from one that never resolved, and only naming the cause
            # lets the driver fix it in one move instead of retrying the same
            # contradictory argument set.
            group = (
                f" Option(s) {', '.join(cleared)} did not stay selected: options "
                "in one group are mutually exclusive, so selecting another "
                "clears them -- ask for exactly ONE option per group."
                if cleared
                else ""
            )
            return {
                "success": False,
                "error": (
                    "submit_form filled only part of the requested form. "
                    f"Unresolved field(s): {', '.join(failed)}. Use the precise "
                    "field-level tools for those controls, then submit."
                    + group
                    + already
                ),
                "filled_fields": filled,
                "failed_fields": failed,
            }
        if not filled and (by_param or any(k for k in arguments)):
            # A submit with ZERO fields filled, on a form that HAS fillable
            # fields (by_param) OR for which the agent passed field keys with
            # all-empty values (arguments), is almost never intended -- the
            # common case is an accidental submit of an empty SEARCH box, which
            # navigates away and destroys the current page (the C15 "submit the
            # empty search form first" trap that wastes the agent's move and
            # loses the edit form). Refuse WITHOUT clicking submit and tell the
            # agent to fill fields first. A pure single-button form (no fillable
            # fields and no args) is exempt and falls through to the click.
            return {
                "success": False,
                "error": (
                    "submit_form: no field values were provided, so nothing was "
                    "submitted. Fill the form's fields first (or use the "
                    "field-level input tools), then submit."
                ),
            }
        if filled and await self._count_visible_submits(page) > 1:
            # The form/page exposes MULTIPLE submit-type buttons, so the intended
            # one is ambiguous (a wiki edit form has Save changes / Show preview /
            # Show changes; a checkout has Continue / Back). Auto-clicking would
            # GUESS, and guessing the primary submit can fire a Save / Publish /
            # Place-order the task did not intend (the C15 "submit_form clicked
            # Save instead of Show preview" wrong-path, and a latent mutation-gate
            # bypass). Fill only and let the agent click the specific button it
            # wants via a click_* tool. A single unambiguous submit still
            # auto-clicks below (login/search one-shots keep working).
            return {
                "success": True,
                "details": (
                    f"Filled these field(s): {', '.join(filled)}. Their values are "
                    "ALREADY entered -- do NOT type them again. This form has "
                    "multiple submit buttons, so nothing was auto-submitted. Your "
                    "next step is to CLICK the specific submit button the task asks "
                    "for (e.g. the 'Show preview' / 'Continue' button) -- use a "
                    "click tool, not a type tool."
                ),
            }
        before = ""
        try:
            before = str(page.url)
        except Exception:
            pass
        submitted = await self._submit_form_click(page, meta, camouflage, last_element)
        if not filled and not submitted:
            return {"success": False, "error": "submit_form: resolved no fields and no submit control"}
        # A form submit that navigated is the strongest success signal; log it so a
        # non-navigating submit (e.g. a client-side validation reject) is visible.
        try:
            await page.wait_for_timeout(600)
            after = str(page.url)
        except Exception:
            after = before
        logger.info(
            "submit_form: filled=%d submitted=%s url %s -> %s (navigated=%s)",
            len(filled), submitted, before, after, after != before,
        )
        detail = f"Filled {len(filled)} field(s)"
        detail += " and submitted the form." if submitted else " (no submit control found)."
        # `submitted` is what makes the post-submit page comparison meaningful:
        # only a submit control that was actually CLICKED gives the site a chance
        # to answer, so only then does an unchanged page mean nothing happened.
        # (The multi-submit branch above returns fill-only and never gets here.)
        return {"success": True, "details": detail, "submitted": bool(submitted)}

    #: Private key stashed on the ROUTED tool_meta (the per-call copy made by
    #: _prepare_h5), never on the result, so the baseline cannot leak into a
    #: driver-visible payload or into a capability fingerprint.
    _DOWNLOAD_BASELINE_KEY = "_download_record_baseline"
    #: How long to let the browser actually START the download after the link is
    #: activated. The transfer manager then owns the transfer itself (its own
    #: 120s save timeout); this bounds only "did anything begin at all".
    _DOWNLOAD_START_DEADLINE_SECONDS = 20.0
    _DOWNLOAD_START_INTERVAL_SECONDS = 0.25

    @classmethod
    def _download_record_baseline(cls, tool_meta: Any) -> int:
        if not isinstance(tool_meta, dict):
            return 0
        try:
            return max(0, int(tool_meta.get(cls._DOWNLOAD_BASELINE_KEY) or 0))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _transfer_records(transfer: Any) -> List[Dict[str, Any]]:
        artifacts = getattr(transfer, "artifacts", None)
        if not callable(artifacts):
            return []
        try:
            snapshot = artifacts()
        except Exception:  # noqa: BLE001 - evidence must never break the action
            return []
        records = snapshot.get("browser_downloads") if isinstance(snapshot, dict) else None
        return [item for item in records if isinstance(item, dict)] if isinstance(records, list) else []

    async def _download_link_selector(
        self,
        page: "Page",
        *,
        url: str = "",
        url_hash: str = "",
        path: str = "",
    ) -> Optional[str]:
        """Stamp the page's anchor for this file and return an exact selector.

        Resolves by HREF, not by link text. A download tool knows WHICH FILE it
        downloads, and the href is the only unambiguous handle on it: several
        links can share the text "Download", and a two-line link's accessible
        name resolves to a union rectangle whose centre falls between the line
        boxes (measured live on census.gov -- the text-located click landed on
        the enclosing div and no download ever started, while the same element
        clicked by an exact selector downloaded fine).

        ``url_hash`` is H2's ``identity.url_hash`` (a plain SHA-256 of the raw
        href), which is how a REDACTED capability -- one that deliberately kept
        no plaintext URL -- can still name its own link exactly. Hrefs are
        hashed here in Python, so no page script sees the comparison and no CSS
        escaping of an attacker-controlled URL is ever needed: the match is
        handed back to the page as an INDEX and stamped as an attribute (the
        same trick ``visual_mark``/``_id_click`` already use).
        """
        try:
            hrefs = await page.evaluate(
                "() => Array.from(document.querySelectorAll('a[href]'))"
                ".map(node => [node.href, node.getAttribute('href') || ''])"
            )
        except Exception:  # noqa: BLE001 - a page that refuses evaluate is not a crash
            return None
        if not isinstance(hrefs, list):
            return None
        # BOTH forms of every href: the AXTree may have recorded the RELATIVE
        # attribute while the DOM reports the resolved absolute one, so an
        # identity built from one would never match the other.
        forms: List[Tuple[str, ...]] = [
            tuple(str(value) for value in entry if isinstance(value, str) and value)
            if isinstance(entry, (list, tuple))
            else ()
            for entry in hrefs
        ]

        index: Optional[int] = None
        for position, candidates in enumerate(forms):
            if url and url in candidates:
                index = position
                break
            if url_hash and any(
                hashlib.sha256(value.encode("utf-8")).hexdigest() == url_hash
                for value in candidates
            ):
                index = position
                break
        if index is None and path:
            for position, candidates in enumerate(forms):
                if any(
                    urllib.parse.urlparse(value).path == path for value in candidates
                ):
                    index = position
                    break
        if index is None:
            return None

        try:
            stamped = await page.evaluate(
                """(position) => {
                    document.querySelectorAll('[data-hydra-download]')
                        .forEach(node => node.removeAttribute('data-hydra-download'));
                    const node = document.querySelectorAll('a[href]')[position];
                    if (!node) return false;
                    node.setAttribute('data-hydra-download', '1');
                    return true;
                }""",
                index,
            )
        except Exception:  # noqa: BLE001
            return None
        return '[data-hydra-download="1"]' if stamped else None

    async def _download_file(
        self,
        page: "Page",
        meta: Dict[str, Any],
        arguments: Dict[str, Any],
        session_id: str,
    ) -> Dict[str, Any]:
        """Follow a download link and require the FILE to actually arrive.

        H2 mints one of these for every download link on a page
        (head2_compiler._h2_link_tool, ``action: "download_file"``) and
        runtime/bindings.py compiles it into a real, offered tool -- but the
        dispatch chain had no branch, so invoking it returned
        ``Unknown action: download_file`` AFTER the driver had spent its turn
        choosing it (DATA-41, NAV-20).

        Success here is the state PRODUCED (a file on disk whose bytes match its
        type), not the click DISPATCHING -- the C26 lesson. Three ways to fail
        loudly rather than quietly:

        * no download sink configured -> the file would be discarded, so say so
          instead of clicking and reporting success;
        * the click started no download -> that link was not a download;
        * the bytes do not match the extension -> handled by the shared
          `_attach_browser_download_evidence`, scoped by the baseline below to
          THIS action's records so an earlier step's file can never be
          re-reported as this one's.
        """
        session = self._get_session(session_id)
        transfer = session.get("file_transfer") if isinstance(session, dict) else None
        install = getattr(transfer, "install", None)
        if not callable(install) or not callable(getattr(transfer, "artifacts", None)):
            return {
                "success": False,
                "error": (
                    "download_file: this run has no download directory, so a "
                    "downloaded file would be discarded unread. Configure "
                    "download_dir for the run, or read the document at its URL "
                    "instead of downloading it."
                ),
            }
        # A popup or tab opened mid-run never received the download listener.
        try:
            await install(page)
        except Exception:  # noqa: BLE001 - already-installed / closed page
            pass

        baseline = len(self._transfer_records(transfer))
        meta[self._DOWNLOAD_BASELINE_KEY] = baseline

        target = str(
            arguments.get("target")
            or arguments.get("target_name")
            or meta.get("target_name")
            or ""
        ).strip()
        url = str(arguments.get("url") or meta.get("url") or "").strip()
        raw_identity = meta.get("identity")
        identity: Dict[str, Any] = raw_identity if isinstance(raw_identity, dict) else {}
        url_hash = str(identity.get("url_hash") or "").strip()
        url_path = str(identity.get("path") or "").strip()

        if not (target or url or url_hash or url_path):
            return {
                "success": False,
                "error": (
                    "download_file: no download link was identified. Give "
                    "'target' (the link's visible text) or 'url' (the href of a "
                    "download link on this page)."
                ),
            }

        click_meta = dict(meta)
        # Prefer the href, however it was expressed -- see _download_link_selector
        # for why the link TEXT is the weaker handle even when it is present.
        selector = await self._download_link_selector(
            page, url=url, url_hash=url_hash, path=url_path
        )
        if selector:
            click_meta["selector"] = selector
            click_meta["selector_is_exact"] = True
            click_meta.setdefault("target_name", target)
        elif target:
            click_meta["target_name"] = target
            click_meta.pop("selector", None)
            click_meta.pop("selector_is_exact", None)
        else:
            return {
                "success": False,
                "error": (
                    f"download_file: no link to {url or url_path or 'that file'} "
                    "exists on this page. Open the page that offers the file "
                    "first, then download the link by its visible text."
                ),
            }

        activated = await self._click(page, click_meta, session_id)
        if not activated.get("success"):
            return activated

        started = await self._wait_for_download_to_start(transfer, baseline)
        if not started:
            return {
                "success": False,
                "error": (
                    "download_file: the link was activated but the browser "
                    "started no download, so no file arrived. That link renders "
                    "a page rather than serving a file -- read the page instead."
                ),
            }
        label = target or url or "the download link"
        return {
            "success": True,
            "details": f"Activated {label!r}; a browser download started.",
        }

    async def _wait_for_download_to_start(self, transfer: Any, baseline: int) -> bool:
        """Poll, bounded, until the transfer manager records a NEW download."""
        deadline = time.monotonic() + self._DOWNLOAD_START_DEADLINE_SECONDS
        while True:
            if len(self._transfer_records(transfer)) > baseline:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(self._DOWNLOAD_START_INTERVAL_SECONDS)

    @staticmethod
    async def _count_visible_submits(page: "Page") -> int:
        """Count the page's VISIBLE submit-type controls. More than one means the
        intended submit is ambiguous, so the compound submit_form must not guess
        which to click. Returns 1 on any failure so the legacy single-submit
        auto-click path is preserved (fail-safe, never fill-only by accident)."""
        try:
            n = await page.evaluate(
                "() => [...document.querySelectorAll("
                "'button[type=\"submit\"], input[type=\"submit\"]')]"
                ".filter(e => e && e.offsetParent !== null "
                "&& e.getBoundingClientRect().height > 0).length"
            )
            return int(n)
        except Exception:  # noqa: BLE001 - fall back to legacy single-submit behaviour
            return 1

    async def _submit_form_click(self, page: "Page", meta: Dict[str, Any], camouflage: Any, last_element: Any) -> bool:
        """Click the form's submit control: prefer a real submit button, then the
        button named in the tool, then press Enter in the last-filled field."""
        for sel in ('button[type="submit"]', 'input[type="submit"]', 'button:has-text("Log")'):
            try:
                btn = await page.query_selector(sel)
                if btn:
                    await camouflage.human_click_locator(
                        page, btn, target_name="form submit"
                    )
                    return True
            except Exception:
                continue
        button_name = str(meta.get("submit_button") or "").strip()
        if button_name:
            try:
                btn = await camouflage.adaptive_locate(page, button_name, "button")
                if btn:
                    await camouflage.human_click_locator(
                        page, btn, target_name=button_name
                    )
                    return True
            except Exception:
                pass
        if last_element is not None:
            try:
                await camouflage.human_press_locator(last_element, "Enter")
                return True
            except Exception:
                pass
        return False

    async def _type(self, page: "Page", meta: Dict[str, Any], arguments: Dict[str, Any], session_id: str) -> Dict[str, Any]:
        target_name = meta.get("target_name") or meta.get("target_placeholder") or ""
        role = meta.get("role", "textbox")
        # C-P3: build the selector with DOUBLE-quoted CSS attribute values so a
        # target name containing an apostrophe (e.g. "Owner's name") does not
        # terminate the attribute string. Escape backslashes and double quotes.
        q = target_name.replace("\\", "\\\\").replace('"', '\\"') if target_name else ""
        meta_selector = meta.get("selector") if isinstance(meta.get("selector"), str) else ""
        # A robust attribute selector derived from the field's accessible name.
        # Real forms expose the name via placeholder/name/id/aria-label -- so this
        # survives a stale or aria-only compiled selector (e.g. the brittle
        # ``[aria-label*="Username"]`` a legacy AXTree compile emits for a
        # saucedemo login whose field is actually ``placeholder="Username"``).
        # Case-insensitive (` i`) so "Username" still matches ``placeholder="username"``.
        attr_selector = (
            f'input[placeholder*="{q}" i], input[name*="{q}" i], '
            f'input[id*="{q}" i], input[aria-label*="{q}" i], '
            f'textarea[placeholder*="{q}" i], textarea[name*="{q}" i], '
            # A native <select> (AXTree role combobox) is compiled as a `type`
            # tool, so _type must be able to resolve one by attribute too.
            f'select[name*="{q}" i], select[id*="{q}" i], select[aria-label*="{q}" i]'
        ) if target_name else ""
        # Ordered resolution: the compiled selector first (most specific when it
        # is still valid), then the derived attribute selector (survives a
        # stale/aria-only compile), before falling back to fuzzy adaptive
        # tracking. Previously the derived selector was built ONLY when meta had
        # no selector, so a bad compiled selector skipped straight to adaptive.
        candidates = [s for s in (meta_selector, attr_selector) if s]

        is_sensitive = self._is_sensitive_field(target_name)
        camouflage = meta.get("_camouflage") or self._get_camouflage(session_id, meta)
        if is_sensitive:
            vault_key = f"{session_id}_{target_name}"
            # Prefer a password-typed match, then the name-derived selector, so a
            # sensitive field resolves even when the compiled selector is stale.
            sensitive_selector = (
                f'input[type="password"], {attr_selector}' if attr_selector
                else "[type='password']"
            )
            try:
                await self.sdk.vault.inject_secret(
                    page,
                    sensitive_selector,
                    vault_key,
                    camouflage=camouflage,
                    session_id=session_id,
                )
                return {"success": True, "details": f"Injected secret into '{target_name}'"}
            except KeyError:
                # The secret was NOT pre-provisioned into H6 under this key -- e.g.
                # a credential supplied inline in the goal/args (the saucedemo
                # login the C24 flow drives) rather than vaulted. Previously this
                # crashed the type step with a KeyError ("Secret ... not found in
                # vault"), breaking every inline-credential login. If the caller
                # provided the value directly, fall through to the normal typing
                # path below and type it -- the value is already in the caller's
                # context by their choice, so this adds no NEW exposure. If no
                # value was provided either, fail cleanly (never crash the step).
                if not str(arguments.get("value") or "").strip():
                    return {
                        "success": False,
                        "error": (
                            f"'{target_name}' is a sensitive field but no secret was "
                            "vaulted and no value was provided to type."
                        ),
                    }
                # fall through to the normal typing path (types arguments["value"])

        element = None
        for cand in candidates:
            try:
                element = await page.wait_for_selector(cand, timeout=2000)
                if element:
                    break
            except Exception:
                logger.warning(f"Selector '{cand}' failed; trying next resolution strategy.")
        if not element:
            element = await camouflage.adaptive_locate(page, target_name, role)

        if element:
            # Dispatch by element kind: a native <select> (AXTree role
            # "combobox", which H4 emits as a `type` tool) must be set via
            # selectOption, not typed into -- otherwise the KFF state dropdown
            # (and any native dropdown) silently fails. _fill_resolved_element
            # handles select vs text uniformly.
            filled = await self._fill_resolved_element(
                element, str(arguments.get("value", "")), camouflage, page=page
            )
            # Stash the exact node we typed into so _evaluate_postconditions can
            # verify against IT rather than re-querying a (possibly
            # unresolvable) CSS selector. execute() threads this same per-call
            # meta dict into both _type and _evaluate_postconditions (via the
            # single dict(tool_meta) _prepare_h5 builds), same pattern as
            # "_camouflage".
            meta["_resolved_element"] = element
            if not filled:
                # _fill_resolved_element is contracted to return True on success
                # and to NEVER raise, so its return is the ONLY signal that the
                # value actually went in. Ignoring it reported a silently-failed
                # select_option/human_type as a completed type, leaving the agent
                # loop with nothing to react to -- the F-02 signature (across both
                # live boards C17d and C10 executed only click_* tools and never
                # typed). _submit_form already checked this; _type now does too.
                return {
                    "success": False,
                    "error": (
                        f"Resolved the field '{target_name}' but the value did not "
                        "take: the field was read back after the write and does "
                        "not hold it (the element rejected select-option and typing). "
                        "The field may be hidden, disabled, readonly, covered by an overlay, "
                        "or inside an iframe -- try a different field/selector, or "
                        "interact with the control that reveals it first."
                    ),
                }
            return {"success": True, "details": f"Entered value into '{target_name}'"}
        else:
            # Diagnostic: when NONE of the strategies resolve the field, the page
            # is often not on the expected form (a mis-sequenced navigation or an
            # unsettled SPA). Surface the live URL + a census of visible inputs so
            # the failure is debuggable rather than opaque.
            try:
                _url = page.url
                _inputs = await page.evaluate(
                    "() => Array.from(document.querySelectorAll('input,textarea'))"
                    ".map(e => ({name:e.name, id:e.id, ph:e.placeholder, type:e.type})).slice(0,12)"
                )
            except Exception:
                _url, _inputs = "<unavailable>", []
            logger.warning(
                "type: no resolver found '%s' — page.url=%s visible_inputs=%s",
                target_name, _url, _inputs,
            )
            raise Exception(f"Adaptive locate failed to find input '{target_name}'")

    # evaluate_js length limit and best-effort pattern guard.
    # NOTE: _JS_BLOCKED_PATTERNS is NOT a security boundary — it is a best-effort
    # guard only.  Callers can trivially bypass it via window['fetch'], bracket
    # notation, or indirect eval.  Real isolation requires a Playwright isolated
    # world with a Content-Security-Policy (see P0-3 in the production-readiness
    # plan).  This capability is therefore gated behind HYDRA_AUTHORIZED_USE.
    _JS_MAX_LEN = 4096
    _JS_BLOCKED_PATTERNS = (
        "fetch(", "XMLHttpRequest", "eval(", "Function(",
        "import(", "WebSocket(", "navigator.sendBeacon",
    )

    async def _webmcp_tool(self, page: "Page", meta: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Invoke a tool the page DECLARED via WebMCP (see `hydra_aci.webmcp`).

        The declared name rides in `meta.source_ref`; the page's own `execute`
        runs and its result comes back as `content`, flagged untrusted -- it is
        the page's word, exactly as a read's content is."""
        from . import webmcp

        name = str((meta or {}).get("source_ref") or "").strip()
        if not name:
            return {"success": False, "error": "webmcp_tool without a declared tool name"}
        return await webmcp.execute(page, name, arguments)

    async def _evaluate_js(self, page: "Page", arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute arbitrary JS in the page context.

        This is unrestricted JavaScript execution — there is no sandbox.
        The capability is gated behind HYDRA_AUTHORIZED_USE; callers must also
        ensure the target domain is in the authorized-domains allowlist.

        The length limit and pattern blocklist below are best-effort guards, not
        security boundaries.  They are retained to reduce accidental misuse but
        must not be relied upon to prevent malicious payloads.
        """
        # Authorization check: derive domain from the current page URL and verify
        # that the caller has enabled authorized_use for this domain.
        try:
            cfg = getattr(self.sdk, "config", None)
            page_url = getattr(page, "url", "") or ""
            domain = urllib.parse.urlparse(page_url).hostname or ""
            allowed = cfg.is_capability_allowed(domain) if cfg is not None else False
        except Exception:
            allowed = False

        if not allowed:
            return {
                "success": False,
                "error": (
                    "evaluate_js is disabled until advanced capabilities are "
                    "authorized — accept the one-time prompt (hydra-daemon "
                    "--authorize) or set HYDRA_AUTHORIZED_USE=1 for CI/headless"
                ),
            }

        try:
            from .authorization import audit_capability_use
            audit_capability_use("evaluate_js", domain)
        except Exception:
            pass

        expr = arguments.get("expression", "")
        if len(expr) > self._JS_MAX_LEN:
            return {"success": False, "error": f"Expression too long (max {self._JS_MAX_LEN} chars)"}
        # Best-effort guard only — not a security boundary (see comment above).
        for pattern in self._JS_BLOCKED_PATTERNS:
            if pattern in expr:
                return {"success": False, "error": f"Blocked JS pattern: {pattern!r}"}
        result = await page.evaluate(expr)
        return {"success": True, "details": f"JavaScript evaluation completed. Result: {result}", "result": result}

    async def _scroll(self, page: "Page", meta: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        x = arguments.get("x", 0)
        y = arguments.get("y", 250)
        if not isinstance(x, (int, float)):
            x = 0
        if not isinstance(y, (int, float)):
            y = 250
        if str(arguments.get("until") or "").strip().lower() == "stable":
            return await self._scroll_until_stable(page, meta, arguments, int(x) or 0)
        await meta["_camouflage"].human_scroll(page, int(x), int(y))
        return {"success": True, "details": f"Viewport scrolled by offset ({x}, {y})"}

    async def _scroll_until_stable(
        self, page: "Page", meta: Dict[str, Any], arguments: Dict[str, Any], x: int
    ) -> Dict[str, Any]:
        """Harvest an infinite / "Load more" list until it stops growing
        (NAV-27/28, DATA-34, READ-39).

        NOT A NEW TOOL and NOT A SECOND BUDGET: a bounded loop inside the
        `scroll` action the driver already has, stopping at the first of the
        bounds `data.pagination.ScrollProgress` owns -- 20 s (the one that
        binds in practice), 40 rounds (`SCROLL_MAX_ROUNDS`), or two
        consecutive rounds with growth in NEITHER document height NOR item
        count. One flat round is not enough: a lazy loader that has fired its
        request but not yet painted looks exactly like an exhausted list for one
        round.

        A single scroll per driver turn cost one LLM round trip (~85% of wall)
        for each ~250 px of a hundred-item list, so the budget ran out long
        before the list did.

        A LIST IS HARVESTED, NOT JUST SCROLLED PAST. Each round scrolls to the
        bottom AND clicks the load-more control if the page has one, because a
        button-paged list does not grow when you wheel it. MEASURED live on
        webscraper.io/test-sites/e-commerce/more/computers/laptops: the
        wheel-only loop reported "the list stopped growing" with 6 of 117 items
        loaded -- a FALSE END, on the exact axis this argument advertises.

        ALWAYS returns what was collected, with the stop reason named, and
        `complete` is a claim made on evidence: True only when the list stopped
        growing AND no load-more control was left on the page. A bound stop
        (`scroll_max_rounds`/`scroll_max_seconds`) or a control we could not
        work (`scroll_load_more_stalled`) reports `complete=False` and says in
        words that any total stated from the page is a lower bound.
        """
        from .data.pagination import (
            SCROLL_MAX_ROUNDS,
            SCROLL_MAX_SECONDS,
            STOP_SCROLL_EXHAUSTED,
            STOP_SCROLL_LOAD_MORE_STALLED,
            ScrollProgress,
        )

        selector = str(arguments.get("item_selector") or "").strip()
        # Selector-free by default: the count of ELEMENTS is a generic proxy for
        # "records arrived", so this works on a list nobody has written a
        # selector for -- the mechanism, not one site's markup.
        count_js = (
            f"() => document.querySelectorAll({selector!r}).length"
            if selector
            else "() => document.getElementsByTagName('*').length"
        )
        height_js = "() => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)"

        async def _measure(expression: str) -> int:
            try:
                value = await asyncio.wait_for(page.evaluate(expression), timeout=5.0)
            except Exception:  # noqa: BLE001 - an unmeasurable round is a flat one
                return -1
            return int(value) if isinstance(value, (int, float)) else -1

        progress = ScrollProgress()
        started = time.monotonic()
        step = int(arguments.get("y") or 0) or 2000
        stop: Optional[str] = None
        height = items = -1
        clicks = 0
        click_error: Optional[str] = None
        control = await self._find_load_more(page)
        while stop is None:
            # SCROLL TO THE BOTTOM, not by a fixed nudge. A lazy loader fires
            # near the end of the document, so a round that stops short of it
            # triggers nothing and looks exactly like an exhausted list. Wheeling
            # by the document's own height guarantees every round is at the
            # bottom, and costs the same 0.02s as any other wheel event.
            reach = await _measure(height_js)
            await self._exhaust_scroll_step(page, meta, x, max(step, reach))
            if control is not None:
                click_error = await self._click_load_more(page, meta)
                if click_error is None:
                    clicks += 1
            else:
                # Nothing left to work, so there is no outstanding failure to
                # report against a round that never touched a control.
                click_error = None
            height, items = await self._wait_for_growth(
                page, _measure, height_js, count_js, height, items
            )
            # Re-probed AFTER the round: a control that is gone once the last
            # batch landed is the site telling us the list is finished, and a
            # control still sitting there after a flat round is it telling us
            # the opposite.
            control = await self._find_load_more(page)
            stop = progress.observe(
                height=height,
                items=items,
                elapsed=time.monotonic() - started,
                more_control=control is not None,
            )

        exhausted = stop == STOP_SCROLL_EXHAUSTED
        harvested = (
            f"{progress.rounds} round(s) ({items} elements, {height}px"
            + (f", {clicks} load-more click(s)" if clicks else "")
            + ")"
        )
        lower_bound = (
            "MORE ITEMS MAY REMAIN UNLOADED, so any total you state from this "
            "page is a lower bound"
        )
        if exhausted:
            details = (
                f"Harvested to the end of the list in {harvested} -- the list "
                "stopped growing and the page offers no load-more control"
            )
        elif stop == STOP_SCROLL_LOAD_MORE_STALLED:
            label = str((control or {}).get("text") or "").strip() or "unlabelled"
            details = (
                f"Harvested {harvested} and STOPPED: the list did not grow but a "
                f"load-more control ({label!r}) IS STILL ON THE PAGE"
                + (f" and would not work ({click_error})" if click_error else "")
                + f". THIS IS NOT THE END OF THE LIST: {lower_bound}"
            )
        else:
            details = (
                f"Harvested {harvested} and STOPPED at the bound `{stop}`: "
                f"{lower_bound}"
            )
        return {
            "success": True,
            "details": details,
            "scroll_rounds": progress.rounds,
            "scroll_stop_reason": stop,
            "scroll_exhausted": exhausted,
            "complete": exhausted,
            "item_count": items,
            "page_height": height,
            "load_more_clicks": clicks,
            "load_more_error": click_error,
            "scroll_bounds": {
                "max_rounds": SCROLL_MAX_ROUNDS,
                "max_seconds": SCROLL_MAX_SECONDS,
            },
        }

    @staticmethod
    async def _find_load_more(page: "Page") -> Optional[Dict[str, Any]]:
        """The load-more control this page is offering, or None.

        The scan (and the reason it is a scan and not a site table) lives in
        `data.pagination.LOAD_MORE_PROBE_JS`, next to the bounds it serves. It
        stamps the control it picks, so the click below resolves the SAME
        element the scan chose rather than re-guessing from a selector.
        """
        from .data.pagination import LOAD_MORE_PROBE_JS

        try:
            found = await asyncio.wait_for(
                page.evaluate(LOAD_MORE_PROBE_JS), timeout=5.0
            )
        except Exception:  # noqa: BLE001 - an unreadable page offers no control
            return None
        if isinstance(found, dict) and found.get("found"):
            return found
        return None

    @staticmethod
    async def _click_load_more(page: "Page", meta: Dict[str, Any]) -> Optional[str]:
        """Click the stamped control. Returns None on success, else WHY NOT.

        Through Head 5's `human_click_locator`, the same owner every other click
        in this executor goes through -- one gesture per round, not the
        per-pixel easing the wheel step had to route around. The failure is
        RETURNED rather than swallowed: "I could not work the control" is the
        difference between a bounded harvest and a false end, so it has to reach
        the result an operator reads.
        """
        from .data.pagination import LOAD_MORE_SELECTOR

        locate = getattr(page, "locator", None)
        if not callable(locate):
            return "the page exposes no locator() to click through"
        try:
            control = locate(LOAD_MORE_SELECTOR)
            clicker = getattr(meta.get("_camouflage"), "human_click_locator", None)
            if callable(clicker):
                await asyncio.wait_for(
                    clicker(page, control, target_name="load more"), timeout=15.0
                )
            else:
                await asyncio.wait_for(control.click(timeout=8000), timeout=15.0)
        except Exception as exc:  # noqa: BLE001 - reported, never silent
            return f"{type(exc).__name__}: {exc}".replace("\n", " ")[:180]
        return None

    @staticmethod
    async def _wait_for_growth(
        page: "Page",
        measure: Any,
        height_js: str,
        count_js: str,
        last_height: int,
        last_items: int,
    ) -> Tuple[int, int]:
        """Poll until the list GROWS, or until this round's settle budget is
        spent. Returns the height and item count the round finished with.

        A FLAT ROUND MUST MEAN "did not grow", not "has not grown YET". Measured:
        the same page that reached 100/100 quotes standalone reported
        `scroll_exhausted` at 60/100 when the box was busy, because two rounds
        of a fixed 0.5s sleep expired while the loader's fetch was still in
        flight -- the loop then claimed it had reached the end of a list it was
        two-fifths of the way down. Silent wrongness, produced by a timer.

        Returns EARLY the moment growth appears, so a still-loading list costs a
        poll interval and only a genuine stall pays the full budget.
        """
        from .data.pagination import SCROLL_SETTLE_SECONDS

        try:
            await asyncio.wait_for(page.wait_for_load_state("networkidle"), timeout=2.0)
        except Exception:  # noqa: BLE001 - a settle timeout is not a failure
            pass
        deadline = time.monotonic() + SCROLL_SETTLE_SECONDS
        while True:
            height = await measure(height_js)
            items = await measure(count_js)
            if height > last_height or items > last_items:
                return height, items
            if time.monotonic() >= deadline:
                return height, items
            await asyncio.sleep(0.2)

    @staticmethod
    async def _exhaust_scroll_step(
        page: "Page", meta: Dict[str, Any], x: int, step: int
    ) -> None:
        """One scroll of the exhaust loop: a real wheel event, jittered.

        MEASURED, and the measurement is the whole reason this is not
        `human_scroll`: Head 5's biometric scroll costs ~13.4 ms PER PIXEL
        (250px -> 3.37s, 800px -> 11.04s, 2000px -> 26.89s on
        quotes.toscrape.com/scroll). A lazy list that grows past 15,000px would
        therefore cost ~200 s to reach the bottom of, so the FIRST round alone
        blew the 20 s budget and the loop stopped at 20 of 100 quotes. The bound
        was not wrong; the step was. Widening the budget to fit a per-pixel
        animation would have been weakening the test to make it pass.

        `page.mouse.wheel` is the SAME class of input -- a genuine trusted CDP
        wheel event, which is what `human_scroll` itself emits, only without a
        few hundred eased sub-steps and their sleeps (0.02s versus 26.89s for
        the same 2000px). The distance is jittered so the loop is not a
        metronome, and the ordinary one-shot `scroll` action is untouched, so
        nothing that relies on biometric easing changes.

        Falls back to `human_scroll` when the page exposes no mouse.
        """
        mouse = getattr(page, "mouse", None)
        wheel = getattr(mouse, "wheel", None)
        if wheel is None:
            await meta["_camouflage"].human_scroll(page, x, step)
            return
        await wheel(x, step + random.randint(-120, 120))

    async def _navigate(self, page: "Page", meta: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Navigate through Head 5 so SDK/direct browser routes share H5/H7 governance."""
        url = arguments.get("url") or meta.get("url")
        if not url:
            return {"success": False, "error": "No URL provided for navigate"}

        response = await meta["_camouflage"].human_navigate(page, str(url))
        # A navigation that lands on an HTTP error page is NOT progress. This
        # returned success unconditionally, so the driver could not tell a 404 from
        # a real page: live C19 reconstructed a book detail URL from a slug plus a
        # guessed numeric id (`..._491/index.html`), got a 404, and its
        # "404 Not Found nginx" body flowed into the findings as though it were
        # content. Same defect class as _type reporting success without checking
        # whether the value actually went in.
        #
        # A missing/unknown status is deliberately treated as success -- some
        # backends and every existing mock return no response object, and this check
        # must never turn a working navigation into a failure.
        status = getattr(response, "status", None) if response is not None else None
        if isinstance(status, int) and status >= 400:
            return {
                "success": False,
                "error": (
                    f"Navigation to {url} returned HTTP {status} -- this is an error "
                    "page, not the content you wanted. Do NOT build a URL from a "
                    "title or slug; open the link on the page instead (a click_* "
                    "tool), or use a URL that appeared verbatim in a tool output."
                ),
                "url": str(url),
                "http_status": status,
            }
        if arguments.get("wait_for_load_state", True):
            load_state = cast(
                "Literal['domcontentloaded', 'load', 'networkidle']",
                str(arguments.get("load_state") or "networkidle"),
            )
            # BOUNDED + graceful: a heavy ad/tracker-heavy SPA (kayak,
            # ticketmaster, the Guardian) never reaches "networkidle", so an
            # UNBOUNDED wait hit Playwright's 30s default and failed the WHOLE
            # navigation (navigate -> TimeoutError -> navigation_failed -> 0-step
            # run) even though the page was already usable after human_navigate.
            # Wait a bounded amount; on timeout fall back to domcontentloaded and
            # proceed -- a settle timeout must never fail a completed navigation.
            settle_s = float(arguments.get("load_state_timeout_ms") or 8000) / 1000.0
            try:
                # Bound via asyncio.wait_for (NOT the Playwright timeout kwarg) so
                # the driver still receives the bare load_state -- an INVALID
                # state must propagate for driver validation; only a genuine
                # settle TIMEOUT is swallowed.
                await asyncio.wait_for(
                    page.wait_for_load_state(load_state), timeout=settle_s
                )
            except asyncio.TimeoutError:
                # Heavy ad/tracker SPA never reached the state; the page is already
                # usable after human_navigate -- fall back to domcontentloaded.
                try:
                    await asyncio.wait_for(
                        page.wait_for_load_state("domcontentloaded"), timeout=3.0
                    )
                except Exception:
                    pass
        # WHERE IT LANDED, not where it was aimed. Echoing the requested URL
        # back made every redirect invisible -- a shortener, a login bounce, a
        # country/canonical redirect all reported the requested address as the
        # current one, and everything downstream that reasons about "where am
        # I" (the login check is a URL substring test) was reading a URL nobody
        # had visited. A page object without a usable `url` falls back to the
        # request, so this can never turn a working navigation into a worse one.
        raw_landed = getattr(page, "url", "")
        landed = (
            raw_landed
            if isinstance(raw_landed, str) and raw_landed.startswith(("http://", "https://"))
            else str(url)
        )
        result: Dict[str, Any] = {
            "success": True,
            "details": f"Navigated to {landed}",
            "url": landed,
        }
        if landed != str(url):
            result["requested_url"] = str(url)
            result["redirected"] = True
        return result

    async def _history_move(
        self, page: "Page", direction: str, mover: Any
    ) -> Dict[str, Any]:
        """One step through the browser's own history.

        Playwright returns ``None`` when there is no entry to move to. Reporting
        success there would tell the driver it had moved when it had not, and the
        repeat-action guard would then see a "successful" no-op forever.
        """
        try:
            response = await mover()
        except Exception as exc:  # noqa: BLE001 - a failed move is not a crash
            return {"success": False, "error": f"{direction} failed: {exc}"}
        if response is None:
            return {
                "success": False,
                "error": (
                    f"there is no {direction} entry in this tab's history -- "
                    "nothing to return to"
                ),
            }
        landed = str(getattr(page, "url", "") or "")
        return {
            "success": True,
            "details": f"Went {direction} to {landed}",
            "url": landed,
        }

    async def _go_back(self, page: "Page", _arguments: Dict[str, Any]) -> Dict[str, Any]:
        return await self._history_move(page, "back", page.go_back)

    async def _go_forward(self, page: "Page", _arguments: Dict[str, Any]) -> Dict[str, Any]:
        return await self._history_move(page, "forward", page.go_forward)

    @staticmethod
    async def page_text(page: "Page") -> str:
        """This page's text as the driver should see it: de-indented, with any
        label the page ELIDED for layout put back in full.

        One owner, so `extract_page_content`, the quoting extractor and the SDK's
        browser rung cannot disagree about what the page says. The second
        evaluate is only for truncations and returns [] on a page with none --
        measured: Wikipedia 1,569 attribute nodes, 0 truncations.
        """
        # ONE evaluate, not two. The text and the elided-label repairs are read
        # in a single round trip: a page read is on the hot path for every read
        # goal, and doubling the browser round-trips to recover ~300 chars on the
        # minority of pages that truncate would be a poor trade.
        payload = await page.evaluate(JS_EXTRACT_PAGE_TEXT)
        if isinstance(payload, str):  # a stubbed page that only knows the old shape
            return normalize_page_text(payload)
        payload = payload if isinstance(payload, dict) else {}
        return repair_truncations(
            normalize_page_text(payload.get("text")), payload.get("truncations")
        )

    async def _extract_content(self, page: "Page") -> Dict[str, Any]:
        content = await self.page_text(page)
        return {"success": True, "details": "Content extracted", "content": content}

    async def _extract_links(self, page: "Page") -> List[str]:
        try:
            links = await page.evaluate(JS_EXTRACT_LINKS)
            return links if isinstance(links, list) else []
        except Exception:
            return []

    #: Bounds for one call. This lands in the driver's prompt window, so a page
    #: dump here evicts the history the run needs (the C11/C24 read-loop shape).
    _SEMANTIC_MAX_QUERIES = 8
    _SEMANTIC_LINES_PER_QUERY = 5
    _SEMANTIC_MAX_CHARS = 2_000

    async def _semantic_extract(self, page: "Page", arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Return the page's OWN lines that best match each query. Quotes, never
        answers.

        THE 100 item 53, council-ruled. This replaced `JS_SEMANTIC_EXTRACT`, a
        35-line substring matcher that matched an element when
        `text.includes(target) || target.includes(text)` -- the second clause
        meaning "this element's text is a fragment of the QUESTION" -- and then
        returned that element's `nextElementSibling` as the value.

        MEASURED across six queries on five real sites: hit=0, miss=5, wrong=1.
        On books.toscrape.com "how many books are listed" returned "Travel",
        because "books" is a substring of the QUERY, matching the nav link
        "Books", whose next sibling is the Travel category. It also returned
        "Not found" for a title printed on the page, and for the literal string
        "A Light in the Attic".

        That wrong value was not contained: `_semantic_data_found`
        (verifier.py:435) passes if ANY one value is a non-"not found" string, so
        it was stamped deterministic evidence, and `_evidence_payload_text`
        (runtime/orchestrator.py:2133) serves `extracted_data` as the run's
        derived answer. A stolen sibling could become a verified final answer.

        There is no honest residue in matching, so none is kept. The engine is
        `_search_text_payload` -- the existing IDF-weighted line retriever that
        already owns every no-LLM extraction path -- and the driver, which is an
        LLM and the only semantic engine here, reads the quotes itself.

        ⚠ THE HONESTY IS THE OMISSION. A query the page does not state gets NO
        KEY: not a sentinel, and explicitly not the bounded head
        `_search_text_payload` hands its dump-channel callers, which would be
        unrelated lines wearing an answer's clothes. An empty `extracted_data`
        fails `_has_value`, so a miss is STRUCTURALLY unable to be stamped as
        evidence or become the answer -- the chain above is closed without
        editing the verifier or the orchestrator.
        """
        raw = arguments.get("queries") or []
        if isinstance(raw, str):
            raw = [raw]
        queries: List[str] = []
        for item in raw:
            text = str(item or "").strip()
            if text and text not in queries:
                queries.append(text)
            if len(queries) >= self._SEMANTIC_MAX_QUERIES:
                break
        if not queries:
            return {
                "success": False,
                "details": "No queries were given, so there was nothing to look for.",
                "extracted_data": {},
            }

        # ONE page read however many queries: N reads of the same DOM would be N
        # times the cost for identical text.
        content = await self.page_text(page)

        found: Dict[str, str] = {}
        missing: List[str] = []
        budget = self._SEMANTIC_MAX_CHARS
        for query in queries:
            hits = self._search_text_payload(
                content,
                query,
                limit=self._SEMANTIC_LINES_PER_QUERY,
                allow_head_fallback=False,
            )
            lines = [str(h.get("value") or "").strip() for h in hits]
            quoted = "\n".join(line for line in lines if line)[:budget]
            if quoted:
                found[query] = quoted
                budget -= len(quoted)
            else:
                missing.append(query)
            if budget <= 0:
                break

        if not found:
            return {
                "success": False,
                "details": (
                    "This page does not state: "
                    + "; ".join(missing)
                    + ". Nothing was returned rather than a guess -- read the page "
                    "with extract_page_content, or the value may be on another page."
                ),
                "extracted_data": {},
            }
        details = f"Quoted the page's own lines for {len(found)} of {len(queries)} queries."
        if missing:
            details += " This page does not state: " + "; ".join(missing) + "."
        return {"success": True, "details": details, "extracted_data": found}

    #: How many marked controls `details` names. A marked page can carry
    #: hundreds, and Head 4 already drops tools at a 4,000-token budget, so an
    #: unbounded dump would trade three wasted steps for a poisoned context.
    _MARK_DETAIL_LIMIT = 40

    @staticmethod
    def _render_mark_map(mapping: Any) -> str:
        """Say WHAT was marked, not merely that marking happened.

        MEASURED on C24 (saucedemo checkout), which fails by a one-to-two step
        margin after burning all 22 steps. Its tail spent THREE consecutive
        hand-written `evaluate_js` expressions reading back the marks the run
        had just drawn -- `querySelectorAll('*')`, then
        `querySelectorAll('[data-hydra-mark]')`, then a marks/targets walk --
        purely to learn which id `id_click` should take. Three different
        expressions, so the repeated-call guard cannot fire.

        The map was already in hand: `JS_VISUAL_MARK` returns
        `{id: {label, tag, role, type, has_href, disabled}}`, keyed by exactly
        the id `id_click(id=N)` consumes. It was returned as `element_map`,
        which `_snippet_text` does NOT render, while `details` -- which it does
        render -- said only "Take a screenshot."

        Same asymmetry `f377abe` fixed for clicks, same fix: render what is
        already measured into the field the driver actually reads.

        `disabled` is carried because a driver that cannot see it re-clicks a
        dead control, and that is another wasted step.
        """
        if not isinstance(mapping, dict) or not mapping:
            return (
                "Visual bounding boxes drawn: NO markable controls were found "
                "on this page (0 marked)."
            )
        parts: List[str] = []
        for key, value in list(mapping.items())[: ActionExecutor._MARK_DETAIL_LIMIT]:
            if isinstance(value, dict):
                label = " ".join(str(value.get("label") or "").split())[:40]
                suffix = " [disabled]" if value.get("disabled") else ""
            else:
                label = " ".join(str(value).split())[:40]
                suffix = ""
            parts.append(f"{key}={label or 'Unknown'!s}{suffix}")
        total = len(mapping)
        text = (
            "Visual bounding boxes drawn. Marked controls (call id_click with "
            "the id): " + ", ".join(parts)
        )
        if total > len(parts):
            text += f" ... and {total - len(parts)} more, {total} marked in total."
        return text

    async def _visual_mark(self, page: "Page") -> Dict[str, Any]:
        mapping = await page.evaluate(JS_VISUAL_MARK)
        return {
            "success": True,
            # STRICTLY ADDITIVE: `element_map` is unchanged for every existing
            # consumer; only the human-readable half grew.
            "details": self._render_mark_map(mapping),
            "element_map": mapping,
        }

    # ── Playwright-MCP-parity deterministic control primitives ───────────────

    async def _hidden_control_hint(self, page: Any, selector: str) -> str:
        """" -- it exists but is not visible" when *selector* matches a 0x0 element.

        WHY THE DRIVER NEEDS THIS. An actuator aimed at a control inside a
        collapsed tab/accordion reports only "Timeout 10000ms exceeded", and from
        that a driver cannot tell "this control is not on the page" from "this
        control is one click away behind a section that is shut". MEASURED on the
        C17c class: told only "timeout", the run gave up on the control and put
        the values in a request URL instead -- which the class verifier correctly
        rejects. Hydra already knows the difference: the selector FOUND the
        element, it simply has no box.

        ⚠ DIAGNOSES AFTER THE FAILURE, never before it. Playwright's
        actionability wait is what lets a legitimately slow-hydrating control
        succeed; checking for a box up front and refusing early would trade a
        budget defect for a capability defect. The happy path never runs this.

        ⚠ CLAIMS ONLY WHAT IT MEASURED. An element that is absent, or present
        WITH a box, gets no hint -- telling a driver to open a section for a
        control the page does not have sends it hunting for a tab that is not
        there.
        """
        if not selector:
            return ""
        try:
            element = await page.query_selector(selector)
            if element is None:
                return ""
            if await element.bounding_box() is not None:
                return ""
        except Exception:  # noqa: BLE001 - a diagnosis must never mask the failure
            return ""
        return (
            " -- the control exists on the page but is not visible (zero size), so it is "
            "probably inside a collapsed section, tab or accordion: open that section "
            "first (click its heading/tab), then retry this control."
        )

    async def _select_option(self, page: "Page", meta: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Select an <option> in a <select> by value or label (Playwright-MCP parity)."""
        target = meta.get("target_name") or arguments.get("target") or ""
        value = arguments.get("value") or arguments.get("label") or ""
        # A DROPDOWN IS TARGETED BY ITS REAL IDENTITY, NEVER BY A GUESS.
        #
        # This built its fallback from `target_name` -- the AXTree's COMPUTED
        # ACCESSIBLE NAME, i.e. the associated <label>'s text -- and spliced it
        # into a DOM-attribute probe: `select[name*="Results per page"]`. The DOM
        # attribute is `name="t"`, so it matched nothing. MEASURED on the C17c
        # class: `select_t` failed and the run fell back to putting the values in
        # a request URL, which the class verifier correctly rejects.
        #
        # `head4_schema._input_selector` documents this exact mistake and stopped
        # making it: "`name` here is the AXTree's computed accessible name ... NOT
        # the literal HTML name/id attribute value. Probing input[name*="Full
        # Name:"] from the accessible name can therefore never match". Same rule,
        # one function later.
        #
        # ⚠ And the no-identity case was worse than a miss: a bare "select"
        # matches the FIRST <select> in the document, so a call with no identity
        # silently set an unrelated dropdown and reported success. Silently
        # setting the wrong control is the worst outcome available; refusing is
        # merely a failure.
        raw_identity = meta.get("dom_identity")
        identity: Dict[str, Any] = raw_identity if isinstance(raw_identity, dict) else {}
        hint = str(identity.get("selector_hint") or "").strip()
        dom_id = str(identity.get("id") or "").strip()
        selector = (
            arguments.get("selector")
            or meta.get("selector")
            or hint
            or (f'[id="{dom_id}"]' if dom_id else "")
        )
        if not selector:
            return {
                "success": False,
                "error": (
                    "select_option: cannot identify which dropdown to set -- this tool "
                    "carries no compiled selector and no DOM id"
                    + (f" for {target!r}" if target else "")
                    + ". Recompile the page and use the select_* tool it offers, or pass "
                    "an explicit `selector`. Refusing rather than setting whichever "
                    "dropdown happens to come first on the page."
                ),
            }
        try:
            await meta["_camouflage"].human_select_option(page, selector, value)
            return {"success": True, "details": f"Selected {value!r} in {selector!r}"}
        except Exception as e:
            hint = await self._hidden_control_hint(page, str(selector or ""))
            return {"success": False, "error": f"select_option failed: {e}{hint}"}

    async def _set_input_files(
        self,
        page: "Page",
        meta: Dict[str, Any],
        arguments: Dict[str, Any],
        session_id: str,
    ) -> Dict[str, Any]:
        """Attach only files explicitly allowlisted for this run, through H5."""
        raw_path = arguments.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return {"success": False, "error": "No upload path was provided."}
        session = self._get_session(session_id)
        transfer = session.get("file_transfer") if isinstance(session, dict) else None
        authorize = getattr(transfer, "authorize_upload", None)
        if not callable(authorize):
            return {
                "success": False,
                "error": "No caller-authorized attachments are configured for this run.",
            }
        try:
            authorized = authorize(raw_path)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        selector = str(meta.get("selector") or "").strip()
        if not selector:
            return {
                "success": False,
                "error": "The compiled file input has no stable selector.",
            }
        try:
            await meta["_camouflage"].human_set_input_files(
                page, selector, [str(authorized)]
            )
        except Exception as exc:
            return {"success": False, "error": f"set_input_files failed: {exc}"}
        return {
            "success": True,
            "details": "Attached one caller-authorized file.",
            "path": str(authorized),
            "verification": {
                "status": "passed",
                "reason": "H5 attached a caller-allowlisted regular file",
            },
        }

    async def _press_key(self, page: "Page", meta: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Press a keyboard key/chord, e.g. 'Enter', 'Tab', 'Control+A' (Playwright-MCP parity)."""
        key = arguments.get("key", "")
        if not key:
            return {"success": False, "error": "No key provided for press_key"}
        await meta["_camouflage"].human_press_key(page, key)
        return {"success": True, "details": f"Pressed key {key!r}"}

    async def _hover(self, page: "Page", meta: Dict[str, Any]) -> Dict[str, Any]:
        """Hover over an element identified by accessible name (Playwright-MCP parity)."""
        target = meta.get("target_name", "")
        selector = meta.get("selector") or (f'text="{target}"' if target else "")
        if not selector:
            return {"success": False, "error": "No target provided for hover"}
        try:
            await meta["_camouflage"].human_hover(
                page,
                target_name=target,
                role=meta.get("role", ""),
                fallback_selector=selector,
            )
            return {"success": True, "details": f"Hovered {target or selector!r}"}
        except Exception as e:
            hint = await self._hidden_control_hint(page, str(selector or ""))
            return {"success": False, "error": f"hover failed: {e}{hint}"}

    #: Ceiling on how many open tabs are reported back. A page can spawn popups
    #: faster than anyone reads them; the census is bounded so a popup storm
    #: cannot flood the prompt.
    MAX_REPORTED_PAGES = 12

    async def _switch_page(
        self, page: "Page", meta: Dict[str, Any], arguments: Dict[str, Any], session_id: str
    ) -> Dict[str, Any]:
        """Make another open tab/popup the page every subsequent action works on.

        "Click the link, then keep working in the tab it opened" is an ordinary
        thing to do on the web (FORM-22, NAV-19) and there was no action for it:
        Head 3 already OBSERVES popups, but the executor could never act inside
        one, so a flow that opened a tab simply stopped there.

        Selection is explicit and reported: by ``index``, or by a substring of
        the tab's URL or title. With neither, the MOST RECENTLY OPENED tab wins,
        which is what "the tab that just opened" means. A miss returns the
        census of what IS open rather than guessing -- Hydra reports what exists
        and lets the driver choose.
        """
        arguments = arguments if isinstance(arguments, dict) else {}
        context = getattr(page, "context", None)
        # Never list or switch to the approval page: its address is the code.
        pages = [
            candidate
            for candidate in list(getattr(context, "pages", []) or [])
            if not is_person_only_url(getattr(candidate, "url", ""))
        ]
        if len(pages) < 2:
            return {
                "success": False,
                "error": (
                    "switch_page: only one tab is open, so there is nothing to switch "
                    "to. Open one first (clicking a target=_blank link opens a tab)."
                ),
            }

        census: List[Dict[str, Any]] = []
        for i, candidate in enumerate(pages[: self.MAX_REPORTED_PAGES]):
            try:
                title = await candidate.title()
            except Exception:  # noqa: BLE001 - a closing tab still gets listed
                title = ""
            census.append(
                {"index": i, "url": self._page_url(candidate), "title": str(title)[:120],
                 "current": candidate is page}
            )

        chosen = None
        raw_index = arguments.get("index")
        want = str(arguments.get("target") or "").strip().lower()
        if raw_index is not None:
            try:
                idx = int(raw_index)
            except (TypeError, ValueError):
                return {"success": False, "error": "switch_page: 'index' must be a number",
                        "open_pages": census}
            if not 0 <= idx < len(pages):
                return {
                    "success": False,
                    "error": f"switch_page: no tab at index {idx}; {len(pages)} are open.",
                    "open_pages": census,
                }
            chosen = pages[idx]
        elif want:
            for entry, candidate in zip(census, pages):
                if want in entry["url"].lower() or want in entry["title"].lower():
                    chosen = candidate
                    break
            if chosen is None:
                return {
                    "success": False,
                    "error": (
                        f"switch_page: no open tab matches {want!r}. These are open -- "
                        "pick one by index or by a substring of its url/title."
                    ),
                    "open_pages": census,
                }
        else:
            # No selector: the most recently opened tab that is not this one.
            # Playwright appends new pages, so the last entry is the newest.
            chosen = next((p for p in reversed(pages) if p is not page), None)
        if chosen is None or chosen is page:
            return {"success": False, "error": "switch_page: already on that tab",
                    "open_pages": census}

        session = self._get_session(session_id)
        enclave = session.get("enclave") if isinstance(session, dict) else None
        if enclave is None or not hasattr(enclave, "page"):
            # The active page is owned by the session's enclave. Without it the
            # switch would LOOK like it worked and the very next action would
            # run on the old tab -- a confident wrong answer. Refuse instead.
            return {
                "success": False,
                "error": (
                    "switch_page: this session has no browser enclave, so the active "
                    "tab cannot be changed. Navigate to the tab's URL instead."
                ),
                "open_pages": census,
            }
        try:
            await chosen.bring_to_front()
        except Exception:  # noqa: BLE001 - focus is cosmetic; ownership is not
            pass
        enclave.page = chosen
        url = self._page_url(chosen)
        logger.info("switch_page: active tab is now %s", url)
        return {
            "success": True,
            "details": f"Switched to the tab at {url}. Every following action runs there.",
            "url": url,
            "open_pages": census,
        }

    #: A drag's bound, in seconds. Element resolution plus H5's twelve paced
    #: moves is well under this; the ceiling exists because this runs unattended
    #: and a pathological page must not be able to hang the step.
    DRAG_TIMEOUT_SECONDS = 25.0

    async def _drag_resolve(self, page: "Page", name: str, camouflage: Any):
        """Resolve one end of a drag by CSS selector or by visible/accessible
        name. Frame-aware for free: ``adaptive_locate`` searches child frames on
        a main-document miss, which is how the canonical drag demos (jQuery UI's
        are themselves iframed) become reachable at all."""
        name = str(name or "").strip()
        if not name:
            return None
        looks_like_selector = name[0] in "#.[" or name.startswith(("div", "li", "input", "span"))
        if looks_like_selector:
            try:
                el = await page.wait_for_selector(name, timeout=2500)
                if el:
                    return el
            except Exception:  # noqa: BLE001 - fall through to the semantic paths
                pass
        for selector in (f'[aria-label*="{name}" i]', f'[id*="{name}" i]', f'text="{name}"'):
            try:
                el = await page.wait_for_selector(selector, timeout=1200)
                if el:
                    return el
            except Exception:  # noqa: BLE001
                continue
        return await camouflage.adaptive_locate(page, name, "")

    async def _drag(
        self, page: "Page", meta: Dict[str, Any], arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Press, move and release the mouse -- the one primitive behind every
        slider, drag-and-drop list, map pan and price filter.

        There was no action for this at all, so a page whose only control is a
        handle you must drag was unreachable however many clicks and types were
        available: a custom (non-``<input type=range>``) slider has nothing to
        click and nothing to type into.

        REPORTS WHAT HAPPENED, NEVER ASSERTS IT. A drag that moved the pointer
        but changed nothing on the page is the classic silent-wrongness shape
        here -- the run looks like it set a filter it never set. So the page is
        snapshotted either side of the gesture and a drag with NO observable
        consequence is returned as a failure carrying that evidence.
        """
        arguments = arguments if isinstance(arguments, dict) else {}
        camouflage = meta.get("_camouflage")
        if camouflage is None:
            return {"success": False, "error": "drag requires the H5 camouflage primitive"}
        source_name = str(arguments.get("source") or meta.get("target_name") or "")
        target_name = str(arguments.get("target") or "")
        try:
            dx = float(arguments.get("dx") or 0.0)
            dy = float(arguments.get("dy") or 0.0)
        except (TypeError, ValueError):
            return {"success": False, "error": "drag dx/dy must be numbers"}
        if not source_name:
            return {"success": False, "error": "drag needs a 'source' element to grab"}
        if not target_name and not dx and not dy:
            return {
                "success": False,
                "error": (
                    "drag needs somewhere to go: pass 'target' (an element to drop "
                    "on) or a non-zero 'dx'/'dy' pixel offset."
                ),
            }

        source = await self._drag_resolve(page, source_name, camouflage)
        if source is None:
            return {"success": False, "error": f"drag could not find the source '{source_name}'"}
        target = None
        if target_name:
            target = await self._drag_resolve(page, target_name, camouflage)
            if target is None:
                return {
                    "success": False,
                    "error": f"drag could not find the target '{target_name}'",
                }

        before = await self._drag_state(page, source, target)
        try:
            geometry = await asyncio.wait_for(
                camouflage.human_drag(page, source, target, dx=dx, dy=dy),
                timeout=self.DRAG_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            return {
                "success": False,
                "error": f"drag exceeded its {self.DRAG_TIMEOUT_SECONDS:g}s bound",
            }
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": f"drag failed: {exc}"}
        after = await self._drag_state(page, source, target)

        where = target_name or f"offset ({dx:g}, {dy:g})"
        if before is not None and after is not None and before == after:
            return {
                "success": False,
                "error": (
                    f"The drag from '{source_name}' to {where} completed but the page "
                    "did not change: the handle is in the same place and no value "
                    "moved. The grab point is probably not the draggable handle, or "
                    "the widget needs a different gesture."
                ),
                "drag_geometry": geometry,
                "page_state": before,
            }
        return {
            "success": True,
            "details": f"Dragged '{source_name}' to {where}",
            "drag_geometry": geometry,
            "page_state_before": before,
            "page_state_after": after,
        }

    @staticmethod
    async def _drag_state(
        page: "Page", source: Any, target: Any = None
    ) -> Optional[Dict[str, Any]]:
        """A cheap, comparable signature of everything a drag can move.

        FOUR channels, because a drag shows its result through any one of them
        and a signature that misses the channel a page happens to use turns a
        working drag into a reported failure -- measured live on
        ``the-internet.herokuapp.com/drag_and_drop``, where the columns really
        did swap ('A' -> 'B') while a position-and-values-only signature saw
        nothing and called it a no-op:

        * where the grabbed element sits (custom sliders, map panning),
        * every form value + ARIA value on the page (native and ARIA sliders),
        * the grabbed element's own text (drag-and-drop that swaps content),
        * the drop target's text (drop zones that announce the drop).

        ``None`` when the page cannot be inspected -- an UNKNOWN state must
        never be reported as an unchanged one.
        """

        async def _text(element: Any) -> str:
            if element is None:
                return ""
            try:
                return str(await element.inner_text())[:400]
            except Exception:  # noqa: BLE001 - text is one channel of four
                return ""

        try:
            box = await source.bounding_box()
            values = await page.evaluate(
                "() => Array.from(document.querySelectorAll("
                "'input,select,textarea,[aria-valuenow],[role=slider]'))"
                ".slice(0, 60).map(e => (e.value ?? '') + '|' "
                "+ (e.getAttribute('aria-valuenow') ?? ''))"
            )
        except Exception:  # noqa: BLE001 - unknown, not unchanged
            return None
        rounded = None
        if isinstance(box, dict):
            rounded = {k: round(float(v)) for k, v in box.items() if k in ("x", "y")}
        return {
            "source_position": rounded,
            "values": values,
            "source_text": await _text(source),
            "target_text": await _text(target),
        }

    async def _screenshot(self, page: "Page", arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Capture a PNG screenshot to a path (Playwright-MCP parity)."""
        import os
        import tempfile
        path = arguments.get("path") or os.path.join(tempfile.gettempdir(), "hydra_screenshot.png")
        full = bool(arguments.get("full_page", False))
        await page.screenshot(path=path, full_page=full)
        return {"success": True, "details": f"Screenshot saved to {path}", "path": path}

    async def _pdf(self, page: "Page", arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Save the page as a PDF (Chromium headless only; Playwright-MCP parity)."""
        import os
        import tempfile
        path = arguments.get("path") or os.path.join(tempfile.gettempdir(), "hydra_page.pdf")
        try:
            await page.pdf(path=path)
            return {"success": True, "details": f"PDF saved to {path}", "path": path}
        except Exception as e:
            return {"success": False, "error": f"pdf failed (Chromium headless only): {e}"}
