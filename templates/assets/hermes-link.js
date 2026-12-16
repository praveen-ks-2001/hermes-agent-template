// Railway setup: adds a "Setup" item to Hermes' own menu, above Notifications,
// linking back to /setup. The template's proxy adds this file to the Webapp's
// page (server.py, _with_setup_link); Hermes has no extension point for it.
//
// Hermes draws its menu with React and redraws it often, so the item is added
// again whenever it goes missing. The selectors are Hermes' own (v1.0.3) and are
// re-checked on every Hermes bump. If an update renames them, a small "Setup"
// link appears in the bottom-right corner on desktop instead, never on phones,
// where it would cover the message box.
(() => {
  'use strict';
  const FOOT = '.portal-global-nav .portal-rail-foot';
  const MARK = 'data-railway-setup';
  const FALLBACK_ID = 'railway-setup-fallback';
  const SVG_NS = 'http://www.w3.org/2000/svg';
  // A server rack on Hermes' 24-unit pixel grid, drawn like its own menu icons.
  const RACK = 'M3 3h18v2H3zM3 9h18v2H3zM3 5h2v4H3zm16 0h2v4h-2zM6 6h2v2H6zM3 13h18v2H3zm0 6h18v2H3zm0-4h2v4H3zm16 0h2v4h-2zM6 16h2v2H6z';
  const ARROW = 'M10 5h2v2h-2zM8 7h2v2H8zM6 9h2v2H6zM4 11h16v2H4zm2 2h2v2H6zm2 2h2v2H8zm2 2h2v2h-2z';

  function icon(d, className) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('width', '1em');
    svg.setAttribute('height', '1em');
    svg.setAttribute('fill', 'currentColor');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    if (className) svg.setAttribute('class', className);
    const path = document.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', d);
    svg.appendChild(path);
    return svg;
  }

  // Built from Hermes' Settings row, so it takes Hermes' own look and spacing.
  function buildItem(model) {
    const item = document.createElement('a');
    item.setAttribute(MARK, '');
    item.href = '/setup';
    item.className = model.className;
    item.setAttribute('aria-label', 'Railway setup');
    item.title = 'Railway setup: status, people, backups and logs';
    item.style.textDecoration = 'none';

    const modelIcon = model.querySelector('.portal-nav-row-icon');
    const modelSvg = modelIcon && modelIcon.querySelector('svg');
    const iconSlot = document.createElement('span');
    iconSlot.className = modelIcon ? modelIcon.className : 'portal-nav-row-icon';
    iconSlot.setAttribute('aria-hidden', 'true');
    const sizing = modelSvg ? (modelSvg.getAttribute('class') || '').replace(/\bcodicon-[\w-]+/g, '').trim() : '';
    iconSlot.appendChild(icon(RACK, sizing));

    const modelLabel = model.querySelector('.portal-nav-row-label');
    const label = document.createElement('span');
    label.className = modelLabel ? modelLabel.className : 'portal-nav-row-label';
    label.textContent = 'Setup';

    item.append(iconSlot, label);
    return item;
  }

  // Every copy of the menu gets one item (phones draw it again inside a drawer).
  function placeAll() {
    let placed = false;
    document.querySelectorAll(FOOT).forEach((foot) => {
      if (foot.querySelector(`[${MARK}]`)) { placed = true; return; }
      const model = foot.querySelector('[data-slot="global-nav-settings"]') || foot.querySelector('.portal-nav-row');
      if (!model) return;
      foot.insertBefore(buildItem(model), foot.firstElementChild);
      placed = true;
    });
    if (placed) {
      const fallback = document.getElementById(FALLBACK_ID);
      if (fallback) fallback.remove();
    }
    return placed;
  }

  function showFallback() {
    if (placeAll() || document.getElementById(FALLBACK_ID)) return;
    if (!window.matchMedia('(min-width: 900px)').matches) return;
    const root = document.getElementById('root');
    if (!root || !root.firstElementChild) return;   // not Hermes' app page
    const link = document.createElement('a');
    link.id = FALLBACK_ID;
    link.href = '/setup';
    link.title = 'Railway setup: status, people, backups and logs';
    Object.assign(link.style, {
      position: 'fixed', right: '16px', bottom: '16px', zIndex: '2147483000',
      display: 'inline-flex', alignItems: 'center', gap: '6px', padding: '6px 12px',
      borderRadius: '999px', background: 'rgba(18,22,29,.92)', color: '#e6e9ef',
      border: '1px solid #2d3648', font: '500 13px/1.4 system-ui, sans-serif', textDecoration: 'none',
    });
    link.append(icon(ARROW), document.createTextNode('Setup'));
    document.body.appendChild(link);
  }

  let queued = false;
  const observer = new MutationObserver(() => {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => { queued = false; placeAll(); });
  });

  function start() {
    placeAll();
    observer.observe(document.body, { childList: true, subtree: true });
    setTimeout(showFallback, 8000);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
