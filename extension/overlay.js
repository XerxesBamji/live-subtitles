// Live English subtitles overlay.
//
// Two sources, chosen automatically:
//   1. On-screen subtitles (Disney+, Netflix, Prime, Max, YouTube CC, native <track>s):
//      the page's own Spanish subtitle text is translated instantly and shown in
//      place of the original, in sync with it. Audio listening is paused meanwhile.
//   2. YouTube look-ahead: the translator fetches the video's audio itself and
//      translates it ahead of you, so each line appears exactly when it's spoken.
//      It pauses for a few seconds at the start to build a head start, and
//      watches live streams ~25 s behind live so it can read ahead.
//   3. Voice (fallback): anywhere else, captions come from the Whisper
//      translation of the tab's audio as it plays, coloured by speaker.
// The "Chrome" setting in the app can force one of these ("mode" from the translator).
(() => {
  const VERSION = 14;
  // Already running in this tab? (Unless that copy belongs to an extension that has
  // since reloaded itself after an update: then it's cut off and we replace it.)
  if (window.__liveSubsVersion === VERSION && window.__liveSubsAlive?.()) return;
  window.__liveSubsVersion = VERSION;
  window.__liveSubsAlive = () => { try { return !!chrome.runtime.id; } catch { return false; } };
  // An older copy may still be running in this tab (extension updated without a
  // page refresh): tell it to shut down so the two don't fight over the subtitles.
  window.dispatchEvent(new Event("live-subs-replaced"));
  document.querySelectorAll("#live-subs-overlay").forEach((el) => el.remove());
  let dead = false;
  const timers = [];
  const every = (ms, f) => timers.push(setInterval(() => { if (!dead) f(); }, ms));

  const MAX_CHARS = 90;          // voice mode: roughly two lines
  const SUB_TIMEOUT_MS = 15000;  // no subtitles for this long -> back to voice
  const SHOW_SPANISH = false;    // set true to also show the original line (small)

  // ---------------------------------------------------------------- overlay box
  const box = document.createElement("div");
  box.id = "live-subs-overlay";
  Object.assign(box.style, {
    left: "50%",
    bottom: "14%",
    transform: "translateX(-50%)",
    width: "max-content",
    maxWidth: "70%",
    padding: "4px 12px",
    borderRadius: "4px",
    background: "rgba(0,0,0,0.7)",
    color: "#fff",
    font: "500 clamp(13px, 1.5vw, 24px)/1.35 -apple-system, Helvetica, Arial, sans-serif",
    textAlign: "center",
    whiteSpace: "pre-line",
    zIndex: "2147483647",
    pointerEvents: "none",
    position: "fixed",
  });
  box.style.setProperty("overflow", "hidden");
  box.style.setProperty("display", "-webkit-box");
  box.style.setProperty("-webkit-box-orient", "vertical");
  box.style.setProperty("-webkit-line-clamp", "3");
  box.style.visibility = "hidden";

  const COLORS = ["#ffffff", "#ffe066", "#7fdbff", "#9cff9c", "#ffadd6", "#ffb366"];
  const colorFor = (spk) => (spk == null ? COLORS[0] : COLORS[spk % COLORS.length]);

  // ---------------------------------------------------------------- state
  let running = true;
  let mode = "auto"; // auto | subtitles | lookahead | listen (set in the app)
  // voice mode
  let finalText = "", finalSpeaker = null, prevSpeaker = null;
  let partialText = "", partialSpeaker = null;
  let hideTimer = null;
  // subtitle mode
  let subMode = false;
  let lastSubAt = 0;
  let lastSubText = "";
  let subEnglish = "";
  let subSpanish = "";
  let reqId = 0;
  let pendingId = null;

  // ---------------------------------------------------------------- shadow-DOM aware search
  let rootsCache = [document];
  let rootsAt = 0;

  function allRoots() {
    const now = Date.now();
    if (now - rootsAt < 3000) return rootsCache;
    const roots = [document];
    const visit = (root) => {
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
      let n = walker.currentNode;
      while (n) {
        if (n.shadowRoot) {
          roots.push(n.shadowRoot);
          visit(n.shadowRoot);
        }
        n = walker.nextNode();
      }
    };
    visit(document);
    rootsCache = roots;
    rootsAt = now;
    return roots;
  }

  function findVideo() {
    let best = null, bestArea = 0;
    for (const r of allRoots()) {
      for (const v of r.querySelectorAll("video")) {
        const rect = v.getBoundingClientRect();
        const area = rect.width * rect.height;
        if (area > bestArea) { best = v; bestArea = area; }
      }
    }
    return best;
  }

  // Known subtitle containers, most specific first.
  const SITE_SELECTORS = [
    ".dss-subtitle-renderer-cue-window",   // Disney+
    ".dss-subtitle-renderer-wrapper",      // Disney+ (older)
    ".player-timedtext-text-container",    // Netflix
    ".atvwebplayersdk-captions-text",      // Prime Video
    "[data-testid='CueBoxContainer']",     // Max
    ".ytp-caption-window-container",       // YouTube CC (present even when CC is off)
    ".ytp-caption-segment",                // YouTube CC text
    ".shaka-text-container",
    ".vjs-text-track-display",
    ".jw-captions",
  ];
  const GENERIC = "[class*='subtitle' i], [class*='caption' i], [class*='timedtext' i]";

  const hiddenEls = new Set();
  const hiddenTracks = new Set();

  function hideInRoot(root) {
    // Check the page itself (not a remembered flag): the style is removed when
    // we fall back to voice mode and must be re-added when subtitles return.
    const parent = root === document ? document.head : root;
    if (parent.querySelector(":scope > style.live-subs-hide")) return;
    const style = document.createElement("style");
    style.className = "live-subs-hide";
    style.textContent = `${SITE_SELECTORS.join(",")} { opacity: 0 !important; }`;
    parent.appendChild(style);
  }

  function overlapsVideo(el, vr) {
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) return false;
    return r.left < vr.right && r.right > vr.left && r.top < vr.bottom && r.bottom > vr.top;
  }

  function cleanText(t) {
    return t.replace(/\u00a0/g, " ").replace(/[ \t]+/g, " ").replace(/\n\s*\n/g, "\n").trim();
  }

  function readSubtitle() {
    const video = findVideo();

    // 1. Native text tracks (<track> / textTracks API).
    if (video) {
      for (const track of video.textTracks || []) {
        if (!["subtitles", "captions"].includes(track.kind)) continue;
        if (track.mode === "showing") { track.mode = "hidden"; hiddenTracks.add(track); }
        if (!hiddenTracks.has(track)) continue;
        const cues = track.activeCues;
        if (cues && cues.length) {
          const tmp = document.createElement("div");
          return cleanText([...cues].map((c) => { tmp.innerHTML = c.text || ""; return tmp.textContent; }).join("\n"));
        }
        return "";
      }
    }

    // 2. Known site containers (also inside shadow roots).
    for (const root of allRoots()) {
      for (const sel of SITE_SELECTORS) {
        const els = root.querySelectorAll(sel);
        if (!els.length) continue;
        hideInRoot(root);
        return cleanText([...els].map((e) => e.innerText || e.textContent || "").join("\n"));
      }
    }

    // 3. Generic: short text in a subtitle-ish element on top of the video.
    if (video) {
      const vr = video.getBoundingClientRect();
      const videoArea = vr.width * vr.height;
      let best = null;
      for (const root of allRoots()) {
        for (const el of root.querySelectorAll(GENERIC)) {
          if (el === box || el.closest("button, [role=button], [role=menu], [role=dialog]")) continue;
          // Never treat the player itself (or anything holding the video or
          // its controls) as a subtitle – hiding it would blank the video.
          if (el.contains(video) || el.querySelector("video, button, input, [role=button], [role=slider]")) continue;
          const er = el.getBoundingClientRect();
          if (er.width * er.height > videoArea * 0.4) continue;
          const t = cleanText(el.innerText || "");
          if (!t || t.length > 300 || !overlapsVideo(el, vr)) continue;
          if (!best || t.length > best.t.length) best = { el, t };
        }
      }
      if (best) {
        best.el.style.setProperty("opacity", "0", "important");
        hiddenEls.add(best.el);
        return best.t;
      }
    }
    return null; // no subtitle container on this page
  }

  function restoreOriginals() {
    for (const root of allRoots()) {
      root.querySelectorAll("style.live-subs-hide").forEach((s) => s.remove());
    }
    hiddenEls.forEach((el) => el.style.removeProperty("opacity"));
    hiddenEls.clear();
    hiddenTracks.forEach((t) => { t.mode = "showing"; });
    hiddenTracks.clear();
  }

  // ---------------------------------------------------------------- positioning
  function mount() {
    let fs = document.fullscreenElement;
    while (fs && fs.shadowRoot && fs.shadowRoot.fullscreenElement) fs = fs.shadowRoot.fullscreenElement;
    let host = fs ? (fs.shadowRoot || fs) : (document.querySelector("#movie_player") || document.body);
    if (box.parentNode !== host) host.appendChild(box);
    // Hide boxes from older copies of this script that can't be told to stop.
    for (const r of allRoots()) {
      r.querySelectorAll("#live-subs-overlay").forEach((el) => {
        if (el !== box) el.style.setProperty("display", "none", "important");
      });
    }
    if (host === document.body) {
      // Sit near the bottom of the video, wherever it is on the page.
      const v = findVideo();
      const r = v && v.getBoundingClientRect();
      box.style.position = "fixed";
      if (r && r.width > 200) {
        box.style.left = `${r.left + r.width / 2}px`;
        box.style.bottom = `${window.innerHeight - r.bottom + r.height * 0.1}px`;
      } else {
        box.style.left = "50%";
        box.style.bottom = "14%";
      }
    } else {
      box.style.position = "absolute";
      box.style.left = "50%";
      box.style.bottom = "14%";
    }
  }
  document.addEventListener("fullscreenchange", mount);

  // ---------------------------------------------------------------- rendering
  function tail(text) {
    if (text.length <= MAX_CHARS) return text;
    const cut = text.slice(-MAX_CHARS);
    const sp = cut.indexOf(" ");
    return "…" + (sp >= 0 ? cut.slice(sp + 1) : cut);
  }

  function render(resetTimer = true) {
    if (!running) { box.style.visibility = "hidden"; return; }
    if (subMode) {
      la.shown = null;
      const text = SHOW_SPANISH && subEnglish ? `${subEnglish}\n(${subSpanish})` : subEnglish;
      box.textContent = text;
      box.style.color = COLORS[0];
      box.style.opacity = "1";
      box.style.visibility = text ? "visible" : "hidden";
      return; // timing follows the original subtitles, no timer needed
    }
    if (laActive()) { renderLookahead(); return; }
    la.shown = null; // the box now shows something else; redraw cues when they return
    const isPartial = !!partialText;
    let text = tail(isPartial ? partialText : finalText);
    const spk = isPartial ? partialSpeaker : finalSpeaker;
    if (text && !isPartial && spk != null && prevSpeaker != null && spk !== prevSpeaker) text = "– " + text;
    box.textContent = text;
    box.style.color = colorFor(spk);
    box.style.opacity = isPartial ? "0.85" : "1";
    box.style.visibility = text ? "visible" : "hidden";
    if (!resetTimer) return;
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => {
      finalText = partialText = "";
      prevSpeaker = null;
      if (!subMode && !laActive()) box.style.visibility = "hidden";
    }, 4000);
  }

  function setSubMode(on) {
    if (on === subMode) return;
    subMode = on;
    chrome.runtime.sendMessage({ type: "audio_pause", paused: on }).catch(() => {});
    if (!on) { subEnglish = ""; restoreOriginals(); }
    if (on) laRelease();
    render();
  }

  // ---------------------------------------------------------------- subtitle polling
  every(120, () => {
    if (!running) return;
    mount();
    if (mode === "lookahead" || mode === "listen") {
      if (subMode) setSubMode(false); // on-screen subtitles switched off in the app
      return;
    }
    const text = readSubtitle();
    const now = Date.now();
    if (text) lastSubAt = now;
    if (text !== null && text !== lastSubText) {
      lastSubText = text;
      if (text) {
        setSubMode(true);
        subSpanish = text;
        pendingId = `${++reqId}`;
        chrome.runtime.sendMessage({ type: "translate", id: pendingId, text }).catch(() => {});
      } else {
        // Original subtitle cleared: clear ours at the same moment.
        subEnglish = "";
        pendingId = null;
        render();
      }
    }
    if (subMode && now - lastSubAt > SUB_TIMEOUT_MS) setSubMode(false);
  });


  // ---------------------------------------------------------------- YouTube look-ahead
  const IS_YOUTUBE = /(^|\.)youtube\.com$/.test(location.hostname);
  const HOLD_BELOW_S = 1.0;  // pause the video if subtitles are less than this far ahead…
  const RESUME_AT_S = 8.0;   // …and play again once they're this far ahead
  const LIVE_DELAY_S = 25;   // live streams: watch this far behind live
  const la = {
    id: null, started: false, state: "off", live: null, from: null, upto: null, done: false, message: "",
    cues: [], held: false, heldAt: 0, override: false, video: null, lastSent: 0, liveSeekAt: 0,
    shown: null, liveHoldUntil: 0, livePaused: false, retryAt: 0,
    connected: false, // to the translator (look-ahead needs it)
  };

  function ytVideoId() {
    if (!IS_YOUTUBE) return null;
    if (location.pathname === "/watch") return new URLSearchParams(location.search).get("v");
    const m = location.pathname.match(/^\/live\/([\w-]{11})/);
    return m ? m[1] : null;
  }
  const adShowing = () => !!document.querySelector("#movie_player.ad-showing");
  const laActive = () => !!la.id && la.started && la.state !== "failed";
  const send = (msg) => chrome.runtime.sendMessage(msg).catch(() => {});

  // Live: [start, live edge] of what you can rewind through, in video time.
  // YouTube's progress bar knows the real live point; the <video>'s own
  // "seekable" range runs about an hour past it, so it's only a fallback.
  function liveRange(v) {
    const bar = document.querySelector("#movie_player .ytp-progress-bar");
    const max = bar && parseFloat(bar.getAttribute("aria-valuemax"));
    if (Number.isFinite(max) && max > 0) {
      return [parseFloat(bar.getAttribute("aria-valuemin")) || 0, max];
    }
    const n = v.seekable.length;
    return n ? [v.seekable.start(0), v.seekable.end(n - 1)] : [NaN, NaN];
  }

  // Live: how far behind the live edge you are (null if the player won't say).
  function behindLive(v) {
    const bar = document.querySelector("#movie_player .ytp-progress-bar");
    const edge = bar && parseFloat(bar.getAttribute("aria-valuemax"));
    // (No progress bar: say nothing rather than guess – the translator then uses video time.)
    return Number.isFinite(edge) && edge > 0 ? Math.max(0, edge - v.currentTime) : null;
  }

  function sendPlayer(v, seek = false) {
    send({ type: "player", t: v.currentTime, rate: v.playbackRate, paused: v.paused, seek, behind: behindLive(v) });
    la.lastSent = Date.now();
  }

  function laRelease() {
    if (!la.held) return;
    la.held = false; // before play(), so our own play isn't taken for the user's
    if (la.video) la.video.play().catch(() => {});
  }

  // Look-ahead gave up: say why. Automatic mode listens instead; look-ahead-only
  // mode keeps trying every 15 s.
  function laFailed(reason) {
    laRelease();
    la.state = "failed";
    la.retryAt = mode === "lookahead" ? Date.now() + 15000 : 0;
    partialText = mode === "lookahead"
      ? `Look-ahead isn't working: ${reason} – trying again shortly…`
      : `Couldn't read ahead (${reason}) – listening instead…`;
    partialSpeaker = null;
    render();
  }

  function laReset() {
    laRelease();
    Object.assign(la, { id: null, started: false, state: "off", live: null, from: null, upto: null, done: false,
                        message: "", cues: [], override: false, liveSeekAt: 0, shown: null,
                        liveHoldUntil: 0, livePaused: false, retryAt: 0 });
  }

  function attachVideo(v) {
    if (la.video === v) return;
    la.video = v;
    v.addEventListener("seeked", () => {
      if (!laActive() || adShowing()) return;
      la.override = false; // a jump gets its own head start
      const t = v.currentTime;
      if (!la.live && (la.upto == null || t > la.upto || t < la.from)) la.upto = null; // hold right away
      sendPlayer(v, true);
    });
    for (const ev of ["play", "pause", "ratechange"]) {
      v.addEventListener(ev, () => { if (laActive() && !adShowing()) sendPlayer(v); });
    }
    v.addEventListener("play", () => {
      // You pressed play while we were building a head start: you're the boss.
      // (Ignore YouTube's own autoplay right after we paused.)
      if (la.held && Date.now() - la.heldAt > 1500) { la.held = false; la.override = true; }
    });
  }

  function addCues(cues) {
    if (!cues || !cues.length) return;
    const lo = Math.min(...cues.map((c) => c.start));
    const hi = Math.max(...cues.map((c) => c.end));
    la.cues = la.cues.filter((c) => c.end <= lo || c.start >= hi).concat(cues);
    la.cues.sort((a, b) => a.start - b.start);
    if (la.cues.length > 3000) la.cues = la.cues.slice(-2000);
  }

  // Look-ahead only mode: say why nothing is happening yet.
  function laNote(text) {
    if (mode !== "lookahead" || partialText === text) return;
    partialText = text;
    partialSpeaker = null;
    render(false);
  }

  function laTick() {
    if (!running) return;
    const id = mode === "auto" || mode === "lookahead" ? ytVideoId() : null;
    if (mode === "lookahead" && !ytVideoId()) laNote("Look-ahead only works on YouTube videos");
    if (id !== la.id) {
      if (la.id) send({ type: "lookahead_stop" });
      laReset();
      la.id = id;
    }
    const v = findVideo();
    if (!la.id || !v) return;
    attachVideo(v);
    if (adShowing()) { laNote("Waiting for the ad to end…"); return; } // ad time means nothing to us
    if (!la.connected) { laNote("Waiting for the translator…"); return; }
    if (!la.started) {
      la.started = true;
      la.state = "starting";
      la.message = "Fetching audio from YouTube…";
      send({ type: "lookahead", url: `https://www.youtube.com/watch?v=${la.id}`, t: v.currentTime, behind: behindLive(v) });
      sendPlayer(v);
    }
    if (la.state === "failed") {
      if (la.retryAt && Date.now() >= la.retryAt) { // look-ahead only: try again
        la.retryAt = 0;
        la.started = false;
        la.state = "off";
        la.liveSeekAt = 0;
      }
      return;
    }
    if (Date.now() - la.lastSent > 1000) sendPlayer(v);

    const lead = la.upto == null ? -Infinity : la.upto - v.currentTime;
    if (la.live) {
      if (la.liveHoldUntil) {
        // Falling behind live by pausing (when the player won't tell us where live is).
        if (!la.held || Date.now() >= la.liveHoldUntil) { la.liveHoldUntil = 0; laRelease(); }
        else if (!v.paused) v.pause();
        return;
      }
      laRelease();
      // Sit behind live so the translator has audio from your "future".
      // (Only while playing: when paused YouTube's live point stops moving.)
      if (!v.paused && Date.now() - la.liveSeekAt > 20000 && lead < 4) {
        const [start, edge] = liveRange(v);
        if (Number.isFinite(edge) && edge - start < LIVE_DELAY_S + 5) {
          send({ type: "lookahead_stop" }); // no rewind on this stream: no look-ahead possible
          laFailed("this stream can't be rewound");
        } else if (Number.isFinite(edge)) {
          if (edge - v.currentTime < LIVE_DELAY_S - 10) {
            la.liveSeekAt = Date.now();
            v.currentTime = edge - LIVE_DELAY_S;
          }
        } else if (!la.livePaused) {
          la.livePaused = true;
          la.liveSeekAt = Date.now();
          la.held = true;
          la.heldAt = Date.now();
          la.liveHoldUntil = Date.now() + (LIVE_DELAY_S - 5) * 1000;
          v.pause();
        }
      }
      return;
    }
    // Normal video (or not known yet): pause briefly to build a head start.
    if (la.held) {
      if (la.done || lead >= RESUME_AT_S || subMode) laRelease();
      else if (!v.paused) v.pause();
    } else if (!la.override && !la.done && !subMode && !v.paused && lead < HOLD_BELOW_S) {
      la.held = true;
      la.heldAt = Date.now();
      v.pause();
    }
  }

  function renderLookahead() {
    const v = la.video;
    let text = "", color = COLORS[0], opacity = "1";
    if (v && !adShowing()) {
      const t = v.currentTime;
      let i = -1;
      for (let k = 0; k < la.cues.length && la.cues[k].start <= t + 0.05; k++) i = k;
      const c = i >= 0 ? la.cues[i] : null;
      if (c && t < Math.max(c.end + 0.4, c.start + 1.2)) {
        const p = la.cues[i - 1];
        const newSpeaker = p && p.speaker != null && c.speaker != null && p.speaker !== c.speaker && c.start - p.end < 2;
        text = (newSpeaker ? "– " : "") + c.text;
        color = colorFor(c.speaker);
      } else if (la.held || la.liveHoldUntil || la.state === "starting" || la.state === "syncing") {
        const lead = la.upto == null ? 0 : Math.max(0, la.upto - t);
        text = la.liveHoldUntil
          ? `Falling behind live to read ahead… ${Math.ceil((la.liveHoldUntil - Date.now()) / 1000)}s`
          : la.held ? `Translating ahead… ${Math.min(RESUME_AT_S, lead).toFixed(0)}/${RESUME_AT_S}s` : la.message;
        opacity = "0.75";
      }
    }
    const key = text + color + opacity;
    if (key === la.shown) return;
    la.shown = key;
    box.textContent = text;
    box.style.color = color;
    box.style.opacity = opacity;
    box.style.visibility = text ? "visible" : "hidden";
  }

  every(80, () => {
    laTick();
    if (running && laActive() && !subMode) render();
  });

  // ---------------------------------------------------------------- messages
  window.addEventListener("live-subs-replaced", () => {
    dead = true;
    timers.forEach(clearInterval);
    clearTimeout(hideTimer);
    box.remove();
  }, { once: true });

  chrome.runtime.onMessage.addListener((msg) => {
    if (dead || msg.type !== "caption") return;
    switch (msg.kind) {
      case "started":
        running = true;
        laReset();
        break;
      case "connected": // (re)connected to the translator: start look-ahead afresh
        la.connected = true;
        if (la.started) { la.started = false; la.state = "off"; }
        return;
      case "disconnected": // translator gone: stop waiting on it, show why
        laRelease();
        la.connected = false;
        la.started = false;
        la.state = "off";
        la.liveHoldUntil = 0;
        return;
      case "cues":
        addCues(msg.cues);
        return;
      case "la_status":
        if (!la.started || la.state === "failed") return;
        // (A restart briefly reports live as unknown: keep what we know, or we'd pause the video.)
        Object.assign(la, { state: msg.state, live: msg.live ?? la.live, from: msg.from, upto: msg.upto,
                            done: msg.done, message: msg.message || "" });
        if (msg.state === "failed") {
          laFailed((msg.message || "unknown problem").replace(/ – listening instead$/, ""));
          return;
        }
        return;
      case "mode":
        // Sent by the translator whenever we connect (and when the setting changes),
        // so it also tells us we're connected: (re)start look-ahead.
        la.connected = true;
        if (msg.mode === mode || !msg.mode) {
          if (la.started && la.state !== "failed") return;
          la.started = false;
          la.state = "off";
          return;
        }
        mode = msg.mode;
        if (!["auto", "subtitles", "lookahead", "listen"].includes(mode)) mode = "auto";
        if (la.id) send({ type: "lookahead_stop" });
        laReset();
        if (mode === "lookahead" || mode === "listen") setSubMode(false);
        finalText = partialText = "";
        break;
      case "translation": // English for the on-screen subtitle we sent
        if (msg.id !== pendingId) return; // stale: the subtitle already changed
        subEnglish = msg.text;
        break;
      case "partial":
        if (subMode || laActive()) return;
        partialText = msg.text;
        partialSpeaker = msg.speaker ?? finalSpeaker;
        break;
      case "status":
        if (subMode || laActive()) return;
        partialText = msg.text;
        partialSpeaker = null;
        break;
      case "final":
        if (subMode || laActive()) return;
        partialText = "";
        if (!msg.text) { render(false); return; }
        prevSpeaker = finalText ? finalSpeaker : null;
        finalText = msg.text;
        finalSpeaker = msg.speaker ?? finalSpeaker;
        break;
      case "stopped":
        running = false;
        finalText = partialText = subEnglish = lastSubText = "";
        finalSpeaker = prevSpeaker = partialSpeaker = null;
        subMode = false;
        restoreOriginals();
        laReset();
        la.connected = false;
        break;
    }
    render();
  });
})();
