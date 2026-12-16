/* Shared helpers for every WorkTracker page. Loaded in <head>, no dependencies. */
(function () {
  'use strict';
  const WT = window.WT = {};

  WT.esc = s => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

  WT.icon = {
    camera: '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 8a2 2 0 0 1 2-2h2l2-3h6l2 3h2a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><circle cx="12" cy="13" r="3.5"/></svg>',
    chevron: '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 5l7 7-7 7"/></svg>',
  };

  // Resolve a colour token to rgb() for canvas charts, which cannot read
  // light-dark() or var().
  WT.col = name => {
    const p = document.createElement('i');
    p.style.cssText = 'display:none;color:var(' + name + ')';
    document.body.appendChild(p);
    const c = getComputedStyle(p).color;
    p.remove();
    return c;
  };

  // Give each name a fixed series colour. Assignments are remembered per scope
  // (a day), so a project keeps its colour when the ranking changes.
  const NEUTRAL = new Set(['', 'Other', 'Unknown', '(no project)', '(no topic)']);
  WT.palette = (scope, names) => {
    const key = 'wt_palette_' + scope.split(':')[0];
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(key) || '{}'); } catch (e) { /* start fresh */ }
    const map = saved.scope === scope ? saved.map : {};
    const used = new Set(Object.values(map));
    for (const n of names) {
      if (NEUTRAL.has(n) || map[n]) continue;
      let slot = 1;
      while (used.has(slot)) slot++;
      if (slot > 8) break;
      map[n] = slot; used.add(slot);
    }
    try { localStorage.setItem(key, JSON.stringify({ scope, map })); } catch (e) { /* private mode */ }
    return n => 'var(--s' + (map[n] || 0) + ')';
  };

  // Patch el to match html without replacing nodes that stay, so CSS
  // transitions run, and hover and focus survive a live refresh.
  WT.morph = (el, html) => {
    const t = document.createElement('template');
    t.innerHTML = html;
    patch(el, t.content);
  };
  function patch(from, to) {
    const a = [...from.childNodes], b = [...to.childNodes];
    b.forEach((n, i) => {
      const o = a[i];
      if (!o) { from.appendChild(n); return; }
      if (o.nodeName !== n.nodeName || (o.dataset && o.dataset.key) !== (n.dataset && n.dataset.key)) { o.replaceWith(n); return; }
      if (o.nodeType !== 1) { if (o.nodeValue !== n.nodeValue) o.nodeValue = n.nodeValue; return; }
      for (const at of [...o.attributes]) if (!n.hasAttribute(at.name)) o.removeAttribute(at.name);
      for (const at of n.attributes) if (o.getAttribute(at.name) !== at.value) o.setAttribute(at.name, at.value);
      patch(o, n);
    });
    a.slice(b.length).forEach(n => n.remove());
  }

  // Five-step intensity meter (score 0 to 10).
  WT.intensity = v => {
    const iv = Math.round(Math.min(v || 0, 10));
    let h = '<div class="sess-int-wrap" data-tip="Intensity ' + (v || 0) + ' of 10">';
    for (let i = 0; i < 5; i++) h += '<div class="sess-int-seg' + (iv > i * 2 ? ' on' : '') + '" style="height:' + (4 + i * 2.5) + 'px"></div>';
    return h + '</div>';
  };

  // On narrow screens the navigation scrolls; bring the current page into view.
  document.addEventListener('DOMContentLoaded', () => {
    const a = document.querySelector('.wt-link.active');
    if (a) a.parentNode.scrollLeft = a.offsetLeft - a.parentNode.offsetLeft - 40;
  });

  // Tooltip: the first line of data-tip is the heading.
  let tip, owner;
  function show(el, x, y) {
    if (!tip) { tip = document.createElement('div'); tip.className = 'wt-tip'; tip.setAttribute('role', 'tooltip'); document.body.appendChild(tip); }
    const [head, ...rest] = el.dataset.tip.split('\n');
    const b = document.createElement('b'); b.textContent = head;
    tip.replaceChildren(b, rest.join('\n'));
    owner = el;
    tip.classList.add('show');
    place(x, y);
  }
  function place(x, y) {
    const r = tip.getBoundingClientRect();
    const left = x + 14 + r.width > innerWidth - 8 ? x - r.width - 14 : x + 14;
    const top = y + 16 + r.height > innerHeight - 8 ? y - r.height - 12 : y + 16;
    tip.style.transform = 'translate(' + Math.max(8, left) + 'px,' + Math.max(8, top) + 'px)';
  }
  function hide() { owner = null; if (tip) tip.classList.remove('show'); }
  document.addEventListener('pointermove', e => {
    const el = e.target.closest && e.target.closest('[data-tip]');
    if (!el) { if (owner) hide(); return; }
    if (el !== owner) show(el, e.clientX, e.clientY); else place(e.clientX, e.clientY);
  });
  document.addEventListener('focusin', e => {
    if (!e.target.matches('[data-tip]:focus-visible')) return;
    const r = e.target.getBoundingClientRect();
    show(e.target, r.left, r.bottom);
  });
  document.addEventListener('focusout', hide);
  document.addEventListener('scroll', hide, { passive: true, capture: true });
})();
