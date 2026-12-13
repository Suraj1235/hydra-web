"""Head 2 -- the AXTree compiler: a live page read as the browser's own semantics.

Responsible for
---------------
* Returning ONE shape from :meth:`AXTreeCompiler.compile_tree` --
  ``{"raw_snapshot", "simplified", "fingerprint"}`` -- via four ordered read
  paths: the legacy ``page.accessibility.snapshot()`` (attempted only when the
  attribute exists, i.e. Playwright < 1.47), ``locator('body').aria_snapshot()``
  YAML, CDP ``Accessibility.getFullAXTree``, and finally an empty stub tree.
* Repairing what the accessibility tree alone cannot express, through the
  ``_enrich_*`` passes: DOM identity for inputs and clickables,
  ``contenteditable`` editors, icon-only buttons, label-operated controls, and
  raw ``<input>`` elements the AXTree omitted.
* Temporarily clearing ``aria-hidden`` on background subtrees while a dialog is
  open (``_unhide_background_subtrees``), so an open modal cannot make the
  page's own content invisible to the compile, and restoring every attribute in
  a ``finally``.
* Emitting capability IR for FORMS, ROUTE TRANSITIONS and LINKS only
  (``compile_capabilities`` -> ``tools_to_capabilities``).
* Owning ``STATE_CONTROL_ROLES`` -- the single list of AX roles whose control
  holds a state rather than a value. Its DOM twin is
  ``action_executor.CHECKABLE_INPUT_TYPES``; the two are meant to agree.

Deliberately NOT
----------------
* It does not name, rank, budget or select the per-control ``input_*`` /
  ``click_*`` catalog the driver sees, and it does not mint their CSS
  selectors. That is Head 4 (``head4_schema.SchemaEngine``), which consumes
  ``compiled["simplified"]``.
* It does not act on the page: no clicks, no typing, no navigation, no waiting
  for the result of an action. The only write it performs is the temporary
  ``aria-hidden`` removal above, and it is undone before ``compile_tree``
  returns on every path including the timeout and stub paths.
* It never sees network traffic (Head 3) and never persists or reads a cache
  (Head 8).
* It does not raise on read failure. Every path degrades to ``_stub_tree()``
  plus a WARNING, because a zero-tool mount must be an observable event rather
  than an exception the caller may swallow.

The invariant a maintainer would otherwise break
------------------------------------------------
The ``_enrich_*`` passes are NOT a uniform set applied everywhere.
``_enrich_named_clickables`` runs ONLY on the stub path -- the total-failure
branch at the end of ``_compile_tree`` -- and is wired into neither the primary
CDP success path nor the retry path. Extending it in the belief that it runs on
every compile produces dead code that a stub-fed unit test will still prove
"works". Before changing any enrichment, check which of the three return paths
actually calls it.

MASTERGUIDE drift
-----------------
MASTERGUIDE section 9 files "goal-first ordering" under Head 2. No ordering
decision is made here: this module emits forms, then route transitions, then
links, in tree order. The ranking it describes is Head 4's ``_ranking_tuple``
and the regeneration order is the registry's.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
import urllib.parse
from typing import Dict, Any, List, Optional

from ..capabilities import tools_to_capabilities

logger = logging.getLogger("hydra_aci.heads.head2")

# Default CDP AXTree timeout in seconds.  Can be overridden via HydraConfig.api_timeout.
_DEFAULT_AX_TIMEOUT = 15.0

#: AX roles whose control holds a STATE, not a value: you select or clear one,
#: you never type into it. THE ONE LIST -- the required-state rule, the
#: allowed-values provenance and the executor's post-fill re-read all read it,
#: so they cannot disagree about what an option control is. Its DOM twin (the
#: ``<input type=...>`` set) is ``action_executor.CHECKABLE_INPUT_TYPES``.
STATE_CONTROL_ROLES = frozenset({"checkbox", "radio", "switch"})

# ---------------------------------------------------------------------------
# Optional YAML support for aria_snapshot parsing.
# PyYAML is used when available; if absent we fall back to a lightweight
# line-by-line parser (handles simple indented 'role "name":' YAML only).
# ---------------------------------------------------------------------------
try:
    import yaml as _yaml
    _YAML_AVAILABLE = True
except ImportError:  # pragma: no cover
    _yaml = None  # type: ignore[assignment]
    _YAML_AVAILABLE = False


# Minimum text length for a hidden subtree to count as real content rather than a
# decorative icon or an sr-only duplicate. 200 chars is well under the 10,223 a real
# results list carries and well over an icon's zero.
_UNHIDE_MIN_TEXT = 200

_JS_UNHIDE_BACKGROUND = """
() => {
    // Only while a dialog is actually open -- see _unhide_background_subtrees.
    const dialog = document.querySelector(
        '[aria-modal="true"], dialog[open], [role="dialog"], [role="alertdialog"]'
    );
    if (!dialog) return 0;
    let n = 0;
    for (const el of document.querySelectorAll('[aria-hidden="true"]')) {
        // Never touch the dialog itself or anything inside it.
        //
        // NOT `el.contains(dialog)`: that guard was here first and skipped the only
        // element that mattered. Measured on the live page -- the content wrapper is
        // an aria-hidden DIV carrying 13,337 chars that CONTAINS the dialog, because
        // the modal is rendered inside the very subtree it hides. Excluding
        // ancestors-of-the-dialog therefore excluded the page. It also guarded
        // nothing: the dialog is not itself aria-hidden, so clearing the attribute
        // on an ancestor cannot hide it.
        if (el === dialog || dialog.contains(el)) continue;
        const text = (el.innerText || el.textContent || '');
        if (text.trim().length < %d) continue;
        el.setAttribute('data-hydra-unhid', el.getAttribute('aria-hidden'));
        el.removeAttribute('aria-hidden');
        n++;
    }
    return n;
}
""" % _UNHIDE_MIN_TEXT

_JS_RESTORE_BACKGROUND = """
() => {
    for (const el of document.querySelectorAll('[data-hydra-unhid]')) {
        el.setAttribute('aria-hidden', el.getAttribute('data-hydra-unhid'));
        el.removeAttribute('data-hydra-unhid');
    }
    return null;
}
"""


class AXTreeCompiler:
    def __init__(self, config=None):
        """
        Parameters
        ----------
        config : HydraConfig, optional
            If provided, ``config.api_timeout`` is used as the wall-clock timeout
            (seconds) for the CDP ``Accessibility.getFullAXTree`` call so it can
            never hang the whole coroutine.  Falls back to ``_DEFAULT_AX_TIMEOUT``
            (15 s) when no config is supplied.
        """
        self._config = config

    @property
    def _ax_timeout(self) -> float:
        """CDP AXTree timeout derived from config or the module-level default."""
        return float(getattr(self._config, "api_timeout", _DEFAULT_AX_TIMEOUT))

    @property
    def _ax_total_deadline(self) -> float:
        """One explicit total wall-clock deadline (seconds) for the whole
        ``compile_tree`` CDP read + settle-wait + retry sequence.

        Defaults to a bounded multiple of ``_ax_timeout`` rather than the sum
        of the four independently-defaulted timeouts (primary read, two
        settle-wait fallbacks, retry read) that used to be able to add up
        unbounded on a permanently busy page. Overridable via
        ``config.ax_total_deadline_seconds``.
        """
        return float(
            getattr(self._config, "ax_total_deadline_seconds", self._ax_timeout * 4.0)
        )

    async def compile_tree(self, page) -> Dict[str, Any]:
        """Compile the page's accessibility tree, with modal-hidden content included.

        A wrapper rather than an edit to the compile body: every snapshot method and
        early-return below stays byte-identical, and the ``finally`` guarantees the
        page is put back even on the stub-tree and timeout paths.

        See :meth:`_unhide_background_subtrees` for why this is needed -- in short, a
        page with an open dialog marks its own content ``aria-hidden``, which drops it
        from the accessibility tree this compiler reads, so the tool menu ends up
        describing the dialog instead of the page.
        """
        unhidden = await self._unhide_background_subtrees(page)
        if unhidden:
            logger.info(
                "Head 2: cleared aria-hidden on %d background subtree(s) behind an "
                "open dialog so the page's own controls can compile",
                unhidden,
            )
        try:
            return await self._compile_tree(page)
        finally:
            if unhidden:
                await self._restore_background_subtrees(page)

    async def _compile_tree(self, page) -> Dict[str, Any]:
        """Compiles the accessibility tree from the current page state.

        Method 1 (legacy compat): ``page.accessibility.snapshot()`` — attempted
        ONLY when the attribute exists on the page object (Playwright < 1.47).
        The attribute was removed in Playwright 1.47+/1.60 so on modern installs
        this branch is silently skipped, preventing AttributeError.

        Method 1.5 (aria_snapshot): Playwright >= 1.46 exposes
        ``page.locator('body').aria_snapshot()`` which returns a YAML-like
        accessibility snapshot.  Tried after the legacy path and before CDP so
        modern Playwright deployments benefit without touching the CDP fallback.
        On any error (missing API, parse failure, timeout) we fall through.

        Method 2 (primary on modern Playwright): CDP
        ``Accessibility.getFullAXTree``, wrapped in ``asyncio.wait_for`` with an
        explicit timeout so it can never hang indefinitely.

        Method 3 (graceful degradation): Returns a stub tree on total failure.
        """
        logger.info("Head 2: Compiling AXTree...")

        # One explicit total deadline for the ENTIRE method covers the
        # primary CDP read, the load-state settle wait(s), and the retry CDP
        # read -- so worst-case wall time on a permanently busy/hanging page
        # is bounded by this single value, never the sum of four
        # independently-defaulted timeouts.
        deadline = time.monotonic() + self._ax_total_deadline

        # ------------------------------------------------------------------
        # Method 1: Playwright built-in accessibility snapshot (legacy path).
        # Guarded by hasattr so it is skipped cleanly on Playwright 1.47+
        # where page.accessibility was removed; present on mock objects in
        # tests, so backward compatibility is preserved.
        # ------------------------------------------------------------------
        if hasattr(page, "accessibility"):
            try:
                snapshot = await page.accessibility.snapshot()
                if snapshot:
                    logger.info("Head 2: Obtained AXTree snapshot natively.")
                    simplified = self._simplify_node(snapshot)
                    await self._enrich_input_dom_identity(page, simplified)
                    await self._enrich_clickable_dom_identity(page, simplified)
                    await self._enrich_contenteditable(page, simplified)
                    await self._enrich_dom_inputs(page, simplified)
                    await self._enrich_label_operated_controls(page, simplified)
                    await self._enrich_icon_clickables(page, simplified)
                    fingerprint = self._generate_fingerprint(simplified)
                    return {
                        "raw_snapshot": snapshot,
                        "simplified": simplified,
                        "fingerprint": fingerprint,
                    }
            except Exception as e:
                logger.warning(f"Native snapshot failed: {e}. Trying aria_snapshot fallback.")

        # ------------------------------------------------------------------
        # Method 1.5: aria_snapshot() — Playwright >= 1.46 API.
        # page.locator('body').aria_snapshot() returns a YAML accessibility
        # representation.  We parse it into our {role,name,value,children}
        # structure.  Any failure falls through to the CDP path.
        # ------------------------------------------------------------------
        try:
            body_locator = page.locator("body")
            # aria_snapshot may not exist on older Playwright or mock objects
            if hasattr(body_locator, "aria_snapshot"):
                # BOUND it: aria_snapshot() is the AXTree path actually used on
                # modern Playwright (page.accessibility was removed), called on
                # every mount AND every settle/recompile. It rode only on
                # Playwright's implicit default timeout -- invisible to this
                # method's own deadline and enforced by the Node driver process,
                # which is exactly what wedges under the resource exhaustion the
                # mount-hang class is about. Wrap it in the same explicit deadline
                # the CDP path uses so a hang here falls through to CDP/stub
                # instead of stalling the whole compile.
                _aria_remaining = deadline - time.monotonic()
                if _aria_remaining <= 0:
                    raise TimeoutError("AXTree deadline exhausted before aria_snapshot")
                aria_yaml = await asyncio.wait_for(
                    body_locator.aria_snapshot(),
                    timeout=min(self._ax_timeout, _aria_remaining),
                )
                if aria_yaml and isinstance(aria_yaml, str):
                    logger.info("Head 2: Obtained aria_snapshot YAML.")
                    parsed_snapshot = self._parse_aria_snapshot(aria_yaml)
                    if parsed_snapshot:
                        await self._enrich_input_dom_identity(page, parsed_snapshot)
                        await self._enrich_clickable_dom_identity(page, parsed_snapshot)
                        await self._enrich_contenteditable(page, parsed_snapshot)
                        await self._enrich_dom_inputs(page, parsed_snapshot)
                        await self._enrich_label_operated_controls(page, parsed_snapshot)
                        await self._enrich_icon_clickables(page, parsed_snapshot)
                        fingerprint = self._generate_fingerprint(parsed_snapshot)
                        return {
                            "raw_snapshot": aria_yaml,
                            "simplified": parsed_snapshot,
                            "fingerprint": fingerprint,
                        }
        except Exception as e:
            logger.warning(f"aria_snapshot path failed: {e}. Falling back to CDP.")

        # ------------------------------------------------------------------
        # Method 2: CDP Accessibility.getFullAXTree — primary path on modern
        # Playwright (1.47+) where page.accessibility was removed.
        # Wrapped in asyncio.wait_for to prevent indefinite hangs. A single
        # failed/timed-out read used to fall straight to the empty stub tree,
        # which silently produced a ZERO-tool mount (no input_*/click_*
        # capabilities at all) on nothing more than one slow/flaky CDP
        # round-trip. We now RETRY ONCE: give the page a chance to settle
        # (networkidle, falling back to domcontentloaded) and re-attempt the
        # read with a longer timeout before giving up.
        # ------------------------------------------------------------------
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning(
                "Head 2: AXTree total deadline (%.2fs) already exhausted before "
                "the primary CDP read; skipping straight to the stub tree.",
                self._ax_total_deadline,
            )
            return self._stub_tree()
        try:
            result = await self._read_cdp_axtree(page, min(self._ax_timeout, remaining))
            # The CDP path is primary on modern Playwright; run the same DOM
            # enrichments the legacy/aria paths do (clickable disambiguation +
            # contenteditable surfacing) so they are not path-dependent.
            await self._enrich_clickable_dom_identity(page, result.get("simplified", {}))
            await self._enrich_contenteditable(page, result.get("simplified", {}))
            await self._enrich_dom_inputs(page, result.get("simplified", {}))
            await self._enrich_label_operated_controls(page, result.get("simplified", {}))
            await self._enrich_icon_clickables(page, result.get("simplified", {}))
            return result
        except asyncio.TimeoutError:
            logger.error(
                f"CDP AXTree timed out after {self._ax_timeout}s. Retrying once "
                "after a load-state wait before falling back to a stub tree."
            )
        except Exception as e:
            logger.error(
                f"CDP AXTree compilation failed: {e}. Retrying once after a "
                "load-state wait before falling back to a stub tree."
            )

        remaining = deadline - time.monotonic()
        if remaining > 0:
            try:
                await asyncio.wait_for(
                    page.wait_for_load_state("networkidle"), timeout=remaining
                )
            except Exception:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    try:
                        await asyncio.wait_for(
                            page.wait_for_load_state("domcontentloaded"),
                            timeout=remaining,
                        )
                    except Exception:
                        pass  # best-effort settle; still attempt the retry read below

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning(
                "Head 2: AXTree total deadline (%.2fs) exhausted before the "
                "retry CDP read; falling back to the stub tree.",
                self._ax_total_deadline,
            )
        else:
            retry_timeout = min(self._ax_timeout * 2, remaining)
            try:
                result = await self._read_cdp_axtree(page, retry_timeout)
                logger.info("Head 2: CDP AXTree retry succeeded after load-state wait.")
                await self._enrich_clickable_dom_identity(page, result.get("simplified", {}))
                await self._enrich_contenteditable(page, result.get("simplified", {}))
                await self._enrich_dom_inputs(page, result.get("simplified", {}))
                await self._enrich_label_operated_controls(page, result.get("simplified", {}))
                await self._enrich_icon_clickables(page, result.get("simplified", {}))
                return result
            except asyncio.TimeoutError:
                logger.error(f"CDP AXTree retry also timed out after {retry_timeout}s.")
            except Exception as e:
                logger.error(f"CDP AXTree retry also failed: {e}")

        # ------------------------------------------------------------------
        # Method 3: Graceful degradation stub — ensures callers always
        # receive the expected {raw_snapshot, simplified, fingerprint} shape.
        #
        # Made OBSERVABLE rather than silent: a stub tree means the
        # SchemaEngine will emit ZERO input_*/click_* tools for this mount --
        # previously that happened with no signal anywhere pointing back at
        # the AXTree read failure. ``compile_tree`` only receives ``page``
        # (every caller -- sdk.py, head8_archive.py, data/fetch_ladder.py --
        # invokes it as ``compiler.compile_tree(page)`` with no execution
        # context/session handle), so there is no ``context.mark_head(...)``
        # hook available to call here without inventing a new plumbing path
        # through files outside this fix's scope. A clear WARNING log is the
        # mechanism available, so a zero-tool mount is never silent.
        # ------------------------------------------------------------------
        logger.warning(
            "Head 2: AXTree read failed on both the primary attempt and the "
            "retry -- compiling to an EMPTY stub tree. Recovering visible form "
            "inputs via a direct-DOM fallback (AXTree-independent) so a heavy "
            "page is not a zero-tool mount."
        )
        stub = self._stub_tree()
        # The AXTree read can time out on a heavy JS SPA (kayak/ticketmaster and
        # other search-heavy sites -- the C17d "heavy-page" class), which used to
        # yield a ZERO-tool mount. The direct-DOM enrichments do NOT depend on
        # that read, so run them on the stub: the page's real ``<input>`` search
        # controls (and contenteditable editors) still become typeable ``input_*``
        # tools, turning "heavy page -> no tools" into "heavy page -> at least the
        # visible inputs are usable". Best-effort; each enrichment already no-ops
        # on failure and leaves the stub shape intact.
        await self._enrich_dom_inputs(page, stub["simplified"])
        await self._enrich_contenteditable(page, stub["simplified"])
        await self._enrich_label_operated_controls(page, stub["simplified"])
        await self._enrich_named_clickables(page, stub["simplified"])
        await self._enrich_icon_clickables(page, stub["simplified"])
        return stub

    @staticmethod
    def _stub_tree() -> Dict[str, Any]:
        """The graceful-degradation empty AXTree shape (Method 3)."""
        return {
            "raw_snapshot": None,
            "simplified": {"role": "Root", "name": "Fallback Page", "children": []},
            "fingerprint": hashlib.sha256(b"fallback").hexdigest(),
        }

    async def _unhide_background_subtrees(self, page: Any) -> int:
        """Temporarily clear ``aria-hidden`` on background content behind a modal.

        Standard modal practice is to mark the rest of the page
        ``aria-hidden="true"`` while a dialog is open. Chrome then drops that whole
        subtree from the accessibility tree, and since the tool menu is compiled
        from that tree, Hydra sees the dialog and nothing else. Measured on a live
        LinkedIn job search: CDP returned 623 nodes of which only 49 were not
        ignored -- ``ariaHiddenSubtree`` accounted for 536 -- so all 59 job cards,
        every filter and the pagination were absent, while the compiled menu offered
        Dismiss / Continue-with-google / Join-now and the cookie links.

        Reading the ignored nodes instead is not an option: Chrome computes no
        accessible name for them (0 of 574 had one), so the content is genuinely
        absent rather than merely flagged.

        Two conditions, because un-hiding indiscriminately would recreate the noise
        problem just removed from H3 -- ``aria-hidden`` is also the normal way to
        hide decorative icons and duplicated nav, and every spurious node competes
        for Head 4's token budget:
          * a dialog must actually be open, and
          * the hidden subtree must carry real text (>= 200 chars).

        Restores exactly what it changed via a marker attribute (see
        :meth:`_restore_background_subtrees`); it never guesses the prior state.
        This changes assistive-tech exposure only -- no navigation, no visual
        change, no click on a site-specific Dismiss control (which timed out on the
        live page anyway). Returns the number of subtrees neutralised, and never
        raises: a compile must not fail because this could not run.
        """
        try:
            return int(await page.evaluate(_JS_UNHIDE_BACKGROUND) or 0)
        except Exception as exc:  # noqa: BLE001 - never fail a compile over this
            logger.debug("Head 2: aria-hidden neutralisation skipped (%s)", exc)
            return 0

    async def _restore_background_subtrees(self, page: Any) -> None:
        """Put back every ``aria-hidden`` this compile cleared.

        Keyed off the ``data-hydra-unhid`` marker rather than a remembered list, so
        it stays correct even if the page re-rendered mid-compile. Never raises.
        """
        try:
            await page.evaluate(_JS_RESTORE_BACKGROUND)
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup
            logger.debug("Head 2: aria-hidden restore skipped (%s)", exc)

    async def _read_cdp_axtree(self, page, timeout: float) -> Dict[str, Any]:
        """Single attempt at the CDP ``Accessibility.getFullAXTree`` read.

        Raises ``asyncio.TimeoutError`` or another ``Exception`` on failure
        so the caller (``compile_tree``) can decide whether to retry; this
        helper never itself falls back to the stub tree.
        """
        cdp = await page.context.new_cdp_session(page)
        dom_attr_map: Dict[int, Dict[str, str]] = {}
        try:
            # Enable Accessibility domain; ignore errors (may already be enabled)
            try:
                await cdp.send("Accessibility.enable")
            except Exception:
                pass

            ax_tree = await asyncio.wait_for(
                cdp.send("Accessibility.getFullAXTree"),
                timeout=timeout,
            )
            # DOM-identity enrichment: while the SAME cdp session is still
            # attached, issue ONE best-effort DOM read to recover the real
            # HTML name/id attributes of form controls (keyed by
            # backendNodeId). This is a READ-only query -- not a nav/click/
            # type/scroll/cookie effect -- so H5 remains the sole owner of DOM
            # *effects*. Any failure degrades honestly to an empty map (dom_*
            # simply stay absent, exactly as before) and never fails the
            # AXTree read.
            dom_attr_map = await self._read_dom_identity_map(cdp, timeout)
        finally:
            # Always detach, even on timeout or error
            try:
                await cdp.detach()
            except Exception:
                pass

        nodes = ax_tree.get("nodes", [])
        simplified = self._simplify_cdp_nodes(nodes, dom_attr_map)
        fingerprint = self._generate_fingerprint(simplified)
        return {
            "raw_snapshot": ax_tree,
            "simplified": simplified,
            "fingerprint": fingerprint,
        }

    async def _read_dom_identity_map(
        self, cdp, timeout: float
    ) -> Dict[int, Dict[str, str]]:
        """Best-effort DOM-identity enrichment over an already-attached ``cdp``.

        Issues a single ``DOM.getDocument`` round-trip and walks the flat DOM
        tree, recording the real HTML ``name``/``id`` attributes of every
        ``input``/``textarea``/``select`` element keyed by its
        ``backendNodeId`` (which matches the AXNode ``backendDOMNodeId`` used
        by :meth:`_simplify_cdp_nodes`). CDP's ``Accessibility.getFullAXTree``
        only carries ARIA/accessibility properties -- never the literal DOM
        ``name``/``id`` -- so this recovers the one piece of ground truth the
        exact-match selector in ``head4_schema.py::_input_selector`` needs.

        Bounded and honest:
          * ``DOM.enable`` is best-effort (may already be enabled).
          * The read is wrapped in ``asyncio.wait_for(timeout=...)`` so it is a
            sub-budget of the caller's single ``compile_tree`` deadline and can
            never extend it.
          * At most ``MAX_DOM_ENRICH`` entries are recorded; the walk stops at
            the cap.
          * ANY exception / timeout returns ``{}`` -- degrading exactly to the
            previous behaviour (``dom_*`` stay absent). Enrichment must never
            fail the AXTree read.
        """
        MAX_DOM_ENRICH = 200
        FORM_TAGS = {"input", "textarea", "select"}
        result: Dict[int, Dict[str, str]] = {}
        try:
            try:
                await cdp.send("DOM.enable")
            except Exception:
                pass

            doc = await asyncio.wait_for(
                cdp.send("DOM.getDocument", {"depth": -1, "pierce": True}),
                timeout=timeout,
            )

            def parse_attrs(flat: List[Any]) -> Dict[str, str]:
                attrs: Dict[str, str] = {}
                for i in range(0, len(flat) - 1, 2):
                    attrs[str(flat[i])] = str(flat[i + 1])
                return attrs

            def walk(node: Dict[str, Any]) -> None:
                if len(result) >= MAX_DOM_ENRICH:
                    return
                node_name = str(node.get("nodeName", "")).lower()
                if node_name in FORM_TAGS:
                    backend_id = node.get("backendNodeId")
                    if backend_id is not None:
                        attrs = parse_attrs(node.get("attributes", []) or [])
                        name = attrs.get("name", "")
                        node_id = attrs.get("id", "")
                        placeholder = attrs.get("placeholder", "")
                        if name or node_id:
                            result[int(backend_id)] = {
                                "name": name,
                                "id": node_id,
                                "placeholder": placeholder,
                                "tag": node_name,
                            }
                            if len(result) >= MAX_DOM_ENRICH:
                                return
                for child in node.get("children", []) or []:
                    if len(result) >= MAX_DOM_ENRICH:
                        return
                    walk(child)
                # Shadow DOM + iframe subtrees.
                for sub in node.get("shadowRoots", []) or []:
                    if len(result) >= MAX_DOM_ENRICH:
                        return
                    walk(sub)
                content_doc = node.get("contentDocument")
                if content_doc and len(result) < MAX_DOM_ENRICH:
                    walk(content_doc)

            root = doc.get("root") if isinstance(doc, dict) else None
            if isinstance(root, dict):
                walk(root)
        except Exception:
            # Includes asyncio.TimeoutError. Honest degradation: dom_* absent.
            return {}
        return result

    _INPUT_DOM_IDENTITY_JS = r"""
    () => {
      const out = [];
      const norm = (value) => String(value || '').replace(/\s+/g, ' ').trim();
      for (const el of document.querySelectorAll('input, textarea, select')) {
        if (out.length >= 200) break;
        const type = norm(el.getAttribute('type')).toLowerCase();
        if (type === 'hidden') continue;
        const labels = el.labels ? Array.from(el.labels).map(
          (label) => norm(label.textContent)).filter(Boolean) : [];
        out.push({
          name: norm(el.getAttribute('name')),
          id: norm(el.id),
          placeholder: norm(el.getAttribute('placeholder')),
          label: norm(el.getAttribute('aria-label')) || labels[0] || '',
          tag: el.tagName.toLowerCase(),
          type,
        });
      }
      return out;
    }
    """

    async def _enrich_input_dom_identity(self, page: Any, simplified: Dict[str, Any]) -> None:
        """Post-pass: attach real DOM ``name``/``id`` to input-like nodes by
        matching their accessible name / placeholder to the live DOM.

        The legacy ``page.accessibility.snapshot()`` and ``aria_snapshot`` paths
        (tried before CDP) carry no ``backendDOMNodeId``, so the exact-id
        enrichment in ``_simplify_cdp_nodes`` can never run for them -- and on
        SPAs those paths usually win, leaving form-fill with only the accessible
        name (which is not a valid selector, e.g. saucedemo label "Username" vs
        id/name "user-name"). This best-effort CDP read recovers the real HTML
        name/id and matches them back by placeholder / accessible label. Any
        failure is a silent no-op (``dom_*`` stay absent, exactly as before);
        never fails or slows the AXTree read beyond one bounded DOM round-trip.
        """
        census: List[Dict[str, str]] = []
        evaluate = getattr(page, "evaluate", None)
        if callable(evaluate):
            try:
                raw_census = await asyncio.wait_for(
                    evaluate(self._INPUT_DOM_IDENTITY_JS), timeout=3.0
                )
                if isinstance(raw_census, list):
                    census = [
                        entry
                        for entry in raw_census[:200]
                        if isinstance(entry, dict)
                        and str(entry.get("tag") or "").lower()
                        in {"input", "textarea", "select"}
                    ]
            except Exception:
                pass

        dom_map: Dict[int, Dict[str, str]] = {}
        try:
            cdp = await page.context.new_cdp_session(page)
        except Exception:
            cdp = None
        if cdp is not None:
            try:
                dom_map = await self._read_dom_identity_map(cdp, self._ax_timeout)
            except Exception:
                dom_map = {}
            finally:
                try:
                    await cdp.detach()
                except Exception:
                    pass
        if not dom_map and not census:
            return

        def identity_key(value: Any) -> str:
            return " ".join(str(value or "").split()).lower()

        fallback_map: Dict[str, Dict[str, str]] = {}
        for entry in dom_map.values():
            for key in (
                identity_key(entry.get("placeholder")),
                identity_key(entry.get("name")),
            ):
                if key and key not in fallback_map:
                    fallback_map[key] = entry

        input_nodes: List[Dict[str, Any]] = []

        def collect(node: Any) -> None:
            if not isinstance(node, dict):
                return
            if node.get("role") in self._INPUT_LIKE_ROLES:
                input_nodes.append(node)
            for child in node.get("children", []) or []:
                collect(child)

        collect(simplified)

        def compatible(node: Dict[str, Any], entry: Dict[str, Any]) -> bool:
            role = str(node.get("role") or "").lower()
            tag = str(entry.get("tag") or "").lower()
            input_type = str(entry.get("type") or "").lower()
            if role == "radio":
                return tag == "input" and input_type == "radio"
            if role in {"checkbox", "switch"}:
                return tag == "input" and input_type == "checkbox"
            if role == "combobox":
                return tag == "select" or (
                    tag == "input"
                    and input_type not in {"radio", "checkbox", "hidden"}
                )
            if role == "slider":
                return tag == "input" and input_type == "range"
            return tag in {"input", "textarea"} and input_type not in {
                "radio",
                "checkbox",
                "hidden",
            }

        used: set[int] = set()
        cursor = 0

        def census_keys(entry: Dict[str, Any]) -> set[str]:
            return {
                key
                for key in (
                    identity_key(entry.get("label")),
                    identity_key(entry.get("placeholder")),
                    identity_key(entry.get("name")),
                )
                if key
            }

        for node in input_nodes:
            node_key = identity_key(node.get("name")) or identity_key(
                node.get("placeholder")
            )
            entry_index: Optional[int] = None

            existing_name = identity_key(node.get("dom_name"))
            existing_id = identity_key(node.get("dom_id"))
            if existing_name or existing_id:
                for index, entry in enumerate(census):
                    if index in used:
                        continue
                    if (
                        existing_id
                        and identity_key(entry.get("id")) == existing_id
                    ) or (
                        existing_name
                        and identity_key(entry.get("name")) == existing_name
                    ):
                        entry_index = index
                        break
            elif node_key:
                # Preserve document order when labels repeat (Yes/No radio
                # groups), then fall back globally for a snapshot that omitted
                # an earlier DOM control.
                ordered = [*range(cursor, len(census)), *range(0, cursor)]
                for index in ordered:
                    if index in used or not compatible(node, census[index]):
                        continue
                    if node_key in census_keys(census[index]):
                        entry_index = index
                        break
            else:
                # An unnamed AX node can still be joined safely by the ordered
                # control census. KFF's dynamically-created applicant-age
                # native select is the concrete case: AX exposes an empty name,
                # while DOM exposes name="adults[0][age]".
                for index in range(cursor, len(census)):
                    if index not in used and compatible(node, census[index]):
                        entry_index = index
                        break

            selected_entry: Optional[Dict[str, str]]
            if entry_index is not None:
                used.add(entry_index)
                cursor = max(cursor, entry_index + 1)
                selected_entry = census[entry_index]
            else:
                selected_entry = fallback_map.get(node_key) if node_key else None

            if not selected_entry:
                continue
            if selected_entry.get("name"):
                node["dom_name"] = selected_entry["name"]
            if selected_entry.get("id"):
                node["dom_id"] = selected_entry["id"]
            if selected_entry.get("tag"):
                node["dom_tag"] = selected_entry["tag"]
            if not identity_key(node.get("name")):
                recovered_name = (
                    selected_entry.get("label")
                    or selected_entry.get("placeholder")
                    or selected_entry.get("name")
                )
                if recovered_name:
                    node["name"] = str(recovered_name)

    # JS that lists every actionable element in document order with its
    # accessible text, DOM id, and a disambiguating context (the nearest
    # ancestor's distinguishing name + price). Used to turn a grid of
    # identically-named controls (six "Add to cart" buttons) into distinct,
    # price-aware, uniquely-selectable tools.
    _CLICKABLE_CONTEXT_JS = r"""
    () => {
      const out = [];
      const els = Array.from(document.querySelectorAll(
        'button, a[href], [role="button"], input[type="submit"], input[type="button"]'));
      const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
      // textContent, not innerText: innerText forces a layout reflow, which on a
      // link-heavy page (Wikipedia) x hundreds of elements x ancestor climbs was
      // catastrophically slow and hung the compile. textContent is layout-free.
      const accName = (el) => norm(el.getAttribute('aria-label') || el.textContent || el.value || '');
      const priceRe = /[$£€]\s?\d[\d.,]*/;
      for (const el of els) {
        if (out.length >= 300) break;
        const name = accName(el).slice(0, 60);
        let ctx = '', price = '';
        // Only climb for context on a GENERIC action control that actually needs
        // disambiguation -- a short-named button/submit (e.g. "Add to cart").
        // Descriptive links carry their own name; skipping them avoids the
        // expensive ancestry walk on every one of a page's links.
        const tag = el.tagName.toLowerCase();
        const isButton = tag === 'button' || tag === 'input' || el.getAttribute('role') === 'button';
        if (isButton && name.length > 0 && name.length <= 24) {
          const own = name.toLowerCase();
          let anc = el;
          for (let d = 0; d < 4 && anc; d++) {
            anc = anc.parentElement;
            if (!anc) break;
            const raw = anc.textContent || '';
            if (raw.length > 400) break;  // ancestor too big (page body) -> stop climbing
            const txt = norm(raw);
            if (!price) { const pm = txt.match(priceRe); if (pm) price = pm[0]; }
            if (!ctx) {
              const cand = anc.querySelector('a, h1, h2, h3, h4, [class*="name" i], [class*="title" i]');
              if (cand) {
                const t = norm(cand.textContent || '');
                if (t && t.toLowerCase() !== own && t.length <= 60) ctx = t;
              }
            }
            if (ctx && price) break;
          }
        }
        out.push({ text: name, id: el.id || '', ctx: ctx.slice(0, 60), price: price });
      }
      return out;
    }
    """

    async def _enrich_clickable_dom_identity(self, page: Any, simplified: Dict[str, Any]) -> None:
        """Post-pass: attach a unique DOM ``id`` and a disambiguating context
        label (nearby product name + price) to actionable AX nodes.

        A product grid renders many controls with an IDENTICAL accessible name
        (six "Add to cart" buttons), which the AX-name-only compile collapses to
        opaque ``click_add_to_cart`` / ``_2`` / ... tools with the same
        non-matching selector -- so the planner cannot pick "the cheapest item"
        and the click cannot target the right button. This best-effort JS read
        recovers each control's real DOM id (e.g. ``add-to-cart-sauce-labs-onesie``)
        and its nearby product name/price by ORDINAL among same-named controls in
        document order. Any failure is a silent no-op (fields stay absent).
        """
        try:
            # Bounded: a pathological page must never let this enrichment extend
            # the single compile_tree deadline (degrade to no context instead).
            items = await asyncio.wait_for(
                page.evaluate(self._CLICKABLE_CONTEXT_JS),
                timeout=min(4.0, float(self._ax_timeout)),
            )
        except Exception:
            return
        if not isinstance(items, list) or not items:
            return
        buckets: Dict[str, List[Dict[str, Any]]] = {}
        for it in items:
            if isinstance(it, dict):
                buckets.setdefault(str(it.get("text") or "").strip().lower(), []).append(it)
        cursor: Dict[str, int] = {}
        actionable = {"button", "link", "menuitem", "tab"}

        def walk(node: Any) -> None:
            if not isinstance(node, dict):
                return
            if str(node.get("role") or "").lower() in actionable:
                key = str(node.get("name") or "").strip().lower()
                bucket = buckets.get(key)
                if bucket:
                    idx = cursor.get(key, 0)
                    if idx < len(bucket):
                        it = bucket[idx]
                        cursor[key] = idx + 1
                        if it.get("id") and not node.get("dom_id"):
                            node["dom_id"] = str(it["id"])
                        ctx = str(it.get("ctx") or "").strip()
                        price = str(it.get("price") or "").strip()
                        if ctx:
                            node["dom_context"] = ctx
                        if price:
                            node["dom_price"] = price
            for child in node.get("children", []) or []:
                walk(child)

        walk(simplified)

    # Visible contenteditable editing surfaces (rich editors: MediaWiki
    # VisualEditor, Notion, Google Docs, TinyMCE/CKEditor, ...). The AXTree
    # exposes a bare `contenteditable` as role='document'/'generic', so head4
    # never emits an input tool for it and the agent cannot type. Stamp a stable
    # selector (id, else an idempotent data-hydra-ce attr) and return it.
    _CONTENTEDITABLE_JS = r"""
    () => {
      const vis = (el) => {
        const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
        return r.width > 20 && r.height > 20 && s.display !== 'none' && s.visibility !== 'hidden';
      };
      const out = [];
      // SEEDED PAST WHAT IS ALREADY ON THE PAGE. `let i = 0` restarted on
      // every pass while the stamped attributes persist, so a control first
      // seen on a later pass (a tab opened, an accordion expanded, an SPA
      // route changed) was handed a number an earlier element already owned
      // -- and `[data-hydra-ce="0"]` then resolves to whichever comes FIRST in
      // document order. MEASURED on mojeek's preferences: after one tab
      // click EVERY value collided, and the compiled select pointed at the
      // search box. A select fails loudly; a `type` would have silently
      // filled the wrong field.
      let i = 0;
      for (const el of document.querySelectorAll('[data-hydra-ce]')) {
        const n = parseInt(el.getAttribute('data-hydra-ce'), 10);
        if (!isNaN(n) && n >= i) i = n + 1;
      }
      for (const el of document.querySelectorAll('[contenteditable="true"],[contenteditable=""]')) {
        if (out.length >= 6) break;
        if (!el.isContentEditable || !vis(el)) continue;
        let sel = el.id ? ('#' + (window.CSS && CSS.escape ? CSS.escape(el.id) : el.id)) : null;
        if (!sel) {
          let v = el.getAttribute('data-hydra-ce');
          if (v === null) { v = String(i++); el.setAttribute('data-hydra-ce', v); }
          sel = '[data-hydra-ce="' + v + '"]';
        }
        const name = (el.getAttribute('aria-label') || el.getAttribute('aria-placeholder')
          || el.getAttribute('title') || '').replace(/\s+/g, ' ').trim();
        out.push({ selector: sel, name: name || 'editor' });
      }
      return out;
    }
    """

    async def _enrich_contenteditable(self, page: Any, simplified: Dict[str, Any]) -> None:
        """Surface contenteditable editing surfaces as typeable input nodes by
        injecting a synthetic textbox node (with a stable selector) so head4's
        existing input path emits an ``input_*`` tool the agent can type into.
        Best-effort; bounded; never raises."""
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate) or not isinstance(simplified, dict):
            return
        try:
            items = await asyncio.wait_for(evaluate(self._CONTENTEDITABLE_JS), timeout=3.0)
        except Exception:
            return
        if not isinstance(items, list) or not items:
            return
        children = simplified.setdefault("children", [])
        for it in items:
            if not isinstance(it, dict) or not it.get("selector"):
                continue
            children.append({
                "role": "textbox",
                "name": str(it.get("name") or "editor"),
                "value": "",
                "contenteditable": True,
                "selector_hint": str(it.get("selector")),
            })

    # Visible DOM form inputs that the accessibility snapshot can MISS: some SPAs
    # render real ``<input aria-label=...>`` / ``[role=combobox]`` search controls
    # (kayak's From/To flight fields, many faceted-search widgets) that never
    # appear as textbox/combobox nodes in the aria/AX snapshot, so head4 emits no
    # ``input_*`` tool and the agent -- having no way to fill the search form --
    # falls back to clicking promo/SEO links. Stamp a stable selector (id, else an
    # idempotent data-hydra-in attr) and return each with its accessible name.
    _DOM_INPUTS_JS = r"""
    () => {
      const vis = (el) => {
        const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
        return r.width > 20 && r.height > 8 && s.display !== 'none'
          && s.visibility !== 'hidden' && s.opacity !== '0';
      };
      const TYPES = new Set([
        'text','search','email','tel','url','number','password','file',''
      ]);
      const nameOf = (el) => {
        let n = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
        if (!n && el.labels && el.labels.length) n = el.labels[0].textContent || '';
        if (!n) n = el.getAttribute('title') || el.getAttribute('name') || '';
        return String(n).replace(/\s+/g, ' ').trim();
      };
      const formContext = (el) => {
        const form = el.closest('form');
        if (!form) return { form_name: '', submit_name: '' };
        let formName = form.getAttribute('aria-label') || form.getAttribute('title') || '';
        if (!formName) {
          const heading = form.querySelector('legend, h1, h2, h3, h4, [role="heading"]');
          if (heading) formName = heading.textContent || '';
        }
        const submit = form.querySelector(
          'button[type="submit"], input[type="submit"], button:not([type])');
        let submitName = '';
        if (submit) {
          submitName = submit.getAttribute('aria-label') || submit.getAttribute('value')
            || submit.textContent || '';
        }
        const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim().slice(0, 80);
        return { form_name: clean(formName), submit_name: clean(submitName) };
      };
      const out = [];
      // SEEDED PAST WHAT IS ALREADY ON THE PAGE. `let i = 0` restarted on
      // every pass while the stamped attributes persist, so a control first
      // seen on a later pass (a tab opened, an accordion expanded, an SPA
      // route changed) was handed a number an earlier element already owned
      // -- and `[data-hydra-in="0"]` then resolves to whichever comes FIRST in
      // document order. MEASURED on mojeek's preferences: after one tab
      // click EVERY value collided, and the compiled select pointed at the
      // search box. A select fails loudly; a `type` would have silently
      // filled the wrong field.
      let i = 0;
      for (const el of document.querySelectorAll('[data-hydra-in]')) {
        const n = parseInt(el.getAttribute('data-hydra-in'), 10);
        if (!isNaN(n) && n >= i) i = n + 1;
      }
      // `select` is listed explicitly: [role="combobox"] is an ATTRIBUTE selector, so
      // it matches only an element carrying an EXPLICIT role. A native <select> has the
      // combobox role implicitly and never matched -- this fallback could not see a
      // dropdown at all. The AXTree path does surface them (KFF's
      // input_1_select_a_state comes from a <select>), but this DOM pass is the safety
      // net for a thin AXTree / unavailable CDP, and a degraded compile is exactly what
      // costs board classes -- one C17a run offered the driver 1 page tool where a clean
      // mount offers 53. In that case every dropdown was invisible.
      const els = document.querySelectorAll(
        'input, textarea, select, [role="combobox"], [role="searchbox"]');
      for (const el of els) {
        if (out.length >= 12) break;
        const tag = el.tagName.toLowerCase();
        let inputType = '';
        if (tag === 'input') {
          inputType = (el.getAttribute('type') || 'text').toLowerCase();
          if (!TYPES.has(inputType)) continue;
        }
        // Production upload widgets normally hide the native <input type=file>
        // behind a styled button. Playwright can still set files on that exact
        // input, so visibility is not a valid reason to omit this capability.
        if ((inputType !== 'file' && !vis(el)) || el.disabled || el.readOnly) continue;
        const name = nameOf(el);
        let sel = el.id ? ('#' + (window.CSS && CSS.escape ? CSS.escape(el.id) : el.id)) : null;
        if (!sel) {
          let v = el.getAttribute('data-hydra-in');
          if (v === null) { v = String(i++); el.setAttribute('data-hydra-in', v); }
          sel = '[data-hydra-in="' + v + '"]';
        }
        const context = formContext(el);
        out.push({
          selector: sel,
          name: name,
          // THE IDENTITY THIS ELEMENT WAS FOUND BY, handed back so the compiler
          // can build a selector that survives a navigation. `sel` above may be
          // a `data-hydra-in` attribute WRITTEN onto this document; it does not
          // exist in the next one. `name` here is the ACCESSIBLE name, so these
          // are additional, never a replacement.
          dom_name: String(el.getAttribute('name') || ''),
          dom_id: String(el.id || ''),
          tag: tag,
          input_type: String(el.getAttribute('type') || '').toLowerCase(),
          accept: String(el.getAttribute('accept') || ''),
          multiple: Boolean(el.multiple),
          autocomplete: String(el.getAttribute('autocomplete') || '').toLowerCase(),
          required: Boolean(el.required || el.getAttribute('aria-required') === 'true'),
          form_name: context.form_name,
          submit_name: context.submit_name,
          ordinal: out.length + 1,
        });
      }
      return out;
    }
    """

    # Visible icon-only clickables (nav icons: saucedemo's cart <a
    # class="shopping_cart_link" href="cart.html" data-test="shopping-cart-link">,
    # header account/search icons, ...). These have NO accessible name (no text,
    # no aria-label -- a numeric badge like a cart count does not count as a
    # name), so head4's click branch skips them (``if name:``) and the agent has
    # NO tool to reach e.g. the cart/checkout page. Derive a name from the
    # machine token (priority: data-test > href basename > id > class-token),
    # stamp a stable selector (id, else an idempotent data-hydra-ic attr) and
    # return each. Named clickables are untouched -- they already compile.
    _ICON_CLICKABLES_JS = r"""
    () => {
      const vis = (el) => {
        const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
        return r.width > 8 && r.height > 8 && s.display !== 'none'
          && s.visibility !== 'hidden' && s.opacity !== '0';
      };
      // A name is MEANINGFUL only if it contains a letter: a bare cart-count
      // badge ("1"), a glyph arrow, etc. do not name the control.
      const meaningful = (n) => n && /[a-zA-Z]/.test(n);
      const accName = (el) => {
        let n = String(el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
        if (!meaningful(n)) n = String(el.getAttribute('aria-label') || '').trim();
        if (!meaningful(n)) n = String(el.getAttribute('title') || '').trim();
        if (!meaningful(n)) {
          const img = el.querySelector('img[alt], svg title');
          if (img) n = String(img.getAttribute ? (img.getAttribute('alt') || img.textContent || '') : '').trim();
        }
        if (!meaningful(n) && el.getAttribute('aria-labelledby')) n = 'labelledby';
        return meaningful(n) ? n : '';
      };
      const tokenOf = (el) => {
        const dt = el.getAttribute('data-test') || el.getAttribute('data-testid')
          || el.getAttribute('data-qa');
        if (dt) return dt;
        const href = el.getAttribute('href');
        if (href && href !== '#' && !/^(javascript|mailto|tel):/i.test(href)) {
          let base = href.split('#')[0].split('?')[0].replace(/\/+$/, '');
          base = base.substring(base.lastIndexOf('/') + 1).replace(/\.[a-z0-9]+$/i, '');
          if (base) return base;
        }
        if (el.id) return el.id;
        for (const c of String(el.getAttribute('class') || '').split(/\s+/)) {
          if (c.length >= 4 && /[a-zA-Z]/.test(c)) return c;
        }
        return '';
      };
      const out = []; const seen = new Set();
      let i = document.querySelectorAll('[data-hydra-ic]').length;
      for (const el of document.querySelectorAll('a, button, [role="button"]')) {
        if (out.length >= 8) break;
        if (!vis(el) || el.disabled) continue;
        if (el.tagName.toLowerCase() === 'a' && !(
          el.getAttribute('href')
          || el.getAttribute('role')
          || el.getAttribute('onclick')
          || el.hasAttribute('tabindex')
          || el.getAttribute('data-test')
          || el.getAttribute('data-testid')
          || el.getAttribute('data-qa')
        )) continue;
        if (accName(el)) continue;  // named -> already compiles normally
        const name = String(tokenOf(el)).replace(/[_\-.]+/g, ' ')
          .replace(/\s+/g, ' ').trim();
        if (!name || name.length < 2 || name.length > 40 || !/[a-zA-Z]/.test(name)) continue;
        const key = name.toLowerCase();
        if (seen.has(key)) continue;
        seen.add(key);
        let sel = el.id ? ('#' + (window.CSS && CSS.escape ? CSS.escape(el.id) : el.id)) : null;
        if (!sel) {
          let v = el.getAttribute('data-hydra-ic');
          if (v === null) { v = String(i++); el.setAttribute('data-hydra-ic', v); }
          sel = '[data-hydra-ic="' + v + '"]';
        }
        const role = el.tagName.toLowerCase() === 'a' ? 'link' : 'button';
        out.push({ selector: sel, name: name, role: role });
      }
      return out;
    }
    """

    # Direct-DOM recovery of NAMED clickables (buttons / links / [role=button] /
    # submit inputs WITH visible text). The inverse of _ICON_CLICKABLES_JS, used
    # ONLY on the empty-stub fallback: when the AXTree read fails (e.g. a
    # non-Chromium stealth engine where CDP Accessibility.getFullAXTree is
    # unavailable, or a heavy SPA that times out the read), the tree is empty, so
    # the page's primary nav/action controls ("Search", "Concerts", "Sign in")
    # never became click tools and the agent had only recovered inputs. This
    # recovers them AXTree-independently so a non-Chromium / heavy mount is a
    # usable interactive surface rather than a near-zero-tool stub.
    # A control a human operates BY ITS LABEL, when the control itself is not
    # reachable. MEASURED on mojeek.com/preferences (the C17c target), the
    # CSS-only tab pattern:
    #
    #   <input type="radio" name="tab" id="search">   display:none, 0x0
    #   <label for="search">Search Results</label>    visible, inline-block
    #
    # The AX tree omits a `display:none` node and every `vis()` predicate here
    # rejects it, so NOTHING in the compiled menu could switch tabs -- three of
    # the four preference panels, including `select[name=t]` ("Results per
    # page"), were permanently unreachable. C17c's whole live run was `navigate`
    # then `click_save`, because Save was the only thing it had been given.
    #
    # The same shape is everywhere on the real web: styled radios and
    # checkboxes, toggle switches, segmented controls, and the hidden
    # `input[type=file]` that `_DOM_INPUTS_JS` already keeps on exactly this
    # reasoning -- "visibility is not a valid reason to omit this capability".
    #
    # SCOPED HARD, because Head 4 drops tools at a 4,000-token budget and a
    # careless enricher would evict the page's real controls:
    #   * only a label whose control is genuinely unreachable (a visible control
    #     already compiles from the AX tree; emitting its label too would hand
    #     the driver two tools for one control);
    #   * capped at 8, like the icon pass;
    #   * deduped by name against what the tree already carries.
    _LABEL_CONTROLS_JS = r"""
    () => {
      const vis = (el) => {
        const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
        return r.width > 8 && r.height > 8 && s.display !== 'none'
          && s.visibility !== 'hidden' && s.opacity !== '0';
      };
      const needsItsLabel = (lab) => {
        const id = lab.htmlFor || lab.getAttribute('for') || '';
        if (!id) return false;
        let ctl = null;
        try { ctl = document.getElementById(id); } catch (e) { ctl = null; }
        // `for` pointing at nothing -- or at a non-control, as mojeek's
        // `for="safe"` points at an <hr id="safe"> -- means the label is the
        // only handle there is.
        if (!ctl) return true;
        const t = ctl.tagName.toLowerCase();
        if (t !== 'input' && t !== 'select' && t !== 'textarea' && t !== 'button') return true;
        if (ctl.disabled) return false;
        return !vis(ctl);
      };
      const out = []; const seen = new Set();
      let i = document.querySelectorAll('[data-hydra-lc]').length;
      for (const lab of document.querySelectorAll('label[for]')) {
        if (out.length >= 8) break;
        if (!vis(lab)) continue;
        if (!needsItsLabel(lab)) continue;
        const name = String(lab.innerText || lab.textContent || '')
          .replace(/\s+/g, ' ').trim().slice(0, 80);
        if (name.length < 2 || !/[a-zA-Z]/.test(name)) continue;
        const key = name.toLowerCase();
        if (seen.has(key)) continue;
        seen.add(key);
        let sel = lab.id ? ('#' + (window.CSS && CSS.escape ? CSS.escape(lab.id) : lab.id)) : null;
        if (!sel) {
          const mark = 'hlc' + (i++);
          lab.setAttribute('data-hydra-lc', mark);
          sel = '[data-hydra-lc="' + mark + '"]';
        }
        out.push({ name: name, selector: sel });
      }
      return out;
    }
    """

    _NAMED_CLICKABLES_JS = r"""
    () => {
      const vis = (el) => {
        const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
        return r.width > 8 && r.height > 8 && s.display !== 'none'
          && s.visibility !== 'hidden' && s.opacity !== '0';
      };
      const meaningful = (n) => n && /[a-zA-Z]/.test(n);
      const accName = (el) => {
        let n = String(el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
        if (!meaningful(n)) n = String(el.getAttribute('aria-label') || '').trim();
        if (!meaningful(n)) n = String(el.getAttribute('title') || '').trim();
        return meaningful(n) ? n : '';
      };
      const out = []; const seen = new Set();
      let i = document.querySelectorAll('[data-hydra-nc]').length;
      const sels = 'a[href], button, [role="button"], input[type="submit"], input[type="button"]';
      for (const el of document.querySelectorAll(sels)) {
        if (out.length >= 30) break;
        if (!vis(el) || el.disabled) continue;
        let name = accName(el);
        if (!meaningful(name) && el.tagName.toLowerCase() === 'input') name = String(el.value || '').trim();
        if (!meaningful(name)) continue;   // nameless -> handled by the icon path
        name = name.replace(/\s+/g, ' ').trim().slice(0, 80);
        if (name.length < 2) continue;
        const key = name.toLowerCase();
        if (seen.has(key)) continue;
        seen.add(key);
        let sel = el.id ? ('#' + (window.CSS && CSS.escape ? CSS.escape(el.id) : el.id)) : null;
        if (!sel) {
          let v = el.getAttribute('data-hydra-nc');
          if (v === null) { v = String(i++); el.setAttribute('data-hydra-nc', v); }
          sel = '[data-hydra-nc="' + v + '"]';
        }
        const role = el.tagName.toLowerCase() === 'a' ? 'link' : 'button';
        out.push({ selector: sel, name: name, role: role });
      }
      return out;
    }
    """

    # Clickable roles used for deduping derived icon names against controls the
    # snapshot already named (head4's click branch roles).
    # `option`/`menuitem` joined head4's click branch (APP-11/FORM-04/FORM-31);
    # this set must track it, or an autocomplete suggestion already named in the
    # tree gets re-added below as a synthetic link and the planner sees the same
    # choice twice under two different tool names.
    _CLICKABLE_ROLES = frozenset(
        {"button", "link", "checkbox", "radio", "switch", "option", "menuitem"}
    )

    async def _enrich_icon_clickables(self, page: Any, simplified: Dict[str, Any]) -> None:
        """Surface visible icon-only clickables (nameless ``a[href]``/``button``/
        ``[role=button]`` with a meaningful machine token) as synthetic
        link/button nodes carrying a derived name + stable ``selector_hint`` so
        head4 emits a click tool the agent can actually invoke (see
        :attr:`_ICON_CLICKABLES_JS` for why saucedemo's cart icon needs this).
        Deduped by derived name against clickables already named in the tree.
        Best-effort; bounded; never raises."""
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate) or not isinstance(simplified, dict):
            return
        try:
            items = await asyncio.wait_for(evaluate(self._ICON_CLICKABLES_JS), timeout=3.0)
        except Exception:
            return
        if not isinstance(items, list) or not items:
            return
        existing: set[str] = set()

        def _collect(node: Any) -> None:
            if not isinstance(node, dict):
                return
            if str(node.get("role") or "").lower() in self._CLICKABLE_ROLES:
                nm = str(node.get("name") or "").strip().lower()
                if nm:
                    existing.add(nm)
            for c in node.get("children", []) or []:
                _collect(c)

        _collect(simplified)
        children = simplified.setdefault("children", [])
        for it in items:
            if not isinstance(it, dict) or not it.get("selector"):
                continue
            nm = str(it.get("name") or "").strip()
            if not nm or nm.lower() in existing:
                continue
            role = str(it.get("role") or "link")
            children.append({
                "role": role if role in ("link", "button") else "link",
                "name": nm,
                "value": "",
                "selector_hint": str(it.get("selector")),
            })
            existing.add(nm.lower())

    async def _enrich_label_operated_controls(self, page: Any, simplified: Dict[str, Any]) -> None:
        """Surface a control whose only operable surface is its visible label.

        See `_LABEL_CONTROLS_JS` for the measurement. Unlike
        :meth:`_enrich_named_clickables` this runs on the HEALTHY path too,
        because the defect is not a thin AXTree -- the tree is complete and
        correct, and a `display:none` radio is simply not in it. Deduped against
        names the tree already carries, capped in the JS, best-effort, never
        raises.
        """
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate) or not isinstance(simplified, dict):
            return
        try:
            items = await asyncio.wait_for(evaluate(self._LABEL_CONTROLS_JS), timeout=3.0)
        except Exception:
            return
        if not isinstance(items, list) or not items:
            return
        existing: set[str] = set()

        def _collect(node: Any) -> None:
            if not isinstance(node, dict):
                return
            nm = str(node.get("name") or "").strip().lower()
            if nm:
                existing.add(nm)
            for c in node.get("children", []) or []:
                _collect(c)

        _collect(simplified)
        children = simplified.setdefault("children", [])
        for it in items:
            if not isinstance(it, dict) or not it.get("selector"):
                continue
            nm = str(it.get("name") or "").strip()
            if not nm or nm.lower() in existing:
                continue
            existing.add(nm.lower())
            children.append({
                "role": "button",
                "name": nm,
                "value": "",
                "selector_hint": str(it.get("selector")),
            })

    async def _enrich_named_clickables(self, page: Any, simplified: Dict[str, Any]) -> None:
        """Surface visible NAMED clickables (buttons/links/[role=button]/submit
        inputs with visible text) as click nodes via direct DOM. The named
        counterpart of :meth:`_enrich_icon_clickables`, intended for the
        empty-stub fallback: when the AXTree read failed the tree carries none of
        the page's primary controls, so this recovers them AXTree-independently.
        Deduped by name against clickables already in the tree, so it is a no-op
        on a healthy tree that already named them. Best-effort; bounded; never
        raises."""
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate) or not isinstance(simplified, dict):
            return
        try:
            items = await asyncio.wait_for(evaluate(self._NAMED_CLICKABLES_JS), timeout=3.0)
        except Exception:
            return
        if not isinstance(items, list) or not items:
            return
        existing: set[str] = set()

        def _collect(node: Any) -> None:
            if not isinstance(node, dict):
                return
            if str(node.get("role") or "").lower() in self._CLICKABLE_ROLES:
                nm = str(node.get("name") or "").strip().lower()
                if nm:
                    existing.add(nm)
            for c in node.get("children", []) or []:
                _collect(c)

        _collect(simplified)
        children = simplified.setdefault("children", [])
        for it in items:
            if not isinstance(it, dict) or not it.get("selector"):
                continue
            nm = str(it.get("name") or "").strip()
            if not nm or nm.lower() in existing:
                continue
            role = str(it.get("role") or "link")
            children.append({
                "role": role if role in ("link", "button") else "button",
                "name": nm,
                "value": "",
                "selector_hint": str(it.get("selector")),
            })
            existing.add(nm.lower())

    async def _enrich_dom_inputs(self, page: Any, simplified: Dict[str, Any]) -> None:
        """Surface visible DOM form inputs the accessibility snapshot missed as
        typeable textbox nodes, so head4 emits an ``input_*`` tool for each (see
        :attr:`_DOM_INPUTS_JS` for why kayak-style search widgets need this).
        Deduped by accessible name against inputs already in the tree, so a
        normal form whose inputs the snapshot already captured is unchanged.
        Best-effort; bounded; never raises."""
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate) or not isinstance(simplified, dict):
            return
        try:
            items = await asyncio.wait_for(evaluate(self._DOM_INPUTS_JS), timeout=3.0)
        except Exception:
            return
        if not isinstance(items, list) or not items:
            return
        existing: set[str] = set()

        def _collect(node: Any) -> None:
            if not isinstance(node, dict):
                return
            if str(node.get("role") or "") in self._INPUT_LIKE_ROLES:
                nm = str(node.get("name") or "").strip().lower()
                if nm:
                    existing.add(nm)
            for c in node.get("children", []) or []:
                _collect(c)

        _collect(simplified)
        children = simplified.setdefault("children", [])
        fallback_counts: Dict[str, int] = {}
        for item in items:
            if not isinstance(item, dict) or str(item.get("name") or "").strip():
                continue
            base = self._contextual_dom_input_name(item)
            fallback_counts[base.lower()] = fallback_counts.get(base.lower(), 0) + 1
        for it in items:
            if not isinstance(it, dict) or not it.get("selector"):
                continue
            nm = str(it.get("name") or "").strip()
            if not nm:
                base = self._contextual_dom_input_name(it)
                nm = self._contextual_dom_input_name(
                    it, disambiguate=fallback_counts.get(base.lower(), 0) > 1
                )
            if not nm or nm.lower() in existing:
                continue
            # A <select> is emitted as `combobox`, matching what the AXTree produces
            # for the same element, so head4 treats a fallback-discovered dropdown
            # exactly as an AXTree-discovered one rather than as a fake textbox.
            # Absent `tag` (older payload shape) keeps the original textbox default.
            tag = str(it.get("tag") or "").lower()
            input_type = str(it.get("input_type") or "").lower()
            if tag == "select":
                role = "combobox"
            elif tag == "input" and input_type == "file":
                role = "fileupload"
            else:
                role = "textbox"
            children.append({
                "role": role,
                "name": nm,
                "value": "",
                "selector_hint": str(it.get("selector")),
                "dom_tag": tag,
                # Carried so `head4_schema._input_selector` can build the durable
                # `select[name="t"]` probe instead of falling back to the stamped
                # handle in `selector_hint`. A control with NEITHER -- a bare
                # contenteditable -- still gets the stamp, which is the case it
                # exists for.
                **({"dom_name": str(it.get("dom_name") or "")} if it.get("dom_name") else {}),
                **({"dom_id": str(it.get("dom_id") or "")} if it.get("dom_id") else {}),
                **({
                    "input_type": "file",
                    "accept": str(it.get("accept") or ""),
                    "multiple": bool(it.get("multiple")),
                } if role == "fileupload" else {}),
            })
            existing.add(nm.lower())

    @staticmethod
    def _contextual_dom_input_name(item: Dict[str, Any], *, disambiguate: bool = False) -> str:
        """Give an unlabelled visible form control a bounded, truthful name.

        Some production forms expose no accessible label, placeholder, or HTML
        ``name`` for a required field. Dropping that control makes the form
        impossible to operate. The control type and its enclosing form/submit
        label are still observable facts, so use those without guessing a
        semantic such as "email" when the page did not provide one.
        """
        tag = str(item.get("tag") or "input").strip().lower()
        input_type = str(item.get("input_type") or "text").strip().lower()
        autocomplete = str(item.get("autocomplete") or "").strip().lower()
        descriptors = {
            "email": "email field",
            "search": "search field",
            "password": "password field",
            "tel": "telephone field",
            "url": "URL field",
            "number": "number field",
            "file": "file upload",
        }
        if tag == "select":
            descriptor = "selection field"
        elif tag == "textarea":
            descriptor = "text area"
        else:
            descriptor = descriptors.get(input_type, "text field")
        if descriptor == "text field" and autocomplete not in {"", "off", "on"}:
            token = re.sub(r"[^a-z0-9]+", " ", autocomplete).strip()
            if token:
                descriptor = f"{token} field"

        prefix = "Required " if bool(item.get("required")) else ""
        ordinal = ""
        if disambiguate:
            try:
                ordinal = f" {max(1, int(item.get('ordinal') or 1))}"
            except (TypeError, ValueError):
                ordinal = " 1"
        context = str(item.get("form_name") or item.get("submit_name") or "")
        context = re.sub(r"\s+", " ", context).strip()[:80]
        suffix = f" for {context}" if context else ""
        return f"{prefix}{descriptor}{ordinal}{suffix}"

    def _simplify_node(self, node: Dict[str, Any]) -> Dict[str, Any]:
        """Filters AXTree nodes to extract semantic controls (inputs, buttons, links).

        Note: this (legacy ``page.accessibility.snapshot()``) node shape never
        carries the raw HTML ``name``/``id`` DOM attributes -- only the
        computed accessible ``name`` (see ``_simplify_cdp_nodes`` below for
        the full explanation, which applies identically here and to the
        aria_snapshot path). ``head4_schema.py``'s ``_input_selector`` treats
        the absence of ``dom_name``/``dom_id`` accordingly.
        """
        simplified = {
            "role": node.get("role", "unknown"),
            "name": node.get("name", ""),
            "value": node.get("value", "")
        }
        
        # Only keep interesting attributes
        for attr in ["placeholder", "description", "checked", "expanded", "disabled", "focused", "required"]:
            if attr in node:
                simplified[attr] = node[attr]
                
        children = []
        for child in node.get("children", []):
            simplified_child = self._simplify_node(child)
            # Prune generic layouts with no content or children to optimize tokens
            if simplified_child["role"] in ["generic", "None"] and not simplified_child["name"] and not simplified_child.get("children"):
                continue
            children.append(simplified_child)
            
        if children:
            simplified["children"] = children
            
        return simplified

    # AX roles whose underlying DOM element is an editable/selectable form
    # control -- the only nodes for which a real HTML ``name``/``id`` from the
    # DOM-identity map is meaningful to attach.
    _INPUT_LIKE_ROLES = frozenset({
        "textbox", "searchbox", "combobox", "fileupload", "checkbox", "radio",
        "switch", "spinbutton", "slider",
    })

    def _simplify_cdp_nodes(
        self,
        nodes: List[Dict[str, Any]],
        dom_attr_map: Optional[Dict[int, Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Converts raw CDP nodes list into a parent-child simplified tree structure.

        DOM-identity enrichment: CDP's ``Accessibility.getFullAXTree``
        ``AXNode.properties`` only ever carries ARIA/accessibility properties
        (``placeholder``, ``disabled``, ``focused``, ``checked``, ``expanded``,
        ``required`` -- see the loop below) -- never the raw HTML ``name``/
        ``id`` attributes, which live on the DOM node. When ``dom_attr_map``
        is supplied (a best-effort, bounded ``backendNodeId -> {name, id}``
        lookup built by :meth:`_read_dom_identity_map` over the same CDP
        session), each input-like AX node's ``backendDOMNodeId`` is looked up
        and its real ``name``/``id`` attached as ``dom_name``/``dom_id`` (only
        when non-empty). ``head4_schema.py``'s ``_input_selector`` then emits a
        precise exact-match selector (``input[name="..."]`` / ``#id``) instead
        of relying on the fuzzy ``adaptive_locate`` fallback. When the map is
        absent/empty (older Playwright paths, or an enrichment failure), the
        behaviour is exactly as before: ``dom_name``/``dom_id`` stay absent and
        only the ``placeholder``/``aria-label`` probes (which can genuinely
        match the accessible name) are produced. The legacy
        ``page.accessibility.snapshot()`` and ``aria_snapshot()`` paths cannot
        supply ``backendDOMNodeId`` and therefore remain honestly dom_*-absent.
        """
        if not nodes:
            return {"role": "Root", "name": "", "children": []}

        dom_attr_map = dom_attr_map or {}

        # Index nodes by id
        node_map = {n["nodeId"]: n for n in nodes}

        # SPA fallback index: DOM placeholder / name -> {name,id}. On a
        # re-rendering SPA (React) the AXNode ``backendDOMNodeId`` can drift
        # between the AXTree read and the DOM read, so the exact-id lookup below
        # misses even though the DOM identity WAS recovered. Recover it by the
        # field's placeholder / accessible label instead.
        label_map: Dict[str, Dict[str, str]] = {}
        for _e in dom_attr_map.values():
            for _k in (str(_e.get("placeholder") or "").strip().lower(),
                       str(_e.get("name") or "").strip().lower()):
                if _k and _k not in label_map:
                    label_map[_k] = _e

        def build_node(node_id: str) -> Dict[str, Any]:
            n = node_map[node_id]
            role = n.get("role", {}).get("value", "unknown")
            simplified = {
                "role": role,
                "name": n.get("name", {}).get("value", ""),
                "value": n.get("value", {}).get("value", "")
            }
            # Add attributes
            for prop in n.get("properties", []):
                prop_name = prop.get("name")
                val = prop.get("value", {}).get("value")
                if prop_name in ["placeholder", "disabled", "focused", "checked", "expanded", "required"] and val is not None:
                    simplified[prop_name] = val
                # C-F2: capture url/href from CDP properties for link nodes
                elif prop_name in ["url", "href"] and val is not None:
                    simplified["url"] = val

            # DOM-identity enrichment for input-like controls only.
            if dom_attr_map and role in self._INPUT_LIKE_ROLES:
                backend_id = n.get("backendDOMNodeId")
                entry = None
                if backend_id is not None:
                    entry = dom_attr_map.get(int(backend_id))
                # SPA fallback: backendDOMNodeId drifted -> recover by matching
                # this control's accessible name / placeholder to a DOM input
                # with the same placeholder (e.g. AX name "Username" <-> input
                # placeholder "Username", id/name "user-name").
                if entry is None and label_map:
                    label = (
                        str(simplified.get("name") or "").strip().lower()
                        or str(simplified.get("placeholder") or "").strip().lower()
                    )
                    if label:
                        entry = label_map.get(label)
                if entry:
                    if entry.get("name"):
                        simplified["dom_name"] = entry["name"]
                    if entry.get("id"):
                        simplified["dom_id"] = entry["id"]
                    if entry.get("tag"):
                        simplified["dom_tag"] = entry["tag"]

            child_ids = [c for c in n.get("childIds", []) if c in node_map]
            children = [build_node(cid) for cid in child_ids]
            if children:
                simplified["children"] = children
            return simplified

        # Start with root node (usually index 0 or node with role 'RootWebArea' / 'document')
        root_node = nodes[0]
        for node in nodes:
            if node.get("role", {}).get("value") in ["RootWebArea", "document"]:
                root_node = node
                break
                
        return build_node(root_node["nodeId"])

    def _generate_fingerprint(self, simplified: Dict[str, Any]) -> str:
        """Generates a stable sha256 hash of the page's semantic control structure."""
        def structural_hash(node: Dict[str, Any]) -> List[Any]:
            # Include role, name, placeholder, but ignore actual inputs/values
            node_repr = [node["role"], node["name"], node.get("placeholder", "")]
            child_reprs = []
            for child in node.get("children", []):
                child_reprs.append(structural_hash(child))
            if child_reprs:
                node_repr.append(child_reprs)
            return node_repr
            
        structure_str = json.dumps(structural_hash(simplified), sort_keys=True)
        return hashlib.sha256(structure_str.encode("utf-8")).hexdigest()

    def compile_capabilities(
        self,
        compiled_page: Dict[str, Any],
        *,
        namespace: str,
        fallback_chain: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Emit canonical capability IR from Head 2's compiled AXTree output."""
        if not isinstance(compiled_page, dict):
            return []

        root = compiled_page.get("simplified")
        if not isinstance(root, dict):
            root = compiled_page
        if not isinstance(root, dict):
            return []

        tools: List[Dict[str, Any]] = []
        for index, form_node in enumerate(self._iter_form_nodes(root), start=1):
            tools.append(self._h2_form_tool(form_node, index))

        for index, item in enumerate(self._iter_route_transition_nodes(root), start=1):
            node = item["node"]
            path = item["path"]
            raw_url = str(node.get("url") or node.get("href") or "").strip()
            if not raw_url or raw_url == "#":
                continue
            tools.append(self._h2_link_tool(node, raw_url, "route_transition", path, index))

        for index, item in enumerate(self._iter_link_nodes(root), start=1):
            node = item["node"]
            path = item["path"]
            raw_url = str(node.get("url") or node.get("href") or "").strip()
            if not raw_url or raw_url == "#":
                continue
            source_type = "download" if self._looks_like_download(raw_url) else "html_link"
            tools.append(self._h2_link_tool(node, raw_url, source_type, path, index))

        return tools_to_capabilities(
            tools,
            namespace=namespace,
            fallback_chain=fallback_chain,
        )

    def _iter_link_nodes(self, root: Dict[str, Any]) -> List[Dict[str, Any]]:
        found: List[Dict[str, Any]] = []

        def walk(node: Any, path: List[int]) -> None:
            if not isinstance(node, dict):
                return
            role = str(node.get("role") or "").lower()
            if role == "link" and (node.get("url") or node.get("href")):
                found.append({"node": node, "path": list(path)})
            children = node.get("children") or []
            if isinstance(children, list):
                for child_index, child in enumerate(children):
                    walk(child, [*path, child_index])

        walk(root, [])
        return found

    def _iter_route_transition_nodes(self, root: Dict[str, Any]) -> List[Dict[str, Any]]:
        found: List[Dict[str, Any]] = []
        route_roles = {"tab", "menuitem", "treeitem", "button"}

        def walk(node: Any, path: List[int]) -> None:
            if not isinstance(node, dict):
                return
            role = str(node.get("role") or "").lower()
            if role in route_roles and (node.get("url") or node.get("href")):
                found.append({"node": node, "path": list(path)})
            children = node.get("children") or []
            if isinstance(children, list):
                for child_index, child in enumerate(children):
                    walk(child, [*path, child_index])

        walk(root, [])
        return found

    def _iter_form_nodes(self, root: Dict[str, Any]) -> List[Dict[str, Any]]:
        explicit_forms: List[Dict[str, Any]] = []

        def walk(node: Any) -> None:
            if not isinstance(node, dict):
                return
            role = str(node.get("role") or "").lower()
            if role in {"form", "group", "region"} and self._form_parts(node):
                explicit_forms.append(node)
            children = node.get("children") or []
            if isinstance(children, list):
                for child in children:
                    walk(child)

        walk(root)
        if explicit_forms:
            return explicit_forms
        return [root] if self._form_parts(root) else []

    def _form_parts(self, node: Dict[str, Any]) -> Optional[Dict[str, List[Dict[str, Any]]]]:
        inputs: List[Dict[str, Any]] = []
        buttons: List[Dict[str, Any]] = []

        def walk(current: Any) -> None:
            if not isinstance(current, dict):
                return
            role = str(current.get("role") or "").lower()
            if role in {"textbox", "searchbox", "combobox", "input", "checkbox", "radio", "switch"}:
                inputs.append(current)
            elif role == "button" and str(current.get("name") or "").strip():
                buttons.append(current)
            for child in current.get("children") or []:
                walk(child)

        walk(node)
        if not inputs or not buttons:
            return None
        submit_buttons = [button for button in buttons if self._looks_like_submit_button(button)]
        return {"inputs": inputs, "buttons": submit_buttons or buttons[:1]}

    def _h2_form_tool(self, node: Dict[str, Any], index: int) -> Dict[str, Any]:
        parts = self._form_parts(node) or {"inputs": [], "buttons": []}
        inputs = parts["inputs"]
        button = parts["buttons"][0] if parts["buttons"] else {}
        button_name = str(button.get("name") or "submit").strip()
        properties: Dict[str, Any] = {}
        required: List[str] = []
        seen_names: Dict[str, int] = {}
        field_identity: List[Dict[str, Any]] = []
        # Human-facing field labels, collected to build a self-documenting tool
        # description (see below). The old opaque "Form discovered from the
        # accessibility tree." told the agent nothing, so a terse model submitted
        # the form empty or typed fields one-by-one and never re-submitted.
        field_labels: List[str] = []
        # Execution-only field map: parameter name -> the field's human target so
        # the ``submit_form`` handler can resolve and fill each field on the live
        # page (identity_seed hashes the labels for redaction; a visible field
        # label / placeholder is page text, carried the same way input_* tools
        # carry target_name/target_placeholder).
        form_fields: List[Dict[str, Any]] = []
        # Human labels of the STATE controls only (checkbox/radio/switch), used
        # to tell the driver in the description that these take true/false and
        # are not text. Without it the driver types the option's own name at it.
        option_labels: List[str] = []
        # Fill+submit postcondition checks -- NOT part of identity_seed (that
        # stays untouched so capability_id/content_fingerprint don't shift);
        # this only feeds the verifier so a submitted form can be validated
        # as "every field got a value, then submit fired" rather than the
        # generic auto-assigned runtime_evidence verifier every other
        # mutating action falls back to (bindings.py's ``_legacy_verifier``).
        postcondition_checks: List[str] = []
        for input_node in inputs:
            label = str(input_node.get("name") or input_node.get("placeholder") or "field").strip()
            param_name = self._unique_param_name(self._parameter_name(label), seen_names)
            if label and label != "field":
                field_labels.append(label)
            role = str(input_node.get("role") or "")
            form_fields.append({
                "param": param_name,
                "target": label,
                "placeholder": str(input_node.get("placeholder") or ""),
                "role": role,
            })
            # Cheap required-state provenance: trust an explicit AXTree
            # ``required`` attribute when the DOM/AXTree exposed one; when
            # absent, treat a discovered field as required -- EXCEPT a control
            # that holds a STATE rather than a value.
            #
            # A checkbox/radio/switch always already HAS an answer (the state
            # the page loaded it in), so "no opinion" is a legitimate,
            # complete input. Marking it required when the tree said nothing
            # obliged the driver to invent a value for every option on the
            # form, and those values were then typed at controls that cannot
            # be typed into -- measured live on https://httpbin.org/forms/post,
            # where the ONE-CALL submit failed with nine "unresolved" fields,
            # six of them the pizza sizes and toppings. An EXPLICIT
            # ``required: True`` (an "I accept the terms" box) is provenance
            # and is still honoured; an explicit False still means optional.
            raw_required = input_node.get("required")
            is_state_control = role.lower() in self._STATE_CONTROL_ROLES
            if raw_required is None and is_state_control:
                is_required = False
            else:
                is_required = raw_required is not False
            if is_state_control and label and label != "field":
                option_labels.append(label)
            allowed_values = self._field_allowed_values(role)
            provenance: Dict[str, Any] = {
                "source_head": "H2",
                "confidence": self._field_confidence(input_node),
                "required": is_required,
            }
            if allowed_values is not None:
                provenance["allowed_values"] = allowed_values
            properties[param_name] = {
                "type": "string",
                "description": (
                    f"Select the {label or param_name} option: 'true' to select "
                    "it, 'false' to clear it, or omit it to leave it as it is."
                    if is_state_control
                    else f"Value for the {label or param_name} field."
                ),
                "x-provenance": provenance,
            }
            if is_required:
                required.append(param_name)
            postcondition_checks.append(f"field_filled:{param_name}")
            field_identity.append(
                {
                    "param": param_name,
                    "role": role,
                    "name_hash": self._hash_text(label),
                    "name_length": len(label),
                    "placeholder_hash": self._hash_text(str(input_node.get("placeholder") or "")),
                }
            )
        postcondition_checks.append("submit_clicked")

        identity_seed = {
            "kind": "html_form",
            "button_name_hash": self._hash_text(button_name),
            "button_name_length": len(button_name),
            "fields": field_identity,
        }
        identity_seed["content_fingerprint"] = self._hash_text(
            json.dumps(identity_seed, sort_keys=True)
        )
        # Self-documenting description: name the submit button and enumerate the
        # fields the agent must supply, so it fills+submits in ONE call instead of
        # submitting empty or typing fields separately then never re-submitting.
        if field_labels:
            _fields = ", ".join(dict.fromkeys(field_labels))  # de-dup, keep order
            form_description = (
                f"Fills every field of the '{button_name}' form and submits it in "
                f"one step. Provide a value for each field: {_fields}. Prefer this "
                "over typing the fields individually."
            )
            # THE DESCRIPTION IS A LEVER: this tool sits at menu position 0 and
            # says "prefer this", so it must also say what the option controls
            # take. Told only "provide a value", drivers passed the option's own
            # name ('small') and it was typed at a radio.
            if option_labels:
                _options = ", ".join(dict.fromkeys(option_labels))
                form_description += (
                    f" These are options, not text -- pass 'true' to select one, "
                    f"'false' to clear it, or leave it out entirely: {_options}."
                )
        else:
            form_description = f"Submits the '{button_name}' form discovered on the page."
        return {
            "name": f"submit_form_{self._safe_tool_suffix(button_name, index)}",
            "description": form_description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
            "meta": {
                "action": "submit_form",
                "source_head": "H2",
                "source_type": "html_form",
                "source_ref": "axtree_form",
                "role": "form",
                "side_effect_class": "browser_mutation",
                "confidence": 0.62,
                "identity": identity_seed,
                # Execution hints for the submit_form handler (not part of
                # identity_seed, so they don't shift capability_id).
                "form_fields": form_fields,
                "submit_button": button_name,
                "postcondition": {
                    "type": "form_submission",
                    "checks": postcondition_checks,
                },
            },
        }

    #: Module-level :data:`STATE_CONTROL_ROLES`, reachable from the class.
    _STATE_CONTROL_ROLES = STATE_CONTROL_ROLES

    @classmethod
    def _field_allowed_values(cls, role: str) -> Optional[List[bool]]:
        """Cheap allowed-value provenance for closed-domain controls.

        Checkbox/radio/switch widgets have a value domain we can state
        without any further DOM inspection.  Every other input role
        (textbox, searchbox, combobox, ...) is open-ended, so we
        deliberately omit ``allowed_values`` there rather than guess.
        """
        if role.lower() in cls._STATE_CONTROL_ROLES:
            return [True, False]
        return None

    @staticmethod
    def _field_confidence(input_node: Dict[str, Any]) -> float:
        """Cheap per-field confidence signal.

        An explicit accessible name is a stronger identity signal than a
        placeholder-only label, which is in turn stronger than falling back
        to the generic 'field' name used when neither is present.
        """
        if str(input_node.get("name") or "").strip():
            return 0.8
        if str(input_node.get("placeholder") or "").strip():
            return 0.65
        return 0.5

    @classmethod
    def _h2_link_tool(
        cls,
        node: Dict[str, Any],
        raw_url: str,
        source_type: str,
        path: List[int],
        index: int,
    ) -> Dict[str, Any]:
        name = str(node.get("name") or node.get("value") or "").strip()
        suffix = cls._safe_tool_suffix(name, index)
        if source_type == "download" and suffix.startswith("download_"):
            suffix = suffix[len("download_") :]
        if source_type == "download":
            prefix = "download"
        elif source_type == "route_transition":
            prefix = "route"
        else:
            prefix = "navigate"
        parsed = urllib.parse.urlparse(raw_url)
        identity_seed = {
            "kind": source_type,
            "role": str(node.get("role") or "link"),
            "name_hash": cls._hash_text(name),
            "name_length": len(name),
            "url_hash": cls._hash_text(raw_url),
            "url_length": len(raw_url),
            "path": parsed.path or "/",
            "tree_path": ".".join(str(part) for part in path),
        }
        identity_seed["content_fingerprint"] = cls._hash_text(
            json.dumps(identity_seed, sort_keys=True)
        )
        tool: Dict[str, Any] = {
            "name": f"{prefix}_{suffix}",
            "description": (
                "Download link discovered from the accessibility tree."
                if source_type == "download"
                else "Route transition discovered from the accessibility tree."
                if source_type == "route_transition"
                else "Link discovered from the accessibility tree."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
            "meta": {
                "action": "download_file" if source_type == "download" else "navigate",
                "source_head": "H2",
                "source_type": source_type,
                "source_ref": "axtree_route" if source_type == "route_transition" else "axtree_link",
                "role": str(node.get("role") or "link"),
                # The accessible name is the SEMANTIC TARGET the executor
                # resolves the element by -- the same handle every other browser
                # action uses, and one bindings.py already reads into
                # BrowserBinding.semantic_target. Without it the compiled tool
                # named itself after the link and then had nothing to click:
                # a tool that exists right up until it is used. It leaks
                # nothing new -- the tool NAME is derived from this same text.
                "target_name": name,
                "side_effect_class": "read",
                "confidence": 0.72 if source_type == "download" else 0.68,
                "identity": identity_seed,
            },
        }
        if source_type == "download":
            # Typed file capability: give downloads a real output_schema
            # instead of the ``None`` every H1-H4 emitter left behind, so it
            # folds into the canonical semantic_fingerprint (capabilities.py)
            # once this reaches the registry. Read at the top level of the
            # tool dict (not meta) -- that's where tool_to_capability
            # (capabilities.py) and executable_from_legacy_tool
            # (bindings.py) both look for it.
            tool["output_schema"] = cls._download_output_schema(parsed)
            # A download's contract is a FILE ON DISK whose bytes match its
            # type, which is exactly what the executor now checks
            # (_download_file -> _attach_browser_download_evidence ->
            # _download_bytes_match_extension). Name that contract here so the
            # descriptor carries the real verifier instead of the generic
            # "runtime_evidence" placeholder assigned to anything non-read-only.
            tool["meta"]["verifier"] = {
                "type": "file_download",
                "checks": ["file_arrived", "bytes_match_type"],
            }
        return tool

    # Extension -> MIME type used only to *describe* the expected
    # content_type in the output_schema below; kept in sync with the
    # extensions ``_looks_like_download`` treats as download-shaped.
    _EXTENSION_CONTENT_TYPES = {
        ".pdf": "application/pdf",
        ".csv": "text/csv",
        ".tsv": "text/tab-separated-values",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xls": "application/vnd.ms-excel",
        ".doc": "application/msword",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".zip": "application/zip",
        ".json": "application/json",
        ".xml": "application/xml",
    }

    @classmethod
    def _download_output_schema(cls, parsed: "urllib.parse.ParseResult") -> Dict[str, Any]:
        """Build a typed-file ``output_schema`` for a download capability.

        Static, cheap derivation from the URL's path extension only -- no
        network fetch, no guessing beyond what the link itself tells us.
        """
        last_segment = parsed.path.rsplit("/", 1)[-1]
        ext = f".{last_segment.rsplit('.', 1)[-1].lower()}" if "." in last_segment else ""
        inferred_content_type = cls._EXTENSION_CONTENT_TYPES.get(ext, "application/octet-stream")
        return {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "format": "uri",
                    "description": "Resolved URL the file was downloaded from.",
                },
                "filename": {
                    "type": "string",
                    "description": "Suggested filename for the downloaded file.",
                },
                "content_type": {
                    "type": "string",
                    "description": f"MIME type of the downloaded file (inferred from URL: {inferred_content_type}).",
                },
                "size_bytes": {
                    "type": ["integer", "null"],
                    "description": "File size in bytes, when known.",
                },
            },
            "required": ["url"],
        }

    @staticmethod
    def _looks_like_download(raw_url: str) -> bool:
        parsed = urllib.parse.urlparse(raw_url)
        path = parsed.path.lower()
        return path.endswith(
            (
                ".pdf",
                ".csv",
                ".tsv",
                ".xlsx",
                ".xls",
                ".doc",
                ".docx",
                ".zip",
                ".json",
                ".xml",
            )
        )

    @staticmethod
    def _safe_tool_suffix(name: str, index: int) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9]+", "_", name.lower()).strip("_")
        return cleaned or f"link_{index}"

    @staticmethod
    def _parameter_name(label: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9]+", "_", label.lower()).strip("_")
        return cleaned or "field"

    @staticmethod
    def _unique_param_name(base_name: str, seen_names: Dict[str, int]) -> str:
        count = seen_names.get(base_name, 0) + 1
        seen_names[base_name] = count
        return base_name if count == 1 else f"{base_name}_{count}"

    @staticmethod
    def _looks_like_submit_button(button: Dict[str, Any]) -> bool:
        name = str(button.get("name") or "").lower()
        return any(token in name for token in ("submit", "send", "save", "login", "sign in", "search"))

    @staticmethod
    def _hash_text(value: str) -> str:
        return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()

    # ------------------------------------------------------------------
    # aria_snapshot YAML parser
    # ------------------------------------------------------------------

    def _parse_aria_snapshot(self, yaml_text: str) -> Optional[Dict[str, Any]]:
        """Parse Playwright's aria_snapshot YAML into a simplified tree.

        The YAML format produced by Playwright is a simple indented structure
        like::

            - document "Page Title":
              - heading "Welcome" [level=1]
              - paragraph: Welcome text here
              - link "Click me"

        We attempt PyYAML first (if available) then fall back to a lightweight
        line-by-line parser.  Returns None on any parse failure so the caller
        can fall back to CDP.
        """
        if not yaml_text or not yaml_text.strip():
            return None

        # ---- Try PyYAML path first ----------------------------------------
        if _YAML_AVAILABLE:
            try:
                data = _yaml.safe_load(yaml_text)
                if data:
                    return self._aria_yaml_to_tree(data)
            except Exception as e:
                logger.debug(f"PyYAML parse of aria_snapshot failed: {e}; trying line parser")

        # ---- Lightweight line-by-line fallback ----------------------------
        return self._aria_snapshot_line_parser(yaml_text)

    def _aria_yaml_to_tree(self, data: Any, role: str = "document", name: str = "",
                           _extras: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """Recursively convert PyYAML-parsed aria_snapshot data into our tree.

        _extras carries optional keys from _split_aria_key (e.g. ref, url)
        that are injected into the node non-destructively.
        """
        node: Dict[str, Any] = {"role": role, "name": name, "value": "", "children": []}
        # C-P1 / C-F2: inject any extras (ref, url) from the parent key
        if _extras:
            for k, v in _extras.items():
                node[k] = v

        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    for key, val in item.items():
                        child_role, child_name, child_extras = self._split_aria_key(key)
                        child = self._aria_yaml_to_tree(val, child_role, child_name, child_extras)
                        node["children"].append(child)
                elif isinstance(item, str):
                    # Bare string leaf. In aria_snapshot YAML these are usually
                    # interactable controls with no children, e.g. 'textbox "Name:"'
                    # or 'button "Send"'. Split role+name so Head 4 can generate
                    # tools for them — NOT blindly label everything StaticText
                    # (that erased all form controls and broke autonomous form-fill).
                    node["children"].append(self._aria_leaf_from_string(item))
        elif isinstance(data, dict):
            for key, val in data.items():
                child_role, child_name, child_extras = self._split_aria_key(key)
                child = self._aria_yaml_to_tree(val, child_role, child_name, child_extras)
                node["children"].append(child)
        elif isinstance(data, str):
            node["value"] = data
        elif data is None:
            pass

        return node

    def _aria_leaf_from_string(self, s: str) -> Dict[str, Any]:
        """Turn a bare aria_snapshot leaf string into a typed node.

        'textbox "Name:"'          -> {role: textbox, name: "Name:"}
        'button "Send" [ref=e5]'   -> {role: button,  name: "Send", ref: "e5"}
        'link "Go" [ref=e2] [url=https://x.com]' -> {role: link, name: "Go",
                                                       ref: "e2", url: "https://x.com"}
        'separator'                -> {role: separator, name: ""}
        'Some prose text'          -> {role: StaticText, name: "Some prose text"}
        """
        s = s.strip()
        node: Dict[str, Any] = {"role": "", "name": "", "value": "", "children": []}

        checked = self._aria_checked_state(s)
        if checked is not None:
            node["checked"] = checked
        expanded = self._aria_expanded_state(s)
        if expanded is not None:
            node["expanded"] = expanded
        required = self._aria_required_state(s)
        if required is not None:
            node["required"] = required

        # C-P1: extract [ref=eN] token
        ref_m = re.search(r'\[ref=([^\]]+)\]', s)
        if ref_m:
            node["ref"] = ref_m.group(1)
            s = s[:ref_m.start()].rstrip() + s[ref_m.end():]

        # C-F2: extract [url=...] or [href=...] token
        url_m = re.search(r'\[(?:url|href)=([^\]]+)\]', s)
        if url_m:
            node["url"] = url_m.group(1)
            s = s[:url_m.start()].rstrip() + s[url_m.end():]

        s = s.strip()
        m = re.match(r'^(\S+)\s+"([^"]*)"', s)
        if m:
            node["role"] = m.group(1)
            node["name"] = m.group(2)
            return node
        # A single bare role token (no quoted name), e.g. 'separator', 'img'.
        if re.match(r'^[A-Za-z][\w-]*$', s):
            node["role"] = s
            return node
        # Otherwise it is plain text content.
        node["role"] = "StaticText"
        node["name"] = s
        return node

    def _split_aria_key(self, key: str):
        """Split an aria YAML key like 'heading "Title" [level=1]' into (role, name).

        Also extracts optional [ref=eN] and url= attributes, returning them as
        a third element (extras dict).  Callers that ignore the third value keep
        working unchanged.
        """
        key = key.strip()
        extras: Dict[str, Any] = {}

        checked = self._aria_checked_state(key)
        if checked is not None:
            extras["checked"] = checked
        expanded = self._aria_expanded_state(key)
        if expanded is not None:
            extras["expanded"] = expanded
        required = self._aria_required_state(key)
        if required is not None:
            extras["required"] = required

        # C-P1: extract [ref=eN] token(s) before matching role/name
        ref_m = re.search(r'\[ref=([^\]]+)\]', key)
        if ref_m:
            extras["ref"] = ref_m.group(1)

        # C-F2: extract url=... or href=... inside brackets, e.g. [url=https://...]
        url_m = re.search(r'\[(?:url|href)=([^\]]+)\]', key)
        if url_m:
            extras["url"] = url_m.group(1)

        # Match: role "name" [attrs]  or  role "name"  or  role
        m = re.match(r'^(\S+)\s+"([^"]*)"', key)
        if m:
            return m.group(1), m.group(2), extras
        # role: (no name)
        return key.rstrip(":"), "", extras

    def _aria_snapshot_line_parser(self, text: str) -> Optional[Dict[str, Any]]:
        """Minimal line-by-line parser for Playwright's aria_snapshot YAML.

        Handles lines of the form (with leading spaces for depth)::

            - role "name":
            - role "name"
            - role:
            - plain text value

        Returns a simplified tree or None on failure.
        """
        try:
            root: Dict[str, Any] = {"role": "document", "name": "", "value": "", "children": []}
            # Stack entries: (indent_level, node)
            stack: List[tuple] = [(-1, root)]

            for raw_line in text.splitlines():
                if not raw_line.strip():
                    continue
                # Measure indent
                stripped = raw_line.lstrip()
                indent = len(raw_line) - len(stripped)

                # Pop the leading "- " list marker if present
                if stripped.startswith("- "):
                    stripped = stripped[2:].strip()
                elif stripped.startswith("-"):
                    stripped = stripped[1:].strip()

                # C-P1: extract [ref=eN] token from the line before other parsing
                extras: Dict[str, Any] = {}
                checked = self._aria_checked_state(stripped)
                if checked is not None:
                    extras["checked"] = checked
                expanded = self._aria_expanded_state(stripped)
                if expanded is not None:
                    extras["expanded"] = expanded
                required = self._aria_required_state(stripped)
                if required is not None:
                    extras["required"] = required

                ref_line_m = re.search(r'\[ref=([^\]]+)\]', stripped)
                if ref_line_m:
                    extras["ref"] = ref_line_m.group(1)
                    stripped = (stripped[:ref_line_m.start()].rstrip()
                                + stripped[ref_line_m.end():])

                # C-F2: extract [url=...] or [href=...] token
                url_line_m = re.search(r'\[(?:url|href)=([^\]]+)\]', stripped)
                if url_line_m:
                    extras["url"] = url_line_m.group(1)
                    stripped = (stripped[:url_line_m.start()].rstrip()
                                + stripped[url_line_m.end():])

                stripped = stripped.strip()

                # Parse 'role "name"' pattern (allow remaining [attrs] like [level=1])
                m = re.match(r'^(\S+)\s+"([^"]*)"\s*(?:\[.*?\])?\s*:?\s*$', stripped)
                if m:
                    role, name = m.group(1), m.group(2)
                    value = ""
                elif re.match(r'^(\S+)\s*:\s*(.+)?$', stripped):
                    mm = re.match(r'^(\S+)\s*:\s*(.*)$', stripped)
                    role = mm.group(1)  # type: ignore[union-attr]
                    name = ""
                    value = mm.group(2).strip() if mm.group(2) else ""  # type: ignore[union-attr]
                else:
                    # Plain value text — attach to nearest ancestor
                    role, name, value = "StaticText", stripped.rstrip(":"), ""

                node: Dict[str, Any] = {"role": role, "name": name, "value": value, "children": []}
                # Inject extras (ref, url) non-destructively
                for k, v in extras.items():
                    node[k] = v

                # Find parent: pop stack until we find an entry with indent < current
                while len(stack) > 1 and stack[-1][0] >= indent:
                    stack.pop()

                parent = stack[-1][1]
                parent["children"].append(node)
                stack.append((indent, node))

            return root
        except Exception as e:
            logger.debug(f"Line-parser for aria_snapshot failed: {e}")
            return None

    @staticmethod
    def _aria_checked_state(text: str) -> Optional[Any]:
        match = re.search(r'\[checked(?:=([^\]]+))?\]', text, flags=re.IGNORECASE)
        if not match:
            return None
        raw = (match.group(1) or "true").strip().lower()
        if raw in {"true", "1", "yes", "on", "checked"}:
            return True
        if raw in {"false", "0", "no", "off", "unchecked"}:
            return False
        if raw == "mixed":
            return "mixed"
        return None

    @staticmethod
    def _aria_expanded_state(text: str) -> Optional[bool]:
        match = re.search(r'\[expanded(?:=([^\]]+))?\]', text, flags=re.IGNORECASE)
        if not match:
            return None
        raw = (match.group(1) or "true").strip().lower()
        if raw in {"true", "1", "yes", "on", "expanded", "open"}:
            return True
        if raw in {"false", "0", "no", "off", "collapsed", "closed"}:
            return False
        return None

    @staticmethod
    def _aria_required_state(text: str) -> Optional[bool]:
        """Extract a ``[required]``/``[required=false]`` marker, if present.

        Mirrors ``_aria_checked_state``/``_aria_expanded_state`` so the
        aria_snapshot YAML path can surface required-field provenance the
        same way the CDP/legacy AXTree paths do (via the plain ``required``
        attribute captured in ``_simplify_node``/``_simplify_cdp_nodes``).
        """
        match = re.search(r'\[required(?:=([^\]]+))?\]', text, flags=re.IGNORECASE)
        if not match:
            return None
        raw = (match.group(1) or "true").strip().lower()
        if raw in {"true", "1", "yes", "on", "required"}:
            return True
        if raw in {"false", "0", "no", "off", "optional"}:
            return False
        return None

    # ------------------------------------------------------------------
    # Prose markdown renderer
    # ------------------------------------------------------------------

    # Roles that map to heading levels 1-6
    _HEADING_ROLES = {"heading"}
    # Roles treated as block-level paragraph text
    _PARAGRAPH_ROLES = {"paragraph", "text", "note", "blockquote", "caption"}
    # Roles rendered as list items
    _LIST_ROLES = {"listitem", "treeitem", "menuitem", "option"}
    # Roles rendered as inline links
    _LINK_ROLES = {"link"}
    # Text-only leaf roles — collapsed into parent prose
    _INLINE_TEXT_ROLES = {"StaticText", "InlineTextBox", "text leaf"}
    # Roles that contribute no visible prose
    _SKIP_ROLES = {"generic", "none", "None", "presentation", "group",
                   "RootWebArea", "document", "WebArea"}

    def to_prose_markdown(
        self,
        node: Dict[str, Any],
        _depth: int = 0,
        _seen_texts: Optional[set] = None,
        links_map: Optional[Dict[str, str]] = None,
    ) -> str:
        """Render a simplified AXTree as clean, human/LLM-readable prose Markdown.

        Unlike ``to_markdown`` (which emits an AXTree outline), this method
        produces output similar to what Firecrawl / Playwright MCP generate:

        * Headings become ``# / ## / ###`` etc.
        * Paragraphs and ``StaticText`` nodes become flowing prose lines.
        * ``InlineTextBox`` children are collapsed into their parent's text so
          the text is NOT duplicated (the main source of noise in AXTree output).
        * Links become ``[text](url)`` when a real URL is available, else
          ``[text](#)`` as a fallback.
        * List items become ``- item``.
        * Interactive controls (button, textbox …) appear as ``[Button: label]``
          inline markers so the structure is still machine-parseable.

        Parameters
        ----------
        node:
            A node from the ``simplified`` tree returned by ``compile_tree``.
        _depth:
            Internal recursion depth (controls heading level).
        _seen_texts:
            Internal deduplication set to avoid emitting the same text twice
            when both a parent StaticText and its InlineTextBox children carry
            identical content.
        links_map:
            Optional ``{link_text: href}`` mapping supplied by the caller (e.g.
            ``sdk.scrape``) so that hrefs harvested from the DOM can be surfaced
            even when the accessibility tree itself doesn't carry them.  When a
            link node has no ``url``/``href`` attribute but its text appears in
            this map the real URL is used; otherwise ``"#"`` is kept as fallback.
            Default ``None`` keeps the existing signature working unchanged.

        Returns
        -------
        str
            Multi-line Markdown string suitable for direct LLM consumption.
        """
        if not node:
            return ""

        if _seen_texts is None:
            _seen_texts = set()

        role = node.get("role", "")
        name = node.get("name", "") or ""
        value = node.get("value", "") or ""
        children = node.get("children", [])

        # ----------------------------------------------------------------
        # Collect *all* leaf text reachable from this node so we can detect
        # and suppress InlineTextBox duplicates.
        # ----------------------------------------------------------------
        def _collect_leaf_texts(n: Dict[str, Any]) -> List[str]:
            """Return all non-empty name/value strings from leaf descendants."""
            texts: List[str] = []
            n_name = (n.get("name", "") or "").strip()
            n_value = (n.get("value", "") or "").strip()
            n_children = n.get("children", [])
            if not n_children:
                if n_name:
                    texts.append(n_name)
                if n_value and n_value != n_name:
                    texts.append(n_value)
            for c in n_children:
                texts.extend(_collect_leaf_texts(c))
            return texts

        # ----------------------------------------------------------------
        # Helper: render children recursively and join non-empty results
        # ----------------------------------------------------------------
        def _render_children(depth_offset: int = 0) -> List[str]:
            parts: List[str] = []
            for child in children:
                rendered = self.to_prose_markdown(
                    child, _depth + depth_offset, _seen_texts, links_map=links_map
                )
                if rendered.strip():
                    parts.append(rendered)
            return parts

        # ----------------------------------------------------------------
        # Headings
        # ----------------------------------------------------------------
        if role in self._HEADING_ROLES:
            # Determine level from aria attribute or depth
            level = node.get("level") or node.get("aria-level")
            if level is None:
                level = max(1, min(_depth + 1, 6))
            try:
                level = int(level)
            except (TypeError, ValueError):
                level = 1
            level = max(1, min(level, 6))
            heading_text = name or value or ""
            if heading_text:
                heading_text = heading_text.strip()
                _seen_texts.add(heading_text)
                child_parts = _render_children(1)
                result_parts = [f"{'#' * level} {heading_text}"]
                result_parts.extend(child_parts)
                return "\n".join(p for p in result_parts if p.strip())
            # Fall through if no text

        # ----------------------------------------------------------------
        # Links
        # ----------------------------------------------------------------
        if role in self._LINK_ROLES:
            link_text = name or value or "link"
            link_text = link_text.strip()
            # De-dup: if children would produce the exact same text, skip them
            _seen_texts.add(link_text)
            # C-F2: prefer url/href from node, then links_map lookup, then "#"
            url = (
                node.get("url")
                or node.get("href")
                or (links_map.get(link_text) if links_map else None)
                or "#"
            )
            return f"[{link_text}]({url})"

        # ----------------------------------------------------------------
        # List items
        # ----------------------------------------------------------------
        if role in self._LIST_ROLES:
            item_parts = [name.strip()] if name.strip() else []
            for child in children:
                rendered = self.to_prose_markdown(child, _depth, _seen_texts, links_map=links_map)
                if rendered.strip():
                    item_parts.append(rendered.strip())
            item_text = " ".join(p for p in item_parts if p)
            if item_text:
                _seen_texts.add(item_text)
                return f"- {item_text}"
            return ""

        # ----------------------------------------------------------------
        # Inline text nodes (StaticText / InlineTextBox) — de-duplicate
        # ----------------------------------------------------------------
        if role in self._INLINE_TEXT_ROLES:
            text = (name or value or "").strip()
            if not text:
                return ""
            # Suppress if already emitted by an ancestor
            if text in _seen_texts:
                return ""
            _seen_texts.add(text)
            return text

        # ----------------------------------------------------------------
        # Paragraph / block text
        # ----------------------------------------------------------------
        if role in self._PARAGRAPH_ROLES:
            parts: List[str] = []
            if name.strip():
                n_stripped = name.strip()
                _seen_texts.add(n_stripped)
                parts.append(n_stripped)
            child_parts = _render_children()
            parts.extend(child_parts)
            text_block = " ".join(p.strip() for p in parts if p.strip())
            return text_block if text_block else ""

        # ----------------------------------------------------------------
        # Interactive controls — show as inline markers
        # ----------------------------------------------------------------
        _INTERACTIVE = {"button", "textbox", "searchbox", "combobox", "checkbox",
                        "radio", "switch", "slider", "spinbutton", "menuitemcheckbox",
                        "menuitemradio"}
        if role in _INTERACTIVE:
            label = name.strip() if name.strip() else value.strip()
            role_display = role.capitalize()
            marker = f"[{role_display}: {label}]" if label else f"[{role_display}]"
            return marker

        # ----------------------------------------------------------------
        # Skip purely structural / presentational roles
        # ----------------------------------------------------------------
        if role in self._SKIP_ROLES or not role:
            child_parts = _render_children()
            return "\n".join(p for p in child_parts if p.strip())

        # ----------------------------------------------------------------
        # Default: render name/value as text + recurse into children
        # ----------------------------------------------------------------
        parts_default: List[str] = []
        text_val = (name or value or "").strip()
        if text_val and text_val not in _seen_texts:
            _seen_texts.add(text_val)
            parts_default.append(text_val)
        child_parts_default = _render_children()
        parts_default.extend(child_parts_default)
        return "\n".join(p for p in parts_default if p.strip())

    def to_markdown(self, node: Dict[str, Any], depth: int = 0, fit: bool = False) -> str:
        """Converts a simplified AXTree node into a compact Markdown string.
        If fit=True, prunes nodes that have no interactable attributes, no name, and are purely structural.
        """
        if not node:
            return ""
            
        md_lines = []
        indent = "  " * depth
        
        role = node.get("role", "")
        name = node.get("name", "")
        
        # Determine if node has attributes
        attrs = []
        for attr in ["placeholder", "value", "checked", "expanded", "disabled", "focused"]:
            if attr in node and node[attr]:
                attrs.append(f"{attr}: {node[attr]}")
                
        is_interactable = bool(attrs or name or role in ["link", "button", "textbox", "checkbox", "radio", "combobox", "searchbox"])
        
        should_print = False
        if role and role not in ["generic", "None", "RootWebArea"]:
            if not fit or is_interactable:
                should_print = True
                
                # Format: - [Button] "Submit" (disabled: true)
                line = f"{indent}- [{role}]"
                if name:
                    line += f" \"{name}\""
                if attrs:
                    line += f" ({', '.join(attrs)})"
                    
                md_lines.append(line)
                
        new_depth = depth + 1 if should_print else depth
            
        for child in node.get("children", []):
            child_md = self.to_markdown(child, new_depth, fit)
            if child_md:
                md_lines.append(child_md)
                
        return "\n".join(md_lines)
