// ─── API Client ───────────────────────────────────────────────────

const API_BASE = 'http://localhost:8001'; // change to production URL

const api = {
  token: () => localStorage.getItem('bve_token'),

  headers() {
    const h = { 'Content-Type': 'application/json' };
    const t = this.token();
    if (t) h['Authorization'] = `Bearer ${t}`;
    return h;
  },

  async request(method, path, body = null) {
    const opts = { method, headers: this.headers() };
    if (body) opts.body = JSON.stringify(body);
    const res = await fetch(`${API_BASE}${path}`, opts);
    if (res.status === 401) {
      // Token expired or invalid — clear session and redirect to login
      clearSession();
      window.location.href = 'login.html';
      throw new Error('401 Not authenticated');
    }
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || 'Request failed');
    return data;
  },

  get: (path) => api.request('GET', path),
  post: (path, body) => api.request('POST', path, body),
  put: (path, body) => api.request('PUT', path, body),
  delete: (path) => api.request('DELETE', path),
};

// ─── Auth Helpers ─────────────────────────────────────────────────

function getSession() {
  try {
    const token = localStorage.getItem('bve_token');
    const user = JSON.parse(localStorage.getItem('bve_user') || 'null');
    const company = JSON.parse(localStorage.getItem('bve_company') || 'null');
    return { token, user, company };
  } catch (e) {
    // Malformed localStorage — clear it so the app can recover
    clearSession();
    return { token: null, user: null, company: null };
  }
}

function saveSession(data) {
  localStorage.setItem('bve_token', data.token);
  localStorage.setItem('bve_user', JSON.stringify(data.user));
  localStorage.setItem('bve_company', JSON.stringify(data.company));
}

function clearSession() {
  localStorage.removeItem('bve_token');
  localStorage.removeItem('bve_user');
  localStorage.removeItem('bve_company');
}

function requireAuth() {
  const { token } = getSession();
  if (!token) window.location.href = 'login.html';
}

function redirectIfAuthed() {
  const { token, user } = getSession();
  if (!token) return;
  // Token exists but no user object = broken session; clear and stay on login
  if (!user) { clearSession(); return; }
  window.location.href = user.onboarding_complete ? 'dashboard.html' : 'onboarding.html';
}

// ─── UI Utilities ─────────────────────────────────────────────────

function showToast(message, type = 'default') {
  let toast = document.getElementById('toast');
  if (!toast) {
    toast = document.createElement('div');
    toast.id = 'toast';
    toast.className = 'toast';
    document.body.appendChild(toast);
  }
  toast.textContent = message;
  toast.className = `toast ${type}`;
  setTimeout(() => toast.classList.add('show'), 10);
  setTimeout(() => toast.classList.remove('show'), 3000);
}

function setLoading(btn, loading) {
  if (loading) {
    btn.dataset.originalText = btn.innerHTML;
    btn.innerHTML = '<span class="spinner"></span>';
    btn.disabled = true;
  } else {
    btn.innerHTML = btn.dataset.originalText;
    btn.disabled = false;
  }
}

// Tag input widget
function initTagInput(containerId, initialTags = [], onChange = null) {
  const container = document.getElementById(containerId);
  if (!container) return;

  let tags = [...initialTags];

  function render() {
    container.innerHTML = '';
    tags.forEach((tag, i) => {
      const el = document.createElement('div');
      el.className = 'tag';
      el.innerHTML = `<span>${tag}</span><button type="button" onclick="removeTag('${containerId}', ${i})">×</button>`;
      container.appendChild(el);
    });
    const input = document.createElement('input');
    input.className = 'tag-input';
    input.placeholder = 'Type and press Enter';
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && input.value.trim()) {
        e.preventDefault();
        tags.push(input.value.trim());
        if (onChange) onChange(tags);
        render();
      }
      if (e.key === 'Backspace' && !input.value && tags.length) {
        tags.pop();
        if (onChange) onChange(tags);
        render();
      }
    });
    container.appendChild(input);
    container.addEventListener('click', () => input.focus());
  }

  window[`removeTag`] = (id, index) => {
    if (id === containerId) {
      tags.splice(index, 1);
      if (onChange) onChange(tags);
      render();
    }
  };

  render();

  return {
    getTags: () => tags,
    setTags: (newTags) => { tags = [...newTags]; render(); }
  };
}

// ── Sidebar collapse ──────────────────────────────────────────────
function toggleSidebar() {
  const shell = document.querySelector('.app-shell');
  const sidebar = document.querySelector('.sidebar');
  const tab = document.querySelector('.sidebar-toggle-tab');
  const collapsed = shell.classList.toggle('sidebar-collapsed');
  sidebar.classList.toggle('collapsed', collapsed);
  if (tab) tab.textContent = collapsed ? '›' : '‹';
  localStorage.setItem('sidebar_collapsed', collapsed ? '1' : '0');
}

function _restoreSidebarState() {
  if (localStorage.getItem('sidebar_collapsed') !== '1') return;
  const shell = document.querySelector('.app-shell');
  const sidebar = document.querySelector('.sidebar');
  const tab = document.querySelector('.sidebar-toggle-tab');
  if (shell) shell.classList.add('sidebar-collapsed');
  if (sidebar) sidebar.classList.add('collapsed');
  if (tab) tab.textContent = '›';
}

// Populate sidebar with company info
function initSidebar() {
  // Always inject the collapse toggle tab regardless of session state
  if (!document.querySelector('.sidebar-toggle-tab')) {
    const tab = document.createElement('button');
    tab.className = 'sidebar-toggle-tab';
    tab.title = 'Toggle sidebar';
    tab.textContent = '‹';
    tab.onclick = toggleSidebar;
    document.body.appendChild(tab);
    _restoreSidebarState();
  }

  const { user, company } = getSession();
  if (!company) return;

  const badge = document.getElementById('plan-badge');
  if (badge) {
    badge.textContent = company.plan;
    badge.className = `plan-badge ${company.plan}`;
  }

  const companyName = document.getElementById('company-name');
  if (companyName) companyName.textContent = company.name;

  // Show admin section only for admin users
  const adminSection = document.getElementById('admin-sidebar-section');
  if (adminSection) {
    adminSection.style.display = (user && user.role === 'admin') ? '' : 'none';
  }

  // Set active nav link
  const path = window.location.pathname.split('/').pop();
  document.querySelectorAll('.sidebar-nav a').forEach(a => {
    if (a.getAttribute('href') === path) a.classList.add('active');
  });
}

// Check for ?subscribed=1 in URL and show toast
function checkSubscriptionSuccess() {
  const params = new URLSearchParams(window.location.search);
  if (params.get('subscribed') === '1') {
    showToast('Subscription active! Welcome aboard.', 'success');
    // Update company plan in session
    api.get('/auth/me').then(data => saveSession({ ...getSession(), ...data }));
    history.replaceState({}, '', window.location.pathname);
  }
}
