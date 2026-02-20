// Brand Voice Enforcer — Content Script
// Injects into supported pages and monitors text fields

const DEBOUNCE_MS = 1200; // wait 1.2s after user stops typing
const MIN_TEXT_LENGTH = 30; // don't check very short text
const VIOLATION_ATTR = 'data-bve-id';

let config = {};
let activeElement = null;
let debounceTimer = null;
let currentViolations = [];
let popover = null;
let sidebar = null;
let isEnabled = true;

// ─── Initialization ───────────────────────────────────────────────

async function init() {
  config = await getConfig();
  if (!config.apiKey) return; // not configured
  if (!isEnabled) return;

  const hostname = window.location.hostname;
  if ((config.ignoredSites || []).includes(hostname)) return;

  injectSidebar();
  attachListeners();
  console.log('[Formili] Active on', hostname);
}

function getConfig() {
  return new Promise(resolve => {
    chrome.runtime.sendMessage({ type: 'GET_CONFIG' }, resolve);
  });
}

// ─── DOM Listeners ────────────────────────────────────────────────

function attachListeners() {
  document.addEventListener('focusin', onFocusIn, true);
  document.addEventListener('input', onInput, true);
  document.addEventListener('focusout', onFocusOut, true);
  document.addEventListener('click', onDocumentClick, true);
}

function onFocusIn(e) {
  const el = e.target;
  if (isTextInput(el)) {
    activeElement = el;
    clearHighlights();
  }
}

function onInput(e) {
  const el = e.target;
  if (!isTextInput(el)) return;
  activeElement = el;
  clearTimeout(debounceTimer);
  debounceTimer = setTimeout(() => checkElement(el), DEBOUNCE_MS);
}

function onFocusOut(e) {
  // Small delay to allow popover clicks to register
  setTimeout(() => {
    if (popover && !popover.contains(document.activeElement)) {
      hidePopover();
    }
  }, 200);
}

function onDocumentClick(e) {
  if (popover && !popover.contains(e.target)) {
    hidePopover();
  }
}

function isTextInput(el) {
  return (
    el.tagName === 'TEXTAREA' ||
    el.getAttribute('contenteditable') === 'true' ||
    (el.tagName === 'DIV' && el.getAttribute('role') === 'textbox') ||
    (el.getAttribute('contenteditable') === '')
  );
}

function getText(el) {
  if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') return el.value;
  return el.innerText || el.textContent || '';
}

// ─── API Call ─────────────────────────────────────────────────────

async function checkElement(el) {
  const text = getText(el);
  if (!text || text.trim().length < MIN_TEXT_LENGTH) return;

  const context = detectContext();

  updateSidebar('checking');

  try {
    const result = await chrome.runtime.sendMessage({
      type: 'ENFORCE',
      payload: { text, context, apiKey: config.apiKey, apiBase: config.apiBase }
    });

    if (result.error) {
      updateSidebar('error', result.error);
      return;
    }

    currentViolations = result.violations || [];
    highlightViolations(el, currentViolations, text);
    updateSidebar('results', result);

  } catch (e) {
    updateSidebar('error', e.message);
  }
}

function detectContext() {
  const hostname = window.location.hostname;

  if (hostname.includes('mail.google')) return 'email_external';
  if (hostname.includes('docs.google')) return 'document';
  if (hostname.includes('notion')) return 'document';
  if (hostname.includes('hubspot')) return 'email_external';
  if (hostname.includes('intercom') || hostname.includes('zendesk')) return 'support';
  if (hostname.includes('slack')) return 'email_internal';
  if (hostname.includes('linkedin')) return 'social';

  return 'general';
}

// ─── Highlighting ──────────────────────────────────────────────────

function highlightViolations(el, violations, originalText) {
  // For contenteditable elements: wrap violations in highlight spans
  // For textareas: we can't highlight inline, so we use the sidebar only

  if (el.tagName === 'TEXTAREA') {
    // Textarea: sidebar-only mode
    return;
  }

  // For contenteditable divs
  clearHighlights();

  if (!violations.length) return;

  // Sort violations by position in text to avoid overlap issues
  violations.forEach((v, i) => {
    if (!v.original_text) return;
    const colorMap = { low: '#FFF9C4', medium: '#FFE0B2', high: '#FFCDD2' };
    const color = colorMap[v.severity] || '#FFF9C4';

    const span = `<span
      class="bve-highlight"
      ${VIOLATION_ATTR}="${v.id}"
      style="background:${color}; border-bottom: 2px solid ${color.replace('C4','88').replace('B2','88').replace('D2','88')}; border-radius:2px; cursor:pointer;"
      data-violation='${JSON.stringify(v).replace(/'/g, "&#39;")}'
    >${v.original_text}</span>`;

    // Only replace first occurrence
    el.innerHTML = el.innerHTML.replace(v.original_text, span);
  });

  // Add click listeners to highlights
  el.querySelectorAll('.bve-highlight').forEach(span => {
    span.addEventListener('click', (e) => {
      e.stopPropagation();
      const violation = JSON.parse(span.getAttribute('data-violation'));
      showPopover(span, violation, el);
    });
  });
}

function clearHighlights() {
  document.querySelectorAll('.bve-highlight').forEach(span => {
    span.replaceWith(document.createTextNode(span.textContent));
  });
}

// ─── Popover ──────────────────────────────────────────────────────

function showPopover(anchor, violation, el) {
  hidePopover();

  popover = document.createElement('div');
  popover.className = 'bve-popover';
  popover.innerHTML = `
    <div class="bve-popover-type bve-badge-${violation.severity}">${violation.type} · ${violation.severity}</div>
    <div class="bve-popover-message">${violation.message}</div>
    ${violation.suggestion ? `
      <div class="bve-popover-suggestion">→ ${violation.suggestion}</div>
      <div class="bve-popover-actions">
        <button class="bve-btn bve-btn-primary" onclick="bveApplyFix('${violation.id}', '${violation.original_text.replace(/'/g,"\\'")}', '${violation.suggestion.replace(/'/g,"\\'")}')">Apply fix</button>
        <button class="bve-btn bve-btn-secondary" onclick="bveDismiss('${violation.id}')">Dismiss</button>
      </div>
    ` : `
      <div class="bve-popover-actions">
        <button class="bve-btn bve-btn-secondary" onclick="bveDismiss('${violation.id}')">Dismiss</button>
      </div>
    `}
  `;

  document.body.appendChild(popover);

  // Position near anchor
  const rect = anchor.getBoundingClientRect();
  popover.style.top = `${window.scrollY + rect.bottom + 8}px`;
  popover.style.left = `${window.scrollX + rect.left}px`;

  // Ensure it stays in viewport
  const popRect = popover.getBoundingClientRect();
  if (popRect.right > window.innerWidth - 20) {
    popover.style.left = `${window.innerWidth - popRect.width - 20}px`;
  }
}

function hidePopover() {
  if (popover) { popover.remove(); popover = null; }
}

// Global functions called from popover HTML
window.bveApplyFix = function(violationId, original, suggestion) {
  if (!activeElement) return;

  if (activeElement.tagName === 'TEXTAREA') {
    activeElement.value = activeElement.value.replace(original, suggestion);
  } else {
    // For contenteditable: find the highlight span and replace
    const span = activeElement.querySelector(`[${VIOLATION_ATTR}="${violationId}"]`);
    if (span) span.replaceWith(document.createTextNode(suggestion));
  }

  // Remove from violations list
  currentViolations = currentViolations.filter(v => v.id !== violationId);
  updateSidebarViolationCount();
  hidePopover();
};

window.bveDismiss = function(violationId) {
  const span = activeElement && activeElement.querySelector(`[${VIOLATION_ATTR}="${violationId}"]`);
  if (span) {
    span.style.background = 'transparent';
    span.style.borderBottom = 'none';
  }
  currentViolations = currentViolations.filter(v => v.id !== violationId);
  updateSidebarViolationCount();
  hidePopover();
};

// ─── Floating Sidebar ─────────────────────────────────────────────

function injectSidebar() {
  sidebar = document.createElement('div');
  sidebar.className = 'bve-sidebar';
  sidebar.innerHTML = `
    <div class="bve-sidebar-header">
      <div class="bve-sidebar-logo">
        <span class="bve-dot"></span> Formili
      </div>
      <button class="bve-toggle" id="bve-toggle-btn" onclick="bveToggleSidebar()">−</button>
    </div>
    <div class="bve-sidebar-body" id="bve-sidebar-body">
      <div class="bve-sidebar-idle">
        <div class="bve-idle-text">Start typing in any text field to check brand compliance.</div>
      </div>
    </div>
  `;
  document.body.appendChild(sidebar);
}

window.bveToggleSidebar = function() {
  const body = document.getElementById('bve-sidebar-body');
  const btn = document.getElementById('bve-toggle-btn');
  if (body.style.display === 'none') {
    body.style.display = 'block';
    btn.textContent = '−';
    sidebar.style.width = '260px';
  } else {
    body.style.display = 'none';
    btn.textContent = '+';
    sidebar.style.width = 'auto';
  }
};

function updateSidebar(state, data = null) {
  const body = document.getElementById('bve-sidebar-body');
  if (!body) return;

  if (state === 'checking') {
    body.innerHTML = `<div class="bve-sidebar-idle"><div class="bve-spinner"></div><div class="bve-idle-text" style="margin-top:8px;">Checking...</div></div>`;
  }

  if (state === 'error') {
    body.innerHTML = `<div class="bve-sidebar-idle"><div class="bve-idle-text" style="color:#cc0000;">Error: ${data}</div></div>`;
  }

  if (state === 'results') {
    const { brand_score, violations, summary } = data;
    const color = brand_score >= 80 ? '#006600' : brand_score >= 60 ? '#cc6600' : '#cc0000';

    body.innerHTML = `
      <div class="bve-score-row">
        <span class="bve-score" style="color:${color}">${brand_score}</span>
        <span class="bve-score-label">brand score</span>
      </div>
      <div class="bve-score-bar-outer">
        <div class="bve-score-bar-inner" style="width:${brand_score}%; background:${color}"></div>
      </div>
      <div class="bve-summary">${summary}</div>
      ${violations.length > 0 ? `
        <div class="bve-violations-header">
          <span id="bve-violation-count">${violations.length} issue${violations.length !== 1 ? 's' : ''}</span>
          <button class="bve-btn bve-btn-primary bve-fix-all" onclick="bveFixAll()">Fix all</button>
        </div>
        <div class="bve-violations-list" id="bve-violations-list">
          ${violations.map(v => `
            <div class="bve-violation-row" onclick="bveHighlightViolation('${v.id}')">
              <div class="bve-v-type bve-badge-${v.severity}">${v.type}</div>
              <div class="bve-v-text">${escapeHtml(v.original_text)}</div>
              ${v.suggestion ? `<div class="bve-v-suggestion">→ ${escapeHtml(v.suggestion)}</div>` : ''}
            </div>
          `).join('')}
        </div>
      ` : `<div class="bve-clean"><span>✓</span> Looking good!</div>`}
    `;
  }
}

window.bveFixAll = function() {
  if (!activeElement) return;
  const violations = [...currentViolations].filter(v => v.suggestion);
  violations.forEach(v => {
    window.bveApplyFix(v.id, v.original_text, v.suggestion);
  });
};

window.bveHighlightViolation = function(id) {
  const span = activeElement && activeElement.querySelector(`[${VIOLATION_ATTR}="${id}"]`);
  if (span) {
    span.scrollIntoView({ behavior: 'smooth', block: 'center' });
    const v = currentViolations.find(v => v.id === id);
    if (v) showPopover(span, v, activeElement);
  }
};

function updateSidebarViolationCount() {
  const el = document.getElementById('bve-violation-count');
  if (el) el.textContent = `${currentViolations.length} issue${currentViolations.length !== 1 ? 's' : ''}`;
}

function escapeHtml(str) {
  return String(str || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

init();
