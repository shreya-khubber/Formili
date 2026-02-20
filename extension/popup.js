async function loadSettings() {
  const settings = await chrome.storage.sync.get(['apiKey', 'apiBase', 'enabled']);
  document.getElementById('api-key').value = settings.apiKey || '';
  document.getElementById('api-base').value = settings.apiBase || 'https://your-api.railway.app';
  document.getElementById('enabled-toggle').checked = settings.enabled !== false;
  document.getElementById('status-val').textContent = settings.apiKey ? 'Connected' : 'Not configured';
}

function saveSettings() {
  const apiKey = document.getElementById('api-key').value.trim();
  const apiBase = document.getElementById('api-base').value.trim();
  const enabled = document.getElementById('enabled-toggle').checked;

  chrome.storage.sync.set({ apiKey, apiBase, enabled }, () => {
    const note = document.getElementById('saved-note');
    note.style.display = 'block';
    document.getElementById('status-val').textContent = apiKey ? 'Connected' : 'Not configured';
    setTimeout(() => note.style.display = 'none', 2000);
  });
}

loadSettings();
