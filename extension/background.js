// Handles communication between content script and API
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message.type === 'ENFORCE') {
    handleEnforce(message.payload).then(sendResponse).catch(err => sendResponse({ error: err.message }));
    return true; // keep channel open for async
  }

  if (message.type === 'GET_CONFIG') {
    chrome.storage.sync.get(['apiKey', 'apiBase', 'enabled', 'ignoredSites'], sendResponse);
    return true;
  }
});

async function handleEnforce({ text, context, apiKey, apiBase }) {
  const base = apiBase || 'https://your-api.railway.app';

  const response = await fetch(`${base}/v1/enforce`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-API-Key': apiKey
    },
    body: JSON.stringify({ text, context, mode: 'both' })
  });

  if (!response.ok) {
    const err = await response.json();
    throw new Error(err.detail || 'API error');
  }

  return response.json();
}
