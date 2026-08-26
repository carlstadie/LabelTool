/* =========================================================
   hotkeys.js – reusable "? for shortcuts" overlay
   Any page includes this + defines its own HOTKEY_GROUPS, then calls
   showHotkeyOverlay() from a toolbar button and/or a '?' keypress.
   ========================================================= */

let _hotkeyModalEl = null;

function _ensureHotkeyModal() {
  if (_hotkeyModalEl) return _hotkeyModalEl;

  const el = document.createElement('div');
  el.className = 'lt-modal';
  el.id = 'hotkeyModal';
  el.hidden = true;
  el.innerHTML = `
    <div class="lt-modal-backdrop" onclick="hideHotkeyOverlay()"></div>
    <div class="lt-modal-panel" style="max-width:520px;">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:.9rem;">
        <h5 style="margin:0;">Keyboard Shortcuts</h5>
        <button type="button" class="btn btn-ghost btn-sm" onclick="hideHotkeyOverlay()">Close</button>
      </div>
      <div id="hotkeyModalBody"></div>
      <div style="margin-top:.9rem;font-size:.75rem;color:var(--gray-500,#6b7280);">
        Press <kbd class="hk-key">?</kbd> anytime to toggle this overlay.
      </div>
    </div>
  `;
  document.body.appendChild(el);
  document.addEventListener('keydown', (e) => {
    if (!el.hidden && e.key === 'Escape') hideHotkeyOverlay();
  });
  _hotkeyModalEl = el;
  return el;
}

function _renderHotkeyGroups(groups) {
  return groups.map(group => `
    <div style="margin-bottom:.9rem;">
      ${group.title ? `<div style="font-size:.72rem;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:var(--gray-500,#6b7280);margin-bottom:.35rem;">${group.title}</div>` : ''}
      <div style="display:grid;grid-template-columns:1fr;gap:.3rem;">
        ${group.items.map(item => `
          <div style="display:flex;align-items:center;justify-content:space-between;gap:1rem;padding:.3rem .1rem;border-bottom:1px solid var(--gray-100,#f3f4f6);">
            <span style="font-size:.85rem;color:#374151;">${item.desc}</span>
            <span style="display:flex;gap:.25rem;flex-shrink:0;">
              ${item.keys.map(k => `<kbd class="hk-key">${k}</kbd>`).join('<span style="align-self:center;color:var(--gray-400,#9ca3af);font-size:.75rem;">or</span>')}
            </span>
          </div>
        `).join('')}
      </div>
    </div>
  `).join('');
}

function showHotkeyOverlay(groups) {
  const el = _ensureHotkeyModal();
  document.getElementById('hotkeyModalBody').innerHTML = _renderHotkeyGroups(groups);
  el.hidden = false;
}

function hideHotkeyOverlay() {
  if (_hotkeyModalEl) _hotkeyModalEl.hidden = true;
}

function toggleHotkeyOverlay(groups) {
  const el = _ensureHotkeyModal();
  if (el.hidden) showHotkeyOverlay(groups);
  else hideHotkeyOverlay();
}
