// Click the toolbar icon on a tab to start capturing its audio; click again to stop.

async function isActive() {
  const ctx = await chrome.runtime.getContexts({ contextTypes: ["OFFSCREEN_DOCUMENT"] });
  return ctx.length > 0;
}

async function stop() {
  const { tabId } = await chrome.storage.session.get("tabId");
  if (await isActive()) await chrome.offscreen.closeDocument(); // ends the capture
  await chrome.action.setBadgeText({ text: "" });
  if (tabId != null) {
    chrome.tabs.sendMessage(tabId, { type: "caption", kind: "stopped" }).catch(() => {});
  }
  await chrome.storage.session.remove("tabId");
}

chrome.action.onClicked.addListener(async (tab) => {
  const { tabId } = await chrome.storage.session.get("tabId");
  if (await isActive()) {
    await stop();
    if (tabId === tab.id) return; // toggled off
  }
  try {
    const streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tab.id });
    await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ["overlay.js"] });
    await chrome.offscreen.createDocument({
      url: `offscreen.html?streamId=${encodeURIComponent(streamId)}&tabId=${tab.id}`,
      reasons: ["USER_MEDIA"],
      justification: "Capture tab audio for live translation",
    });
    await chrome.storage.session.set({ tabId: tab.id });
    // If the overlay was already loaded earlier in this tab, wake it up.
    chrome.tabs.sendMessage(tab.id, { type: "caption", kind: "started" }).catch(() => {});
    await chrome.action.setBadgeBackgroundColor({ color: "#d93025" });
    await chrome.action.setBadgeText({ text: "ON" });
  } catch (e) {
    console.error(e);
    await chrome.action.setBadgeText({ text: "ERR" });
  }
});

// Relay captions from the offscreen document to the page overlay.
chrome.runtime.onMessage.addListener((msg) => {
  if (msg.type === "caption" && msg.tabId != null) {
    chrome.tabs.sendMessage(msg.tabId, msg).catch(() => {});
  }
});

chrome.tabs.onRemoved.addListener(async (id) => {
  const { tabId } = await chrome.storage.session.get("tabId");
  if (id === tabId) stop();
});


// ---------------------------------------------------------------- self-update
// The Live Subtitles app updates the project folder from GitHub. Chrome doesn't
// notice changed files in an unpacked extension, so once a minute (while the
// subtitles are off) ask the translator for a fingerprint of the extension's files
// on disk, and reload if it changed since we were loaded.

function askFingerprint() {
  return new Promise((resolve) => {
    let ws;
    try {
      ws = new WebSocket("ws://localhost:8765/version");
    } catch {
      return resolve(null);
    }
    const timer = setTimeout(() => { try { ws.close(); } catch {} resolve(null); }, 3000);
    ws.onmessage = (e) => {
      clearTimeout(timer);
      let fp = null;
      try { fp = JSON.parse(e.data).fingerprint || null; } catch {}
      ws.close();
      resolve(fp);
    };
    ws.onerror = () => { clearTimeout(timer); resolve(null); };
  });
}

async function checkForUpdate() {
  if (await isActive()) return; // never interrupt subtitles that are on
  const fp = await askFingerprint();
  if (!fp) return; // translator not running
  const { loadedFingerprint } = await chrome.storage.local.get("loadedFingerprint");
  await chrome.storage.local.set({ loadedFingerprint: fp });
  if (loadedFingerprint && loadedFingerprint !== fp) chrome.runtime.reload();
}

// Freshly loaded (installed, reloaded, or Chrome started): we're running what's on disk.
async function freshlyLoaded() {
  await chrome.storage.local.remove("loadedFingerprint");
  checkForUpdate();
}
chrome.runtime.onInstalled.addListener(freshlyLoaded);
chrome.runtime.onStartup.addListener(freshlyLoaded);

chrome.alarms.create("update-check", { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((a) => { if (a.name === "update-check") checkForUpdate(); });
