"""The JavaScript of the page runtime (§14.1): the only Hydra code that runs in a page.

Why two worlds: page code can override ``querySelectorAll`` or ``JSON`` and hang
or forge any main-world read, so the walker, registry and probes run in an
isolated world, installed at document start. Only what must see page globals runs
in the main world: the WebMCP shim and a setTimeout probe. They talk to the
isolated world with DOM events carrying strings.

Why strings in a Python module: the wheel packages only ``assets/*.json|md``
besides Python files, so a separate ``.js`` file would be missing after install.
"""

from __future__ import annotations

import json
from typing import Final

WORLD_NAME: Final = "hydra-runtime"

# Isolated world, one per frame. Exposes globalThis.__hydra. Never reads page JS.
# DOM access goes through prototype getters: a <form> with a child named
# "childNodes" or a <form name="body"> otherwise clobbers the property.
RUNTIME_JS: Final = r"""
(() => {
  "use strict";
  if (globalThis.__hydra) return;
  const startedEarly = !document.body;  // installed at document start, before page scripts (EXE-2)

  const get = (proto, name) => Object.getOwnPropertyDescriptor(proto, name)?.get;
  const E = Element.prototype, N = Node.prototype, D = Document.prototype, F = DocumentFragment.prototype;
  const tagG = get(E, 'localName'), parentElementG = get(N, 'parentElement'), parentNodeG = get(N, 'parentNode');
  const childNodesG = get(N, 'childNodes'), textG = get(N, 'textContent'), nodeTypeG = get(N, 'nodeType');
  const childrenG = get(E, 'children'), shadowG = get(E, 'shadowRoot'), slotG = get(E, 'assignedSlot');
  const bodyG = get(D, 'body') || get(HTMLDocument.prototype, 'body'), rootElG = get(D, 'documentElement');
  const activeG = get(D, 'activeElement'), shadowActiveG = get(ShadowRoot.prototype, 'activeElement');
  const formElementsG = get(HTMLFormElement.prototype, 'elements');
  const prevG = get(E, 'previousElementSibling'), nextG = get(E, 'nextElementSibling');
  const editableG = get(HTMLElement.prototype, 'isContentEditable'), innerTextG = get(HTMLElement.prototype, 'innerText');
  const scrollTopG = get(E, 'scrollTop'), scrollHeightG = get(E, 'scrollHeight'), clientHeightG = get(E, 'clientHeight');
  const baseG = get(N, 'baseURI'), readyG = get(D, 'readyState'), titleG = get(D, 'title'), scrollingG = get(D, 'scrollingElement');
  // <img name="addEventListener"> clobbers document members too, so events go through prototypes.
  const on = (type, fn) => EventTarget.prototype.addEventListener.call(document, type, fn);
  const off = (type, fn) => EventTarget.prototype.removeEventListener.call(document, type, fn);
  const fire = (type, detail) => EventTarget.prototype.dispatchEvent.call(document, new CustomEvent(type, { detail }));

  const tag = (el) => tagG.call(el);
  const nodeType = (n) => nodeTypeG.call(n);
  const attr = (el, n) => E.getAttribute.call(el, n);
  const has = (el, n) => E.hasAttribute.call(el, n);
  const matches = (el, s) => { try { return E.matches.call(el, s); } catch { return false; } };
  const closest = (el, s) => E.closest.call(el, s);
  const rectOf = (el) => E.getBoundingClientRect.call(el);
  const text = (n) => textG.call(n) || '';
  const qsa = (root, s) => (root === document ? D : nodeType(root) === 11 ? F : E).querySelectorAll.call(root, s);
  const qs = (root, s) => (root === document ? D : nodeType(root) === 11 ? F : E).querySelector.call(root, s);
  const byId = (root, id) => (root === document ? D.getElementById : F.getElementById).call(root, id);
  const body = () => bodyG.call(document);
  const contentEditable = (el) => el instanceof HTMLElement && editableG.call(el);
  const innerText = (el) => (el instanceof HTMLElement ? innerTextG.call(el) : text(el)) || '';

  const norm = (s) => (s == null ? '' : String(s)).replace(/\s+/g, ' ').trim();
  const cut = (s, n) => (s.length > n ? s.slice(0, n - 1) + '\u2026' : s);
  const SKIP = new Set(['script', 'style', 'noscript', 'template', 'head', 'meta', 'link', 'base']);
  const INTERACTIVE = new Set(['button', 'link', 'textbox', 'searchbox', 'combobox', 'listbox', 'option', 'checkbox',
    'radio', 'switch', 'slider', 'spinbutton', 'tab', 'menuitem', 'menuitemcheckbox', 'menuitemradio', 'treeitem',
    'gridcell']);
  const LANDMARK = new Set(['banner', 'navigation', 'main', 'complementary', 'contentinfo', 'search', 'form', 'region',
    'dialog', 'alertdialog']);
  const STRUCTURAL = new Set(['heading', 'dialog', 'alertdialog', 'table', 'grid', 'listbox', 'status', 'alert',
    'tablist', 'tabpanel', 'progressbar', 'form', 'region', 'main', 'navigation', 'row', 'cell', 'columnheader',
    'rowheader', 'listitem', 'article', 'img', 'list', 'radiogroup', 'group', 'tree']);
  const NAME_FROM_CONTENT = new Set(['button', 'link', 'option', 'tab', 'menuitem', 'menuitemcheckbox',
    'menuitemradio', 'checkbox', 'radio', 'switch', 'treeitem', 'gridcell', 'cell', 'columnheader', 'rowheader',
    'heading', 'clickable', 'row', 'listitem', 'status', 'alert']);
  const INPUT_ROLES = { button: 'button', submit: 'button', reset: 'button', image: 'button', file: 'button',
    color: 'button', checkbox: 'checkbox', radio: 'radio', range: 'slider', number: 'spinbutton',
    search: 'searchbox', hidden: null };

  /* ---------- registry: a ref names a node, never a position ---------- */
  const refs = new WeakMap(), byRef = new Map();
  let nextRef = 1;
  const closedRoots = new WeakMap();
  const observedRoots = new WeakSet();

  // Numbers only grow within a tab (the host passes its floor), so a new document never reuses a ref.
  function floor(n) { if (n > nextRef) nextRef = n; return nextRef; }
  function refFor(el) {
    let r = refs.get(el);
    if (!r) { r = 'e' + nextRef++; refs.set(el, r); byRef.set(r, new WeakRef(el)); }
    return r;
  }
  function elementOf(ref) {
    const el = byRef.get(ref)?.deref();
    return el && el.isConnected ? el : null;
  }
  const rootOf = (el) => shadowG.call(el) || closedRoots.get(el) || null;
  const inputType = (el) => (attr(el, 'type') || 'text').toLowerCase();
  // Values never shown, rendered or read back: passwords, card data and one-time codes (§16.3).
  const SECRET_NAME = /(^|[^a-z])(otp|cvc|cvv|csc)([^a-z]|$)|one.?time|security.?code|verification.?code/i;
  function secretField(el) {
    if (tag(el) !== 'input') return false;
    const ac = (attr(el, 'autocomplete') || '').toLowerCase();
    if (inputType(el) === 'password' || /(^|\s)(cc-\S+|one-time-code|current-password|new-password)(\s|$)/.test(ac)) return true;
    return SECRET_NAME.test((attr(el, 'name') || '') + ' ' + (attr(el, 'id') || ''));
  }

  function composedParent(el) {
    const slot = slotG ? slotG.call(el) : null;
    if (slot) return slot;
    const pe = parentElementG.call(el);
    if (pe) {
      const sr = closedRoots.get(pe);
      if (sr) for (const s of F.querySelectorAll.call(sr, 'slot')) if (s.assignedNodes().includes(el)) return s;
      return pe;
    }
    const pn = parentNodeG.call(el);
    return pn && nodeType(pn) === 11 && pn.host ? pn.host : null;
  }
  function composedContains(a, b) { for (let p = b; p; p = composedParent(p)) if (p === a) return true; return false; }

  function forEach(root, cb) {
    for (const el of qsa(root, '*')) {
      cb(el);
      const sr = rootOf(el);
      if (sr) { observe(sr); forEach(sr, cb); }
    }
  }

  /* ---------- roles, visibility, names ---------- */
  function roleOf(el) {
    const explicit = attr(el, 'role');
    if (explicit) {
      const r = explicit.trim().split(/\s+/)[0].toLowerCase();
      if (/^[a-z][a-z0-9-]*$/.test(r) && r !== 'presentation' && r !== 'none') return r;
    }
    const t = tag(el);
    switch (t) {
      case 'a': case 'area': return has(el, 'href') ? 'link' : null;
      case 'button': case 'summary': return 'button';
      case 'input': { const ty = inputType(el); return ty in INPUT_ROLES ? INPUT_ROLES[ty] : (has(el, 'list') ? 'combobox' : 'textbox'); }
      case 'select': return el.multiple || el.size > 1 ? 'listbox' : 'combobox';
      case 'textarea': return 'textbox';
      case 'option': return 'option';
      case 'img': return 'img';
      case 'nav': return 'navigation';
      case 'main': return 'main';
      case 'aside': return 'complementary';
      case 'dialog': return 'dialog';
      case 'header': return closest(el, 'article,aside,main,nav,section') ? null : 'banner';
      case 'footer': return closest(el, 'article,aside,main,nav,section') ? null : 'contentinfo';
      case 'form': case 'section':
        return has(el, 'aria-label') || has(el, 'aria-labelledby') ? (t === 'form' ? 'form' : 'region') : null;
      case 'fieldset': return 'group';
      case 'tr': return 'row';
      case 'td': return 'cell';
      case 'th': return attr(el, 'scope') === 'row' ? 'rowheader' : 'columnheader';
      case 'table': return 'table';
      case 'ul': case 'ol': return 'list';
      case 'li': return 'listitem';
      case 'article': return 'article';
      case 'progress': return 'progressbar';
      case 'output': return 'status';
    }
    return /^h[1-6]$/.test(t) ? 'heading' : null;
  }

  function newPass() {
    let modal = null;
    for (const d of qsa(document, 'dialog[open], [aria-modal="true"]')) {
      if ((matches(d, ':modal') || attr(d, 'aria-modal') === 'true') && rendered(d)) { modal = d; break; }
    }
    // Per-pass caches: a walk asks the same questions of the same parents thousands of times.
    return { modal, hidden: new WeakMap(), regions: new WeakMap(), indexes: new WeakMap(), isRecord: new WeakMap(),
      classes: new WeakMap(), groups: new WeakMap(), chunks: new WeakMap(), urls: new Map() };
  }

  // aria-hidden background behind a modal keeps substantial text (old LinkedIn case: 59 jobs vanished).
  function ariaHidden(el, ctx) {
    let v = ctx.hidden.get(el);
    if (v !== undefined) return v;
    const marked = attr(el, 'aria-hidden') === 'true';
    v = has(el, 'hidden') || (marked && !(ctx.modal && !composedContains(el, ctx.modal) && norm(text(el)).length >= 200));
    if (!v) { const p = composedParent(el); if (p) v = ariaHidden(p, ctx); }
    ctx.hidden.set(el, v);
    return v;
  }
  function rendered(el) {
    const t = tag(el);
    if (t === 'option' || t === 'optgroup') return true;
    if (E.checkVisibility && !E.checkVisibility.call(el, { visibilityProperty: true, checkVisibilityCSS: true })) {
      return getComputedStyle(el).display === 'contents';
    }
    return true;
  }
  const parked = (r) => r.right + scrollX <= 0 || r.bottom + scrollY <= 0;
  const visible = (el, ctx) => !ariaHidden(el, ctx) && rendered(el) && !parked(rectOf(el));
  const hasBox = (el) => { const r = rectOf(el); return r.width >= 1 && r.height >= 1; };
  const inView = (el) => { const r = rectOf(el); return r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth; };

  function visibleLabel(el) {
    for (const l of el.labels || []) if (rendered(l) && hasBox(l) && !parked(rectOf(l))) return l;
    return null;
  }
  // The node a person would click: the control, or the label that operates a hidden control.
  function actionTarget(el, ctx) {
    if (tag(el) === 'option') return el;
    if (visible(el, ctx) && hasBox(el)) return el;
    if (tag(el) === 'input' && /^(checkbox|radio|file)$/.test(inputType(el)) && !ariaHidden(el, ctx)) return visibleLabel(el);
    return null;
  }

  function composedKids(n) {
    if (nodeType(n) === 1) {
      const sr = rootOf(n);
      if (sr) return childNodesG.call(sr);
      if (tag(n) === 'slot') { const a = n.assignedNodes(); if (a.length) return a; }
    }
    return childNodesG.call(n);
  }
  function hiddenForName(el) {
    if (attr(el, 'aria-hidden') === 'true' || has(el, 'hidden')) return true;
    const cs = getComputedStyle(el);
    return cs.display === 'none' || cs.visibility === 'hidden';
  }
  // Accessible text: keeps screen-reader-only text, that is how sites label icon controls.
  function accText(el, skip) {
    let out = '';
    const walk = (n) => {
      const nt = nodeType(n);
      if (nt === 3) { out += n.nodeValue; return; }
      if (nt !== 1 || n === skip) return;
      const t = tag(n);
      if (SKIP.has(t) || hiddenForName(n)) return;
      if (t === 'img') { out += ' ' + (attr(n, 'alt') || '') + ' '; return; }
      const al = attr(n, 'aria-label');
      if (al) { out += ' ' + al + ' '; return; }
      if (t === 'input' || t === 'select' || t === 'textarea') return;
      for (const c of composedKids(n)) walk(c);
      if (/^(div|p|li|tr|td|th|br|dt|dd|h[1-6])$/.test(t)) out += ' ';
    };
    for (const c of composedKids(el)) walk(c);
    return norm(out);
  }
  function idText(el, ids) {
    const root = N.getRootNode.call(el);
    return norm(ids.split(/\s+/).map((id) => { const n = byId(root, id); return n ? (accText(n) || norm(text(n))) : ''; }).join(' '));
  }
  function nameOf(el, role) {
    const lb = attr(el, 'aria-labelledby');
    if (lb) { const s = idText(el, lb); if (s) return s; }
    const al = norm(attr(el, 'aria-label'));
    if (al) return al;
    const t = tag(el);
    if ((t === 'input' || t === 'select' || t === 'textarea' || t === 'meter' || t === 'progress') && el.labels && el.labels.length) {
      const s = norm([...el.labels].map((l) => accText(l, el)).join(' '));
      if (s) return s;
    }
    if (t === 'img') return norm(attr(el, 'alt'));
    if (t === 'input' && /^(submit|button|reset)$/.test(inputType(el))) return norm(el.value) || inputType(el);
    if (t === 'input' && inputType(el) === 'image') return norm(attr(el, 'alt')) || norm(attr(el, 'value'));
    if (t === 'fieldset') { const lg = qs(el, 'legend'); if (lg) return norm(text(lg)); }
    if (t === 'table') { const cap = qs(el, 'caption'); if (cap) return norm(text(cap)); }
    if (t === 'details') { const sm = qs(el, 'summary'); if (sm) return norm(text(sm)); }
    if (role && NAME_FROM_CONTENT.has(role)) {
      const s = accText(el);
      const title = norm(attr(el, 'title'));
      if (s) return s.endsWith('\u2026') && title.length > s.length ? title : s;
    }
    return norm(attr(el, 'title')) || norm(attr(el, 'placeholder')) || '';
  }

  /* ---------- descriptor parts (§11.5) ---------- */
  function normUrl(u) {
    try {
      const x = new URL(u, baseG.call(document));
      if (x.protocol !== 'http:' && x.protocol !== 'https:') return null;
      const q = [...x.searchParams].filter(([k]) => !/^(utm_|gclid|fbclid|msclkid|csrf|_ga$|_$|sid$|sessionid|token$|ts$|ref$)/i.test(k)).sort();
      const query = q.length ? '?' + q.map(([k, v]) => encodeURIComponent(k) + '=' + encodeURIComponent(v)).join('&') : '';
      return cut((x.origin === location.origin ? '' : x.origin) + x.pathname + query, 2000);
    } catch { return null; }
  }
  function cachedUrl(u, ctx) {
    let v = ctx?.urls.get(u);
    if (v === undefined) { v = normUrl(u); ctx?.urls.set(u, v); }
    return v;
  }
  function targetOf(el, ctx) {
    const a = closest(el, 'a[href], area[href]');
    if (a) return cachedUrl(attr(a, 'href'), ctx);
    const t = tag(el);
    if ((t === 'button' && (el.type || 'submit') === 'submit') || (t === 'input' && /^(submit|image)$/.test(inputType(el)))) {
      const form = el.form;
      if (form) return cachedUrl(attr(el, 'formaction') || attr(form, 'action') || location.pathname, ctx);
    }
    return null;
  }
  function regionLabel(el, ctx) {
    let label = ctx?.regions.get(el);
    if (label !== undefined) return label;
    label = norm(attr(el, 'aria-label'));
    if (!label) { const lb = attr(el, 'aria-labelledby'); if (lb) label = idText(el, lb); }
    if (!label) { const h = qs(el, 'h1,h2,h3,legend'); if (h) label = norm(text(h)); }
    label = cut(label, 40);
    ctx?.regions.set(el, label);
    return label;
  }
  const regionKey = (el, role, ctx) => { const label = regionLabel(el, ctx); return label ? role + ':' + label : role; };
  function regionOf(el, ctx) {
    const out = [];
    for (let p = composedParent(el); p && out.length < 3; p = composedParent(p)) {
      const role = roleOf(p);
      if (role && LANDMARK.has(role)) out.unshift(regionKey(p, role, ctx));
    }
    return out.join(' > ') || null;
  }

  // A repeated item ("record"): a row, list item, article, or one of several same-class siblings.
  function classCounts(parent, ctx) {
    let map = ctx.classes.get(parent);
    if (map) return map;
    map = new Map();
    for (const s of childrenG.call(parent)) {
      const cls = attr(s, 'class');
      if (!cls) continue;
      const key = tag(s) + ' ' + cls;
      const found = map.get(key) || { same: 0, rich: 0 };
      found.same++;
      if (found.rich < 2 && qs(s, 'a[href],button,input,select')) found.rich++;
      map.set(key, found);
    }
    ctx.classes.set(parent, map);
    return map;
  }
  function isRecord(p, ctx) {
    let v = ctx.isRecord.get(p);
    if (v !== undefined) return v;
    const role = roleOf(p);
    v = role === 'row' || role === 'listitem' || tag(p) === 'article';
    const parent = parentElementG.call(p), cls = attr(p, 'class');
    if (!v && parent && cls) {
      const found = classCounts(parent, ctx).get(tag(p) + ' ' + cls);
      v = !!found && (found.same >= 3 || (found.same === 2 && found.rich === 2));
    }
    ctx.isRecord.set(p, v);
    return v;
  }
  function recordOf(el, ctx) {
    for (let p = composedParent(el), i = 0; p && i < 8; p = composedParent(p), i++) if (isRecord(p, ctx)) return p;
    return null;
  }
  function chunkText(node, own) {
    if (node === own) return '';
    let out = '';
    const walk = (n) => {
      const nt = nodeType(n);
      if (nt === 3) { out += n.nodeValue; return; }
      if (nt !== 1 || n === own) return;
      const t = tag(n);
      if (SKIP.has(t) || /^(button|input|select|textarea|label)$/.test(t) || attr(n, 'role') === 'button' || hiddenForName(n)) return;
      if (t === 'img') { out += ' ' + (attr(n, 'alt') || '') + ' '; return; }
      for (const c of composedKids(n)) walk(c);
      out += ' ';
    };
    walk(node);
    return cut(norm(out), 60);
  }
  function chunks(rec, own) {
    const out = [];
    const heading = tag(rec) === 'tr' ? null : qs(rec, 'h1,h2,h3,h4,h5,h6,[role="heading"]');
    if (heading && heading !== own) { const s = cut(norm(text(heading)), 60); if (s) out.push(s); }
    for (const c of childrenG.call(rec)) {
      if (heading && composedContains(c, heading)) continue;
      const s = chunkText(c, own);
      if (s) out.push(s);
    }
    if (!out.length) { const s = chunkText(rec, own); if (s) out.push(s); }
    return out;
  }
  function recordChunks(rec, ctx) {
    let c = ctx.chunks.get(rec);
    if (!c) { c = chunks(rec, null); ctx.chunks.set(rec, c); }
    return c;
  }
  // How often each 1-4 chunk prefix occurs among a record's siblings (the first 200), counted once.
  function siblingPrefixes(rec, ctx) {
    const parent = parentElementG.call(rec);
    if (!parent) return null;
    const table = tag(rec) === 'tr' ? closest(rec, 'table') : null;
    const holder = table || parent, kind = table ? 'tr' : tag(rec);
    let byKind = ctx.groups.get(holder);
    if (!byKind) ctx.groups.set(holder, byKind = new Map());
    let group = byKind.get(kind);
    if (group) return group;
    const all = table ? [...qsa(table, 'tr')] : [...childrenG.call(parent)].filter((s) => tag(s) === kind);
    const members = new Set(all.slice(0, 201));
    group = { members, counts: [new Map(), new Map(), new Map(), new Map()] };
    for (const s of members) {
      const c = recordChunks(s, ctx);
      for (let k = 1; k <= 4; k++) {
        const key = c.slice(0, k).join(' ');
        group.counts[k - 1].set(key, (group.counts[k - 1].get(key) || 0) + 1);
      }
    }
    byKind.set(kind, group);
    return group;
  }
  // The record's key: its first distinguishing texts, extended until no sibling shares them.
  function rowKeyOf(el, ctx) {
    const rec = recordOf(el, ctx);
    if (!rec || rec === el) return null;
    const mine = chunks(rec, el);
    if (!mine.length) { const img = qs(rec, 'img[alt]'); return img ? cut(norm(attr(img, 'alt')), 80) || null : null; }
    const group = siblingPrefixes(rec, ctx);
    const own = group && group.members.has(rec) ? recordChunks(rec, ctx) : null;
    const shared = (k) => {
      if (!group) return false;
      const prefix = mine.slice(0, k).join(' ');
      const self = own && own.slice(0, k).join(' ') === prefix ? 1 : 0;
      return (group.counts[k - 1].get(prefix) || 0) - self > 0;
    };
    let k = 1;
    while (k < Math.min(mine.length, 4) && shared(k)) k++;
    return cut(mine.slice(0, k).join(' '), 80);
  }
  function attrsOf(el) {
    const out = {};
    const id = attr(el, 'id');
    if (id && !/(\d{4,}|[0-9a-f]{8,}|^:|^radix-|^ember\d|^react-|^headlessui-)/i.test(id)) out.id = cut(id, 500);
    for (const k of ['name', 'type', 'data-testid', 'data-test', 'autocomplete', 'aria-haspopup']) {
      const v = attr(el, k);
      if (v) out[k] = cut(v, 500);
    }
    return out;
  }
  function nearOf(el) {
    const out = [];
    const prev = prevG.call(el);
    if (prev) out.push(cut(norm(text(prev)), 40));
    const up = composedParent(el);
    if (up && prevG.call(up)) out.push(cut(norm(text(prevG.call(up))), 40));
    const fs = closest(el, 'fieldset');
    if (fs) { const lg = qs(fs, 'legend'); if (lg) out.push(cut(norm(text(lg)), 40)); }
    return out.filter(Boolean).slice(0, 3);
  }
  // Position among same-tag siblings, computed once per parent (a 1,000-row table stays linear).
  function indexOf(el, ctx) {
    let i = ctx.indexes.get(el);
    if (i !== undefined) return i;
    const parent = parentNodeG.call(el);
    if (!parent) return 1;
    const seen = {};
    for (let c = childNodesG.call(parent), k = 0; k < c.length; k++) {
      if (nodeType(c[k]) !== 1) continue;
      const t = tag(c[k]);
      seen[t] = (seen[t] || 0) + 1;
      ctx.indexes.set(c[k], seen[t]);
    }
    return ctx.indexes.get(el) || 1;
  }
  function pathOf(el, ctx) {
    const seg = [];
    for (let p = el; p && seg.length < 16; p = composedParent(p)) seg.unshift(tag(p) + '[' + indexOf(p, ctx) + ']');
    return seg.join('/');
  }
  // What matching compares; describe() adds the path and neighbours a step records.
  function identity(el, role, ctx) {
    const name = cut(nameOf(el, role), 200);
    return { role, name: name || null, target: targetOf(el, ctx), region: regionOf(el, ctx), row_key: rowKeyOf(el, ctx),
      attrs: attrsOf(el) };
  }
  function describe(el, role, ctx) {
    return { ...identity(el, role, ctx), path: cut(pathOf(el, ctx), 2000), near: nearOf(el) };
  }

  /* ---------- state ---------- */
  const isEditable = (el) => {
    const t = tag(el);
    if (contentEditable(el)) return true;
    if (t === 'textarea') return !el.readOnly;
    return t === 'input' && !el.readOnly && !/^(button|submit|reset|image|checkbox|radio|file|hidden|range|color)$/.test(inputType(el));
  };
  function valueOf(el) {
    const t = tag(el);
    if (t === 'select') return [...el.selectedOptions].map((o) => norm(o.label || text(o))).join(', ');
    if (t === 'input') {
      const ty = inputType(el);
      if (secretField(el)) return null;
      if (ty === 'checkbox' || ty === 'radio') return el.checked ? 'true' : 'false';
      if (ty === 'file') return [...(el.files || [])].map((f) => f.name).join(', ');
      return el.value;
    }
    if (t === 'textarea') return el.value;
    if (contentEditable(el)) return norm(innerText(el));
    const role = roleOf(el);
    if (role === 'slider' || role === 'spinbutton') return attr(el, 'aria-valuenow') ?? norm(text(el));
    if (role === 'checkbox' || role === 'radio' || role === 'switch') return attr(el, 'aria-checked') === 'true' ? 'true' : 'false';
    if (role === 'combobox') return norm(attr(el, 'aria-valuetext')) || norm(innerText(el) || text(el));
    return null;
  }
  function stateOf(el, ctx) {
    const t = tag(el), target = actionTarget(el, ctx);
    const r = rectOf(target || el);
    const s = { tag: t, type: t === 'input' ? inputType(el) : null,
      box: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
      inViewport: r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth,
      visible: !!target, enabled: !(matches(el, ':disabled') || closest(el, '[aria-disabled="true"]')),
      editable: isEditable(el) };
    if (has(el, 'readonly') || attr(el, 'aria-readonly') === 'true') s.readonly = true;
    if (has(el, 'required') || attr(el, 'aria-required') === 'true') s.required = true;
    if (attr(el, 'aria-invalid') === 'true' || matches(el, ':user-invalid')) s.invalid = true;
    if (has(el, 'placeholder')) s.placeholder = cut(norm(attr(el, 'placeholder')), 100);
    const role = roleOf(el);
    if (role === 'checkbox' || role === 'radio' || role === 'switch') {
      s.checked = t === 'input' ? (el.indeterminate ? 'mixed' : el.checked) : attr(el, 'aria-checked') === 'true';
    }
    for (const k of ['aria-expanded', 'aria-selected', 'aria-current', 'aria-sort', 'aria-pressed']) {
      const v = attr(el, k);
      if (v !== null) s[k.slice(5)] = v;
    }
    if (t === 'input' && inputType(el) === 'password') s.password = true;
    if (/(^|\s)cc-/.test(attr(el, 'autocomplete') || '')) s.payment = true;
    if (secretField(el)) { s.secret = true; s.filled = !!el.value; }
    const link = closest(el, 'a[href], area[href]');
    const newTarget = link ? attr(link, 'target') : (el.form && attr(el, 'formtarget') || (el.form && attr(el.form, 'target')));
    if (newTarget && !/^_(self|parent|top)$/i.test(newTarget)) s.newTab = true;
    const submitter = t === 'button' ? (el.type || 'submit') === 'submit'
      : t === 'input' && /^(submit|image)$/.test(inputType(el));
    if (submitter && el.form && (el.form.noValidate || has(el, 'formnovalidate') || !matches(el.form, ':invalid'))) {
      s.submits = true;
    }
    const value = valueOf(el);
    if (value !== null && value !== undefined) s.value = cut(String(value), 2000);
    const next = t === 'input' ? nextG.call(el) : null;
    if (has(el, 'aria-autocomplete') || has(el, 'aria-controls') || has(el, 'aria-owns') || has(el, 'list')
      || (next && attr(next, 'role') === 'listbox')) s.popup = true;
    if (t === 'select') { s.multiple = el.multiple; s.options = [...el.options].slice(0, 500).map((o) => cut(norm(o.label || text(o)), 200)); }
    return s;
  }

  function interactive(el, role) {
    if (role && INTERACTIVE.has(role)) return !(tag(el) === 'option' && closest(el, 'select'));
    if (tag(el) === 'label' && el.control) return false;
    if (contentEditable(el)) { const p = parentElementG.call(el); return !p || !contentEditable(p); }
    if (has(el, 'onclick')) return true;
    const ti = attr(el, 'tabindex');
    if (ti !== null && +ti >= 0 && !(role && STRUCTURAL.has(role))) return true;
    if (getComputedStyle(el).cursor === 'pointer') {
      const p = parentElementG.call(el);
      return !p || getComputedStyle(p).cursor !== 'pointer';
    }
    return false;
  }
  function insideControl(el) {
    for (let p = composedParent(el); p; p = composedParent(p)) {
      const role = roleOf(p);
      if (role && INTERACTIVE.has(role) && role !== 'listbox' && role !== 'gridcell') return true;
    }
    return false;
  }
  // The role an element is described with, or null when it is not listed.
  function listedRole(el) {
    const role = roleOf(el);
    if (interactive(el, role)) {
      if (role && INTERACTIVE.has(role)) return { role, interactive: true };
      return insideControl(el) ? null : { role: 'clickable', interactive: true };
    }
    if (role && STRUCTURAL.has(role)) return { role, interactive: false };
    return !role && container(el) ? { role: 'group', interactive: false } : null;
  }
  // A component without an ARIA role (disclosure, pager, windowed list) is still addressable.
  function container(el) {
    if (tag(el) === 'details' || /pagination|pager/i.test(attr(el, 'class') || '')) return true;
    const first = childrenG.call(el)[0];
    return !!first && (has(first, 'aria-posinset') || has(first, 'aria-setsize'));
  }

  // Every element a person could act on or name, filtered before anything costly is computed.
  function eachListed(opts, ctx, cb) {
    const wanted = new Set(opts.structural || []), roles = opts.roles ? new Set(opts.roles) : null;
    forEach(document, (el) => {
      if (SKIP.has(tag(el))) return;
      // Off screen is cheap to rule out; hidden controls operated by a label have no box of their own.
      if (opts.viewport) {
        const r = rectOf(el);
        if ((r.width || r.height) && (r.bottom <= 0 || r.top >= innerHeight || r.right <= 0 || r.left >= innerWidth)) return;
      }
      const listed = listedRole(el);
      if (!listed || (roles && !roles.has(listed.role))) return;
      if (listed.interactive ? !actionTarget(el, ctx) : !(wanted.has(listed.role) && visible(el, ctx) && hasBox(el))) return;
      if (opts.viewport && !inView(actionTarget(el, ctx) || el)) return;
      cb(el, listed);
    });
  }
  function candidates(opts = {}) {
    const ctx = newPass(), out = [], limit = opts.limit || 4000;
    let total = 0;
    eachListed(opts, ctx, (el, listed) => {
      if (total++ < limit) out.push({ ref: refFor(el), d: describe(el, listed.role, ctx), s: stateOf(el, ctx), i: listed.interactive });
    });
    return { items: out, truncated: total > limit };
  }
  // The page just before an act, for counts and "was it already true": no paths, no neighbours.
  function before(structural) {
    const ctx = newPass(), items = [];
    eachListed({ structural }, ctx, (el, listed) => {
      if (items.length < 4000) items.push([refFor(el), identity(el, listed.role, ctx)]);
    });
    return { items, roles: itemCounts(), regions: regionCounts() };
  }
  function describeRef(ref) {
    const el = elementOf(ref);
    if (!el) return null;
    const ctx = newPass(), listed = listedRole(el);
    return { ref, d: describe(el, listed ? listed.role : (roleOf(el) || 'clickable'), ctx), s: stateOf(el, ctx) };
  }

  /* ---------- text rendering ---------- */
  function stateText(el, role) {
    const s = [], t = tag(el);
    if (matches(el, ':disabled') || attr(el, 'aria-disabled') === 'true') s.push('disabled');
    if (has(el, 'required')) s.push('required');
    if (attr(el, 'aria-invalid') === 'true' || matches(el, ':user-invalid')) s.push('invalid');
    if ((role === 'checkbox' || role === 'radio' || role === 'switch') && (el.checked || attr(el, 'aria-checked') === 'true')) s.push('checked');
    const ex = attr(el, 'aria-expanded');
    if (ex !== null) s.push(ex === 'true' ? 'expanded' : 'collapsed');
    if (attr(el, 'aria-selected') === 'true') s.push('selected');
    if (secretField(el)) { if (el.value) s.push('filled'); }
    else if (t === 'select' || t === 'textarea' || (t === 'input' && !/^(checkbox|radio|submit|button|reset|hidden|file|image)$/.test(inputType(el)))) {
      const v = valueOf(el);
      if (v) s.push('value="' + cut(norm(v), 60) + '"');
    }
    if (t === 'select') s.push('options=[' + cut([...el.options].map((o) => norm(o.label || text(o))).join('|'), 160) + ']');
    return s.length ? ' {' + s.join(', ') + '}' : '';
  }

  function render(opts = {}) {
    const ctx = newPass(), lines = [], start = opts.ref ? elementOf(opts.ref) : body();
    let offscreen = 0, pending = [], depth = 0;
    if (!start) return { text: '', offscreen: 0 };
    const pad = () => '  '.repeat(Math.min(depth, 6));
    // Page text must not look like a ref or a frame header.
    const safe = (s) => s.replace(/\[(?=(f\d+)?e\d+\])/g, '(').replace(/^==/, '= =');
    const flush = () => {
      const s = safe(norm(pending.join(' ')));
      pending = [];
      if (s) lines.push(pad() + cut(s, opts.viewport ? 240 : 2000));
    };
    const rowText = (tr) => [...childrenG.call(tr)].map((c) => cellText(c)).join(' | ');
    const cellText = (cell) => {
      const controls = [...qsa(cell, 'a[href],button,input,select,textarea')];
      if (!controls.length || !opts.refs) return accText(cell) || norm(text(cell));
      const parts = [];
      const own = accText(cell);
      for (const c of controls) {
        const listed = listedRole(c);
        if (listed && actionTarget(c, ctx)) parts.push('[' + refFor(c) + '] ' + listed.role + ' "' + cut(nameOf(c, listed.role), 80) + '"' + stateText(c, listed.role));
      }
      const plain = own && !controls.some((c) => accText(c) === own) ? cut(own, 120) + ' ' : '';
      return plain + parts.join(' ');
    };
    const visit = (node, inside) => {
      const nt = nodeType(node);
      if (nt === 3) {
        if (!inside && node.nodeValue.trim()) {
          const p = parentElementG.call(node);
          if (!opts.viewport || !p || inView(p)) pending.push(node.nodeValue);
        }
        return;
      }
      if (nt !== 1) return;
      const el = node, t = tag(el);
      if (SKIP.has(t) || ariaHidden(el, ctx)) return;
      if (!rendered(el) && !(t === 'input' && visibleLabel(el))) return;
      const r = rectOf(el);
      if (r.width && parked(r)) return;
      if (t === 'label' && el.control && !inside) { for (const c of qsa(el, 'input,select,textarea')) visit(c, false); return; }
      if (t === 'iframe' || t === 'frame') {
        flush();
        lines.push(pad() + 'iframe "' + cut(attr(el, 'title') || attr(el, 'name') || '', 60) + '" ' + cut(attr(el, 'src') || 'about:srcdoc', 100));
        return;
      }
      if (t === 'tr' && !inside) {
        flush();
        if (!opts.viewport || inView(el)) lines.push(pad() + safe(rowText(el)));
        else offscreen++;
        return;
      }
      const listed = listedRole(el);
      const isControl = !!listed && listed.interactive && (!inside || INTERACTIVE.has(listed.role));
      const role = listed ? listed.role : roleOf(el);
      if (opts.viewport && (isControl || role === 'heading') && !inView(el)) { offscreen++; return; }
      let opened = false;
      if (isControl) {
        flush();
        if (actionTarget(el, ctx)) {
          const head = opts.refs ? '[' + refFor(el) + '] ' : '';
          lines.push(pad() + head + role + ' "' + safe(cut(nameOf(el, role), 100)) + '"' + stateText(el, role));
        }
        if (t === 'select' || t === 'textarea') return;
      } else if (role === 'heading') {
        flush();
        const marks = '#'.repeat(+t[1] || +attr(el, 'aria-level') || 2);
        if (!qs(el, 'a[href],button,[role],[onclick]')) { lines.push(pad() + marks + ' ' + cut(accText(el), 200)); return; }
        lines.push(pad() + marks);
      } else if (role === 'img' && !inside && attr(el, 'alt')) {
        pending.push('(image: ' + attr(el, 'alt') + ')');
      } else if (role && (LANDMARK.has(role) || role === 'listitem' || role === 'article' || role === 'table' || role === 'alert' || role === 'status')) {
        flush();
        const label = LANDMARK.has(role) && !opts.ref ? regionLabel(el, ctx) : '';
        lines.push(pad() + role + (label ? ' "' + label + '"' : ''));
        depth++; opened = true;
      } else if (/^(div|p|section|br|ul|ol|dt|dd|label|fieldset|legend|figure|caption|option)$/.test(t) && !inside) {
        flush();
      }
      for (const c of composedKids(el)) visit(c, inside || (isControl && role !== 'listbox'));
      if (opened) {
        flush(); depth--;
        const last = lines[lines.length - 1];
        if (last !== undefined && /^\s*(listitem|article|table|alert|status|region|main|navigation|form|banner|contentinfo)( "[^"]*")?$/.test(last)) lines.pop();
      }
    };
    visit(start, false);
    flush();
    const max = opts.maxChars || 12000;
    let out = lines.join('\n');
    if (out.length > max) out = out.slice(0, max) + '\n(text cut at ' + max + ' characters)';
    if (offscreen) out += '\n(' + offscreen + ' more controls, rows or headings outside the viewport)';
    return { text: out, offscreen };
  }

  /* ---------- tables: rectangular, spans expanded (§14.6.3) ---------- */
  function table(ref) {
    const el = ref ? elementOf(ref) : body();
    if (!el) return null;
    const tb = matches(el, 'table,[role="table"],[role="grid"]') ? el : (closest(el, 'table,[role="table"],[role="grid"]') || qs(el, 'table,[role="table"],[role="grid"]'));
    if (!tb) return null;
    const rows = [...qsa(tb, 'tr,[role="row"]')].filter((r) => closest(r, 'table,[role="table"],[role="grid"]') === tb && rendered(r));
    const grid = [], header = [];
    rows.forEach((row, ri) => {
      grid[ri] = grid[ri] || [];
      let col = 0;
      for (const cell of childrenG.call(row)) {
        while (grid[ri][col] !== undefined) col++;
        const cs = Math.max(1, Math.min(+attr(cell, 'colspan') || 1, 100));
        const rs = Math.max(1, Math.min(+attr(cell, 'rowspan') || 1, 1000));
        const value = accText(cell) || norm(text(cell));
        const isHead = tag(cell) === 'th' && attr(cell, 'scope') !== 'row' || attr(cell, 'role') === 'columnheader';
        for (let y = 0; y < rs && ri + y < rows.length; y++) {
          grid[ri + y] = grid[ri + y] || [];
          for (let x = 0; x < cs; x++) grid[ri + y][col + x] = value;
        }
        if (isHead) header[ri] = (header[ri] || 0) + 1;
        col += cs;
      }
    });
    const width = Math.max(0, ...grid.map((r) => r.length));
    let head = 0;
    while (head < rows.length && header[head] && header[head] >= childrenG.call(rows[head]).length) head++;
    const fill = (r) => Array.from({ length: width }, (_, i) => (r[i] === undefined ? '' : r[i]));
    const columns = head ? fill(grid[0]).map((_, i) => norm([...new Set(grid.slice(0, head).map((r) => r[i] || ''))].join(' '))) : null;
    return { columns, rows: grid.slice(head).slice(0, 20000).map(fill), total: rows.length - head,
      sort: [...qsa(tb, '[aria-sort]')].map((h) => [accText(h), attr(h, 'aria-sort')]) };
  }

  /* ---------- components (§12.3) ---------- */
  function components() {
    const ctx = newPass(), out = [], seen = new Set();
    const push = (kind, el, state) => {
      const key = kind + ':' + refFor(el);
      if (seen.has(key) || out.length >= 60) return;
      seen.add(key);
      const listed = listedRole(el);
      out.push({ kind, ref: refFor(el), d: describe(el, listed ? listed.role : (roleOf(el) || 'group'), ctx), state });
    };
    const shown = (el) => !!actionTarget(el, ctx) || (visible(el, ctx) && hasBox(el));
    forEach(document, (el) => {
      const t = tag(el), role = attr(el, 'role');
      if (t === 'select' && shown(el)) push('select', el, { multiple: el.multiple, value: valueOf(el), options: [...el.options].slice(0, 50).map((o) => norm(o.label || text(o))) });
      else if (t === 'input' && /^(date|datetime-local|month|week|time)$/.test(inputType(el)) && shown(el)) push('date_picker', el, { value: el.value, min: attr(el, 'min'), max: attr(el, 'max') });
      else if (t === 'input' && has(el, 'readonly') && /date|check.?in|check.?out|depart|return|arriv/i.test([attr(el, 'name'), attr(el, 'data-role'), attr(el, 'placeholder'), nameOf(el, 'textbox')].join(' ')) && shown(el)) push('date_picker', el, { value: el.value, custom: true });
      else if ((role === 'combobox' || has(el, 'aria-autocomplete')) && shown(el)) push('combobox', el, { value: valueOf(el), expanded: attr(el, 'aria-expanded') });
      else if (t === 'input' && /^(text|search)$/.test(inputType(el)) && shown(el)) {
        const next = nextG.call(el);
        if ((next && attr(next, 'role') === 'listbox') || has(el, 'list')) push('typeahead', el, { value: el.value });
      }
      else if ((t === 'input' && inputType(el) === 'range' || role === 'slider') && shown(el)) push('slider', el, { value: valueOf(el), min: attr(el, 'min') || attr(el, 'aria-valuemin'), max: attr(el, 'max') || attr(el, 'aria-valuemax') });
      else if ((t === 'table' || role === 'table' || role === 'grid') && shown(el)) {
        if (qsa(el, 'tr,[role="row"]').length >= 2) {
          const data = table(refFor(el));
          // The first rows travel with the component so reads can bind to them (§14.6.1).
          if (data) push('table', el, { columns: (data.columns || []).slice(0, 30), rows: data.rows.slice(0, 50).map((r) => r.slice(0, 30).map((c) => cut(c, 200))), row_count: data.total, sort: data.sort });
        }
      }
      else if (role === 'tablist' && shown(el)) push('tabs', el, { tabs: [...qsa(el, '[role="tab"]')].map((x) => accText(x)), active: accText(qs(el, '[role="tab"][aria-selected="true"]') || el).slice(0, 80) });
      else if (role === 'tree' && shown(el)) push('tree', el, {});
      else if (t === 'details' && shown(el)) push('accordion', el, { open: el.open, label: norm(text(qs(el, 'summary') || el)).slice(0, 80) });
      else if (t === 'fieldset' || role === 'radiogroup' || role === 'group') {
        const radios = qsa(el, 'input[type="radio"],[role="radio"]'), boxes = qsa(el, 'input[type="checkbox"],[role="checkbox"]');
        if (radios.length >= 2) push('radio_group', el, { options: [...radios].map((x) => nameOf(x, 'radio')), checked: [...radios].filter((x) => x.checked || attr(x, 'aria-checked') === 'true').map((x) => nameOf(x, 'radio')) });
        else if (boxes.length >= 2) push('checkbox_group', el, { options: [...boxes].map((x) => nameOf(x, 'checkbox')), checked: [...boxes].filter((x) => x.checked || attr(x, 'aria-checked') === 'true').map((x) => nameOf(x, 'checkbox')) });
      }
      const label = (attr(el, 'aria-label') || attr(el, 'class') || '').toString();
      if ((t === 'nav' || t === 'ul' || t === 'div') && /pagination|pager/i.test(label) && shown(el)) {
        push('pagination', el, { current: norm(text(qs(el, '[aria-current]') || el)).slice(0, 20), pages: [...qsa(el, 'a,button')].slice(0, 30).map((x) => nameOf(x, 'link')) });
      }
      const first = childrenG.call(el)[0];
      if (first && (has(first, 'aria-setsize') || has(first, 'aria-posinset'))) {
        const items = [...childrenG.call(el)].slice(0, 50);
        push('list', el, { setsize: +attr(first, 'aria-setsize') || null, row_count: childrenG.call(el).length, rows: items.map((x) => [cut(norm(innerText(x) || text(x)), 200)]) });
      }
    });
    return out;
  }

  /* ---------- overlays, consent, page signals (§14.2) ---------- */
  // Cookie or tracking words: a "Decline" in a terms or invitation dialog is not a consent choice.
  const CONSENT = /cookie|gdpr|tracking (technolog|preferences)|personali[sz]ed (ads|advertising|content)|ad partners/i;
  function short(el) {
    if (!el) return 'nothing';
    return tag(el) + (attr(el, 'id') ? '#' + attr(el, 'id') : '') + ' "' + cut(norm(innerText(el) || text(el)), 60) + '"';
  }
  function deepFromPoint(x, y) {
    let el = D.elementFromPoint.call(document, x, y);
    while (el) {
      const sr = rootOf(el);
      if (!sr) break;
      const inner = ShadowRoot.prototype.elementFromPoint.call(sr, x, y);
      if (!inner || inner === el) break;
      el = inner;
    }
    return el;
  }
  function overlays(opts = {}) {
    const ctx = newPass(), found = new Map();
    const add = (el, modal) => {
      if (found.has(el) || !visible(el, ctx) || !hasBox(el)) return;
      const r = rectOf(el);
      const coverage = Math.max(0, Math.min(r.right, innerWidth) - Math.max(r.left, 0)) * Math.max(0, Math.min(r.bottom, innerHeight) - Math.max(r.top, 0)) / Math.max(1, innerWidth * innerHeight);
      const content = norm(innerText(el) || text(el));
      const buttons = [...qsa(el, 'button,[role="button"],input[type="button"],input[type="submit"],a[href]')]
        .filter((b) => actionTarget(b, ctx)).slice(0, 20).map((b) => ({ ref: refFor(b), name: cut(nameOf(b, roleOf(b) || 'button'), 100) }));
      const consent = CONSENT.test(content.slice(0, 1500)) && buttons.length > 0;
      found.set(el, { ref: refFor(el), kind: consent ? 'consent' : modal ? 'modal' : 'banner', modal,
        blocking: modal || coverage >= 0.25 || (consent && coverage >= 0.05), coverage: Math.round(coverage * 100) / 100,
        text: cut(content, 300), buttons });
    };
    for (const el of qsa(document, 'dialog[open],[role="dialog"],[role="alertdialog"],[aria-modal="true"]')) {
      const modal = matches(el, ':modal') || attr(el, 'aria-modal') === 'true';
      if (modal || getComputedStyle(el).position === 'fixed') add(el, modal);
    }
    const w = innerWidth, h = innerHeight;
    for (const [x, y] of [[w / 2, h / 2], [w / 2, h - 20], [w / 2, 20], [20, h - 20], [w - 20, h - 20], [w / 4, h * 0.75], [w * 0.75, h / 4]]) {
      for (let p = deepFromPoint(x, y); p; p = composedParent(p)) {
        const pos = getComputedStyle(p).position;
        if (pos === 'fixed' || pos === 'sticky') { add(p, false); break; }
      }
    }
    for (const el of qsa(document, '[id*="cookie" i],[id*="consent" i],[class*="cookie" i],[class*="consent" i]')) {
      const pos = getComputedStyle(el).position;
      if (pos === 'fixed' || pos === 'sticky') add(el, false);
    }
    const list = [...found.entries()];
    const top = list.filter(([el]) => !list.some(([other]) => other !== el && composedContains(other, el))).map(([, v]) => v);
    // A consent manager's own iframe IS the banner: judge its whole document.
    const b = body();
    if (opts.consentFrame && b && !top.some((v) => v.kind === 'consent')) {
      add(b, true);
      const whole = found.get(b);
      if (whole && whole.kind === 'consent') return [{ ...whole, blocking: true }];
    }
    return top;
  }
  function signals() {
    const b = body();
    const content = b ? norm(innerText(b)) : '';
    const password = [...qsa(document, 'input[type="password"]')].some((el) => rendered(el) && hasBox(el));
    const frames = [...qsa(document, 'iframe')].map((f) => attr(f, 'src') || '').join(' ');
    const challenge = /recaptcha|hcaptcha|challenges\.cloudflare|captcha-delivery|arkoselabs/i.test(frames)
      || !!qs(document, '.g-recaptcha,.h-captcha,#cf-challenge-running,#challenge-form,[data-sitekey]')
      || /verify (that )?you('| a)re (a )?human|are you a robot|checking your browser|unusual traffic|enable javascript and cookies to continue|press and hold|additional verification required/i.test(content.slice(0, 3000));
    return { ready: readyG.call(document), password, challenge, textLength: content.length, title: titleG.call(document) };
  }

  /* ---------- settle probes ---------- */
  let lastMutation = performance.now(), churn = new WeakSet(), recent = new Set();
  const lastHit = new WeakMap(), hits = new WeakMap();
  // Text or attribute changes repeating on one node are a clock or a ticker; added elements are progress.
  const textOnly = (r) => r.type !== 'childList' || [...r.addedNodes, ...r.removedNodes].every((x) => x.nodeType === 3);
  const observer = new MutationObserver((records) => {
    const now = performance.now();
    for (const r of records) {
      const n = r.target.nodeType === 3 ? r.target.parentNode : r.target;
      if (!n) continue;
      let h = hits.get(n);
      if (!h || now - h.last > 1500) h = { count: 0, first: now, last: now };
      h.count++; h.last = now; hits.set(n, h);
      const ticking = textOnly(r) && h.count >= 4 && now - h.first >= 500;
      if (!churn.has(n) && !ticking) lastMutation = now;
      lastHit.set(n, now);
      if (recent.size < 500) recent.add(n);
    }
  });
  const OBSERVE = { subtree: true, childList: true, attributes: true, characterData: true };
  observer.observe(document, OBSERVE);
  function observe(root) { if (!observedRoots.has(root)) { observedRoots.add(root); observer.observe(root, OBSERVE); } }
  function mark() {
    const now = performance.now();
    churn = new WeakSet([...recent].filter((n) => now - (lastHit.get(n) || 0) < 1000));
    recent = new Set();
    lastMutation = now;
    fire('__hydra_mark');
    return true;
  }
  function timers() {
    let pending = 0;
    const listener = (e) => { pending = +e.detail || 0; };
    on('__hydra_timers', listener);
    fire('__hydra_timers_query');
    off('__hydra_timers', listener);
    return pending;
  }
  function settle() {
    const anims = D.getAnimations ? D.getAnimations.call(document).filter((a) => {
      const t = a.effect?.getComputedTiming?.();
      return a.playState === 'running' && t && t.iterations !== Infinity && t.endTime < 5000;
    }).length : 0;
    const busy = [...qsa(document, '[aria-busy="true"],[role="progressbar"]:not([aria-valuenow]),progress:not([value])')].some((el) => rendered(el) && hasBox(el));
    return { ready: readyG.call(document), quietMs: performance.now() - lastMutation, anims, busy, timers: timers() };
  }

  /* ---------- acting helpers ---------- */
  function reveal(ref, block) {
    const el = elementOf(ref);
    if (!el) return false;
    const ctx = newPass();
    E.scrollIntoView.call(actionTarget(el, ctx) || el, { block: block || 'center', inline: 'center', behavior: 'instant' });
    return true;
  }
  function hit(ref) {
    const el = elementOf(ref);
    if (!el) return { ok: false, why: 'detached' };
    const ctx = newPass(), target = actionTarget(el, ctx);
    if (!target) return { ok: false, why: 'not visible' };
    const rects = E.getClientRects.call(target), r = rects.length ? rects[0] : rectOf(target);
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) return { ok: false, why: 'outside viewport', x, y };
    const top = deepFromPoint(x, y);
    const label = top && closest(top, 'label');
    const ok = !!top && (composedContains(target, top) || composedContains(el, top) || (label && label.control === el));
    return ok ? { ok, x, y, dx: x - rectOf(target).left, dy: y - rectOf(target).top } : { ok, x, y, why: 'covered', by: short(top) };
  }
  function activeElement() {
    let a = activeG.call(document);
    while (a) {
      const sr = rootOf(a);
      const inner = sr ? shadowActiveG.call(sr) : null;
      if (!inner) break;
      a = inner;
    }
    return a;
  }
  function focus(ref, selectAll) {
    const el = elementOf(ref);
    if (!el) return false;
    if (activeElement() !== el) HTMLElement.prototype.focus.call(el);
    if (selectAll) {
      if (tag(el) === 'input' || tag(el) === 'textarea') { try { el.select(); } catch { /* not selectable */ } }
      else if (contentEditable(el)) {
        const range = D.createRange.call(document); range.selectNodeContents(el);
        const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range);
      }
    }
    return activeElement() === el;
  }
  function valueLength(ref) {
    const el = elementOf(ref);
    return el && typeof el.value === 'string' ? el.value.length : null;
  }
  function read(ref) {
    const el = elementOf(ref);
    if (!el || secretField(el)) return null;
    const v = valueOf(el);
    if (v !== null && v !== undefined) return String(v);
    return norm(innerText(el) || text(el));
  }
  // Whether an option, menu item or tab says it is on, and how (null: it states nothing).
  function chosenState(ref) {
    const el = elementOf(ref);
    if (!el) return null;
    for (const k of ['aria-selected', 'aria-checked', 'aria-pressed']) { const v = attr(el, k); if (v !== null) return v === 'true'; }
    return null;
  }
  // The text of the small box around a field: where chips of chosen values appear.
  function aroundText(ref) {
    const el = elementOf(ref);
    if (!el) return '';
    let box = el;
    for (let i = 0; i < 2 && composedParent(box) && composedParent(box) !== body(); i++) box = composedParent(box);
    const boxed = closest(el, '[role="group"],fieldset,[class*="chip" i],[class*="token" i],[class*="tag" i]');
    return norm(innerText(boxed || box) || text(boxed || box));
  }
  // The text of the row, list item or card each element sits in ('' outside one).
  function recordTexts(refs) {
    const ctx = newPass();
    return refs.map((ref) => {
      const el = elementOf(ref), rec = el && recordOf(el, ctx);
      return rec ? cut(norm(innerText(rec) || text(rec)), 600) : '';
    });
  }
  // The options of the listbox a multi-select uses, with what is selected now.
  function listboxOptions(ref) {
    const el = elementOf(ref);
    if (!el) return null;
    let box = attr(el, 'role') === 'listbox' ? el : null;
    for (const k of ['aria-controls', 'aria-owns']) {
      const id = !box && attr(el, k);
      const found = id && byId(N.getRootNode.call(el), id);
      if (found) box = attr(found, 'role') === 'listbox' ? found : qs(found, '[role="listbox"]');
    }
    if (!box) return null;
    const ctx = newPass();
    const options = [...qsa(box, '[role="option"]')].filter((o) => visible(o, ctx)).slice(0, 500);
    return { multi: attr(box, 'aria-multiselectable') === 'true', options: options.map((o) => {
      const check = qs(o, 'input[type="checkbox"]');
      const on = check ? check.checked : attr(o, 'aria-selected') === 'true' || attr(o, 'aria-checked') === 'true';
      return { ref: refFor(o), name: cut(accText(o) || norm(text(o)), 200), value: attr(o, 'data-value') || attr(o, 'value'), selected: on };
    }) };
  }
  function setValue(ref, value) {
    const el = elementOf(ref);
    if (!el) return null;
    HTMLElement.prototype.focus.call(el);
    const proto = tag(el) === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
    el.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return el.value;
  }
  function selectOptions(ref, indexes) {
    const el = elementOf(ref);
    if (!el || tag(el) !== 'select') return null;
    const want = new Set(indexes);
    let changed = false;
    [...el.options].forEach((o, i) => {
      const on = want.has(i);
      if (o.selected !== on) { o.selected = on; changed = true; }
    });
    if (changed) {
      el.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
    }
    return [...el.selectedOptions].map((o) => norm(o.label || text(o)));
  }
  function optionList(ref) {
    const el = elementOf(ref);
    if (!el || tag(el) !== 'select') return null;
    return [...el.options].map((o) => ({ label: norm(o.label || text(o)), value: o.value, disabled: o.disabled || !!closest(o, 'optgroup[disabled]'), selected: o.selected }));
  }
  // Options a typeahead or combobox currently offers.
  function popupOptions(ref) {
    const el = elementOf(ref);
    const ctx = newPass();
    let boxes = [];
    if (el) {
      for (const id of [attr(el, 'aria-controls'), attr(el, 'aria-owns'), attr(el, 'list')]) {
        const n = id && byId(N.getRootNode.call(el), id);
        if (n) boxes.push(n);
      }
      let sib = nextG.call(el);
      for (let i = 0; sib && i < 3; sib = nextG.call(sib), i++) if (attr(sib, 'role') === 'listbox' || matches(sib, 'ul,ol')) boxes.push(sib);
    }
    boxes = boxes.filter((b) => tag(b) === 'datalist' || (rendered(b) && qs(b, '[role="option"],li,option')));
    if (!boxes.length) boxes = [...qsa(document, '[role="listbox"]')].filter((b) => rendered(b) && qs(b, '[role="option"],li'));
    const out = [];
    for (const b of boxes) {
      let items = [...qsa(b, '[role="option"]')];
      if (!items.length) items = [...qsa(b, 'li,option')];
      for (const o of items) {
        if (tag(b) !== 'datalist' && !(visible(o, ctx) && hasBox(o))) continue;
        out.push({ ref: refFor(o), name: cut(accText(o) || attr(o, 'value') || norm(text(o)), 200), value: attr(o, 'data-value') || attr(o, 'value'), datalist: tag(b) === 'datalist' });
      }
      if (out.length) break;
    }
    return out.slice(0, 100);
  }

  /* ---------- calendars ---------- */
  const MONTHS = {};
  ['january february march april may june july august september october november december',
    'jan feb mar apr may jun jul aug sep oct nov dec', 'januar februar m\u00e4rz april mai juni juli august september oktober november dezember',
    'janvier f\u00e9vrier mars avril mai juin juillet ao\u00fbt septembre octobre novembre d\u00e9cembre',
    'enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre',
    'gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre'].forEach((row) => row.split(' ').forEach((m, i) => { MONTHS[m] = i + 1; }));
  const iso = (y, m, d) => y + '-' + String(m).padStart(2, '0') + '-' + String(d).padStart(2, '0');
  function parseDate(s) {
    if (!s) return null;
    const low = s.toLowerCase().replace(/(\d+)(st|nd|rd|th|er)\b/g, '$1');
    let m = low.match(/(\d{4})-(\d{2})-(\d{2})/);
    if (m) return iso(+m[1], +m[2], +m[3]);
    m = low.match(/\b(\d{1,2})\.?\s+(?:de\s+)?([a-z\u00e0-\u00fc]+)\.?,?\s+(?:de\s+)?(\d{4})\b/);
    if (m && MONTHS[m[2]]) return iso(+m[3], MONTHS[m[2]], +m[1]);
    m = low.match(/\b([a-z\u00e0-\u00fc]+)\.?\s+(\d{1,2}),?\s+(\d{4})\b/);
    if (m && MONTHS[m[1]]) return iso(+m[3], MONTHS[m[1]], +m[2]);
    return null;
  }
  function monthHeading(s) {
    const m = (s || '').toLowerCase().match(/^\s*([a-z\u00e0-\u00fc]+)\.?\s+(\d{4})\s*$/);
    return m && MONTHS[m[1]] ? m[2] + '-' + String(MONTHS[m[1]]).padStart(2, '0') : null;
  }
  function calendar() {
    const ctx = newPass(), days = [], months = new Set();
    let heading = null;
    forEach(document, (el) => {
      if (!childrenG.call(el).length) { const h = monthHeading(text(el)); if (h && visible(el, ctx)) { heading = h; months.add(h); return; } }
      const role = roleOf(el);
      const cellish = role === 'button' || role === 'gridcell' || has(el, 'data-date') || (role === 'cell' && /^\s*\d{1,2}\s*$/.test(text(el)));
      if (!cellish || !visible(el, ctx) || !hasBox(el)) return;
      let date = parseDate(attr(el, 'data-date')) || parseDate(attr(el, 'aria-label')) || parseDate(attr(el, 'title'));
      if (!date && heading && /^\s*\d{1,2}\s*$/.test(text(el)) && !/outside|adjacent|muted|other-month/i.test(attr(el, 'class') || '')) {
        date = heading + '-' + String(+text(el).trim()).padStart(2, '0');
      }
      if (!date) return;
      months.add(date.slice(0, 7));
      days.push({ ref: refFor(el), date, label: cut(nameOf(el, 'button'), 80), disabled: matches(el, ':disabled') || attr(el, 'aria-disabled') === 'true' });
    });
    let prev = null, next = null;
    if (days.length) {
      let box = elementOf(days[0].ref);
      for (let i = 0; box && i < 6 && !(prev && next); i++) {
        box = composedParent(box);
        if (!box) break;
        for (const b of qsa(box, 'button,[role="button"],a')) {
          if (days.some((d) => d.ref === refs.get(b))) continue;
          const name = (nameOf(b, 'button') + ' ' + (attr(b, 'class') || '')).toLowerCase();
          const listed = !matches(b, ':disabled') && actionTarget(b, ctx);
          if (!next && /\bnext\b|\u203a|\u00bb|^>|forward|suivant|weiter|siguiente/.test(name)) next = listed ? refFor(b) : 'disabled';
          if (!prev && /\bprev|\u2039|\u00ab|^<|\bback\b|pr[e\u00e9]c[e\u00e9]dent|zur\u00fcck|anterior/.test(name)) prev = listed ? refFor(b) : 'disabled';
        }
      }
    }
    return { days, months: [...months].sort(), prev: prev === 'disabled' ? null : prev, next: next === 'disabled' ? null : next };
  }

  /* ---------- scrolling and long lists ---------- */
  const scrolls = (n) => /(auto|scroll)/.test(getComputedStyle(n).overflowY) && scrollHeightG.call(n) > clientHeightG.call(n) + 4;
  function scroller(el) {
    for (let p = el; p && p !== body() && p !== rootElG.call(document); p = composedParent(p)) if (scrolls(p)) return p;
    for (const c of qsa(el, '*')) if (scrolls(c)) return c;
    return null;
  }
  function scroll(ref, dy) {
    const el = ref ? elementOf(ref) : null;
    const box = el ? scroller(el) : null;
    if (box) {
      const before = box.scrollTop;
      box.scrollTop = dy === undefined || dy === null ? box.scrollTop + box.clientHeight : dy;
      return { moved: box.scrollTop !== before, top: box.scrollTop, height: box.scrollHeight, client: box.clientHeight };
    }
    const root = scrollingG.call(document) || rootElG.call(document);
    const before = root.scrollTop;
    if (el) E.scrollIntoView.call(el, { block: 'center', behavior: 'instant' });
    else window.scrollTo(0, dy === undefined || dy === null ? before + innerHeight * 0.8 : dy);
    return { moved: root.scrollTop !== before, top: root.scrollTop, height: root.scrollHeight, client: innerHeight };
  }
  // Scroll to the block of the page that holds the most of these words: what an answer was read from.
  function showText(needles) {
    const want = needles.map((n) => String(n).toLowerCase()).filter(Boolean);
    // a figure may carry its unit ("50GB") but is not part of a longer number ("50,000")
    const after = (n) => (/\d$/.test(n) ? '(?![0-9]|[.,][0-9])' : '($|[^a-z0-9])');
    const whole = new Map(want.map((n) => [n, new RegExp('(^|[^a-z0-9])' + n.replace(/[^a-z0-9 ]/g, '\\$&') + after(n))]));
    const walker = document.createTreeWalker(document.body || document.documentElement, 4);
    const boxes = new Set(), times = new Map();
    let node, seen = 0;
    while (want.length && (node = walker.nextNode()) && seen++ < 30000) {
      const text = node.data.toLowerCase();
      const here = want.filter((n) => whole.get(n).test(text));
      let box = here.length && node.parentElement;
      if (!box || !E.getClientRects.call(box).length) continue;
      if (box.checkVisibility && !box.checkVisibility({ visibilityProperty: true, opacityProperty: true })) continue;
      for (const n of here) times.set(n, (times.get(n) || 0) + 1);
      while (box.parentElement && box.parentElement.textContent.length <= 600) box = box.parentElement;
      boxes.add(box);
    }
    // a word the page says once points better than one it says everywhere, a figure better than a name (even
    // one with a number in it, like a model's), and a
    // short block that holds them better than a long one (footnotes hold everything)
    let best = null, score = 0;
    for (const box of boxes) {
      // its text nodes apart: textContent runs "5 stars" into the "84%" of the next element
      const parts = document.createTreeWalker(box, 4), said = [];
      for (let part = parts.nextNode(); part; part = parts.nextNode()) said.push(part.data);
      const inner = said.join(' ').toLowerCase();
      const worth = (n) => (/^[$€£]?\d/.test(n) ? 4 : n.includes(' ') && !/\d/.test(n) ? 3 : 1) * Math.min(n.length, 8) / (times.get(n) || 1);
      const found = want.reduce((sum, n) => sum + (whole.get(n).test(inner) ? worth(n) : 0), 0) * 300 / (300 + inner.length);
      if (found > score) { best = box; score = found; }
    }
    if (!best) return false;
    E.scrollIntoView.call(best, { block: 'center', behavior: 'instant' });
    return true;
  }
  function listRows(ref) {
    const el = elementOf(ref);
    if (!el) return null;
    const box = scroller(el) || el;
    let rows = [...qsa(box, '[role="row"],[role="listitem"],[role="option"],li,tr,[aria-posinset]')];
    if (!rows.length) rows = [...qsa(box, '*')].filter((n) => !childrenG.call(n).length && norm(text(n)));
    return { top: box.scrollTop, height: box.scrollHeight, client: box.clientHeight,
      rows: rows.filter((r) => rendered(r)).slice(0, 500).map((r) => ({ ref: refFor(r), text: cut(norm(text(r)), 300), posinset: +attr(r, 'aria-posinset') || null, offset: r.offsetHeight })),
      loading: !!qs(box, '[aria-busy="true"],[role="progressbar"],.loading,.spinner') || /^\s*(loading|chargement|wird geladen)\b/i.test(norm(text(box)).slice(0, 40)) };
  }

  /* ---------- component parts, for the L2 drivers ---------- */
  const folded = (s) => norm(s).toLowerCase();
  const isOn = (x) => x.checked === true || attr(x, 'aria-checked') === 'true';
  function group(ref) {
    const el = elementOf(ref);
    if (!el) return null;
    const box = closest(el, 'fieldset,[role="radiogroup"],[role="group"]') || el;
    return [...qsa(box, 'input[type="radio"],input[type="checkbox"],[role="radio"],[role="checkbox"],[role="switch"]')]
      .map((x) => ({ ref: refFor(x), name: cut(nameOf(x, roleOf(x)), 100), checked: isOn(x), radio: roleOf(x) === 'radio' }));
  }
  function tabs(ref) {
    const el = elementOf(ref);
    if (!el) return null;
    const list = closest(el, '[role="tablist"]') || qs(el, '[role="tablist"]') || el;
    return [...qsa(list, '[role="tab"]')].map((t) => ({ ref: refFor(t), name: cut(nameOf(t, 'tab'), 100), selected: attr(t, 'aria-selected') === 'true' }));
  }
  const tableOf = (el) => (matches(el, 'table,[role="table"],[role="grid"]') ? el : closest(el, 'table,[role="table"],[role="grid"]') || qs(el, 'table,[role="table"],[role="grid"]'));
  function header(ref, column) {
    const el = elementOf(ref), tb = el && tableOf(el);
    if (!tb) return null;
    const heads = [...qsa(tb, 'th,[role="columnheader"]')].filter((h) => attr(h, 'scope') !== 'row');
    const want = folded(column);
    const found = heads.find((h) => folded(accText(h)) === want) || heads.find((h) => folded(accText(h)).includes(want));
    if (!found) return { columns: heads.map((h) => accText(h)) };
    const click = qs(found, 'button,a,[role="button"]') || found;
    return { ref: refFor(click), index: found.cellIndex ?? heads.indexOf(found), sort: attr(found, 'aria-sort') };
  }
  function filterInput(ref, column) {
    const el = elementOf(ref), tb = el && (tableOf(el) || el);
    if (!tb) return null;
    const ctx = newPass(), want = folded(column || '');
    const describes = (i) => folded([nameOf(i, 'textbox'), attr(i, 'name'), attr(i, 'placeholder'), attr(i, 'class')].join(' '));
    for (let box = tb, depth = 0; box && depth < 5; box = composedParent(box), depth++) {
      const inputs = [...qsa(box, 'input,select')].filter((i) => actionTarget(i, ctx) && /^(text|search|)$/.test(attr(i, 'type') || ''));
      const found = inputs.find((i) => want && describes(i).includes(want))
        || inputs.find((i) => attr(tb, 'id') && attr(i, 'aria-controls') === attr(tb, 'id'))
        || inputs.find((i) => /filter|search|find|suche|recherch|buscar/.test(describes(i)));
      if (found) return { ref: refFor(found), own: want && describes(found).includes(want) };
    }
    return null;
  }
  function pager(ref) {
    const el = elementOf(ref);
    if (!el) return null;
    const box = closest(el, 'nav,[class*="paginat" i],[class*="pager" i]') || el;
    const ctx = newPass();
    return [...qsa(box, 'a,button,[role="button"],[aria-current]')].filter((x) => actionTarget(x, ctx) || has(x, 'aria-current'))
      .map((x) => ({ ref: refFor(x), name: cut(nameOf(x, roleOf(x) || 'link') || norm(text(x)), 60), rel: attr(x, 'rel'),
        current: has(x, 'aria-current') && attr(x, 'aria-current') !== 'false' || /(^|\s)(active|current|selected)(\s|$)/.test(attr(x, 'class') || ''),
        disabled: matches(x, ':disabled') || attr(x, 'aria-disabled') === 'true' }));
  }
  function expander(ref, name) {
    let el = elementOf(ref);
    if (!el) return null;
    if (name) {
      const want = folded(name);
      const found = [...qsa(el, 'summary,[aria-expanded]')].find((x) => folded(accText(x)) === want)
        || (folded(accText(el)) === want ? el : null);
      if (!found) return null;
      el = found;
    }
    const details = closest(el, 'details');
    if (details && (tag(el) === 'summary' || tag(el) === 'details')) {
      const summary = tag(el) === 'summary' ? el : qs(details, 'summary');
      return summary ? { ref: refFor(summary), expanded: details.open } : null;
    }
    const toggle = has(el, 'aria-expanded') ? el : qs(el, '[aria-expanded],summary') || closest(el, '[aria-expanded]');
    if (!toggle) return null;
    if (tag(toggle) === 'summary') return { ref: refFor(toggle), expanded: closest(toggle, 'details').open };
    return { ref: refFor(toggle), expanded: attr(toggle, 'aria-expanded') === 'true' };
  }
  const adopt = (el) => refFor(el);
  function submitOf(form) {
    const b = E.querySelector.call(form, 'button:not([type="button"]):not([type="reset"]),input[type="submit"],input[type="image"]');
    return b ? refFor(b) : null;
  }

  /* ---------- forms, regions, counts ---------- */
  function form(ref) {
    const el = elementOf(ref);
    if (!el) return null;
    const f = tag(el) === 'form' ? el : (el.form || closest(el, 'form'));
    if (!f) return null;
    const fields = [...formElementsG.call(f)].filter((x) => tag(x) !== 'fieldset').map((x) => ({
      ref: refFor(x), name: attr(x, 'name'), label: cut(nameOf(x, roleOf(x) || 'textbox'), 100), type: x.type,
      value: secretField(x) ? (x.value ? '(filled)' : '') : (x.type === 'checkbox' || x.type === 'radio' ? String(x.checked) : cut(String(x.value ?? ''), 500)),
      required: has(x, 'required'), valid: x.checkValidity ? x.checkValidity() : true,
    }));
    return { method: (attr(f, 'method') || 'get').toLowerCase(), action: normUrl(attr(f, 'action') || location.pathname), fields };
  }
  function fieldErrors() {
    const out = [];
    forEach(document, (el) => {
      if (!(attr(el, 'aria-invalid') === 'true' || matches(el, 'input:user-invalid,select:user-invalid,textarea:user-invalid'))) return;
      const described = [attr(el, 'aria-errormessage'), attr(el, 'aria-describedby')].filter(Boolean).join(' ');
      out.push({ ref: refFor(el), name: cut(nameOf(el, roleOf(el) || 'textbox'), 100), message: cut((described ? idText(el, described) : '') || el.validationMessage || '', 300) });
    });
    return out;
  }
  function landmarks() {
    const ctx = newPass(), out = [];
    forEach(document, (el) => {
      const role = roleOf(el);
      if (role && LANDMARK.has(role) && visible(el, ctx) && hasBox(el)) out.push({ key: regionKey(el, role, ctx), role });
    });
    return out.slice(0, 100);
  }
  // Text of every region whose key matches (exactly, by role, or as the last step of a path).
  function regionText(key) {
    const ctx = newPass(), want = norm(key).split(' > ').pop(), out = [];
    forEach(document, (el) => {
      const role = roleOf(el);
      if (!role || !visible(el, ctx)) return;
      if (!(LANDMARK.has(role) || role === 'status' || role === 'alert' || role === 'table' || role === 'list')) return;
      const k = regionKey(el, role, ctx);
      if (k === want || role === want) out.push(norm(innerText(el) || text(el)));
    });
    return out;
  }
  // Rows and items by role, without describing each one (count expectations).
  function itemCounts() {
    const ctx = newPass(), out = {};
    forEach(document, (el) => {
      const role = roleOf(el);
      if (role && /^(row|listitem|article|option|cell|img)$/.test(role) && visible(el, ctx)) out[role] = (out[role] || 0) + 1;
    });
    return out;
  }
  function regionCounts() {
    const ctx = newPass(), out = {};
    forEach(document, (el) => {
      const role = roleOf(el);
      if (!role || !visible(el, ctx) || !(LANDMARK.has(role) || role === 'table' || role === 'list')) return;
      const n = [...qsa(el, 'li,tr,article,[role="row"],[role="listitem"],[role="option"]')].filter((x) => rendered(x)).length;
      const k = regionKey(el, role, ctx);
      out[k] = (out[k] || 0) + n;
    });
    return out;
  }

  /* ---------- embedded data and layout signals (§12.2, §11.3.1) ---------- */
  function embedded() {
    const parse = (s) => { try { return JSON.parse(s); } catch { return null; } };
    const out = { ld_json: [], json_scripts: {}, meta: {} };
    let budget = 2_000_000;
    for (const s of qsa(document, 'script[type="application/ld+json"],script[type="application/json"]')) {
      const raw = text(s);
      if (raw.length > budget) continue;
      budget -= raw.length;
      const data = parse(raw);
      if (data === null) continue;
      if (attr(s, 'type') === 'application/ld+json') out.ld_json.push(data);
      else out.json_scripts[attr(s, 'id') || attr(s, 'data-testid') || String(Object.keys(out.json_scripts).length)] = data;
    }
    for (const m of qsa(document, 'meta[property^="og:"],meta[property^="product:"],meta[name="description"],meta[itemprop]')) {
      out.meta[attr(m, 'property') || attr(m, 'name') || attr(m, 'itemprop')] = cut(attr(m, 'content') || '', 2000);
    }
    return out;
  }
  function layoutSignals() {
    const href = (sel) => { const n = qs(document, sel); return n ? n.href : null; };
    const ctx = newPass(), found = new Set();
    forEach(document, (el) => {
      const role = roleOf(el);
      if (!role || !LANDMARK.has(role) || role === 'dialog' || role === 'alertdialog' || !visible(el, ctx) || !hasBox(el)) return;
      const label = norm(attr(el, 'aria-label'));  // heading text changes with results; labels do not
      found.add(label ? role + ':' + cut(label, 40) : role);
    });
    return { width: innerWidth, host: location.host, canonical: href('link[rel="canonical"]'), landmarks: [...found] };
  }
  function visibleText() { const b = body(); return b ? norm(innerText(b)) : ''; }
  const scrollOffset = () => [window.scrollX, window.scrollY];

  /* ---------- closed shadow roots, found with the host's help (CDP) ---------- */
  const ATTACHABLE = new Set(['article', 'aside', 'blockquote', 'body', 'div', 'footer', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header', 'main', 'nav', 'p', 'section', 'span']);
  // Hosts already asked about; a snapshot asks again, since a root may be attached later.
  let checkedHosts = new WeakSet();
  function closedCandidates(again) {
    if (again) checkedHosts = new WeakSet();
    const out = [];
    forEach(document, (el) => {
      if (out.length >= 200 || rootOf(el) || checkedHosts.has(el)) return;
      const t = tag(el);
      if (t.includes('-')) {
        out.push(el);
        if (matches(el, ':defined')) checkedHosts.add(el);  // an element not yet upgraded may still attach one
        return;
      }
      if (ATTACHABLE.has(t) && !childNodesG.call(el).length) {
        const r = rectOf(el);
        if (r.width >= 16 && r.height >= 16) { out.push(el); checkedHosts.add(el); }
      }
    });
    return out;
  }
  function addClosedRoots(...roots) { for (const r of roots) { closedRoots.set(r.host, r); observe(r); } return roots.length; }

  /* ---------- WebMCP bridge to the main-world shim ---------- */
  let shimTools = [];
  const shimAnswers = new Map();  // a declarative form's answer arrives after its button is pressed
  on('__hydra_webmcp', (e) => { try { shimTools = JSON.parse(e.detail); } catch { /* page forged it */ } });
  on('__hydra_webmcp_result', (e) => { try { const d = JSON.parse(e.detail); if (d && !d.pending) shimAnswers.set(d.id, d); } catch { /* forged */ } });
  function webmcpTools() { fire('__hydra_webmcp_query'); return shimTools; }
  function webmcpResult(id) { const d = shimAnswers.get(id) || null; shimAnswers.delete(id); return d; }
  function toolSubmit(name) {
    const found = [...qsa(document, 'form[toolname]')].find((f) => attr(f, 'toolname') === name);
    return found ? submitOf(found) : null;
  }
  function webmcpCall(name, input, timeoutMs) {
    return new Promise((resolve) => {
      const id = 'c' + Math.random().toString(36).slice(2);
      const done = (result) => { off('__hydra_webmcp_result', listener); clearTimeout(timer); shimAnswers.delete(id); resolve(result); };
      const listener = (e) => { let d; try { d = JSON.parse(e.detail); } catch { return; } if (d && d.id === id) done(d); };
      const timer = setTimeout(() => done({ id, ok: false, error: 'timeout' }), timeoutMs);
      on('__hydra_webmcp_result', listener);
      fire('__hydra_webmcp_call', JSON.stringify({ id, name, input }));
    });
  }

  // The pixel rung (§12.5): the region to crop is what only a picture shows, with its controls boxed.
  function pixelRegion() {
    const seen = (el) => { const r = rectOf(el); const w = Math.min(r.right, innerWidth) - Math.max(r.left, 0), h = Math.min(r.bottom, innerHeight) - Math.max(r.top, 0); return w >= 32 && h >= 32 ? { el, r, area: w * h } : null; };
    let found = [...qsa(document, 'canvas,img,svg,video,[role="img"]')].map(seen).filter(Boolean);
    const largest = Math.max(0, ...found.map((f) => f.area));
    found = found.filter((f) => f.area >= largest / 4);  // logos and icons beside a chart are not the region
    if (!found.length) found = [seen(qs(document, 'main') || body())].filter(Boolean);
    if (!found.length) return null;
    const left = Math.max(0, Math.floor(Math.min(...found.map((f) => f.r.left)) - 16));
    const top = Math.max(0, Math.floor(Math.min(...found.map((f) => f.r.top)) - 16));
    const right = Math.min(innerWidth, Math.ceil(Math.max(...found.map((f) => f.r.right)) + 16));
    const bottom = Math.min(innerHeight, Math.ceil(Math.max(...found.map((f) => f.r.bottom)) + 16));
    const inside = [...qsa(document, 'a[href],button,input:not([type="hidden"]),select,textarea,[role="button"]')]
      .map((el) => ({ el, r: rectOf(el) }))
      .filter(({ r }) => r.width > 0 && r.height > 0 && r.left >= left && r.top >= top && r.right <= right && r.bottom <= bottom)
      .slice(0, 20).map(({ el, r }) => ({ ref: refFor(el), rect: [r.left, r.top, r.width, r.height] }));
    return { region: [left, top, right - left, bottom - top], boxes: inside };
  }
  function drawBoxes(rects) {
    const old = byId(document, '__hydra_boxes');
    if (old) old.remove();
    if (!rects.length) return true;
    const layer = document.createElement('div');
    layer.id = '__hydra_boxes';
    layer.style.cssText = 'position:fixed;left:0;top:0;width:0;height:0;z-index:2147483647;pointer-events:none';
    rects.forEach(([x, y, w, h], i) => {
      const box = document.createElement('div');
      box.style.cssText = `position:fixed;left:${x}px;top:${y}px;width:${w}px;height:${h}px;outline:2px solid #d00;font:bold 12px sans-serif;color:#d00`;
      const label = document.createElement('span');
      label.style.cssText = 'background:#fff;padding:0 2px';
      label.textContent = String(i + 1);
      box.appendChild(label);
      layer.appendChild(box);
    });
    rootElG.call(document).appendChild(layer);
    return true;
  }
  function humanCheckAt(x, y) {
    // A widget that asks whether a person is there. A submit button that only runs an invisible check is not one.
    const el = deepFromPoint(x, y);
    if (!el) return false;
    if (el.tagName === 'IFRAME' && /recaptcha|hcaptcha|challenges\.cloudflare|turnstile|arkoselabs|funcaptcha|captcha-delivery|px-captcha|geetest/i.test(attr(el, 'src') || '')) return true;
    return !!closest(el, '.g-recaptcha,.h-captcha,.cf-turnstile,[data-sitekey],.frc-captcha,.geetest_holder,[id^="px-captcha"]')
      && !closest(el, 'button,input[type="submit"],input[type="button"],a[href]');
  }
  function refAtPoint(x, y) {
    const el = deepFromPoint(x, y);
    if (!el) return null;
    return refFor(closest(el, 'a[href],button,input,select,textarea,[role="button"]') || el);
  }

  Object.defineProperty(globalThis, '__hydra', { value: Object.freeze({
    pixelRegion, drawBoxes, refAtPoint, humanCheckAt,
    element: elementOf, candidates, before, describeRef, render, table, components, overlays, signals, settle, mark, reveal,
    hit, deepFromPoint, short, focus, read, valueLength, setValue, selectOptions, optionList, popupOptions, calendar, scroll,
    listRows, showText, chosenState, aroundText, recordTexts, listboxOptions,
    form, fieldErrors, landmarks, regionText, regionCounts, itemCounts, embedded, layoutSignals, visibleText, closedCandidates,
    group, tabs, header, filterInput, pager, expander, adopt, submitOf, scrollOffset,
    addClosedRoots, webmcpTools, webmcpCall, webmcpResult, toolSubmit,
    startedEarly: () => startedEarly, floor,
  }) });
})();
"""


# Where a web worker asks whether a WebSocket message may leave. The host answers it at
# request interception; nothing ever connects to it (and ``.invalid`` never resolves).
WS_GATE_URL: Final = "https://hydra-ws-gate.invalid/"

# Runs first in every dedicated worker: a worker's WebSocket sends bypass the page's
# socket routing, so each one asks the gate first and is dropped unless allowed.
WORKER_GATE_JS: Final = r"""(function hydraWorkerGate() {
  if (typeof WorkerGlobalScope === 'undefined' || !(self instanceof WorkerGlobalScope) || self.__hydraGated) return;
  Object.defineProperty(self, '__hydraGated', { value: true });
  const apply = Reflect.apply, ask = self.fetch.bind(self), gate = '__WS_GATE__?u=', enc = encodeURIComponent;
  const proto = self.WebSocket && self.WebSocket.prototype;
  if (proto) {
    const send = proto.send, urlOf = Object.getOwnPropertyDescriptor(proto, 'url').get;
    const stateOf = Object.getOwnPropertyDescriptor(proto, 'readyState').get;
    const queues = new WeakMap();
    Object.defineProperty(proto, 'send', { configurable: false, writable: false, value: function (data) {
      const socket = this;
      if (apply(stateOf, socket, []) !== 1) return apply(send, socket, [data]);  // throws or drops as native does
      const url = apply(urlOf, socket, []);
      const queue = queues.get(socket) || Promise.resolve();  // answers keep the order of the sends
      queues.set(socket, queue.then(() => ask(gate + enc(url), { method: 'POST', body: data, credentials: 'omit' }))
        .then((answer) => { if (answer.status === 200 && apply(stateOf, socket, []) === 1) apply(send, socket, [data]); }, () => {}));
    } });
  }
  // Nested workers made from blobs or data URLs carry the same guard; network scripts are rewritten by the host.
  const Native = self.Worker;
  if (Native) {
    const guard = '(' + hydraWorkerGate + ')();\n';
    self.Worker = function Worker(url, options) {
      const text = String(url);
      if (!/^(blob|data):/i.test(text)) return new Native(url, options);
      const load = options && options.type === 'module' ? 'import ' : 'importScripts(';
      const body = guard + load + JSON.stringify(text) + (load === 'import ' ? ';' : ');');
      return new Native(URL.createObjectURL(new Blob([body], { type: 'text/javascript' })), options);
    };
    self.Worker.prototype = Native.prototype;
  }
})();
""".replace("__WS_GATE__", WS_GATE_URL)


# Main world, document start, every frame. Records WebMCP registrations across the
# three API shapes of December 2026 and tracks causal timers for settle. Everything
# it reports is page-controlled data: untrusted by definition.
SHIM_JS: Final = r"""
(() => {
  "use strict";
  const key = Symbol.for('hydra.shim');
  if (window[key]) return;
  Object.defineProperty(window, key, { value: true });
  const doc = document, CE = CustomEvent;
  const dispatch = EventTarget.prototype.dispatchEvent, listen = EventTarget.prototype.addEventListener;
  const stringify = JSON.stringify, parse = JSON.parse;
  const setT = window.setTimeout, clearT = window.clearTimeout, apply = Reflect.apply;
  const emit = (type, detail) => apply(dispatch, doc, [new CE(type, { detail })]);
  const safe = (value) => { try { return stringify(value === undefined ? null : value); } catch { return stringify(String(value)); } };

  /* Speculative loading fetches and prerenders pages past request interception, so past the
     request gate: speculation rules are removed before Chromium acts on them. */
  const RULES = 'script[type="speculationrules" i]';
  const Observer = window.MutationObserver, qsaE = Element.prototype.querySelectorAll, shadow = Object.getOwnPropertyDescriptor(Element.prototype, 'shadowRoot').get;
  const watch = (root) => new Observer((records) => {
    for (const r of records) for (const n of r.addedNodes) {
      if (n.nodeType !== 1) continue;
      if (n.localName === 'script' && String(n.type).trim().toLowerCase() === 'speculationrules') n.remove();
      else for (const s of apply(qsaE, n, [RULES])) s.remove();
      const open = apply(shadow, n, []);
      if (open) watch(open);
    }
  }).observe(root, { childList: true, subtree: true });
  watch(doc);
  const attach = Element.prototype.attachShadow;
  Element.prototype.attachShadow = function attachShadow(init) { const root = apply(attach, this, [init]); watch(root); return root; };

  /* A worker made from a blob or data URL never reaches the network: it gets the worker
     gate here. Network worker scripts are rewritten by the host. */
  const Native = window.Worker, BlobType = window.Blob, urlFor = URL.createObjectURL.bind(URL);
  if (Native) {
    const guard = __WORKER_GATE__;
    const Guarded = function Worker(url, options) {
      const text = String(url);
      if (!/^(blob|data):/i.test(text)) return new Native(url, options);
      const load = options && options.type === 'module' ? 'import ' : 'importScripts(';
      const body = guard + load + stringify(text) + (load === 'import ' ? ';' : ');');
      return new Native(urlFor(new BlobType([body], { type: 'text/javascript' })), options);
    };
    Guarded.prototype = Native.prototype;
    window.Worker = Guarded;
  }

  /* causal timers: only chains started after the act's mark count toward settle */
  let marked = false, current;
  const pending = new Map();
  apply(listen, doc, ['__hydra_mark', () => { marked = true; pending.clear(); }]);
  apply(listen, doc, ['__hydra_timers_query', () => { let n = 0; for (const c of pending.values()) if (c) n++; emit('__hydra_timers', String(n)); }]);
  window.setTimeout = function setTimeout(fn, ms, ...args) {
    if (typeof fn !== 'function' || (ms || 0) > 3000) return apply(setT, window, [fn, ms, ...args]);
    const causal = current !== undefined ? current : marked;
    const id = apply(setT, window, [function (...a) {
      pending.delete(id);
      const prev = current;
      current = causal;
      try { return apply(fn, this, a); } finally { current = prev; }
    }, ms, ...args]);
    pending.set(id, causal);
    return id;
  };
  window.clearTimeout = function clearTimeout(id) { pending.delete(id); return apply(clearT, window, [id]); };

  if (!window.isSecureContext) return;
  const tools = new Map();
  const describe = (t, api) => {
    const nl = t.naturalLanguageProperties || t;
    const a = nl.annotations || {};
    let schema = nl.inputSchema;
    if (typeof schema === 'string') { try { schema = parse(schema); } catch { schema = null; } }
    const annotations = {};
    for (const k of ['readOnlyHint', 'consequentialHint', 'untrustedContentHint', 'debugging', 'effectHint', 'outputTrustHint']) if (a[k] !== undefined) annotations[k] = a[k];
    return { name: String(t.name).slice(0, 128), description: String(nl.description || '').slice(0, 4000), inputSchema: schema || {}, annotations, api };
  };
  const scriptUrl = () => {
    const stack = String(new Error().stack || '').split('\n').slice(3);
    for (const line of stack) { const m = line.match(/(https?:\/\/[^\s)]+?):\d+:\d+/); if (m) return m[1]; }
    return null;
  };
  // Declarative tools: forms that name themselves (toolname); unmarked forms are never tools. Read here
  // only where the engine has no WebMCP of its own: a native engine reports them over the protocol.
  const engine = 'modelContext' in doc || 'modelContext' in navigator;  // before any stub is defined
  const getAttr = Element.prototype.getAttribute, hasAttr = Element.prototype.hasAttribute;
  const elementsOf = Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, 'elements').get;
  const requestSubmit = HTMLFormElement.prototype.requestSubmit, validity = HTMLFormElement.prototype.checkValidity;
  const forms = () => (engine ? [] : [...doc.querySelectorAll('form[toolname]')].filter((f) => apply(getAttr, f, ['toolname'])));
  const fieldsOf = (form) => [...apply(elementsOf, form, [])].filter((f) => f.name && !f.disabled
    && !/^(hidden|submit|button|reset|image|password|file)$/.test(f.type));
  const captionOf = (field) => {
    const stated = apply(getAttr, field, ['toolparamdescription']);
    if (stated) return stated;
    const label = field.labels && field.labels[0];
    if (label) {
      const copy = label.cloneNode(true);
      for (const x of copy.querySelectorAll('input,select,textarea,button')) x.remove();
      if (copy.textContent.trim()) return copy.textContent.trim();
    }
    return apply(getAttr, field, ['aria-label']) || apply(getAttr, field, ['placeholder']) || '';
  };
  const describeForm = (form) => {
    const properties = {}, required = [];
    for (const f of fieldsOf(form)) {
      if (properties[f.name]) continue;  // a radio group appears once
      const p = { type: f.type === 'checkbox' ? 'boolean' : f.type === 'number' || f.type === 'range' ? 'number' : 'string' };
      if (f.localName === 'select') p.enum = [...f.options].filter((o) => !o.disabled && o.value !== '').map((o) => o.value);
      if (f.type === 'radio') p.enum = fieldsOf(form).filter((r) => r.type === 'radio' && r.name === f.name).map((r) => r.value);
      if (f.type === 'date') p.format = 'date';
      const title = apply(getAttr, f, ['toolparamtitle']);
      if (title) p.title = title.slice(0, 200);
      const caption = captionOf(f);
      if (caption) p.description = caption.slice(0, 500);
      properties[f.name] = p;
      if (f.required) required.push(f.name);
    }
    return { name: String(apply(getAttr, form, ['toolname'])).slice(0, 128), api: 'declarative', declarative: true,
      description: String(apply(getAttr, form, ['tooldescription']) || '').slice(0, 4000),
      inputSchema: { type: 'object', properties, required },
      annotations: apply(hasAttr, form, ['toolautosubmit']) ? { autosubmit: true } : {} };
  };
  const setters = [HTMLInputElement, HTMLTextAreaElement, HTMLSelectElement].map((c) =>
    [c, Object.getOwnPropertyDescriptor(c.prototype, 'value').set]);
  const fill = (form, input) => {
    for (const f of fieldsOf(form)) {
      const value = input ? input[f.name] : undefined;
      if (value === undefined) continue;
      if (f.type === 'checkbox') f.checked = !!value;
      else if (f.type === 'radio') f.checked = f.value === String(value);
      else apply(setters.find(([c]) => f instanceof c)[1], f, [String(value)]);
      for (const type of ['input', 'change']) apply(dispatch, f, [new Event(type, { bubbles: true })]);
    }
  };
  const invoked = new Map();  // a form a tool call filled -> where its answer goes
  apply(listen, window, ['submit', (e) => {
    const answer = invoked.get(e.target);
    if (!answer) return;
    invoked.delete(e.target);
    let responded = false;
    Object.defineProperty(e, 'agentInvoked', { value: true });
    Object.defineProperty(e, 'respondWith', { value: (response) => {
      responded = true;
      Promise.resolve(response).then((value) => answer({ ok: true, value }),
        (err) => answer({ ok: false, error: String(err && err.message || err) }));
    } });
    apply(setT, window, [() => { if (!responded) answer({ ok: true, value: null }); }, 0]);
  }, true]);
  const submitTool = (form, name, input, answer) => {
    fill(form, input);
    apply(dispatch, window, [Object.assign(new Event('toolactivated'), { toolName: name })]);
    if (!apply(hasAttr, form, ['toolautosubmit'])) {  // filled: its own button sends it
      invoked.set(form, answer);
      answer({ ok: true, pending: true });
      return;
    }
    if (!apply(validity, form, [])) { answer({ ok: false, error: 'the form refuses these values' }); return; }
    invoked.set(form, answer);
    apply(requestSubmit, form, []);
  };
  const publish = () => {
    const listed = [...tools.values()].map(({ execute, ...rest }) => rest);
    for (const form of forms()) {
      const tool = describeForm(form);
      if (!listed.some((t) => t.name === tool.name)) listed.push(tool);
    }
    emit('__hydra_webmcp', safe(listed));
  };
  const record = (t, api, opts) => {
    if (!t || !t.name || typeof t.execute !== 'function' || opts?.signal?.aborted) return;
    tools.set(String(t.name), { ...describe(t, api), script: scriptUrl(), execute: t.execute });
    opts?.signal?.addEventListener('abort', () => { tools.delete(String(t.name)); publish(); }, { once: true });
    publish();
  };
  const HOOKS = {
    registerTool: (api) => (t, o) => record(t, api, o),
    unregisterTool: () => (t) => { tools.delete(typeof t === 'string' ? t : String(t?.name)); publish(); },
    provideContext: (api) => (c) => { tools.clear(); for (const t of c?.tools || []) record(t, api); publish(); },
    clearContext: () => () => { tools.clear(); publish(); },
  };
  const wrapped = new WeakSet();
  const wrap = (obj, api) => {
    if (!obj || wrapped.has(obj)) return obj;
    for (const [method, hook] of Object.entries(HOOKS)) {
      const orig = obj[method];
      if (typeof orig !== 'function') continue;
      const h = hook(api);
      Object.defineProperty(obj, method, { configurable: true, writable: true, value: function (...a) { h(...a); return apply(orig, this, a); } });
    }
    wrapped.add(obj);
    return obj;
  };
  const run = async (name, input) => {
    const t = tools.get(name);
    if (!t) throw new DOMException('tool not found', 'NotFoundError');
    return t.execute(input || {}, { signal: new AbortController().signal });
  };
  const stub = () => Object.assign(new EventTarget(), {
    registerTool: async () => {}, unregisterTool() {}, provideContext() {}, clearContext() {}, waitForToolsUntil: async () => {},
    getTools: async () => [...tools.values()].map(({ execute, script, ...rest }) => rest),
    executeTool: async (t, input) => run(typeof t === 'string' ? t : t.name, typeof input === 'string' ? parse(input) : input),
  });
  // Native surfaces are never wrapped or shadowed: the host sees them over CDP.
  for (const [target, prop, api] of [[doc, 'modelContext', 'document'], [navigator, 'modelContext', 'navigator'], [window, 'toolManager', 'toolManager']]) {
    if (prop in target) continue;
    let value = wrap(stub(), api);
    Object.defineProperty(target, prop, { configurable: true, enumerable: true, get: () => value, set: (v) => { value = wrap(v, api); } });
  }
  apply(listen, doc, ['__hydra_webmcp_query', publish]);
  apply(listen, doc, ['__hydra_webmcp_call', async (e) => {
    let call;
    try { call = parse(e.detail); } catch { return; }
    const answer = (result) => emit('__hydra_webmcp_result', safe({ id: call.id, ...result }));
    if (tools.has(call.name)) {
      try { answer({ ok: true, value: await run(call.name, call.input) }); }
      catch (err) { answer({ ok: false, error: String(err && err.message || err) }); }
      return;
    }
    const form = forms().find((f) => apply(getAttr, f, ['toolname']) === call.name);
    if (form) submitTool(form, call.name, call.input, answer);
  }]);
})();
""".replace("__WORKER_GATE__", json.dumps(WORKER_GATE_JS + "\n"))
