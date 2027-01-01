/* ClipForge frontend */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);

  const DURATIONS = {
    vertical:  { short: [15, 30],  medium: [30, 45],  long: [45, 60] },
    landscape: { short: [30, 60],  medium: [60, 120], long: [120, 180] },
  };
  const FORMAT_LABEL = { vertical: "Short Video (9:16)", landscape: "Landscape Video (16:9)" };
  const MORE_COUNT = 5;
  const MAX_TOTAL_CLIPS = 30;   // same limit as the server (one render / ZIP request and total suggestions)

  const state = {
    source: null, youtubeLink: null, upload: null, format: null,
    settings: { count: "5", customCount: 7, dur: "medium", min: null, max: null,
                quality: "1080", downloadQuality: "480", subStyle: "bold", whisperModel: "base", language: "", cameraMode: "track", panStyle: "natural",
                padStyle: "blur",
                subs: true, reframe: true, audio: true, aiPick: true },
    jobTimer: null, activeTimer: null, running: false, ffmpegOk: true, generating: false, gettingMore: false,
    clips: [], shown: [], sets: { vertical: null, landscape: null }, selected: new Set(),
    previewEnd: null, rendering: false, editing: null, edit: {},
    edited: { creator: false, title: false, url: false },   // true once the user types in that box
    ai: null, youtube: null, publishing: null, publishBusy: false,
    discover: { items: [], busy: false, ready: false }, category: "clips",
    // Views Engine: studio selection, recordings, series, monetisation, originality meter
    views: { loaded: false, mon: null, monBusy: false, series: [], presets: [],
             studio: null, recordings: [], rec: null, recKind: "", recTimer: null,
             recStarted: 0, script: null, seriesEpisode: null,
             // Auto Create: guided commentary clip session, polling and voice recording
             auto: null, autoTimer: null, autoToken: 0, autoPolling: false, autoSync: "",
             autoShowVoice: false, autoVoices: null, autoVoicesPromise: null, autoVoicesMsg: "",
             autoScriptDirty: false, autoMetaDirty: false, autoRec: null, autoRecStream: null,
             autoRecChunks: [], autoRecTimer: null, autoRecStarted: 0, autoRecSid: "",
             autoPublishBusy: false, autoPublishFails: 0, autoPublishToken: 0 },
    orig: null, origSeq: 0, origTimer: null, publishDraft: null,
  };

  /* ---------- helpers ---------- */
  function showError(el, text) { el.textContent = text; el.hidden = !text; }
  function setBar(bar, fraction) {
    if (!bar) return;
    const pct = Math.max(0, Math.min(100, Math.round((Number(fraction) || 0) * 100)));
    bar.style.width = pct + "%";
    bar.setAttribute("aria-valuenow", String(pct));
  }
  function humanSize(bytes) {
    const u = ["B", "KB", "MB", "GB"]; let i = 0; let n = bytes;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return n.toFixed(i ? 1 : 0) + " " + u[i];
  }
  function fmtTime(sec) {
    sec = Math.round(sec); const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
  }

  /* ---------- settings (saved in the browser) ---------- */
  function loadSettings() {
    try { Object.assign(state.settings, JSON.parse(localStorage.getItem("clipforge_settings") || "{}")); } catch (e) {}
  }
  function saveSettings() {
    try { localStorage.setItem("clipforge_settings", JSON.stringify(state.settings)); } catch (e) {}
  }

  /* ---------- shared modal focus handling (Edit + Publish windows) ---------- */
  let modalReturnFocus = null;
  function openModal(modal, focusEl) {
    if (modal.hidden) modalReturnFocus = document.activeElement;
    modal.hidden = false;
    const target = focusEl || modal.querySelector(".modal-card");
    if (target) {
      if (!target.hasAttribute("tabindex")) target.setAttribute("tabindex", "-1");
      target.focus({ preventScroll: true });
    }
  }
  function restoreModalFocus() {
    const el = modalReturnFocus; modalReturnFocus = null;
    if (el && typeof el.focus === "function" && document.contains(el)) el.focus({ preventScroll: true });
  }
  function modalFocusables(modal) {
    return [...modal.querySelectorAll(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])'
    )].filter(el => el.offsetParent !== null);
  }
  function trapModalFocus(modal, e) {
    const items = modalFocusables(modal);
    if (!items.length) { e.preventDefault(); return; }
    const first = items[0], last = items[items.length - 1], active = document.activeElement;
    if (e.shiftKey && (active === first || !modal.contains(active))) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && (active === last || !modal.contains(active))) { e.preventDefault(); first.focus(); }
  }

  /* ---------- optional settings drawer ---------- */
  let settingsReturnFocus = null;
  function openSettings(sectionId) {
    const drawer = $("settings-drawer");
    if (!drawer) return;
    if (drawer.hidden) {
      settingsReturnFocus = document.activeElement;
      drawer.hidden = false;
      document.body.classList.add("drawer-open");
      const close = $("settings-close");
      if (close) close.focus({ preventScroll: true });
    }
    if (sectionId) {
      const target = $(sectionId);
      if (target) requestAnimationFrame(() => target.scrollIntoView({ block: "start" }));
    }
  }
  function closeSettings() {
    const drawer = $("settings-drawer");
    if (!drawer || drawer.hidden) return;
    drawer.hidden = true;
    document.body.classList.remove("drawer-open");
    if (settingsReturnFocus && typeof settingsReturnFocus.focus === "function") {
      settingsReturnFocus.focus({ preventScroll: true });
    }
    settingsReturnFocus = null;
  }
  function applyPresetDurations() {
    const [mn, mx] = DURATIONS[state.format || "vertical"][state.settings.dur];
    state.settings.min = mn; state.settings.max = mx;
    $("min-dur").value = mn; $("max-dur").value = mx;
  }
  function clipCount() {
    return state.settings.count === "custom" ? Number(state.settings.customCount) || 1 : Number(state.settings.count);
  }
  function layoutValue(s) {                        // one control drives reframe + background style
    if (!s.reframe) return s.padStyle === "black" ? "black" : "blur";
    return "fill";
  }
  function renderSettings() {
    const s = state.settings;
    document.querySelectorAll("#count-seg button").forEach(b => b.classList.toggle("active", b.dataset.count === s.count));
    $("count-custom").hidden = s.count !== "custom";
    $("count-custom").value = s.customCount;
    document.querySelectorAll("#dur-seg button").forEach(b => b.classList.toggle("active", b.dataset.dur === s.dur));
    if (s.min == null) applyPresetDurations(); else { $("min-dur").value = s.min; $("max-dur").value = s.max; }
    $("quality").value = s.quality; $("download-quality").value = s.downloadQuality || "480"; $("sub-style").value = s.subStyle; $("whisper-model").value = s.whisperModel; $("language").value = s.language || ""; $("camera-mode").value = s.cameraMode; $("pan-style").value = s.panStyle || "natural";
    $("opt-subs").checked = s.subs; $("opt-audio").checked = s.audio;
    $("short-layout").value = layoutValue(s);
    $("layout-field").hidden = state.format !== "vertical";
    $("short-layout").disabled = state.format === "landscape";
    const aiReady = !!(state.ai && state.ai.ready);
    $("opt-ai").checked = aiReady && s.aiPick !== false;
    $("opt-ai").disabled = !aiReady;
    $("opt-ai").title = aiReady ? "AI will review candidate moments for virality." : "Configure Viral clip AI above to turn this on.";
    $("sub-style").disabled = !s.subs;
    renderSummary();
  }

  /* ---------- credit / attribution ---------- */
  function attribution() {
    return { creator: $("attr-creator").value.trim(), title: $("attr-title").value.trim(),
             source_url: $("attr-url").value.trim(), permission: $("attr-permission").checked,
             license: $("attr-license").value };
  }
  function updateLicenseUI() {
    const note = $("attr-license-note");
    if (note) note.hidden = $("attr-license").value !== "creativeCommon";
  }
  // Credit details and the permission tick belong to one video only. A new video must
  // never inherit the previous video's creator or a checked permission box.
  function resetAttribution() {
    state.edited = { creator: false, title: false, url: false };
    $("attr-creator").value = ""; $("attr-title").value = ""; $("attr-url").value = "";
    $("attr-license").value = "";
    $("attr-permission").checked = false;
    updateLicenseUI();
    refreshDescription();
  }
  let descTimer = null;
  function refreshDescription() {
    clearTimeout(descTimer);
    descTimer = setTimeout(async () => {
      const a = attribution();
      const box = $("attr-preview");
      const wrap = $("desc-preview-wrap");
      if (!a.creator) {
        box.value = "";
        $("copy-desc").disabled = true;
        if (wrap) wrap.hidden = true;
        return;
      }
      if (wrap) wrap.hidden = false;
      try {
        const res = await fetch("/api/attribution/preview", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(a) });
        const data = await res.json();
        box.value = data.ok ? data.description : "⚠ " + data.error;
        $("copy-desc").disabled = !data.ok;
      } catch (e) { box.value = "⚠ Could not reach the server."; $("copy-desc").disabled = true; }
    }, 300);
  }
  function fillAttributionFromYouTube(v) {
    if (!state.edited.url) $("attr-url").value = v.url;
    if (v.title && !state.edited.title) $("attr-title").value = v.title;
    if (v.channel && !state.edited.creator) $("attr-creator").value = v.channel;
    // A plain pasted link is not treated as Creative Commons unless discovery chose it.
    if (!state.edited.url) $("attr-license").value = v.license === "creativeCommon" ? "creativeCommon" : "";
    updateLicenseUI();
    refreshDescription(); renderSummary();
  }

  /* ---------- optional viral AI ---------- */
  function aiMsg(text, isError) {
    const m = $("ai-msg"); m.className = "msg" + (isError ? " error" : ""); showError(m, text);
  }
  function updateAiFields() {
    const p = $("ai-provider").value;
    $("ai-base").disabled = p === "off";
    $("ai-model").disabled = p === "off";
    $("ai-key").disabled = p !== "openai";
    $("ai-clear-key").disabled = !(state.ai && state.ai.has_key);
  }
  function fillAiForm(cfg) {
    if (!cfg) return;
    $("ai-provider").value = cfg.provider || "off";
    $("ai-preset").value = cfg.preset || "custom";
    $("ai-base").value = cfg.base_url || "";
    $("ai-model").value = cfg.model || "";
    $("ai-key").value = "";
    $("ai-key").placeholder = cfg.has_key ? "Saved – leave blank to keep" : "Paste your key (not needed for Ollama)";
    $("ai-state").textContent = cfg.ready ? `Ready · ${cfg.model}` : "Viral AI not configured";
    if ($("ai-off-note")) $("ai-off-note").hidden = !!cfg.ready;
    updateAiFields();
  }
  async function loadAI() {
    try {
      const d = await (await fetch("/api/ai/status")).json();
      if (!d.ok) throw new Error(d.error || "Could not load AI settings.");
      state.ai = d; fillAiForm(d); renderSettings();
    } catch (err) { aiMsg("Could not load the viral AI settings: " + err.message, true); }
  }
  function aiPayload(extra) {
    return Object.assign({ provider: $("ai-provider").value, preset: $("ai-preset").value,
      base_url: $("ai-base").value.trim(), model: $("ai-model").value.trim(),
      api_key: $("ai-key").value }, extra || {});
  }
  async function saveAI(clearKey) {
    const buttons = [$("ai-save"), $("ai-test"), $("ai-clear-key")];
    buttons.forEach(b => { b.disabled = true; });
    aiMsg(clearKey ? "Removing the saved key…" : "Saving…");
    try {
      const res = await fetch("/api/ai/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(aiPayload({ clear_key: !!clearKey })) });
      const d = await res.json();
      if (!d.ok) throw new Error(d.error);
      state.ai = d; fillAiForm(d); renderSettings();
      aiMsg(d.ready ? `Saved. ${d.provider === "ollama" ? "Local Ollama" : "The AI service"} is ready with ${d.model}.`
                    : "Saved. Add the missing details to make it ready.", false);
    } catch (err) { aiMsg(err.message, true); }
    finally { buttons.forEach(b => { b.disabled = false; }); updateAiFields(); }
  }
  async function testAI() {
    $("ai-test").disabled = true; $("ai-save").disabled = true;
    aiMsg("Testing the AI connection… a local model can take a few seconds to wake up.");
    try {
      const res = await fetch("/api/ai/test", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(aiPayload()) });
      const d = await res.json();
      if (!d.ok) throw new Error(d.error);
      const list = (d.models || []).length ? ` Models on this server: ${d.models.slice(0, 8).join(", ")}.` : "";
      aiMsg(`Connection works: ${d.model} answered in ${(d.latency_ms / 1000).toFixed(1)}s.${list}`, false);
    } catch (err) { aiMsg(err.message, true); }
    finally { $("ai-test").disabled = false; $("ai-save").disabled = false; updateAiFields(); }
  }

  /* ---------- optional YouTube account ---------- */
  function ytMsg(text, isError) {
    const m = $("yt-account-msg"); m.className = "msg" + (isError ? " error" : ""); showError(m, text);
  }
  async function loadYouTube() {
    try {
      const d = await (await fetch("/api/youtube/status")).json();
      if (!d.ok) throw new Error(d.error || "Could not check YouTube.");
      state.youtube = d;
      $("yt-status-loading").hidden = true;
      $("yt-disconnected").hidden = !!d.connected;
      $("yt-connected").hidden = !d.connected;
      $("yt-connect").hidden = !d.configured;
      $("yt-not-configured").hidden = !!d.configured;
      if (d.redirect_uri) $("yt-redirect").textContent = d.redirect_uri;
      $("yt-setup").open = !d.configured && !d.connected;
      if (d.connected && d.channel) {
        $("yt-channel-name").textContent = d.channel.title || "YouTube channel";
        const bits = [d.channel.handle, d.channel.subscriber_count ? `${d.channel.subscriber_count} subscribers` : ""].filter(Boolean);
        $("yt-channel-handle").textContent = bits.join(" · ");
        if (d.channel.thumbnail) $("yt-avatar").src = d.channel.thumbnail;
      }
      if (d.error) ytMsg(d.error, true);
      if (d.connected && !d.channel) ytMsg("Connected, but this Google account has no YouTube channel.", true);
      if (d.connected && !d.upload_allowed) ytMsg("Connected, but upload permission was not granted. Disconnect and connect again.", true);
      if (d.discover) renderDiscoverStatus(d.discover);
      drawAll();
    } catch (err) {
      $("yt-status-loading").hidden = true; $("yt-disconnected").hidden = false;
      renderDiscoverStatus(null);
      ytMsg("Could not check the YouTube connection: " + err.message, true);
    }
  }
  function handleYouTubeQuery() {
    const params = new URLSearchParams(location.search);
    const stateParam = params.get("youtube");
    if (!stateParam) return;
    if (stateParam === "connected") ytMsg("YouTube connected. Render a clip, then press “Publish to YouTube”.", false);
    else ytMsg(params.get("message") || "YouTube sign-in did not finish. Please try again.", true);
    openSettings("youtube");
    history.replaceState({}, "", location.pathname + location.hash);
  }

  /* ---------- categories: Make Your Clips (main) / Find CC Videos ---------- */
  function categoryFromHash() {
    const id = (location.hash || "").replace(/^#/, "");
    if (!id) return null;
    if (id === "discover") return "cc";
    const target = document.getElementById(id), clips = $("category-clips");
    return target && clips && clips.contains(target) ? "clips" : null;
  }
  function setCategory(name, opts) {
    opts = opts || {};
    const cat = name === "cc" ? "cc" : "clips";
    state.category = cat;
    const clips = $("category-clips"), discover = $("discover");
    if (!clips || !discover) return;
    clips.hidden = cat !== "clips";
    discover.hidden = cat !== "cc";
    document.querySelectorAll(".category-tab").forEach(b => {
      const on = b.dataset.category === cat;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
      b.tabIndex = on ? 0 : -1;
    });
    // The fixed clip-summary bar only belongs to the "Make Your Clips" category.
    document.body.classList.toggle("category-cc", cat === "cc");
    if (cat === "cc") loadViewsEngine();     // loads the monetisation tracker + series once
    if (opts.scroll !== false) window.scrollTo({ top: 0, behavior: "smooth" });
    if (opts.focus) {
      const active = document.querySelector(".category-tab.active");
      if (active) active.focus({ preventScroll: true });
    } else if (cat === "cc") {
      const q = $("discover-query");
      if (q) q.focus({ preventScroll: true });
    }
  }
  function initCategories() {
    const tabs = [...document.querySelectorAll(".category-tab")];
    tabs.forEach((tab) => {
      tab.addEventListener("click", () => {
        const cat = tab.dataset.category === "cc" ? "cc" : "clips";
        setCategory(cat);
        try { history.replaceState({}, "", location.pathname + (cat === "cc" ? "#discover" : "#top")); } catch (e) {}
      });
      // Roving arrow-key navigation inside the tab list.
      tab.addEventListener("keydown", (e) => {
        const i = tabs.indexOf(tab);
        let next = null;
        if (e.key === "ArrowRight" || e.key === "ArrowDown") next = tabs[(i + 1) % tabs.length];
        else if (e.key === "ArrowLeft" || e.key === "ArrowUp") next = tabs[(i - 1 + tabs.length) % tabs.length];
        else if (e.key === "Home") next = tabs[0];
        else if (e.key === "End") next = tabs[tabs.length - 1];
        if (!next) return;
        e.preventDefault();
        next.click();
        next.focus({ preventScroll: true });
      });
    });
    // Header/rail/skip links must first reveal the category that owns their target.
    document.querySelectorAll('a[href^="#"]').forEach(link => {
      link.addEventListener("click", (e) => {
        const id = (link.getAttribute("href") || "").slice(1);
        if (!id) return;
        const target = document.getElementById(id), clips = $("category-clips"), discover = $("discover");
        const want = id === "discover" ? "cc"
          : target && clips && clips.contains(target) ? "clips"
          : target && discover && discover.contains(target) ? "cc" : null;
        if (!want) return;                    // #how, #features, #help are visible in both categories
        if (state.category !== want) {
          e.preventDefault();
          setCategory(want, { scroll: false, focus: false });
          requestAnimationFrame(() => {
            const now = document.getElementById(id);
            if (now) now.scrollIntoView({ block: "start" });
          });
          try { history.replaceState({}, "", location.pathname + "#" + id); } catch (err) {}
        } else if (id === "discover") {
          e.preventDefault();
          window.scrollTo({ top: 0, behavior: "smooth" });
          try { history.replaceState({}, "", location.pathname + "#discover"); } catch (err) {}
        }
      });
    });
    window.addEventListener("hashchange", () => {
      const cat = categoryFromHash();
      if (cat && cat !== state.category) setCategory(cat, { scroll: false, focus: false });
    });
    const initial = categoryFromHash();
    if (initial && initial !== state.category) setCategory(initial, { scroll: false, focus: false });
  }

  /* ---------- Creative Commons discovery (official YouTube Data API) ---------- */
  function discoverMsg(text, isError) {
    const m = $("discover-msg");
    if (!m) return;
    m.className = "msg" + (isError ? " error" : "");
    showError(m, text);
  }
  function renderDiscoverStatus(info) {
    if (!state.discover) state.discover = { items: [], busy: false, ready: false };
    const st = $("discover-status");
    if (!st) return;
    state.discover.ready = !!(info && info.ready);
    st.textContent = info && info.message ? info.message
      : "Could not check whether YouTube search is available.";
    $("discover-settings").hidden = state.discover.ready;
    const go = $("discover-go");
    go.disabled = !state.discover.ready || state.discover.busy;
    if (!state.discover.busy) go.textContent = "Find rising CC videos";
  }
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); return true; }
    catch (e) {
      // Older browsers / stricter permissions: fall back to the classic hidden-textarea copy.
      try {
        const ta = document.createElement("textarea");
        ta.value = text; ta.setAttribute("readonly", "");
        ta.style.position = "fixed"; ta.style.top = "-1000px"; ta.style.opacity = "0";
        document.body.append(ta); ta.select();
        const ok = document.execCommand("copy"); ta.remove();
        return !!ok;
      } catch (e2) { return false; }
    }
  }
  function copyButton(label, text) {
    const b = el("button", "btn small", label);
    if (!text) { b.disabled = true; return b; }
    b.addEventListener("click", async () => {
      const ok = await copyText(text);
      b.textContent = ok ? "Copied ✓" : "Copy failed";
      setTimeout(() => (b.textContent = label), 1500);
    });
    return b;
  }
  function discoverPublished(iso) {
    const d = new Date(iso || "");
    if (isNaN(d.getTime())) return "";
    try { return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }); }
    catch (e) { return d.toISOString().slice(0, 10); }
  }
  function safeThumb(url) {
    return typeof url === "string" && /^https:\/\//i.test(url) ? url : "";
  }
  function buildDiscoverCard(item) {
    const card = el("article", "discover-item");
    const link = el("a", "discover-thumb");
    link.href = item.url; link.target = "_blank"; link.rel = "noopener";
    link.setAttribute("aria-label", "Open on YouTube: " + item.title);
    const thumb = safeThumb(item.thumbnail);
    if (thumb) {
      const img = document.createElement("img");
      img.src = thumb; img.alt = ""; img.loading = "lazy"; img.referrerPolicy = "no-referrer";
      img.addEventListener("error", () => img.remove());
      link.append(img);
    }
    link.append(el("span", "discover-badge discover-views", item.view_label || ""));
    link.append(el("span", "discover-badge discover-duration", fmtTime(item.duration_seconds || 0)));
    if (typeof item.rise_score === "number") {
      const rise = el("span", "discover-badge discover-rise", "▲ Rising " + item.rise_score.toFixed(2));
      rise.title = "Rising score: views per hour, views relative to channel size, and freshness";
      link.append(rise);
    }
    card.append(link);

    const body = el("div", "discover-body");
    const title = el("a", "discover-title", item.title || "Untitled video");
    title.href = item.url; title.target = "_blank"; title.rel = "noopener";
    const h3 = document.createElement("h3"); h3.append(title); body.append(h3);

    const metaParts = [item.channel || "Unknown creator", item.view_label || ""];
    const published = discoverPublished(item.published_at);
    if (published) metaParts.push("Published " + published);
    if (item.age_label) metaParts.push(item.age_label);
    body.append(el("p", "muted small discover-meta", metaParts.filter(Boolean).join(" · ")));

    // Rising metrics: views/hour, views compared with the channel's subscriber count.
    const metricParts = [];
    if (item.views_per_hour_label) metricParts.push(item.views_per_hour_label);
    if (item.views_per_sub_label) metricParts.push(item.views_per_sub_label);
    if (item.channel_subs_label) metricParts.push(item.channel_subs_label);
    if (metricParts.length) body.append(el("p", "discover-metrics", metricParts.join(" · ")));

    const chips = el("div", "discover-chips");
    chips.append(el("span", "chip cc", "Marked CC by uploader"));
    if (item.risk) {
      const riskCls = item.risk === "High risk" ? "chip risk-high"
        : (item.risk === "Check carefully" ? "chip risk-check" : "chip risk-none");
      const riskChip = el("span", riskCls, item.risk);
      if (item.risk_reason) riskChip.title = item.risk_reason;
      chips.append(riskChip);
    }
    if (item.has_captions) chips.append(el("span", "chip", "Has captions"));
    if (typeof item.rise_score === "number") chips.append(el("span", "chip", item.rise_label || ("Rising score " + item.rise_score)));
    body.append(chips);

    // Hook generator: three opening lines for the first two seconds.
    const hooks = Array.isArray(item.hooks) ? item.hooks : [];
    if (hooks.length) {
      const hookBox = el("div", "discover-hooks");
      hookBox.append(el("span", "discover-hooks-label", "Hooks for the first 2 seconds"));
      const list = el("div", "hook-list");
      hooks.forEach(h => {
        const row = el("div", "hook");
        const txt = el("div", "hook-text");
        txt.append(el("span", "hook-style", (h.label || h.style || "Hook") + " · " + (h.seconds || 2) + "s"));
        txt.append(el("p", "hook-line", h.text || ""));
        row.append(txt, copyButton("Copy", h.text || ""));
        list.append(row);
      });
      hookBox.append(list);
      body.append(hookBox);
    }

    // Suggested text is generated fresh by the server for every result. It always
    // keeps the creator credit, licence note and disclaimer, and never auto-posts.
    const details = document.createElement("details");
    details.className = "discover-copy";
    const summary = document.createElement("summary");
    summary.textContent = "Updated caption & description";
    details.append(summary);

    const capRow = el("div", "discover-copy-block");
    const capHead = el("div", "desc-head");
    capHead.append(el("span", "discover-copy-label", "Suggested caption"), copyButton("Copy caption", item.caption || ""));
    capRow.append(capHead, el("pre", "discover-text", item.caption || ""));
    details.append(capRow);

    const descRow = el("div", "discover-copy-block");
    const descHead = el("div", "desc-head");
    descHead.append(el("span", "discover-copy-label", "Suggested description"), copyButton("Copy description", item.description || ""));
    descRow.append(descHead, el("pre", "discover-text", item.description || ""));
    details.append(descRow);
    body.append(details);

    const actions = el("div", "discover-actions");
    const use = el("button", "btn small primary", "Use as source");
    use.title = "Fill in this video as the source. You still review the credit and tick permission before anything is downloaded.";
    use.addEventListener("click", () => useDiscoverSource(item));
    const studio = el("button", "btn small", "Commentary studio");
    studio.title = "Open this video in the Commentary studio: see the script and record your voiceover or facecam.";
    studio.addEventListener("click", () => {
      selectStudio({ key: item.video_id, title: item.title, channel: item.channel, url: item.url,
                     license: item.license === "creativeCommon" ? "creativeCommon" : "", hooks: hooks });
      const panel = $("studio-panel");
      if (panel) panel.scrollIntoView({ behavior: "smooth", block: "start" });
    });
    const open = el("a", "btn small", "Check licence on YouTube ↗");
    open.href = item.url; open.target = "_blank"; open.rel = "noopener";
    actions.append(use, studio, open);
    body.append(actions);
    card.append(body);
    return card;
  }
  function renderDiscoverResults(data) {
    const box = $("discover-results");
    box.replaceChildren();
    const items = (data && data.items) || [];
    if (!items.length) { box.hidden = true; return; }
    items.forEach(item => box.append(buildDiscoverCard(item)));
    box.hidden = false;
  }
  async function runDiscover() {
    if (!state.discover) state.discover = { items: [], busy: false, ready: false };
    if (state.discover.busy) return;
    if (!state.discover.ready) { discoverMsg("YouTube search is not available yet. Use “Open YouTube settings” above.", true); return; }
    state.discover.busy = true;
    const go = $("discover-go");
    go.disabled = true; go.textContent = "Searching…";
    discoverMsg("Searching YouTube for Creative Commons videos…");
    try {
      const sort = ($("discover-sort") && $("discover-sort").value) || "rising";
      const params = new URLSearchParams({
        q: $("discover-query").value.trim(), min_views: $("discover-min-views").value,
        window: $("discover-window").value, duration: $("discover-duration").value,
        sort: sort, max_results: "18" });
      const res = await fetch("/api/discover?" + params.toString());
      let data = {};
      try { data = await res.json(); } catch (e) { throw new Error("The server sent an unexpected answer."); }
      if (!data.ok) {
        if (data.discover) renderDiscoverStatus(data.discover);
        throw new Error(data.error || "Could not search YouTube.");
      }
      state.discover.items = data.items || [];
      renderDiscoverResults(data);
      const n = state.discover.items.length;
      const how = data.sort === "views" ? "ranked by total views" : "ranked by rising score (views/hour, channel size and freshness)";
      const note = data.channel_note ? " " + data.channel_note : "";
      discoverMsg(n ? `Found ${n} Creative Commons video${n === 1 ? "" : "s"} with ${data.min_views_label || "the chosen views"}, ${how}. Each card includes an updated caption and description; open Commentary studio on one to record your take.${note}`
        : "No Creative Commons videos matched those filters. Try a different topic, a wider time window or a lower minimum view count." +
          (data.channel_note ? " " + data.channel_note : ""), !n);
    } catch (err) {
      discoverMsg(err.message, true);
    } finally {
      state.discover.busy = false;
      go.disabled = !state.discover.ready; go.textContent = "Find rising CC videos";
    }
  }
  function useDiscoverSource(item) {
    if (state.running || state.rendering || state.generating || state.gettingMore) {
      discoverMsg("Wait for the current job to finish before changing the source video.", true); return;
    }
    showError($("yt-error"), ""); showError($("yt-fetch-msg"), "");
    const previousId = state.youtubeLink && state.youtubeLink.video_id;
    const sameSource = !!previousId && previousId === item.video_id && !state.upload;
    // Fill the same source fields a pasted YouTube link uses, so the normal
    // permission-gated download, clip, render and publish flow handles it.
    const v = { video_id: item.video_id, url: item.url, title: item.title, channel: item.channel,
                thumbnail: safeThumb(item.thumbnail), metadata_available: true,
                embed_url: "https://www.youtube.com/embed/" + encodeURIComponent(item.video_id),
                license: item.license === "creativeCommon" ? "creativeCommon" : "" };
    // Only one source is active at a time: choosing a CC video replaces an uploaded file.
    if (state.upload) {
      state.upload = null; clearClipState(); hideFilePreview(); showError($("upload-msg"), "");
      try { localStorage.removeItem("clipforge_last_upload"); } catch (e) {}
      updateSavedAnalysisUI(); refreshRecentActive();
    }
    if (!sameSource) clearClipState();   // clips from a different video must never carry over
    state.youtubeLink = v; state.source = { type: "youtube", id: v.video_id };
    $("yt-url").value = v.url;
    // A newly chosen source always needs a fresh credit review and permission tick.
    state.edited = { creator: false, title: false, url: false };
    $("attr-permission").checked = false;
    $("attr-license").value = v.license;
    if (v.thumbnail) $("yt-thumb").src = v.thumbnail; else $("yt-thumb").removeAttribute("src");
    $("yt-title").textContent = v.title || "YouTube video (" + v.video_id + ")";
    $("yt-channel").textContent = (v.channel ? "by " + v.channel : "") + " · Creative Commons on YouTube";
    $("yt-embed").src = v.embed_url;
    $("yt-preview").hidden = false; $("yt-note").hidden = false;
    fillAttributionFromYouTube(v);
    updateLicenseUI();
    // The source preview and credit card live in the main category: reveal it
    // before scrolling so "Use as source" works from the Find CC Videos category.
    setCategory("clips", { scroll: false, focus: false });
    try { history.replaceState({}, "", location.pathname + "#credit"); } catch (e) {}
    renderSummary();
    $("credit").scrollIntoView({ behavior: "smooth", block: "center" });
    const perm = $("attr-permission");
    if (perm) perm.focus({ preventScroll: true });
    showError($("yt-fetch-msg"), state.format
      ? "Review the credit details, tick the permission box, then press “Download and create clips”. After rendering, use “Publish to YouTube” on the clip."
      : "Review the credit details, tick the permission box, choose a format below, then press “Download and create clips”. After rendering, use “Publish to YouTube” on the clip.");
  }

  /* ---------- Views Engine: commentary studio, hooks, series, monetisation, originality ---------- */
  function viewsMsg(id, text, isError) {
    const m = $(id); if (!m) return;
    m.className = "msg" + (isError ? " error" : "");
    showError(m, text);
  }
  function compactNum(n) {
    const v = Number(n);
    if (!isFinite(v)) return "0";
    const a = Math.abs(v);
    if (a >= 1e9) return (v / 1e9).toFixed(1).replace(/\.0$/, "") + "B";
    if (a >= 1e6) return (v / 1e6).toFixed(1).replace(/\.0$/, "") + "M";
    if (a >= 1e3) return (v / 1e3).toFixed(1).replace(/\.0$/, "") + "K";
    return String(Math.round(v));
  }
  function recDuration(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
  }
  function hookRows(hooks, list) {
    (hooks || []).forEach(h => {
      const row = el("div", "hook");
      const txt = el("div", "hook-text");
      txt.append(el("span", "hook-style", (h.label || h.style || "Hook") + " · " + (h.seconds || 2) + "s"));
      txt.append(el("p", "hook-line", h.text || ""));
      row.append(txt, copyButton("Copy", h.text || ""));
      list.append(row);
    });
  }

  // Called when the Views Engine category is opened: loads the tracker and series once.
  function loadViewsEngine() {
    if (!state.views.mon) loadMonetisation(false);
    loadSeries();
    if (!state.views.studio) renderStudioHeader();
  }

  // ----- Monetisation tracker
  async function loadMonetisation(force) {
    const v = state.views;
    if (v.monBusy) return;
    v.monBusy = true;
    viewsMsg("mon-msg", "");
    const st = $("mon-status");
    if (st && !v.mon) st.textContent = "Loading your channel goals…";
    try {
      const d = await (await fetch("/api/monetisation" + (force ? "?force=1" : ""))).json();
      if (!d.ok) throw new Error(d.error || "Could not load the monetisation tracker.");
      v.mon = d;
      renderMonetisation(d);
    } catch (err) {
      if (st) st.textContent = "Could not load the monetisation tracker right now.";
      viewsMsg("mon-msg", err.message, true);
    } finally { v.monBusy = false; }
  }
  function renderMonetisation(d) {
    const body = $("mon-body"), st = $("mon-status");
    if (!d || !d.ready) {
      if (st) st.textContent = (d && d.message) || "Connect YouTube to see subscribers, views still needed and days left.";
      body.hidden = true;
      return;
    }
    st.textContent = `Channel: ${d.channel.title} · ${d.source}`;
    body.hidden = false;
    const goals = $("mon-goals"); goals.replaceChildren();
    // Next nearer goal (a short pointer; the goal cards below show the full detail).
    const next = $("mon-next");
    if (next) { next.replaceChildren(); next.hidden = true; }
    if (d.next_milestone) {
      const nm = d.next_milestone;
      const need = (typeof nm.needed === "number") ? nm.needed : "more subscribers";
      const p = el("p", "mon-next-line", `Next milestone: ${need} to reach ${nm.label}.`);
      next.append(p); next.hidden = false;
    }
    (d.goals || []).forEach(g => {
      const card = el("div", "mon-goal" + (g.met ? " met" : "") + (g.milestone ? " milestone" : ""));
      const top = el("div", "mon-goal-top");
      top.append(el("span", "", g.label));
      if (g.milestone) top.append(el("span", "mon-goal-tag", g.tag || (Number(g.target) >= 500 ? "early tier" : "nearer goal")));
      let cur = "Unavailable";
      if (g.available && g.current != null) {
        const show = (x) => g.key === "watch_hours" ? Number(x).toLocaleString(undefined, { maximumFractionDigits: 1 }) : compactNum(x);
        cur = `${show(g.current)} / ${show(g.target)}`;
      }
      top.append(el("strong", "", cur));
      card.append(top);
      const bar = el("div", "progress"); const fill = el("div");
      const pct = g.available && g.target ? Math.max(0, Math.min(100, (Number(g.current) / Number(g.target)) * 100)) : 0;
      fill.style.width = pct.toFixed(1) + "%"; bar.append(fill); card.append(bar);
      let note = "";
      if (!g.available) note = g.note || "This number is not available yet.";
      else if (g.met) note = "Goal met ✓" + (g.note ? " · " + g.note : "");
      else {
        const need = g.key === "watch_hours" ? Number(g.needed).toLocaleString(undefined, { maximumFractionDigits: 1 }) : compactNum(g.needed);
        note = `${need} to go` + (g.note ? " · " + g.note : "");
      }
      card.append(el("p", "mon-goal-note", note));
      if (g.key === "watch_hours" && !g.available) {
        // The watch-hours card points to the YouTube connect flow instead of Settings.
        const link = el("a", "mon-reconnect");
        link.href = "/oauth/youtube/start";
        link.textContent = "Reconnect YouTube";
        link.target = "_blank";
        link.rel = "noopener";
        card.append(link);
      }
      goals.append(card);
    });
    // Bar context: current thresholds, or the upcoming new-applicant bar.
    const barNote = $("mon-bar-note");
    if (barNote) {
      if (d.bar && d.bar.upcoming) {
        barNote.textContent = `Heads up: from ${d.bar.switch_date}, the new-applicant ad-revenue bar becomes ${d.bar.upcoming_watch_hours.toLocaleString()} public watch hours or ${d.bar.upcoming_shorts_views.toLocaleString()} Shorts views (fan funding already unlocks at the 500-subscriber tier).`;
      } else if (d.bar && d.bar.label) {
        barNote.textContent = d.bar.label + ` — ${d.bar.subscribers.toLocaleString()} subscribers, ${d.bar.watch_hours.toLocaleString()} public watch hours or ${d.bar.shorts_views.toLocaleString()} Shorts views.`;
      } else barNote.textContent = "";
    }
    const elig = $("mon-eligibility");
    // Avoid repeating the same "X to go" numbers the goal cards already show.
    const showElig = d.eligible === true || d.eligible === null || !(d.goals || []).length;
    elig.textContent = showElig ? (d.eligibility_note || "") : "";
    elig.hidden = !showElig || !d.eligibility_note;
    const dateInput = $("mon-goal-date");
    if (document.activeElement !== dateInput) dateInput.value = d.goal_date || "";
    $("mon-days").textContent = d.goal_date ? (d.days_note || "") : "Pick a goal date to see days left.";
    // Turn the goal date into a daily target: how many to go per day to hit it.
    const daily = $("mon-daily");
    if (daily) { daily.replaceChildren(); daily.hidden = true; }
    if (Number(d.days_left) > 0) {
      // The first unmet goal (nearer milestones first) keeps the daily target concrete.
      const gap = (d.goals || []).find(x => x.available && !x.met && typeof x.needed === "number" && x.needed > 0);
      if (gap) {
        const perDay = Math.max(1, Math.ceil(gap.needed / Number(d.days_left)));
        const isSubs = gap.key === "subscribers" || String(gap.key).startsWith("subs_");
        const unit = isSubs ? "subscribers" : (gap.key === "watch_hours" ? "watch hours" : "Shorts views");
        const amount = gap.key === "watch_hours" ? perDay.toLocaleString() : compactNum(perDay);
        const target = isSubs ? `${compactNum(gap.target)} subscribers` : String(gap.label || "").replace(/\s*\(.*?\)\s*/g, "").trim().toLowerCase();
        if (daily) {
          daily.append(el("p", "", `Daily pace for your next goal: about ${amount} more ${unit} a day to reach ${target} by your goal date.`));
          daily.hidden = false;
        }
      }
    }
    $("mon-formats-title").textContent = d.formats_title || "Which formats bring in the most subscribers";
    $("mon-formats-note").textContent = d.formats_note || "";
    const fmtBox = $("mon-formats"); fmtBox.replaceChildren();
    (d.formats || []).forEach(f => {
      const row = el("div", "mon-format");
      const left = el("div");
      left.append(el("div", "", f.format));
      const bar = el("div", "mon-format-bar");
      bar.style.width = Math.max(2, Math.min(100, Number(f.share) || 0)) + "%";
      left.append(bar);
      row.append(left);
      const val = d.formats_metric === "subscribers"
        ? `${compactNum(f.subscribers_gained)} subs · ${f.share}%`
        : `${compactNum(f.views)} views · ${f.share}%`;
      row.append(el("span", "mon-format-val", val));
      fmtBox.append(row);
    });
    if (!(d.formats || []).length) fmtBox.append(el("p", "muted small", "No uploads in the last year were found for this channel."));
  }
  async function saveMonetisationGoal() {
    const goal_date = $("mon-goal-date").value;
    viewsMsg("mon-msg", "");
    try {
      const res = await fetch("/api/monetisation/goal", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ goal_date }) });
      const d = await res.json();
      if (!d.ok) throw new Error(d.error || "Could not save the goal date.");
      if (d.monetisation) { state.views.mon = d.monetisation; renderMonetisation(d.monetisation); }
      const note = (d.goal_date ? "Goal date saved." : "Goal date cleared.") + (d.monetisation_error ? " " + d.monetisation_error : "");
      viewsMsg("mon-msg", note, !!d.monetisation_error);
    } catch (err) { viewsMsg("mon-msg", err.message, true); }
  }

  // ----- Series builder
  async function loadSeries(force) {
    const v = state.views;
    if (v.seriesLoaded && !force) return;
    try {
      const d = await (await fetch("/api/series")).json();
      if (!d.ok) throw new Error(d.error || "Could not load your series.");
      v.series = d.series || []; v.presets = d.presets || []; v.seriesLoaded = true;
      renderSeries();
    } catch (err) { viewsMsg("series-msg", err.message, true); }
  }
  function currentSeries() {
    const sid = $("series-select").value;
    return (state.views.series || []).find(s => s.id === sid) || null;
  }
  function fillSeriesForm(series) {
    $("series-name").value = series ? series.name || "" : "";
    $("series-niche").value = series ? series.niche || "" : "";
    $("series-format").value = series ? series.format || "" : (state.views.presets[0] || "{series} — {topic} (Part {part})");
    $("series-next").value = series ? series.next_part || 1 : 1;
    $("series-delete").hidden = !series;
  }
  function renderSeries(preferredId) {
    const v = state.views, sel = $("series-select");
    const keep = preferredId !== undefined ? preferredId : sel.value;
    sel.replaceChildren();
    const fresh = document.createElement("option"); fresh.value = ""; fresh.textContent = "＋ New series…"; sel.append(fresh);
    (v.series || []).forEach(s => {
      const o = document.createElement("option"); o.value = s.id;
      o.textContent = `${s.name} · next part ${s.next_part}${s.niche ? " · " + s.niche : ""}`;
      sel.append(o);
    });
    const exists = (v.series || []).some(s => s.id === keep);
    sel.value = exists ? keep : "";
    const dl = $("series-presets"); dl.replaceChildren();
    (v.presets || []).forEach(p => { const o = document.createElement("option"); o.value = p; dl.append(o); });
    fillSeriesForm(currentSeries());
  }
  async function saveSeries() {
    viewsMsg("series-msg", "");
    const body = { id: $("series-select").value || "", name: $("series-name").value.trim(), niche: $("series-niche").value.trim(),
                   format: $("series-format").value.trim(), next_part: $("series-next").value };
    try {
      const res = await fetch("/api/series", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const d = await res.json();
      if (!d.ok) throw new Error(d.error || "Could not save the series.");
      state.views.series = d.list || []; state.views.presets = d.presets || state.views.presets;
      renderSeries(d.series.id);
      viewsMsg("series-msg", `Saved “${d.series.name}”. Next episode will be part ${d.series.next_part}.`, false);
    } catch (err) { viewsMsg("series-msg", err.message, true); }
  }
  async function buildSeriesEpisode() {
    viewsMsg("series-msg", "");
    const series = currentSeries();
    if (!series) { viewsMsg("series-msg", "Save the series first, then build the next episode.", true); return; }
    const topic = $("series-topic").value.trim();
    if (!topic) { viewsMsg("series-msg", "Enter this episode’s topic (for example the subject of the clip).", true); $("series-topic").focus(); return; }
    const st = state.views.studio || {};
    const attr = attribution();
    const isYtId = /^[A-Za-z0-9_-]{11}$/.test(st.key || "");
    const creator = isYtId ? (st.channel || attr.creator || "") : (attr.creator || "");
    const body = { topic, video_id: isYtId ? st.key : "",
      attribution: { creator, title: isYtId ? (st.title || topic) : (attr.title || topic),
                     source_url: isYtId ? (st.url || attr.source_url || "") : (attr.source_url || ""),
                     license: isYtId ? (st.license || "") : (attr.license || "") } };
    try {
      const res = await fetch("/api/series/" + encodeURIComponent(series.id) + "/episode", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const d = await res.json();
      if (!d.ok) throw new Error(d.error || "Could not build the episode.");
      state.views.series = d.list || state.views.series;
      state.views.seriesEpisode = d.episode;
      renderSeries(series.id);
      renderSeriesEpisode(d.episode, d.series);
      viewsMsg("series-msg", `Built part ${d.episode.part}. Next part number is now ${d.series.next_part}.`, false);
    } catch (err) { viewsMsg("series-msg", err.message, true); }
  }
  function renderSeriesEpisode(ep, series) {
    const box = $("series-out"); box.replaceChildren(); box.hidden = false;
    const card = el("div", "series-ep");
    const head = el("div", "desc-head");
    head.append(el("span", "discover-copy-label", `Part ${ep.part} · ${ep.series_name}`), copyButton("Copy title", ep.title));
    card.append(head, el("p", "series-ep-title", ep.title));
    const descHead = el("div", "desc-head");
    descHead.append(el("span", "discover-copy-label", "Pre-filled description (credit + disclaimer kept)"), copyButton("Copy description", ep.description));
    card.append(descHead, el("pre", "discover-text", ep.description));
    const actions = el("div", "views-actions");
    const use = el("button", "btn small primary", "Use in Publish window");
    use.addEventListener("click", () => {
      state.publishDraft = { video_id: ep.video_id || (state.views.studio && state.views.studio.key) || "",
        title: ep.title, description: ep.description, series_id: series.id, series_name: series.name };
      viewsMsg("series-msg", "Saved for the Publish window. Open a rendered clip’s “Publish to YouTube” to use this title, description and series framing.", false);
    });
    actions.append(use, copyButton("Copy caption", ep.caption || ""));
    card.append(actions);
    box.append(card);
  }
  async function deleteSeries() {
    const series = currentSeries();
    if (!series) return;
    try {
      const res = await fetch("/api/series/" + encodeURIComponent(series.id) + "/delete", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      const d = await res.json();
      if (!d.ok) throw new Error(d.error || "Could not delete the series.");
      state.views.series = d.list || [];
      renderSeries(""); $("series-out").hidden = true; $("series-out").replaceChildren();
      viewsMsg("series-msg", `Deleted “${series.name}”.`, false);
    } catch (err) { viewsMsg("series-msg", err.message, true); }
  }

  // ----- Commentary studio
  function renderStudioScript() {
    const st = state.views.studio, script = state.views.script, wrap = $("studio-script-wrap"), ol = $("studio-script");
    if (!st || !script || !Array.isArray(script.sections)) { wrap.hidden = true; return; }
    ol.replaceChildren();
    script.sections.forEach(s => {
      const li = document.createElement("li");
      li.append(el("strong", "", s.label || ""));
      li.append(document.createTextNode(s.text || ""));
      if (s.tip) li.append(el("span", "muted", s.tip));
      ol.append(li);
    });
    wrap.hidden = false;
  }
  function renderStudioHeader() {
    const st = state.views.studio;
    const title = $("studio-current-title"), meta = $("studio-meta");
    if (!st) {
      title.textContent = "No video selected";
      meta.textContent = "Pick “Commentary studio” on a result above, or press “Use current source”.";
    } else {
      title.textContent = st.title || "Untitled video";
      meta.textContent = [st.channel ? "by " + st.channel : "", st.license === "creativeCommon" ? "Creative Commons source" : ""].filter(Boolean).join(" · ");
    }
    if (!st) { const hb = $("studio-hooks"); hb.hidden = true; hb.replaceChildren(); }
    $("studio-record").hidden = !st;
    if ($("auto-box")) $("auto-box").hidden = !st;
    if (!st) { $("studio-recordings").replaceChildren(); renderAuto(); return; }
  }
  function renderStudioRecordings() {
    const box = $("studio-recordings");
    box.replaceChildren();
    const st = state.views.studio;
    const recs = state.views.recordings || [];
    if (!st) return;
    if (!recs.length) {
      box.append(el("p", "muted small", "No recordings for this video yet. A voiceover or facecam take here is what makes the clip yours."));
      return;
    }
    recs.forEach(rec => {
      const row = el("div", "studio-rec" + (rec.active ? " active" : ""));
      const head = el("div", "studio-rec-head");
      const name = el("div");
      name.append(el("strong", "", rec.kind === "face" ? "Facecam reaction" : "Voiceover"));
      const when = new Date((rec.created_at || 0) * 1000);
      const whenText = isNaN(when.getTime()) ? "" : when.toLocaleString();
      name.append(el("span", "muted small", ` · ${recDuration(rec.duration)}` + (whenText ? " · " + whenText : "")));
      head.append(name);
      if (rec.active) head.append(el("span", "chip cc", "Active — used in renders"));
      row.append(head);
      const url = typeof rec.url === "string" && rec.url.startsWith("/media/commentary/") ? rec.url : "";
      if (url) {
        if (rec.kind === "face") {
          const v = document.createElement("video"); v.controls = true; v.preload = "metadata"; v.src = url; row.append(v);
        } else {
          const a = document.createElement("audio"); a.controls = true; a.preload = "metadata"; a.src = url; row.append(a);
        }
      }
      const actions = el("div", "studio-rec-actions");
      if (!rec.active && url) {
        const use = el("button", "btn small primary", "Use in clips"); use.type = "button";
        use.addEventListener("click", () => setActiveRecording(rec.filename));
        actions.append(use);
      }
      const del = el("button", "btn small danger", "Delete"); del.type = "button";
      del.addEventListener("click", () => deleteRecording(rec.filename));
      actions.append(del);
      row.append(actions);
      box.append(row);
    });
  }
  async function loadStudio() {
    const st = state.views.studio; if (!st) return;
    viewsMsg("studio-msg", "");
    renderStudioHeader();
    const p = new URLSearchParams({ title: st.title || "", channel: st.channel || "", key: st.key });
    if (st.hooks && st.hooks.length === 3) p.set("hooks", JSON.stringify(st.hooks));
    try {
      const d = await (await fetch("/api/views/script?" + p.toString())).json();
      if (d.ok && state.views.studio && state.views.studio.key === st.key) {
        state.views.script = d;
        if (!st.hooks && d.hooks) st.hooks = d.hooks;
        renderStudioHooks(); renderStudioScript(); renderStudioHeader();
      }
    } catch (e) { /* the studio still records without the suggested script */ }
    try {
      const d = await (await fetch("/api/commentary/" + encodeURIComponent(st.key))).json();
      if (d.ok && state.views.studio && state.views.studio.key === st.key) state.views.recordings = d.recordings || [];
      else if (!d.ok) viewsMsg("studio-msg", d.error || "Could not load recordings for this video.", true);
    } catch (e) { /* recordings list unavailable right now */ }
    renderStudioRecordings();
    loadAuto();
  }
  function renderStudioHooks() {
    const st = state.views.studio;
    const box = $("studio-hooks");
    if (!st || !st.hooks || !st.hooks.length) { box.hidden = true; box.replaceChildren(); return; }
    box.replaceChildren();
    box.append(el("span", "discover-hooks-label", "Hooks for the first 2 seconds — say or show one before anything else"));
    const list = el("div", "hook-list"); hookRows(st.hooks, list); box.append(list); box.hidden = false;
  }
  function selectStudio(item) {
    if (state.views.rec || state.views.autoRec) { viewsMsg("studio-msg", "Stop the current recording before switching videos.", true); return; }
    state.views.studio = { key: item.key, title: item.title || "Untitled video", channel: item.channel || "",
      url: item.url || "", license: item.license === "creativeCommon" ? "creativeCommon" : "",
      hooks: Array.isArray(item.hooks) && item.hooks.length === 3 ? item.hooks : null };
    state.views.recordings = []; state.views.script = null;
    stopAutoPoll(); state.views.auto = null; state.views.autoSync = "";
    state.views.autoShowVoice = false; state.views.autoScriptDirty = false; state.views.autoMetaDirty = false;
    renderStudioHeader(); renderStudioHooks(); renderStudioScript(); renderStudioRecordings(); renderAuto();
    loadStudio();
  }
  function studioUseCurrent() {
    // Prefer the selected YouTube / CC source; otherwise the uploaded file itself.
    const yt = state.youtubeLink || {};
    if (yt.video_id) {
      const attr = attribution();
      const item = state.discover.items.find(x => x.video_id === yt.video_id);
      selectStudio({ key: yt.video_id, title: attr.title || yt.title || "Untitled video",
        channel: attr.creator || yt.channel || "", url: "https://www.youtube.com/watch?v=" + yt.video_id,
        license: yt.license === "creativeCommon" || attr.license === "creativeCommon" ? "creativeCommon" : "",
        hooks: item && item.hooks ? item.hooks : null });
    } else if (state.upload && state.upload.upload_id) {
      const attr = attribution();
      selectStudio({ key: state.upload.upload_id, title: attr.title || state.upload.original_name || "Untitled video",
        channel: attr.creator || "", url: attr.source_url || "", license: attr.license === "creativeCommon" ? "creativeCommon" : "", hooks: null });
    } else {
      viewsMsg("studio-msg", "Add a video first: pick “Commentary studio” on a result above, or load a source in Make Your Clips.", true);
    }
  }
  async function setActiveRecording(filename) {
    const st = state.views.studio; if (!st) return;
    try {
      const res = await fetch("/api/commentary/" + encodeURIComponent(st.key) + "/active", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ filename }) });
      const d = await res.json();
      if (!d.ok) throw new Error(d.error || "Could not use that recording.");
      state.views.recordings = d.recordings || [];
      renderStudioRecordings();
      viewsMsg("studio-msg", filename ? "Active recording updated. Clips rendered from this source will include it, and the originality meter will count it." : "No active recording. Clips will be the plain source again.", false);
    } catch (err) { viewsMsg("studio-msg", err.message, true); }
  }
  async function deleteRecording(filename) {
    const st = state.views.studio; if (!st) return;
    try {
      const res = await fetch("/api/commentary/" + encodeURIComponent(st.key) + "/delete", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ filename }) });
      const d = await res.json();
      if (!d.ok) throw new Error(d.error || "Could not delete that recording.");
      state.views.recordings = d.recordings || [];
      renderStudioRecordings();
      viewsMsg("studio-msg", "Recording deleted.", false);
    } catch (err) { viewsMsg("studio-msg", err.message, true); }
  }
  function stopStudioTracks() {
    const v = state.views;
    if (v.recStream) { try { v.recStream.getTracks().forEach(t => t.stop()); } catch (e) {} v.recStream = null; }
    if (v.recTimer) { clearInterval(v.recTimer); v.recTimer = null; }
  }
  function updateStudioTimer() {
    const v = state.views;
    if (!v.rec) { $("studio-rec-timer").textContent = ""; return; }
    $("studio-rec-timer").textContent = "Recording… " + recDuration((Date.now() - v.recStarted) / 1000) + " (max 15:00)";
  }
  function setStudioRecordingUI(busy) {
    const v = state.views, recording = !!v.rec;
    $("studio-rec-voice").disabled = recording || !!busy;
    $("studio-rec-face").disabled = recording || !!busy;
    $("studio-rec-stop").hidden = !recording;
    if (!recording && !busy) $("studio-rec-timer").textContent = "";
    if (!recording) {
      const prev = $("studio-preview");
      prev.pause(); prev.srcObject = null; prev.removeAttribute("src"); prev.hidden = true;
    }
  }
  async function startStudioRecording(kind) {
    const v = state.views, st = v.studio;
    if (!st) { viewsMsg("studio-msg", "Pick a video first — “Commentary studio” on a result, or “Use current source”.", true); return; }
    if (v.rec) return;
    if (v.autoRec) { viewsMsg("studio-msg", "Stop the Auto Create recording first.", true); return; }
    viewsMsg("studio-msg", "");
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === "undefined") {
      viewsMsg("studio-msg", "This browser cannot record inside the page. Use a recent Chrome, Edge or Firefox opened on localhost (or HTTPS).", true);
      return;
    }
    const wantVideo = kind === "face";
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia(wantVideo
        ? { audio: true, video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: "user" } }
        : { audio: true });
    } catch (err) {
      viewsMsg("studio-msg", (wantVideo ? "Could not start the camera and microphone: " : "Could not start the microphone: ") + (err.message || "permission denied"), true);
      return;
    }
    const prefs = wantVideo
      ? ["video/webm;codecs=vp9,opus", "video/webm;codecs=vp8,opus", "video/webm", "video/mp4"]
      : ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
    let mime = "";
    for (const m of prefs) { try { if (typeof MediaRecorder.isTypeSupported !== "function" || MediaRecorder.isTypeSupported(m)) { mime = m; break; } } catch (e) {} }
    let recorder;
    try { recorder = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream); }
    catch (err) { stream.getTracks().forEach(t => t.stop()); viewsMsg("studio-msg", "Could not start recording: " + err.message, true); return; }
    const chunks = [], recKey = st.key, recMime = recorder.mimeType || mime || (wantVideo ? "video/webm" : "audio/webm");
    recorder.addEventListener("dataavailable", (e) => { if (e.data && e.data.size) chunks.push(e.data); });
    recorder.addEventListener("error", () => { viewsMsg("studio-msg", "The recording stopped with an error. Please try again.", true); });
    recorder.addEventListener("stop", async () => {
      const seconds = (Date.now() - v.recStarted) / 1000;
      stopStudioTracks();
      v.rec = null; v.recKind = "";
      const blob = new Blob(chunks, { type: recMime });
      setStudioRecordingUI(true);
      if (blob.size < 1000 || seconds < 0.2) {
        setStudioRecordingUI(false); renderStudioHeader();
        viewsMsg("studio-msg", "That recording was too short. Record at least a second and try again.", true);
        return;
      }
      viewsMsg("studio-msg", "Saving recording…", false);
      try {
        const fd = new FormData();
        fd.append("kind", kind);
        fd.append("file", blob, (kind === "face" ? "facecam" : "voiceover") + (recMime.includes("mp4") ? ".mp4" : (recMime.includes("ogg") ? ".ogg" : ".webm")));
        const res = await fetch("/api/commentary/" + encodeURIComponent(recKey), { method: "POST", body: fd });
        let d = {}; try { d = await res.json(); } catch (e) { throw new Error("The server sent an unexpected answer while saving the recording."); }
        if (!d.ok) throw new Error(d.error || "Could not save the recording.");
        if (v.studio && v.studio.key === recKey) { v.recordings = d.recordings || []; renderStudioRecordings(); }
        setStudioRecordingUI(false);
        renderStudioHeader();
        if (v.studio && v.studio.key === recKey) { renderStudioHooks(); renderStudioScript(); }
        viewsMsg("studio-msg", d.message || "Recording saved.", false);
      } catch (err) {
        setStudioRecordingUI(false); renderStudioHeader();
        if (v.studio && v.studio.key === recKey) { renderStudioHooks(); renderStudioScript(); }
        viewsMsg("studio-msg", err.message, true);
      }
    });
    v.rec = recorder; v.recKind = kind; v.recChunks = chunks; v.recStream = stream; v.recKey = recKey; v.recStarted = Date.now();
    const prev = $("studio-preview");
    if (wantVideo) { prev.hidden = false; prev.srcObject = stream; try { await prev.play(); } catch (e) {} } else { prev.hidden = true; }
    try { recorder.start(); } catch (err) {
      stopStudioTracks(); v.rec = null; v.recKind = "";
      viewsMsg("studio-msg", "Could not start recording: " + err.message, true); renderStudioHeader(); return;
    }
    updateStudioTimer();
    v.recTimer = setInterval(updateStudioTimer, 250);
    setStudioRecordingUI();
    viewsMsg("studio-msg", wantVideo ? "Recording facecam… press Stop when you finish your take." : "Recording voiceover… press Stop when you finish your take.", false);
  }
  function stopStudioRecording() {
    const v = state.views;
    if (v.rec && v.rec.state !== "inactive") { try { v.rec.stop(); } catch (e) {} }
  }

  // ----- Auto Create: guided transcript → script → voice → mixed preview → metadata → review → approve → publish
  const AUTO_STATE_LABEL = { pending: "Queued", running: "Running", done: "Done", failed: "Failed", waiting: "Needs you" };
  async function autoPost(path, body) {
    const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    let d = {};
    try { d = await res.json(); } catch (e) { throw new Error("The server sent an unexpected answer. Is ClipForge still running?"); }
    if (!d.ok) throw new Error(d.error || "The Auto Create request failed.");
    return d;
  }
  function stopAutoPoll() {
    const v = state.views;
    v.autoToken = (v.autoToken || 0) + 1;
    v.autoPolling = false;
    if (v.autoTimer) { clearTimeout(v.autoTimer); v.autoTimer = null; }
  }
  function startAutoPoll() {
    const v = state.views;
    if (!v.auto || v.autoPolling) return;
    v.autoPolling = true;
    const sid = v.auto.id, token = v.autoToken;
    const tick = async () => {
      if (v.autoToken !== token) return;
      try {
        const res = await fetch("/api/auto/" + encodeURIComponent(sid));
        const d = await res.json();
        if (!d.ok) throw new Error(d.error || "Could not load the Auto Create session.");
        if (v.autoToken !== token) return;
        if (!v.auto || v.auto.id !== sid) { v.autoPolling = false; return; }
        v.auto = d;
        renderAuto();
        const active = d.running || (d.steps || []).some(s => s.status === "running");
        if (active) { v.autoTimer = setTimeout(tick, 800); }
        else { v.autoPolling = false; v.autoTimer = null; }
      } catch (err) {
        if (v.autoToken !== token) return;
        v.autoTimer = setTimeout(tick, 1600);   // a single dropped poll should not stop progress
      }
    };
    v.autoTimer = setTimeout(tick, 500);
  }
  function autoApply(d) {
    if (!d || !d.ok) throw new Error((d && d.error) || "Auto Create did not answer.");
    state.views.auto = d;
    renderAuto();
    const active = d.running || (d.steps || []).some(s => s.status === "running");
    if (active) startAutoPoll();
  }
  function fillAutoVoices() {
    const sel = $("auto-voice-name");
    if (!sel) return;
    const voices = state.views.autoVoices || [];
    const keep = sel.value;
    sel.replaceChildren();
    if (!voices.length) {
      const o = document.createElement("option"); o.value = ""; o.textContent = "No TTS voices available"; sel.append(o); sel.disabled = true; return;
    }
    sel.disabled = false;
    voices.forEach(voice => {
      const o = document.createElement("option");
      o.value = voice.name;
      o.textContent = voice.name + (voice.gender ? " (" + voice.gender + ")" : "") + (voice.culture ? " · " + voice.culture : "");
      sel.append(o);
    });
    const a = state.views.auto;
    const want = keep || (a && a.voice && a.voice.mode === "tts" ? a.voice.voice_name : "");
    if (want && voices.some(x => x.name === want)) sel.value = want;
  }
  function ensureAutoVoices() {
    const v = state.views;
    if (v.autoVoices) { fillAutoVoices(); return Promise.resolve(v.autoVoices); }
    if (v.autoVoicesPromise) return v.autoVoicesPromise;
    v.autoVoicesPromise = (async () => {
      try {
        const d = await (await fetch("/api/auto/voices")).json();
        if (d.ok) { v.autoVoices = d.voices || []; v.autoVoicesMsg = d.message || ""; }
        else { v.autoVoices = []; v.autoVoicesMsg = d.error || ""; }
      } catch (e) { v.autoVoices = []; v.autoVoicesMsg = "Could not load the available voices."; }
      fillAutoVoices();
      if (v.auto) renderAuto();
      return v.autoVoices;
    })();
    return v.autoVoicesPromise;
  }
  function renderAuto() {
    const v = state.views, d = v.auto;
    const prog = $("auto-progress"), rev = $("auto-review");
    if (!prog || !rev) return;
    const startBtn = $("auto-start");
    if (startBtn) startBtn.textContent = d ? "Start over" : "Auto Create";
    if (!d || !v.studio || v.studio.key !== d.key) { prog.hidden = true; rev.hidden = true; return; }
    if (v.autoRenderedId !== d.id) {
      v.autoRenderedId = d.id; v.autoSync = ""; v.autoScriptDirty = false; v.autoMetaDirty = false;
      v.autoShowVoice = false; v.autoPublishResult = null; v.autoPublishBusy = false; v.autoPublishFails = 0;
      v.autoPublishToken = (v.autoPublishToken || 0) + 1;
      $("auto-script").value = ""; $("auto-opinion").value = "";
      $("auto-meta-title").value = ""; $("auto-meta-desc").value = "";
      viewsMsg("auto-script-msg", ""); viewsMsg("auto-meta-msg", ""); viewsMsg("auto-publish-msg", "");
      $("auto-publish-progress").hidden = true; $("auto-publish-result").hidden = true;
      $("auto-publish-link").textContent = "";
      $("auto-voice-mode").dataset.sid = "";
    }
    prog.hidden = false;
    $("auto-title").textContent = d.source_title || "Auto Create clip";
    const steps = d.steps || [];
    const runningStep = steps.find(s => s.status === "running");
    const failedStep = steps.find(s => s.status === "failed");
    const waitingStep = steps.find(s => s.status === "waiting");
    const doneCount = steps.filter(s => s.status === "done").length;
    let statusText;
    if (runningStep) statusText = "Step " + (steps.indexOf(runningStep) + 1) + "/" + steps.length + " running…";
    else if (failedStep) statusText = "Paused at “" + failedStep.label + "” — press Retry";
    else if (waitingStep) statusText = "Action needed below";
    else if (steps.length && doneCount === steps.length) statusText = "All steps done — review below";
    else statusText = doneCount + "/" + steps.length + " steps done";
    $("auto-status").textContent = statusText;

    const ol = $("auto-steps");
    ol.replaceChildren();
    steps.forEach((s, i) => {
      const li = el("li", "auto-step " + (s.status || "pending"));
      const head = el("div", "auto-step-head");
      const dot = el("span", "auto-step-dot");
      dot.textContent = s.status === "done" ? "✓" : s.status === "failed" ? "!" : s.status === "running" ? "…" : String(i + 1);
      head.append(dot, el("span", "auto-step-label", s.label || s.key), el("span", "auto-step-state", AUTO_STATE_LABEL[s.status] || s.status || "Queued"));
      li.append(head);
      if (s.detail) li.append(el("p", "auto-step-detail", s.detail));
      if (s.status === "failed" || s.status === "running") {
        const bar = el("div", "auto-step-bar"), fill = document.createElement("i");
        fill.style.width = Math.max(2, Math.round((Number(s.progress) || 0) * 100)) + "%";
        bar.append(fill); li.append(bar);
      }
      if (s.status === "failed" && s.error) li.append(el("p", "auto-step-error", s.error));
      if (s.status === "failed") {
        const act = el("div", "auto-step-actions");
        const btn = el("button", "btn small primary", "Retry this step"); btn.type = "button";
        btn.disabled = !!d.running;
        btn.addEventListener("click", () => autoRetry(s.key));
        act.append(btn); li.append(act);
      }
      ol.append(li);
    });

    // Voice choice: shown once the script exists and the voice is waiting, failed, or the user asked to redo it.
    const voiceStep = steps.find(s => s.key === "voice");
    const showVoice = !!(d.script && voiceStep && (voiceStep.status === "waiting" || voiceStep.status === "failed" || v.autoShowVoice));
    $("auto-voice-choice").hidden = !showVoice;
    if (showVoice) {
      if (!v.autoVoices && !v.autoVoicesPromise) ensureAutoVoices();
      const modeSel = $("auto-voice-mode");
      if (modeSel.dataset.sid !== d.id) {
        modeSel.value = (d.voice_request && d.voice_request.mode) || "tts";
        modeSel.dataset.sid = d.id;
      }
      const mode = modeSel.value === "recorded" ? "recorded" : "tts";
      $("auto-tts-row").hidden = mode !== "tts";
      $("auto-voice-go").hidden = mode !== "tts";
      $("auto-rec-start").hidden = mode !== "recorded";
      $("auto-voice-go").disabled = !!d.running || (!!v.autoVoices && !v.autoVoices.length) || !!v.autoRec;
      $("auto-rec-start").disabled = !!d.running || !!v.autoRec;
      $("auto-rec-stop").hidden = !v.autoRec;
      $("auto-rec-start").textContent = (d.voice && d.voice.mode === "recorded") ? "● Re-record my take" : "● Record my take";
      $("auto-voice-go").textContent = d.voice ? "Regenerate AI voice" : "Generate AI voice";
      const note = $("auto-voice-note");
      if (mode === "tts") {
        if (v.autoVoices && !v.autoVoices.length) note.textContent = v.autoVoicesMsg || "No built-in speech voices were found on this computer. Choose “Record my own voice” instead.";
        else note.textContent = "AI text-to-speech uses the configured cloud TTS provider when available, or the built-in Windows speech voices on this computer. " + (d.voice ? "Generating again replaces the voiceover, captions and preview." : "The voiceover is spoken from the script above, then captions are timed to it.");
      } else {
        note.textContent = "Record your take in this browser (microphone permission required). It stays on this computer and captions are aligned to your words. " + ((d.voice && d.voice.mode === "recorded" && d.voice.note) || "");
      }
    }

    // Analysis: transcript window + sampled key frames (shows exactly what the script is grounded in).
    const an = d.analysis, anBox = $("auto-analysis");
    if (an && (an.frames || an.frames_summary)) {
      anBox.replaceChildren();
      anBox.append(el("p", "", "Clip window " + Number(an.clip_start || 0).toFixed(1) + "s–" + Number(an.clip_end || 0).toFixed(1) + "s (" + Number(an.window_duration || 0).toFixed(0) + "s) · transcript: " + (an.transcript_source || "saved analysis") + " · " + (an.frames_summary || "")));
      if (Array.isArray(an.frames) && an.frames.length) {
        const strip = el("div", "auto-frames");
        an.frames.forEach(f => {
          const cell = el("div", "auto-frame");
          const img = document.createElement("img"); img.loading = "lazy"; img.alt = "Sampled frame at " + Number(f.t || 0).toFixed(1) + " seconds: " + (f.description || ""); img.src = f.url || "";
          cell.append(img, el("span", "", Number(f.t || 0).toFixed(1) + "s · " + (f.description || "")));
          strip.append(cell);
        });
        anBox.append(strip);
      }
      anBox.hidden = false;
    } else { anBox.hidden = true; anBox.replaceChildren(); }

    // Review screen (preview video, script + opinion, metadata, approval).
    const voice = d.voice, preview = d.preview, meta = d.metadata;
    rev.hidden = !(preview && voice);
    if (rev.hidden) return;

    const syncKey = [d.id, d.revision, voice.generated_at || 0, preview.rendered_at || 0,
      meta ? (meta.generated_at || 0) + ":" + (meta.edited_at || 0) : 0,
      d.metadata_edited ? 1 : 0, d.approved ? 1 : 0].join("|");
    const changed = v.autoSync !== syncKey;
    v.autoSync = syncKey;

    const vid = $("auto-preview-video");
    if (preview.url) {
      if (vid.dataset.src !== preview.url) { vid.dataset.src = preview.url; vid.src = preview.url; try { vid.load(); } catch (e) {} }
      let note = "Preview " + Number(preview.duration || 0).toFixed(1) + "s · " + (preview.captions || 0) + " caption lines · voice: " + (preview.voice_name || preview.voice_mode || "");
      if (preview.warning) note += " · ⚠ " + preview.warning;
      if (d.preview_stale) note += " · Out of date — regenerate the voice/preview.";
      $("auto-preview-note").textContent = note;
    } else {
      vid.pause(); vid.removeAttribute("src"); vid.dataset.src = ""; try { vid.load(); } catch (e) {}
      $("auto-preview-note").textContent = "";
    }

    const hooksBox = $("auto-hooks");
    hooksBox.replaceChildren();
    const hasHooks = Array.isArray(d.hooks) && d.hooks.length > 0;
    if (hasHooks) { hookRows(d.hooks, hooksBox); hooksBox.hidden = false; }
    else { hooksBox.hidden = true; }
    const hooksLabel = $("auto-hooks-label");
    if (hooksLabel) hooksLabel.hidden = !hasHooks;

    const scriptTa = $("auto-script");
    if (d.script && changed && !v.autoScriptDirty && scriptTa.value !== (d.script.text || "")) scriptTa.value = d.script.text || "";
    if (d.script) {
      const label = d.script.label || (d.script.source === "ai" ? "AI draft" : "template draft");
      $("auto-script-meta").textContent = (d.script.word_count || 0) + " words · about " + (d.script.est_seconds || 0) + "s spoken · " + (d.script.structure || "") + " · " + label + (d.script.note ? " — " + d.script.note : "");
    }

    if (meta && changed && !v.autoMetaDirty) {
      $("auto-meta-title").value = meta.title || "";
      $("auto-meta-desc").value = meta.description || "";
    }
    $("auto-meta-fields").hidden = !meta;
    $("auto-meta-fields").querySelectorAll("input,textarea,button").forEach(f => { f.disabled = !!d.running || !meta; });

    const approveBox = $("auto-approve-box");
    approveBox.hidden = !meta;
    if (meta) {
      $("auto-credit").textContent = (meta.credit || "") + " · Keep the creator credit, CC BY note and disclaimer in the description.";
      const approveBtn = $("auto-approve");
      const needContribution = !d.contribution_ok && !d.approved;
      approveBtn.disabled = !d.can_approve || !!d.running || needContribution;
      approveBtn.textContent = d.approved ? "Approved ✓" : "Approve for publishing";
      const aiNote = (!d.ai_ready && d.script && d.script.source === "local")
        ? " No AI provider is configured — the script is a template draft. Edit it in your own words."
        : "";
      $("auto-approved").textContent = d.approved
        ? "Approved for this exact preview — publishing is unlocked below."
        : (needContribution
          ? "Before approving, add your own contribution: edit the script, add your own opinion, or record your own voice. Template text plus AI text-to-speech alone cannot be approved." + aiNote
          : (d.can_approve ? "Approval is required before publishing." + aiNote
            : "The script, voice or metadata changed — regenerate the voice (and preview), then approve again." + aiNote));
    }

    const pubBox = $("auto-publish-box");
    pubBox.hidden = !(d.approved || v.autoPublishResult);
    $("auto-publish").hidden = !d.approved;
    $("auto-publish").disabled = v.autoPublishBusy || !d.approved;
    $("auto-publish").textContent = v.autoPublishBusy ? "Uploading…" : (d.published && !v.autoPublishResult ? "Publish again" : "Publish to YouTube");
    if (v.autoPublishResult) {
      $("auto-publish-result").hidden = false;
      const a = $("auto-publish-link");
      a.href = v.autoPublishResult.url || "";
      a.textContent = "Open on YouTube: " + (v.autoPublishResult.url || "");
    } else {
      $("auto-publish-result").hidden = true;
      $("auto-publish-link").textContent = "";
    }
  }
  async function loadAuto() {
    const st = state.views.studio;
    if (!st) return;
    stopAutoPoll();
    try {
      const p = new URLSearchParams({ key: st.key });
      if (state.upload && state.upload.upload_id) p.set("upload_id", state.upload.upload_id);
      const d = await (await fetch("/api/auto/latest?" + p.toString())).json();
      if (!d.ok) return;
      if (!state.views.studio || state.views.studio.key !== st.key) return;
      state.views.auto = d.session || null;
      state.views.autoRenderedId = "";
      renderAuto();
      if (d.session) {
        ensureAutoVoices();
        if (d.session.running || (d.session.steps || []).some(s => s.status === "running")) startAutoPoll();
      }
    } catch (e) { /* Auto Create is optional; the studio still works without it */ }
  }
  async function autoStart() {
    const v = state.views, st = v.studio;
    if (!st) { viewsMsg("auto-msg", "Pick a video first — “Commentary studio” on a result, or “Use current source”.", true); return; }
    if (v.auto && v.auto.running) { viewsMsg("auto-msg", "Auto Create is already running for this video.", true); return; }
    if (!state.upload || !state.upload.upload_id) {
      viewsMsg("auto-msg", "Upload your video file in Make Your Clips (or download the selected source) first — Auto Create needs the media on this computer.", true);
      return;
    }
    if (v.auto && v.auto.id && typeof window.confirm === "function"
        && !window.confirm("Start a new Auto Create session? Your current review, edits and approval will be left behind.")) return;
    if (v.rec || v.autoRec) { viewsMsg("auto-msg", "Stop the current recording before starting Auto Create.", true); return; }
    viewsMsg("auto-msg", "");
    const btn = $("auto-start"); btn.disabled = true; btn.textContent = "Starting…";
    try {
      const d = await autoPost("/api/auto/create", { key: st.key, upload_id: state.upload.upload_id, title: st.title || "", channel: st.channel || "", url: st.url || "", license: st.license || "" });
      v.autoRenderedId = "";
      autoApply(d);
      ensureAutoVoices();
    } catch (err) { viewsMsg("auto-msg", err.message, true); }
    finally { btn.disabled = false; renderAuto(); }
  }
  async function autoRetry(step) {
    const v = state.views, d = v.auto;
    if (!d) return;
    try {
      viewsMsg("auto-msg", "");
      const res = await autoPost("/api/auto/" + d.id + "/retry", { step });
      if (step === "voice") v.autoShowVoice = false;
      autoApply(res);
    } catch (err) { viewsMsg("auto-msg", err.message, true); }
  }
  async function autoScriptSave(quiet) {
    const v = state.views, d = v.auto;
    if (!d) return false;
    const script = $("auto-script").value.trim(), opinion = $("auto-opinion").value.trim();
    if (!script) { viewsMsg("auto-script-msg", "The commentary script cannot be empty.", true); return false; }
    try {
      const res = await autoPost("/api/auto/" + d.id + "/script", { script, opinion });
      v.autoScriptDirty = false;
      $("auto-opinion").value = "";
      if (!quiet) viewsMsg("auto-script-msg", "Script saved." + (res.voice ? " Regenerate the voice to apply your changes, then approve again." : ""), false);
      v.autoShowVoice = true;
      autoApply(res);
      return true;
    } catch (err) { viewsMsg("auto-script-msg", err.message, true); return false; }
  }
  async function autoVoiceGo() {
    const v = state.views;
    if (!v.auto) return;
    const mode = $("auto-voice-mode").value === "recorded" ? "recorded" : "tts";
    try {
      if (v.autoScriptDirty) { const ok = await autoScriptSave(true); if (!ok) return; }
      const cur = v.auto;
      if (!cur) return;
      if (mode === "tts" && v.autoVoices && !v.autoVoices.length) { viewsMsg("auto-msg", v.autoVoicesMsg || "No built-in speech voices were found. Choose “Record my own voice” instead.", true); return; }
      v.autoShowVoice = false;
      const body = mode === "tts" ? { mode: "tts", voice: $("auto-voice-name").value || "" } : { mode: "recorded" };
      const res = await autoPost("/api/auto/" + cur.id + "/voice", body);
      viewsMsg("auto-msg", mode === "tts" ? "Generating the AI voiceover…" : "Record your take below, then it will be aligned and mixed automatically.", false);
      autoApply(res);
    } catch (err) { viewsMsg("auto-msg", err.message, true); v.autoShowVoice = true; renderAuto(); }
  }
  function autoStopRecTracks() {
    const v = state.views;
    if (v.autoRecStream) { try { v.autoRecStream.getTracks().forEach(t => t.stop()); } catch (e) {} v.autoRecStream = null; }
    if (v.autoRecTimer) { clearInterval(v.autoRecTimer); v.autoRecTimer = null; }
  }
  async function autoStartRec() {
    const v = state.views, d = v.auto;
    if (!d || v.autoRec) return;
    if (v.rec) { viewsMsg("auto-msg", "Stop the studio recording before recording an Auto Create voiceover.", true); return; }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === "undefined") {
      viewsMsg("auto-msg", "This browser cannot record inside the page. Use a recent Chrome, Edge or Firefox opened on localhost (or HTTPS).", true);
      return;
    }
    let stream;
    try { stream = await navigator.mediaDevices.getUserMedia({ audio: true }); }
    catch (err) { viewsMsg("auto-msg", "Could not start the microphone: " + (err.message || "permission denied"), true); return; }
    const prefs = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
    let mime = "";
    for (const m of prefs) { try { if (typeof MediaRecorder.isTypeSupported !== "function" || MediaRecorder.isTypeSupported(m)) { mime = m; break; } } catch (e) {} }
    let rec;
    try { rec = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream); }
    catch (err) { stream.getTracks().forEach(t => t.stop()); viewsMsg("auto-msg", "Could not start recording: " + err.message, true); return; }
    const chunks = [], sid = d.id, recMime = rec.mimeType || mime || "audio/webm";
    rec.addEventListener("dataavailable", e => { if (e.data && e.data.size) chunks.push(e.data); });
    rec.addEventListener("error", () => viewsMsg("auto-msg", "The recording stopped with an error. Please try again.", true));
    rec.addEventListener("stop", async () => {
      const seconds = (Date.now() - v.autoRecStarted) / 1000;
      autoStopRecTracks();
      v.autoRec = null; v.autoRecChunks = []; v.autoRecStarted = 0;
      $("auto-rec-stop").hidden = true; $("auto-rec-timer").textContent = "";
      const blob = new Blob(chunks, { type: recMime });
      if (blob.size < 1000 || seconds < 0.8) {
        viewsMsg("auto-msg", "That recording was too short. Record at least a second and try again.", true);
        renderAuto(); return;
      }
      viewsMsg("auto-msg", "Saving your voiceover…", false);
      try {
        const fd = new FormData();
        fd.append("file", blob, "auto_voiceover" + (recMime.includes("mp4") ? ".mp4" : (recMime.includes("ogg") ? ".ogg" : ".webm")));
        const res = await fetch("/api/auto/" + sid + "/voice/recording", { method: "POST", body: fd });
        let out = {};
        try { out = await res.json(); } catch (e) { throw new Error("The server sent an unexpected answer while saving the recording."); }
        if (!out.ok) throw new Error(out.error || "Could not save the recording.");
        if (!v.auto || v.auto.id !== sid) return;
        v.autoShowVoice = false;
        viewsMsg("auto-msg", "Recording saved. Aligning captions and mixing your preview…", false);
        autoApply(out);
      } catch (err) { viewsMsg("auto-msg", err.message, true); renderAuto(); }
    });
    v.autoRec = rec; v.autoRecChunks = chunks; v.autoRecStream = stream; v.autoRecSid = sid; v.autoRecStarted = Date.now();
    try { rec.start(); }
    catch (err) { autoStopRecTracks(); v.autoRec = null; viewsMsg("auto-msg", "Could not start recording: " + err.message, true); renderAuto(); return; }
    $("auto-rec-stop").hidden = false; $("auto-rec-start").disabled = true;
    $("auto-rec-timer").textContent = "Recording… 0:00";
    v.autoRecTimer = setInterval(() => {
      if (v.autoRec) $("auto-rec-timer").textContent = "Recording… " + recDuration((Date.now() - v.autoRecStarted) / 1000);
    }, 250);
    viewsMsg("auto-msg", "Recording your voiceover… press Stop when you finish your take.", false);
  }
  function autoStopRec() {
    const v = state.views;
    if (v.autoRec && v.autoRec.state !== "inactive") { try { v.autoRec.stop(); } catch (e) {} }
  }
  async function autoMetaSave(quiet) {
    const v = state.views, d = v.auto;
    if (!d) return false;
    try {
      const res = await autoPost("/api/auto/" + d.id + "/metadata", { title: $("auto-meta-title").value.trim(), description: $("auto-meta-desc").value.trim() });
      v.autoMetaDirty = false;
      if (!quiet) viewsMsg("auto-meta-msg", "Title and description saved. Approval was reset — review and Approve again.", false);
      autoApply(res);
      return true;
    } catch (err) { viewsMsg("auto-meta-msg", err.message, true); return false; }
  }
  async function autoApprove() {
    const v = state.views;
    if (!v.auto) return;
    try {
      if (v.autoMetaDirty) { const ok = await autoMetaSave(true); if (!ok) return; }
      const cur = v.auto;
      if (!cur) return;
      viewsMsg("auto-script-msg", ""); viewsMsg("auto-meta-msg", "");
      const res = await autoPost("/api/auto/" + cur.id + "/approve", {});
      v.autoPublishResult = null;
      const score = res.originality;
      viewsMsg("auto-msg", "Approved" + (score ? " — originality " + score.score + "/100" : "") + ". Publishing to YouTube is unlocked below.", false);
      autoApply(res);
    } catch (err) { viewsMsg("auto-msg", err.message, true); }
  }
  async function autoPublish() {
    const v = state.views, d = v.auto;
    if (!d) return;
    if (!d.approved) { viewsMsg("auto-msg", "Press Approve before publishing.", true); return; }
    if (v.autoPublishBusy) return;
    try {
      if (v.autoMetaDirty) { const ok = await autoMetaSave(true); if (!ok) return; }
      const cur = v.auto;
      if (!cur || !cur.approved) { viewsMsg("auto-msg", "Press Approve again before publishing.", true); return; }
      v.autoPublishBusy = true; v.autoPublishFails = 0;
      v.autoPublishToken = (v.autoPublishToken || 0) + 1;
      const token = v.autoPublishToken;
      v.autoPublishResult = null;
      $("auto-publish").disabled = true; $("auto-publish-msg").hidden = true; $("auto-publish-result").hidden = true;
      $("auto-publish-progress").hidden = false; setBar($("auto-publish-bar"), 0);
      const res = await autoPost("/api/auto/" + cur.id + "/publish", { privacy: $("auto-privacy").value, made_for_kids: $("auto-kids").checked });
      pollAutoPublish(res.job_id, cur.id, token);
    } catch (err) {
      v.autoPublishBusy = false;
      viewsMsg("auto-publish-msg", err.message, true);
      $("auto-publish").disabled = false; $("auto-publish-progress").hidden = true;
    }
  }
  function pollAutoPublish(jobId, sid, token) {
    const v = state.views;
    const tick = async () => {
      if (v.autoPublishToken !== token) return;
      try {
        const res = await fetch("/api/jobs/" + encodeURIComponent(jobId));
        const d = await res.json();
        if (!d.ok) throw new Error(d.error || "Could not check the upload.");
        v.autoPublishFails = 0;
        const job = d.job;
        setBar($("auto-publish-bar"), job.available_progress);
        const m = $("auto-publish-msg"); m.className = "msg"; showError(m, job.message || "");
        if (["completed", "failed", "cancelled"].includes(job.status)) {
          v.autoPublishBusy = false;
          if (job.status === "completed" && job.result && job.result.youtube) {
            const info = job.result.youtube;
            v.autoPublishResult = info;
            $("auto-publish-result").hidden = false;
            const a = $("auto-publish-link"); a.href = info.url || ""; a.textContent = "Open on YouTube: " + (info.url || "");
            showError(m, ""); $("auto-publish-progress").hidden = true;
            try {
              const sres = await (await fetch("/api/auto/" + sid)).json();
              if (sres.ok && v.auto && v.auto.id === sid) { v.auto = sres; renderAuto(); }
            } catch (e) { /* the upload still succeeded; the link above is valid */ }
          } else {
            viewsMsg("auto-publish-msg", job.error || "The upload did not finish.", true);
            $("auto-publish").disabled = false; $("auto-publish-progress").hidden = true;
          }
          return;
        }
      } catch (err) {
        if (v.autoPublishToken !== token) return;
        v.autoPublishFails += 1;
        if (v.autoPublishFails <= 4) {
          viewsMsg("auto-publish-msg", "Reconnecting to check the upload… (attempt " + (v.autoPublishFails + 1) + ")", false);
          setTimeout(tick, 1000 * Math.pow(2, v.autoPublishFails - 1));
          return;
        }
        v.autoPublishBusy = false;
        viewsMsg("auto-publish-msg", "Lost contact with the server. The upload may still finish on YouTube — check YouTube Studio before trying again.", true);
        $("auto-publish").disabled = false; $("auto-publish-progress").hidden = true;
        return;
      }
      if (v.autoPublishToken === token) setTimeout(tick, 800);
    };
    tick();
  }

  // ----- Originality meter (publish window)
  function origExtras() {
    return { own_edits: $("orig-edits").checked, own_text: $("orig-text").checked,
             series: $("orig-series").checked, comparison: $("orig-comparison").checked,
             comparison_note: $("orig-note").value.trim() };
  }
  function clipCameraForScore(clip) {
    const cam = (clip && clip.camera) || {};
    return { mode: cam.mode || state.settings.cameraMode || "track", zoom: cam.zoom || 1,
             cx: cam.cx == null ? null : cam.cx, cy: cam.cy == null ? null : cam.cy, keyframes: cam.keyframes || null };
  }
  function originalityPayload() {
    const t = state.publishing || {};
    const idx = state.publishing ? findPublishedClip(state.publishing) : -1;
    const clip = idx >= 0 ? state.clips[idx] : null;
    return { upload_id: t.uploadId || "", key: t.key || "", license: t.license || "",
             title: $("yt-publish-title-input").value.trim(), default_title: t.defaultTitle || "",
             description: $("yt-publish-desc-input").value.trim(), auto_description: t.autoDesc || "",
             series_id: t.seriesId || "", camera: clipCameraForScore(clip), extras: origExtras() };
  }
  async function refreshOriginality() {
    if (!$("orig-box") || !state.publishing) return null;
    const payload = originalityPayload();
    const seq = ++state.origSeq;
    $("orig-status").textContent = "Scoring what makes this clip yours…";
    try {
      const res = await fetch("/api/originality/score", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
      const d = await res.json();
      if (seq !== state.origSeq) return state.orig;         // a newer keystroke already started another check
      if (!d.ok) throw new Error(d.error || "Could not score originality.");
      state.orig = d; renderOriginality(d);
      return d;
    } catch (err) {
      if (seq === state.origSeq) $("orig-status").textContent = "Could not score originality: " + err.message;
      return state.orig;
    }
  }
  function scheduleOriginality() {
    clearTimeout(state.origTimer);
    state.origTimer = setTimeout(refreshOriginality, 280);
  }
  function renderOriginality(d) {
    const score = Number(d.score) || 0;
    const scoreEl = $("orig-score");
    scoreEl.textContent = `${score}/${d.max || 100}`;
    scoreEl.className = d.pass ? "pass" : "fail";
    setBar($("orig-bar"), score);
    $("orig-bar").setAttribute("aria-valuenow", String(score));
    $("orig-status").textContent = (d.message || "") + (d.required ? "" : " This source is not marked Creative Commons, so the meter is guidance only.");
    const list = $("orig-pillars"); list.replaceChildren();
    (d.pillars || []).forEach(p => {
      const li = document.createElement("li");
      li.append(el("strong", "", `${p.label}: ${p.points}/${p.max}`));
      li.append(el("span", "", p.detail || ""));
      list.append(li);
    });
    const go = $("yt-publish-go");
    if (go && !state.publishBusy) {
      const blocked = !!d.required && !d.pass;
      go.disabled = blocked;
      go.textContent = blocked ? "Reach 50/100 to upload" : "Upload to YouTube";
      go.title = blocked ? "Add your own voice, edits, text or a comparison until the score reaches 50." : "";
    }
  }

  function openPublish(idx) {
    const c = state.clips[idx];
    if (!c || !c.rendered) { msg("Render the clip first, then publish it.", true); return; }
    if (!state.youtube || !state.youtube.connected) {
      openSettings("youtube");
      ytMsg("Connect your YouTube channel first, then publish the clip.", true);
      return;
    }
    const yt = state.youtubeLink || {};
    const draft = state.publishDraft && state.publishDraft.video_id && state.publishDraft.video_id === yt.video_id ? state.publishDraft : null;
    // Track the upload by video + clip rank + file, never by the mutable array index alone.
    state.publishing = { idx, uploadId: state.upload && state.upload.upload_id, rank: c.rank,
                         filename: c.rendered.filename, title: c.title || "",
                         key: yt.video_id || "", license: yt.license === "creativeCommon" ? "creativeCommon" : "",
                         seriesId: draft ? draft.series_id || "" : "" };
    state.publishBusy = false;
    const sourceTitle = attribution().title || (state.youtubeLink && state.youtubeLink.title) || "";
    const baseTitle = c.title || (c.hook ? c.hook : `Clip ${c.rank}${sourceTitle ? " – " + sourceTitle : ""}`);
    const autoDesc = c.description || "";
    $("yt-publish-clip").textContent = `Clip ${c.rank} · ${Math.round(c.end - c.start)}s · ${c.rendered.filename}`;
    $("yt-publish-title-input").value = ((draft && draft.title) || baseTitle).slice(0, 100);
    $("yt-publish-desc-input").value = (draft && draft.description) || autoDesc;
    state.publishing.defaultTitle = baseTitle.slice(0, 100);
    state.publishing.autoDesc = autoDesc;
    $("yt-publish-privacy").value = "private";
    $("yt-publish-kids").checked = false;
    $("yt-publish-progress").hidden = true; setBar($("yt-publish-bar"), 0);
    $("yt-publish-result").hidden = true; $("yt-publish-link").textContent = "";
    showError($("yt-publish-msg"), "");
    // Reset the originality meter for this clip (series framing stays ticked when a series draft was applied).
    $("orig-edits").checked = false; $("orig-text").checked = false;
    $("orig-series").checked = !!state.publishing.seriesId;
    $("orig-comparison").checked = false; $("orig-note").value = "";
    $("orig-note-field").hidden = true;
    state.orig = null;
    const go = $("yt-publish-go"); go.disabled = true; go.textContent = "Upload to YouTube"; go.title = "";
    $("orig-score").textContent = "…"; $("orig-score").className = "";
    setBar($("orig-bar"), 0); $("orig-pillars").replaceChildren();
    openModal($("yt-publish-modal"), $("yt-publish-title-input"));
    refreshOriginality();
  }
  // Where is the clip being published right now? (matched by video, rank and rendered file)
  function findPublishedClip(target) {
    if (!target || !state.upload || state.upload.upload_id !== target.uploadId || !target.filename) return -1;
    let i = state.clips.findIndex(c => c.rank === target.rank && c.rendered && c.rendered.filename === target.filename);
    if (i < 0) i = state.clips.findIndex(c => c.rendered && c.rendered.filename === target.filename);
    return i;
  }
  function closePublish() {
    const modal = $("yt-publish-modal");
    if (modal.hidden) return;
    if (state.publishBusy) {
      showError($("yt-publish-msg"), "Upload in progress. Keep this window open until it finishes.");
      return;
    }
    modal.hidden = true; state.publishing = null;
    restoreModalFocus();
  }
  async function publishToYouTube() {
    const target = state.publishing;
    if (!target || state.publishBusy) return;
    const idx = findPublishedClip(target), c = idx >= 0 ? state.clips[idx] : null;
    if (!c || !c.rendered) { showError($("yt-publish-msg"), "That rendered clip is no longer available. Close this window and render it again."); return; }
    const title = $("yt-publish-title-input").value.trim();
    const description = $("yt-publish-desc-input").value.trim();
    const creator = attribution().creator;
    if (!title) { showError($("yt-publish-msg"), "Please enter a YouTube title."); return; }
    if (!description) { showError($("yt-publish-msg"), "Keep the generated description, which credits the creator."); return; }
    if (!creator || !description.toLowerCase().includes(creator.toLowerCase())) {
      showError($("yt-publish-msg"), "The description must keep the original creator's name. Keep the generated credit text.");
      return;
    }
    if (!description.toLowerCase().includes("disclaimer")) {
      showError($("yt-publish-msg"), "The description must keep the disclaimer. Keep the generated description.");
      return;
    }
    // Final originality check before spending a YouTube upload quota: the server
    // enforces the same 50/100 gate for Creative Commons sources.
    const orig = await refreshOriginality();
    if (orig && orig.required && !orig.pass) {
      showError($("yt-publish-msg"), orig.message || "Originality must reach 50/100 before a Creative Commons clip can be uploaded.");
      return;
    }
    const go = $("yt-publish-go"); go.disabled = true; go.textContent = "Uploading…";
    state.publishBusy = true;
    showError($("yt-publish-msg"), ""); $("yt-publish-progress").hidden = false; setBar($("yt-publish-bar"), 0);
    const payload = originalityPayload();
    try {
      const res = await fetch("/api/youtube/upload", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ upload_id: target.uploadId, filename: target.filename,
          title, description, creator, privacy: $("yt-publish-privacy").value,
          made_for_kids: $("yt-publish-kids").checked,
          key: payload.key, license: payload.license, series_id: payload.series_id,
          default_title: payload.default_title, auto_description: payload.auto_description,
          camera: payload.camera, extras: payload.extras }) });
      const d = await res.json();
      if (!d.ok) throw new Error(d.error);
      trackJob(d.job_id);
      pollPublish(d.job_id, target);
    } catch (err) {
      state.publishBusy = false;
      showError($("yt-publish-msg"), err.message);
      go.disabled = false; go.textContent = "Upload to YouTube";
    }
  }
  function pollPublish(jobId, target) {
    let fails = 0;
    const tick = async () => {
      try {
        const d = await (await fetch("/api/jobs/" + jobId)).json();
        if (!d.ok) throw new Error(d.error);
        fails = 0;
        const job = d.job;
        setBar($("yt-publish-bar"), job.available_progress);
        $("yt-publish-msg").className = "msg";
        showError($("yt-publish-msg"), job.message || "");
        if (["completed", "failed", "cancelled"].includes(job.status)) {
          untrackJob(jobId);
          state.publishBusy = false;
          const go = $("yt-publish-go"); go.disabled = false; go.textContent = "Upload to YouTube";
          if (job.status === "completed" && job.result.youtube) {
            const info = job.result.youtube;
            const i = findPublishedClip(target);
            if (i >= 0) { state.clips[i].youtube = info; saveActiveSet(); refreshCard(i); }
            $("yt-publish-result").hidden = false;
            const a = $("yt-publish-link"); a.href = info.url; a.textContent = "Open on YouTube: " + info.url;
            showError($("yt-publish-msg"), "");
            $("yt-publish-progress").hidden = true;
          } else {
            showError($("yt-publish-msg"), job.error || "The upload did not finish.");
          }
          return;
        }
      } catch (err) {
        // A single dropped poll must not leave the window stuck on "Uploading…": retry with backoff first.
        fails += 1;
        if (fails <= 4) {
          showError($("yt-publish-msg"), `Reconnecting to check the upload… (attempt ${fails + 1})`);
          setTimeout(tick, 1000 * Math.pow(2, fails - 1));
          return;
        }
        state.publishBusy = false;
        const go = $("yt-publish-go"); go.disabled = false; go.textContent = "Upload to YouTube";
        showError($("yt-publish-msg"), "Lost contact with the server. The upload may still finish on YouTube — check YouTube Studio before trying again.");
        return;
      }
      setTimeout(tick, 800);
    };
    tick();
  }

  /* ---------- summary + start button ---------- */
  function missingItems() {
    const miss = [];
    if (!state.ffmpegOk) miss.push("FFmpeg installed (see the red banner)");
    if (!state.upload) miss.push("a video (upload or YouTube download)");
    if (!state.format) miss.push("a format");
    if (!attribution().creator) miss.push("the original creator name");
    if (!attribution().permission) miss.push("the permission checkbox");
    return miss;
  }
  function updateRail() {
    const done = [!!state.upload, !!state.format, !!(state.upload && state.format), !$("results-section").hidden];
    const current = done.findIndex(d => !d);
    for (let i = 1; i <= 4; i++) {
      const li = $("rail-" + i);
      li.classList.toggle("done", done[i - 1]); li.classList.toggle("active", i - 1 === current);
    }
  }

  function renderSummary() {
    updateRail();
    const src = state.upload ? `Uploaded file – ${state.upload.original_name}`
      : state.source ? `YouTube link (${state.source.id}) – ready to download` : "not added yet";
    document.querySelector('[data-k="source"] b').textContent = src;
    document.querySelector('[data-k="format"] b').textContent = state.format ? FORMAT_LABEL[state.format] : "not selected yet";
    document.querySelector('[data-k="config"] b').textContent =
      `${clipCount()} clips, ${state.settings.min}–${state.settings.max}s each, ${state.settings.quality}p max`
      + (state.format === "vertical" ? `, ${state.settings.reframe ? "crop to fill" : (state.settings.padStyle === "black" ? "black background" : "blurred background")}` : "");
    const a = attribution();
    document.querySelector('[data-k="credit"] b').textContent = a.creator ? `Credit to ${a.creator}` : "creator name needed";
    const miss = missingItems();

    const fetchBtn = $("yt-fetch-btn");
    if (fetchBtn) {
      const canFetch = !!state.youtubeLink && !!a.creator && !!a.permission &&
                       state.ffmpegOk && !state.running && !state.rendering;
      fetchBtn.disabled = !canFetch;
      $("yt-fetch-hint").textContent = !state.youtubeLink ? "Paste a YouTube link above first."
        : !a.creator ? "Add the original creator name below."
        : !a.permission ? "Tick the permission checkbox below."
        : !state.ffmpegOk ? "FFmpeg is not available."
        : state.running ? "Working…"
        : "Uses the format and settings on this page.";
    }

    $("find-btn").disabled = miss.length > 0 || state.running || state.rendering || state.generating || state.gettingMore;
    $("find-hint").textContent = state.gettingMore ? "Finding more clips…"
      : state.generating ? "Creating the other clip type…"
      : state.running ? "Processing…"
      : miss.length ? "Still needed: " + miss.join(", ") + "."
      : state.upload && state.upload.analysis && $("results-section").hidden
        ? "Saved analysis found — use “Create clips from saved analysis” above, or click here to analyse from scratch."
        : "Everything is ready. Click to start.";
    renderActionBar();
    updateResultFormatUI();
    updateSavedAnalysisUI();
  }

  /* always-visible summary bar: shows the current choices and one clear action */
  function renderActionBar() {
    const bar = $("action-bar");
    if (!bar) return;
    const up = state.upload, a = attribution(), miss = missingItems();
    $("action-source").textContent = up ? (up.original_name || "Video")
      : state.youtubeLink ? `YouTube link (${state.youtubeLink.video_id})` : "No video yet";
    const bits = [];
    bits.push(state.format ? FORMAT_LABEL[state.format] : "no format yet");
    bits.push(`${clipCount()} clip${clipCount() === 1 ? "" : "s"}`, `${state.settings.min}–${state.settings.max}s`, `${state.settings.quality}p`);
    if (a.creator) bits.push(`Credit: ${a.creator}`);
    // Show only the single next step so the summary line never gets cut off.
    let next = "", label = "Find Best Clips";
    if (!state.ffmpegOk) { next = "fix FFmpeg setup"; label = "Check setup"; }
    else if (!state.upload) {
      next = state.youtubeLink ? "download the YouTube video" : "add a video";
      label = "Add a video";
    } else if (!state.format) { next = "choose a format"; label = "Choose a format"; }
    else if (!a.creator) { next = "add the creator's name"; label = "Add creator credit"; }
    else if (!a.permission) { next = "confirm you have permission"; label = "Confirm permission"; }
    const shortConfig = `${clipCount()} clip${clipCount() === 1 ? "" : "s"} · ${state.settings.min}–${state.settings.max}s · ${state.settings.quality}p`;
    $("action-meta").textContent = miss.length ? `Next: ${next} · ${shortConfig}` : bits.join(" · ");
    const busy = state.running || state.rendering || state.generating || state.gettingMore;
    const btn = $("action-find-btn");
    btn.disabled = busy;
    btn.textContent = busy ? "Working…" : label;
    btn.title = miss.length ? "Takes you to the next step: " + next : "Find the best moments and suggest clips";
    bar.classList.toggle("ready", !miss.length);
  }

  function actionFind() {
    if (state.running || state.rendering || state.generating || state.gettingMore) return;
    const miss = missingItems();
    if (!miss.length) { startJob(); return; }
    if (!state.ffmpegOk) {
      $("sys-banner").scrollIntoView({ behavior: "smooth", block: "center" });
      return;
    }
    if (!state.upload) {
      if (state.youtubeLink) {
        $("yt-note").scrollIntoView({ behavior: "smooth", block: "center" });
        showError($("yt-fetch-msg"), miss.join(", ").replace(/^a /, "A ") + " is still needed before downloading.");
        $("yt-fetch-btn").focus();
      } else {
        $("start").scrollIntoView({ behavior: "smooth", block: "center" });
        showError($("upload-msg"), "Add a video first — upload a file or paste a YouTube link.");
        $("dropzone").focus();
      }
      return;
    }
    if (!state.format) {
      $("format").scrollIntoView({ behavior: "smooth", block: "center" });
      document.querySelector(".format").focus();
      return;
    }
    if (!attribution().creator) {
      $("attr-creator").scrollIntoView({ behavior: "smooth", block: "center" });
      $("attr-creator").focus();
      return;
    }
    $("attr-permission").scrollIntoView({ behavior: "smooth", block: "center" });
    $("attr-permission").focus();
  }

  /* ---------- YouTube link ---------- */
  async function pasteLink() {
    const url = $("yt-url").value.trim();
    const previousId = state.youtubeLink && state.youtubeLink.video_id;
    showError($("yt-error"), "");
    showError($("yt-fetch-msg"), "");
    state.youtubeLink = null; state.source = null;
    $("yt-note").hidden = true;
    $("paste-btn").disabled = true; $("paste-btn").textContent = "Checking…";
    try {
      const res = await fetch("/api/youtube/parse", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url }) });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "Invalid link.");
      const v = data.video;
      if (v.video_id !== previousId) {
        // A different video needs its own credit details and a fresh permission tick.
        state.edited = { creator: false, title: false, url: false };
        $("attr-permission").checked = false;
      }
      // Only one source is active at a time: a pasted link replaces an uploaded file.
      if (state.upload) {
        state.upload = null;
        clearClipState();
        hideFilePreview();
        showError($("upload-msg"), "");
        try { localStorage.removeItem("clipforge_last_upload"); } catch (e) {}
        updateSavedAnalysisUI(); refreshRecentActive();
      }
      state.youtubeLink = v; state.source = { type: "youtube", id: v.video_id };
      $("yt-thumb").src = v.thumbnail;
      $("yt-title").textContent = v.title || "YouTube video (" + v.video_id + ")";
      $("yt-channel").textContent = v.channel ? "by " + v.channel : (v.metadata_available ? "" : "Title unavailable (offline or private video)");
      $("yt-embed").src = v.embed_url;
      $("yt-preview").hidden = false;
      $("yt-note").hidden = false;
      fillAttributionFromYouTube(v);
    } catch (err) {
      showError($("yt-error"), err.message);
    } finally {
      $("paste-btn").disabled = false; $("paste-btn").textContent = "Paste Link";
      renderSummary();
    }
  }

  /* ---------- upload ---------- */
  // Drop everything that belongs to the previous video's clips and previews.
  function clearClipState() {
    state.sets = { vertical: null, landscape: null };
    state.clips = []; state.shown = []; state.selected = new Set();
    $("results-section").hidden = true;
    $("render-status").hidden = true;
    msg("");
    showError($("saved-clips-msg"), "");
  }
  function hideFilePreview() {
    const vid = $("file-video");
    $("file-preview").hidden = true;
    vid.pause(); vid.removeAttribute("src"); vid.load();
  }
  function hideYoutubePreview() {
    state.youtubeLink = null; state.source = null;
    $("yt-preview").hidden = true;
    $("yt-embed").src = "about:blank";
    $("yt-note").hidden = true;
  }

  function showUploadInfo(up, opts) {
    const v = up.video || {};
    const changed = !state.upload || state.upload.upload_id !== up.upload_id;
    const keepAttr = !!(opts && opts.keepAttribution);   // a YouTube download keeps the credit just confirmed
    state.upload = up;
    try { localStorage.setItem("clipforge_last_upload", up.upload_id); } catch (e) {}
    if (changed) {
      clearClipState();
      hideYoutubePreview();
      if (!keepAttr) resetAttribution();
    }
    $("file-video").src = up.preview_url;
    $("file-name").textContent = up.original_name || "Video";
    $("file-size").textContent = up.size_bytes ? humanSize(up.size_bytes) : "";
    $("file-meta").textContent = v.width
      ? `${fmtTime(v.duration || 0)} · ${v.width}×${v.height} · ${v.fps} fps · ${v.has_audio ? "has audio" : "NO AUDIO TRACK"}`
      : "";
    $("file-preview").hidden = false;
    $("yt-note").hidden = true;
    $("upload-msg").className = "msg";
    showError($("upload-msg"), "");
    showError($("yt-fetch-msg"), "");
    if (v.has_audio === false) {
      $("upload-msg").className = "msg error";
      showError($("upload-msg"), "Warning: this video has no audio track, so speech analysis will not work.");
    }
    renderSummary();
    refreshRecentActive();
    updateSavedAnalysisUI();
  }

  /* ---------- recent videos saved on disk ---------- */
  function fmtDate(ts) {
    const d = new Date((Number(ts) || 0) * 1000);
    if (!Number.isFinite(d.getTime()) || d.getTime() <= 0) return "";
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric" }) + " " +
           d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  }

  function buildRecentItem(up) {
    const li = el("li", "recent-item");
    li.dataset.uploadId = up.upload_id;
    const main = el("div", "recent-main");
    const name = el("strong", "", up.original_name || "Video");
    name.title = up.original_name || "Video";
    main.append(name);
    const v = up.video || {};
    const parts = [];
    if (v.duration) parts.push(fmtTime(v.duration));
    if (v.width && v.height) parts.push(`${v.width}×${v.height}`);
    if (up.size_bytes) parts.push(humanSize(up.size_bytes));
    if (up.uploaded_at) parts.push(fmtDate(up.uploaded_at));
    main.append(el("span", "recent-meta", parts.join(" · ")));
    const badges = el("span", "recent-badges");
    if (up.source === "youtube") badges.append(el("span", "chip youtube", "YouTube"));
    if (up.license === "creativeCommon") badges.append(el("span", "chip cc", "Creative Commons"));
    if (up.analysis) badges.append(el("span", "chip saved", "Saved analysis"));
    if (up.rendered_clips) badges.append(el("span", "chip", `${up.rendered_clips} rendered`));
    if (up.creator) badges.append(el("span", "chip", `Credit: ${up.creator}`));
    if (badges.childNodes.length) main.append(badges);
    const actions = el("div", "recent-actions");
    const pick = el("button", "btn small primary", "Clip this again");
    pick.type = "button"; pick.dataset.pick = "1";
    pick.addEventListener("click", (e) => { e.stopPropagation(); selectRecentVideo(up); });
    actions.append(pick);
    li.append(main, actions);
    li.addEventListener("click", () => selectRecentVideo(up));
    return li;
  }

  function refreshRecentActive() {
    document.querySelectorAll("#recent-list .recent-item").forEach((li) => {
      const active = !!(state.upload && li.dataset.uploadId === state.upload.upload_id);
      li.classList.toggle("active", active);
      const b = li.querySelector("button[data-pick]");
      if (b) { b.textContent = active ? "Selected" : "Clip this again"; b.disabled = active; }
    });
  }

  function applyRecentAttribution(up) {
    state.edited = { creator: false, title: false, url: false };
    $("attr-creator").value = up.creator || "";
    $("attr-title").value = up.title || (up.source === "youtube" ? (up.original_name || "") : "");
    $("attr-url").value = up.source_url || "";
    // Keep the Creative Commons marker saved with this source (it is what gives the
    // description its licence wording); permission is never remembered.
    $("attr-license").value = up.license === "creativeCommon" ? "creativeCommon" : "";
    $("attr-permission").checked = false;      // permission is never remembered for another video
    updateLicenseUI();
    refreshDescription();
  }

  function selectRecentVideo(up) {
    if (state.running || state.rendering || state.generating || state.gettingMore) {
      showError($("upload-msg"), "Wait for the current job to finish before switching video."); return;
    }
    if (state.upload && state.upload.upload_id === up.upload_id) { refreshRecentActive(); return; }
    showUploadInfo(up);                       // clears the previous video's clips, link and credit
    applyRecentAttribution(up);               // then fills in this video's saved credit (permission stays unticked)
    hydrateSavedSet(up.upload_id);
    $("upload-msg").className = "msg ok";
    showError($("upload-msg"), `Selected “${up.original_name || "video"}” from this computer.`);
    updateSavedAnalysisUI();
    $("file-preview").scrollIntoView({ behavior: "smooth", block: "center" });
  }

  async function loadRecentVideos() {
    const wrap = $("recent-videos"), list = $("recent-list");
    if (!wrap || !list) return;
    try {
      const data = await (await fetch("/api/uploads")).json();
      if (!data.ok) throw new Error(data.error || "Could not read saved videos.");
      const items = data.uploads || [];
      list.innerHTML = "";
      items.forEach((up) => list.append(buildRecentItem(up)));
      wrap.hidden = !items.length;
      if (!state.upload && items.length) {
        let last = null;
        try { last = localStorage.getItem("clipforge_last_upload"); } catch (e) {}
        const up = (last && items.find((x) => x.upload_id === last)) || items[0];
        if (up) {
          showUploadInfo(up);
          applyRecentAttribution(up);
          hydrateSavedSet(up.upload_id);
          updateSavedAnalysisUI();
        }
      }
      refreshRecentActive();
    } catch (e) {
      wrap.hidden = true;
    }
  }

  function updateSavedAnalysisUI() {
    const box = $("saved-analysis");
    if (!box) return;
    const up = state.upload;
    const summary = up && up.analysis;
    box.hidden = !summary;
    if (!summary) return;
    const btn = $("saved-clips-btn"), hint = $("saved-clips-hint");
    const busy = state.running || state.rendering || state.generating || state.gettingMore;
    const a = attribution();
    btn.disabled = busy;
    if (busy) hint.textContent = "Working…";
    else if (!state.format) hint.textContent = "Pick a format in Step 2 first (short or landscape).";
    else if (!a.creator) hint.textContent = "Add the original creator name below.";
    else if (!a.permission) hint.textContent = "Tick the permission checkbox below.";
    else {
      const secs = Math.round(summary.duration || (up.video && up.video.duration) || 0);
      hint.textContent = `${secs}s analysed · ${summary.language || "language detected"} · ${summary.words || 0} words. No re-transcription.`;
    }
  }

  function renderSavedResults(data) {
    $("results-section").hidden = false;
    const s = state.upload.analysis || {};
    const ai = data.ai || {};
    const aiText = ai.used ? `viral AI: ${ai.model} (${ai.reviewed} reviewed)` : "viral AI not configured";
    $("score-chip").textContent = ai.used ? "AI Viral Potential" : "AI Estimated Highlight";
    $("score-note-text").textContent = ai.used
      ? "These scores blend an AI virality estimate with local speech and audio analysis of this video. They are not real viewer statistics, and they only compare moments within this video."
      : "These scores come from speech and audio analysis of this video. They are not real viewer statistics, and they only compare moments within this video.";
    $("analysis-summary").textContent =
      `Language: ${s.language || "unknown"} · ${s.words || 0} words in ${s.sentences || 0} sentences · saved on this computer · ${aiText}`;
    const w = data.weights || {};
    $("weights-text").textContent = "Local score = " + Object.entries(w).map(([k, v]) => `${k} ${Math.round(v * 100)}%`).join(" + ") +
      ". Clips start and end on sentence boundaries (with a short lead-in), stay inside your chosen duration range, never overlap, and are spread about a minute apart when possible. Repeated content is skipped. " +
      "These are estimates, not real viewer statistics.";
    $("result-video").src = state.upload.preview_url;
    showCandidateSet(data);
    $("results-section").scrollIntoView({ behavior: "smooth" });
  }

  async function startFromSavedAnalysis() {
    const up = state.upload;
    if (!up || !up.analysis) return;
    if (state.running || state.rendering || state.generating || state.gettingMore) return;
    if (!state.format) {
      state.format = "vertical";
      document.querySelectorAll(".format").forEach((c) => c.classList.toggle("selected", c.dataset.format === "vertical"));
      applyPresetDurations(); saveSettings(); renderSettings();
    }
    const a = attribution();
    if (!a.creator) {
      showError($("saved-clips-msg"), "Add the original creator name so every clip can credit them.");
      $("attr-creator").scrollIntoView({ behavior: "smooth", block: "center" }); $("attr-creator").focus(); return;
    }
    if (!a.permission) {
      showError($("saved-clips-msg"), "Please confirm that you own this video or have permission to clip it.");
      $("attr-permission").scrollIntoView({ behavior: "smooth", block: "center" }); $("attr-permission").focus(); return;
    }
    showError($("saved-clips-msg"), "");
    state.generating = true; renderSummary(); updateSavedAnalysisUI(); updateBulk();
    try {
      const res = await fetch(`/api/analysis/${up.upload_id}/rerank`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ format: state.format, settings: apiSettings(), attribution: a, exclude: [] }) });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "Could not create clips from the saved analysis.");
      if (!data.candidates || !data.candidates.length) {
        msg("No clips fit the current duration settings. Try a wider duration range or fewer clips, then press the button again.", true);
        return;
      }
      renderSavedResults(data);
    } catch (err) {
      showError($("saved-clips-msg"), err.message);
    } finally {
      state.generating = false; renderSummary(); updateSavedAnalysisUI();
      drawAll(); updateBulk();          // cards were built while "generating" was true
    }
  }

  function uploadFile(file) {
    const msg = $("upload-msg"), bar = $("upload-bar"), wrap = $("upload-progress");
    msg.className = "msg"; showError(msg, "");
    const exts = (document.body.dataset.exts || "").split(","), maxMb = Number(document.body.dataset.maxMb) || 2048;
    const ext = "." + file.name.split(".").pop().toLowerCase();
    if (exts.length && !exts.includes(ext)) { msg.className = "msg error"; showError(msg, `"${ext}" files are not supported. Allowed: ${exts.join(" ")}`); return; }
    if (file.size > maxMb * 1024 * 1024) { msg.className = "msg error"; showError(msg, `This file is ${humanSize(file.size)}. The maximum is ${maxMb} MB.`); return; }
    const form = new FormData(); form.append("video", file);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/upload");
    wrap.hidden = false; setBar(bar, 0);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) setBar(bar, e.loaded / e.total);
      if (e.lengthComputable && e.loaded === e.total) { msg.className = "msg"; showError(msg, "Verifying the video…"); }
    };
    xhr.onerror = () => { wrap.hidden = true; msg.className = "msg error"; showError(msg, "Upload failed. Is the server still running?"); };
    xhr.onload = () => {
      wrap.hidden = true;
      let data = {};
      try { data = JSON.parse(xhr.responseText); } catch (e) {}
      if (xhr.status !== 200 || !data.ok) {
        msg.className = "msg error"; showError(msg, data.error || "Upload failed (status " + xhr.status + ").");
        return;
      }
      showError(msg, "");
      showUploadInfo(data.upload);
      loadRecentVideos();
    };
    xhr.send(form);
  }

  /* ---------- processing job ---------- */
  const ICONS = { pending: "", running: "", done: "✓", failed: "✕", cancelled: "–", unavailable: "🔒" };

  const JOB_IDS = { msg: "job-message", bar: "overall-bar", label: "overall-label", list: "stage-list", err: "job-error" };
  const RENDER_IDS = { msg: "render-message", bar: "render-bar", label: "render-label", list: "render-stages", err: "render-error" };

  function renderJob(job, ids) {
    $(ids.msg).textContent = job.message;
    setBar($(ids.bar), job.available_progress);
    const pct = Math.round((job.available_progress || 0) * 100);
    let label;
    if (job.status === "queued") label = "Waiting for another job to finish…";
    else if (job.status === "completed") label = "Finished";
    else if (job.status === "running") {
      label = `Progress: ${pct}%` + (job.eta_seconds ? ` · about ${fmtTime(job.eta_seconds)} left` : "");
    } else label = `Progress: ${pct}%`;
    $(ids.label).textContent = label;
    const list = $(ids.list); list.innerHTML = "";
    job.stages.forEach((st, i) => {
      const li = document.createElement("li"); li.className = "stage " + st.status;
      const ico = document.createElement("div"); ico.className = "ico"; ico.textContent = ICONS[st.status] || (i + 1);
      const body = document.createElement("div");
      const top = document.createElement("div"); top.className = "top";
      const name = document.createElement("span"); name.textContent = st.label;
      const detail = document.createElement("span"); detail.className = "detail"; detail.textContent = st.detail;
      top.append(name, detail); body.append(top);
      if (st.available && st.status !== "pending") {
        const p = document.createElement("div"); p.className = "progress";
        const b = document.createElement("div");
        b.setAttribute("role", "progressbar"); b.setAttribute("aria-label", st.label + " progress");
        b.setAttribute("aria-valuemin", "0"); b.setAttribute("aria-valuemax", "100");
        setBar(b, st.progress); p.append(b); body.append(p);
      }
      li.append(ico, body); list.append(li);
    });
    showError($(ids.err), job.error ? "Error: " + job.error : "");
  }

  function apiSettings() {
    const vertical = state.format === "vertical";
    return Object.assign({}, state.settings, {
      count: clipCount(), ai_pick: state.settings.aiPick !== false,
      reframe: vertical ? state.settings.reframe : true,       // the background layout is a short-video option
      padStyle: vertical ? state.settings.padStyle : "blur",
    });
  }

  function pollJob(jobId, ids, onTick, onDone) {
    const tick = async () => {
      try {
        const data = await (await fetch("/api/jobs/" + jobId)).json();
        if (!data.ok) throw new Error(data.error);
        renderJob(data.job, ids);
        if (onTick) onTick(data.job);
        if (["completed", "failed", "cancelled"].includes(data.job.status)) { untrackJob(jobId); onDone(data.job); return; }
      } catch (err) {
        // Keep the job tracked: the active-job watcher will pick up its result once the server answers again.
        showError($(ids.err), "Lost contact with the server: " + err.message); onDone(null); return;
      }
      state.jobTimer = setTimeout(tick, 800);
    };
    tick();
  }

  function finishJob() { state.running = false; hideCancel("cancel-job-btn"); renderSummary(); refreshActiveJobs(); }
  function showCancel(btnId, jobId) {
    const b = $(btnId); b.hidden = false; b.disabled = false; b.textContent = "Cancel"; b.dataset.job = jobId;
    refreshActiveJobs();                     // show the persistent card immediately
  }
  function hideCancel(btnId) { $(btnId).hidden = true; }
  async function cancelJob(btnId) {
    const b = $(btnId); b.disabled = true; b.textContent = "Cancelling…";
    try { await fetch(`/api/jobs/${b.dataset.job}/cancel`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }); } catch (e) { /* polling will show the result */ }
    refreshActiveJobs();
  }

  /* ---------- persistent active-job card (also finds a job after a reload) ---------- */
  const KIND_LABEL = { analysis: "Finding clips", render: "Rendering clips",
                       download: "Downloading from YouTube", publish: "Publishing to YouTube" };
  let activeJobId = null, cancellingJobId = null, activeFetching = false;

  function scheduleActiveRefresh(ms) {
    clearTimeout(state.activeTimer);
    state.activeTimer = setTimeout(refreshActiveJobs, ms);
  }

  function renderActiveJob(items) {
    const box = $("active-job"), primary = items.find(j => j.status === "running") || items[0];
    if (!primary) {
      box.hidden = true; activeJobId = null; cancellingJobId = null;
      document.body.classList.remove("job-active");
      return;
    }
    activeJobId = primary.id;
    const label = KIND_LABEL[primary.kind] || "Job";
    $("active-job-title").textContent = items.length > 1 ? `${items.length} jobs active · ${label}` : label;
    const text = primary.message === "Waiting to start..." ? "Starting…" : (primary.message || "Working…");
    if ($("active-job-msg").textContent !== text) $("active-job-msg").textContent = text;
    const pct = Math.round((primary.available_progress || 0) * 100);
    $("active-job-pct").textContent = primary.status === "queued"
      ? ""
      : primary.eta_seconds ? `${pct}% · ~${fmtTime(primary.eta_seconds)}` : pct + "%";
    const cancel = $("active-job-cancel"), busy = primary.id === cancellingJobId;
    cancel.hidden = primary.cancellable === false;
    cancel.disabled = busy;
    cancel.textContent = busy ? "Cancelling…" : "Cancel";
    cancel.title = `Cancel ${label.toLowerCase()}`;
    box.hidden = false;
    document.body.classList.add("job-active");
  }

  async function refreshActiveJobs() {
    if (activeFetching) return;
    activeFetching = true;
    let items;
    try {
      const data = await (await fetch("/api/jobs/active")).json();
      if (!data.ok) throw new Error(data.error || "Could not check running jobs.");
      items = data.jobs || [];
    } catch (e) {
      scheduleActiveRefresh(5000);       // keep the card as it is, retry quietly
      return;
    } finally {
      activeFetching = false;
    }
    renderActiveJob(items);
    scheduleActiveRefresh(items.length ? 1500 : 8000);
    resolvePendingJobs();                // jobs whose POST response never reached this page before a reload
    // Pick up jobs this browser started (even before a reload) that have just finished.
    const activeIds = new Set(items.map(j => j.id));
    const pending = trackedJobs.filter(id => !activeIds.has(id));
    for (const id of pending) {
      try {
        const res = await fetch("/api/jobs/" + id);
        const d = await res.json();
        if (!d.ok) { untrackJob(id); continue; }        // forgotten by the server: nothing to recover
        if (!["completed", "failed", "cancelled"].includes(d.job.status)) continue;   // still queued/running
        untrackJob(id);
        handleBackgroundFinished(d.job);
      } catch (e) { /* offline for a moment: try again on the next refresh */ }
    }
  }

  // A job that finished while this page was reloaded (or was not being polled) delivers its result here.
  async function handleBackgroundFinished(job) {
    if (!job) return;
    const result = job.result || {};
    if (job.kind === "download" && result.upload) {
      showUploadInfo(result.upload, { keepAttribution: true });
      loadRecentVideos();
      if (job.status === "completed" && Array.isArray(result.candidates)) renderResults(result);
      return;
    }
    if (job.kind === "analysis") {
      if (job.status === "completed" && state.upload && state.upload.upload_id === job.upload_id
          && Array.isArray(result.candidates) && $("results-section").hidden) {
        renderResults(result);
      }
      loadRecentVideos();
      return;
    }
    if (job.kind === "render") {
      const rendered = result.rendered || [];
      if (!applyRenderedResults(job.upload_id, rendered)) pendingRenders[job.upload_id] = rendered;
      loadRecentVideos();                          // refresh the "N rendered" badges
      if (job.status === "failed") showError($("render-error"), job.error || "The render did not finish.");
    }
  }

  async function cancelActiveJob() {
    if (!activeJobId) return;
    cancellingJobId = activeJobId;
    const btn = $("active-job-cancel");
    btn.disabled = true; btn.textContent = "Cancelling…";
    try {
      const res = await fetch(`/api/jobs/${activeJobId}/cancel`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      const data = await res.json();
      if (!data.ok) cancellingJobId = null;       // already finished; the next check hides the card
    } catch (e) { cancellingJobId = null; }
    refreshActiveJobs();
  }

  function startActiveJobWatch() {
    $("active-job-cancel").addEventListener("click", cancelActiveJob);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshActiveJobs(); });
    window.addEventListener("focus", refreshActiveJobs);
    refreshActiveJobs();
  }

  async function startJob() {
    state.running = true; renderSummary();
    $("progress-section").hidden = false; $("results-section").hidden = true; showError($("job-error"), ""); updateRail();
    $("job-message").textContent = "Starting…";
    $("progress-section").scrollIntoView({ behavior: "smooth" });
    const token = beginPendingJob("analysis", state.upload.upload_id);
    try {
      const res = await fetch("/api/jobs", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ upload_id: state.upload.upload_id, format: state.format,
                               settings: apiSettings(), attribution: attribution(), client_token: token }) });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error);
      finishPendingJob(token);
      clearTimeout(state.jobTimer); showCancel("cancel-job-btn", data.job_id); trackJob(data.job_id);
      pollJob(data.job_id, JOB_IDS, null, (job) => {
        finishJob();
        if (job && job.status === "completed") renderResults(job.result);
      });
    } catch (err) { finishPendingJob(token); showError($("job-error"), err.message); finishJob(); }
  }

  async function startYoutubeJob() {
    const a = attribution();
    showError($("yt-fetch-msg"), "");
    if (!state.youtubeLink) { showError($("yt-fetch-msg"), "Paste a YouTube link first."); return; }
    if (!a.creator) {
      showError($("yt-fetch-msg"), "Add the original creator name below so every clip can credit them.");
      $("attr-creator").scrollIntoView({ behavior: "smooth", block: "center" }); $("attr-creator").focus();
      return;
    }
    if (!a.permission) {
      showError($("yt-fetch-msg"), "Please confirm that you own this video or have permission to clip it.");
      $("attr-permission").scrollIntoView({ behavior: "smooth", block: "center" }); $("attr-permission").focus();
      return;
    }
    if (!state.ffmpegOk) { showError($("yt-fetch-msg"), "FFmpeg is not available. See the red banner."); return; }

    if (!state.format) {
      state.format = "vertical";
      document.querySelectorAll(".format").forEach(c => c.classList.toggle("selected", c.dataset.format === "vertical"));
      applyPresetDurations(); saveSettings(); renderSettings();
    }

    state.running = true; renderSummary();
    $("progress-section").hidden = false; $("results-section").hidden = true;
    showError($("job-error"), ""); updateRail();
    $("job-message").textContent = "Starting the YouTube download…";
    $("progress-section").scrollIntoView({ behavior: "smooth" });
    const token = beginPendingJob("download", "");
    try {
      const res = await fetch("/api/youtube/fetch", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: state.youtubeLink.url, format: state.format,
                               settings: apiSettings(), attribution: a, client_token: token }) });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error);
      finishPendingJob(token);
      clearTimeout(state.jobTimer); showCancel("cancel-job-btn", data.job_id); trackJob(data.job_id);
      pollJob(data.job_id, JOB_IDS, null, (job) => {
        finishJob();
        if (job && job.result && job.result.upload) { showUploadInfo(job.result.upload, { keepAttribution: true }); loadRecentVideos(); }
        if (job && job.status === "completed") renderResults(job.result);
        else if (job && job.status === "failed") showError($("yt-fetch-msg"), job.error || "The download did not finish.");
        else if (job && job.status === "cancelled") showError($("yt-fetch-msg"), "Download cancelled. Nothing was added.");
      });
    } catch (err) { finishPendingJob(token); showError($("yt-fetch-msg"), err.message); finishJob(); }
  }

  /* ---------- results ---------- */
  const PARTS = [["speech", "Speech"], ["opening", "Opening"], ["moment", "Moment"], ["audio", "Audio"], ["completeness", "Complete"]];

  function el(tag, cls, text) {
    const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e;
  }
  function msg(text, kind) { const m = $("results-msg"); m.className = "msg" + (kind === true || kind === "error" ? " error" : kind ? " " + kind : ""); showError(m, text); }

  function cameraForRender(c) {
    const cam = c.camera || {};
    return { mode: cam.mode || null, zoom: cam.zoom || 1, cx: cam.cx == null ? null : cam.cx,
             cy: cam.cy == null ? null : cam.cy, keyframes: cam.keyframes || null };
  }
  function cameraEdited(c) {
    const cam = c.camera || {};
    return (cam.zoom || 1) > 1.001 || cam.cx != null || cam.cy != null
      || ["fixed", "manual", "stack"].includes(cam.mode)
      || !!(cam.keyframes && cam.keyframes.length);
  }
  function cameraSummary(c) {
    const cam = c.camera || {}, parts = [];
    if ((cam.zoom || 1) > 1.001) parts.push(`${(+cam.zoom).toFixed(2).replace(/0$/, "")}× zoom`);
    if (cam.mode === "manual") {
      const n = (cam.keyframes || []).length;
      parts.push(n > 1 ? `manual pan (${n} keyframes)` : "manual crop");
    } else {
      parts.push(cam.mode === "fixed" || cam.cx != null ? "fixed position"
        : cam.cy != null ? "speaker tracking with a fixed height" : "following the speaker");
    }
    return "Your crop: " + parts.join(", ");
  }

  function updateBulk() {
    $("selected-count").textContent = state.selected.size + " selected";
    $("select-all").checked = state.clips.length > 0 && state.selected.size === state.clips.length;
    const sel = [...state.selected].map(i => state.clips[i]);
    $("zip-btn").disabled = !(sel.length && sel.every(c => c.rendered));
    $("zip-btn").title = $("zip-btn").disabled ? "Render the selected clips first" : "Download all selected clips as a ZIP";
    const busy = state.rendering || state.generating || state.gettingMore;
    const nothing = !state.clips.length;
    $("render-selected-btn").disabled = busy || !state.selected.size;
    $("render-selected-btn").title = !state.selected.size
      ? "Tick at least one clip first, or use Render all." : "Render the ticked clips.";
    const all = $("render-all-btn");
    if (all) {
      all.disabled = busy || nothing;
      all.textContent = nothing ? "Render all" : `Render all (${state.clips.length})`;
      all.title = nothing ? "Find clips first, then render them all." : "Render every clip in this set.";
    }
    $("regen-btn").disabled = busy;
    const more = $("more-btn");
    if (more) {
      const full = state.clips.length >= MAX_TOTAL_CLIPS;
      more.disabled = busy || full || !state.clips.length;
      more.title = full
        ? `Maximum ${MAX_TOTAL_CLIPS} suggestions reached. Regenerate for a different set.`
        : "Add more suggestions from the same video without removing the ones shown";
    }
  }

  function sourcePoster(time) {
    return state.upload ? `/api/frame/${state.upload.upload_id}?t=${Math.max(0, Number(time) || 0).toFixed(1)}` : "";
  }

  function prepareSourcePreview() {
    const v = $("result-video");
    if (!v || !state.upload) return;
    const first = state.clips[0];
    const t = first ? Number(first.start) : 0;
    v.poster = sourcePoster(t);
    const seek = () => { try { v.currentTime = Math.max(0, t); } catch (e) { /* metadata may still be loading */ } };
    if (v.readyState >= 1) seek(); else v.addEventListener("loadedmetadata", seek, { once: true });
  }

  function previewClip(c) {
    const v = $("result-video");
    v.poster = sourcePoster(c.start);
    v.currentTime = c.start; state.previewEnd = c.end;
    v.play().catch(() => {});
    v.scrollIntoView({ behavior: "smooth", block: "center" });
  }

  function buildCard(idx) {
    const c = state.clips[idx];
    const card = el("article", "card clip"); card.id = "clip-" + idx;
    const score = el("div", "score"); score.append(el("b", "", String(c.score)), el("small", "", "/ 100"));
    const body = el("div");

    const top = el("div", "clip-top");
    const pick = el("label", "toggle"); const cb = document.createElement("input"); cb.type = "checkbox";
    cb.checked = state.selected.has(idx);
    cb.addEventListener("change", () => { cb.checked ? state.selected.add(idx) : state.selected.delete(idx); updateBulk(); });
    pick.append(cb, el("h3", "", "Clip " + c.rank));
    const chip = el("span", "chip" + (c.ai_picked ? " viral-chip" : ""), c.label);
    chip.title = c.ai_picked
      ? "An AI language model rated this moment for short-form virality. It is an estimate, not real viewer data."
      : "Based on speech and audio analysis, not real viewer data.";
    top.append(pick, chip);
    if (c.hook_type) {
      const ht = el("span", "chip hook-chip", c.hook_type);
      const extra = (c.hook_tags || []).filter(t => t !== c.hook_type);
      ht.title = (c.hook_why || "The kind of moment this clip contains.") +
                 (extra.length ? " Also: " + extra.join(", ") : "");
      top.append(ht);
    }
    body.append(top, el("p", "time", `${fmtTime(c.start)} → ${fmtTime(c.end)} · ${Math.round(c.end - c.start)}s` + (c.rendered && c.rendered.width ? ` · ${c.rendered.width}×${c.rendered.height}` : "") + (c.edited ? " · edited" : "")));
    if (c.title) body.append(el("p", "clip-title", c.title));
    if (c.hook) {
      const hook = el("p", "clip-hook"); hook.append(el("b", "", "Opening line: "), document.createTextNode(c.hook));
      body.append(hook);
    }

    const reasons = c.reasons || [];
    if (reasons.length) {
      const topReason = el("p", "clip-top-reason");
      topReason.append(el("b", "", "Top reason: "), document.createTextNode(reasons[0]));
      body.append(topReason);
    }
    if (reasons.length > 1) {
      const ul = el("ul", "reasons");
      reasons.slice(1).forEach(r => ul.append(el("li", "", r)));
      body.append(ul);
    }
    if (c.text) body.append(el("blockquote", "", c.text.length > 240 ? c.text.slice(0, 240) + "…" : c.text));
    const bars = el("div", "bars");
    const parts = PARTS.concat(c.breakdown && c.breakdown.viral != null ? [["viral", "AI viral"]] : []);
    parts.forEach(([k, label]) => {
      const v = c.breakdown ? c.breakdown[k] : null; const d = el("div", "", v == null ? label + " –" : `${label} ${v}`);
      const bar = el("div", "bar"); const fill = document.createElement("i"); fill.style.width = (v || 0) + "%";
      bar.append(fill); d.append(bar); bars.append(d);
    });
    body.append(bars);
    if (!c.rendered && cameraEdited(c)) body.append(el("p", "muted small", cameraSummary(c)));
    else if (!c.rendered && state.format === "vertical" && !state.settings.reframe) {
      const bg = (c.pad_style || state.settings.padStyle) === "black" ? "black" : "blurred";
      body.append(el("p", "muted small", `Whole video on a ${bg} background.`));
    } else if (c.framing && c.framing.note && !c.rendered) body.append(el("p", "muted small", "Framing: " + c.framing.note));

    const actions = el("div", "clip-actions");
    const prev = el("button", "btn small", "▶ Preview in source"); prev.addEventListener("click", () => previewClip(c));
    const edit = el("button", "btn small", "Edit · cut & crop"); edit.title = "Trim this clip, split it into two, and change the crop or camera."; edit.addEventListener("click", () => openEdit(idx));
    const render = el("button", "btn small primary", c.rendered ? "Re-render" : "Render clip");
    render.disabled = state.rendering || state.generating; render.addEventListener("click", () => startRender([idx]));
    const copy = el("button", "btn small", "Copy description");
    copy.addEventListener("click", async () => {
      let ok = false;
      try { await navigator.clipboard.writeText(c.description); ok = true; }
      catch (e) {
        // Older browsers / stricter permissions: fall back to the classic hidden-textarea copy.
        try {
          const ta = document.createElement("textarea");
          ta.value = c.description; ta.setAttribute("readonly", "");
          ta.style.position = "fixed"; ta.style.top = "-1000px"; ta.style.opacity = "0";
          document.body.append(ta); ta.select();
          ok = document.execCommand("copy"); ta.remove();
        } catch (e2) { ok = false; }
      }
      copy.textContent = ok ? "Copied ✓" : "Copy failed";
      setTimeout(() => (copy.textContent = "Copy description"), 1500);
    });
    if (!c.description) copy.disabled = true;
    actions.append(render, prev, edit, copy); body.append(actions);

    if (c.rendered) {
      const r = c.rendered, box = el("div", "rendered");
      const vid = document.createElement("video"); vid.controls = true; vid.preload = "metadata"; vid.src = r.url;
      if (state.format === "landscape") vid.className = "land";
      const meta = el("div", "meta");
      meta.append(el("strong", "", "Ready: MP4 · " + (r.width && r.height ? `${r.width}×${r.height} · ` : "") + r.size_mb + " MB"),
                  el("span", "muted small", r.framing_note + (r.subtitle_lines ? ` · ${r.subtitle_lines} subtitle lines` : " · no subtitles")));
      const adjust = el("button", "btn small", "Edit cut / crop");
      adjust.title = "Trim, split, or change the camera and crop for this rendered clip, then re-render it.";
      adjust.addEventListener("click", () => openEdit(idx));
      meta.append(adjust);
      const dl = el("a", "btn primary", "⬇ Download MP4"); dl.href = r.download_url; dl.setAttribute("download", r.filename);
      meta.append(dl);
      const yt = el("div", "yt-published");
      if (c.youtube) {
        const open = el("a", "btn small", "▶ View on YouTube");
        open.href = c.youtube.url; open.target = "_blank"; open.rel = "noopener";
        yt.append(el("span", "muted small", `Published (${c.youtube.privacy}):`), open);
      } else {
        const pub = el("button", "btn small", "Publish to YouTube");
        pub.disabled = !(state.youtube && state.youtube.connected);
        pub.title = pub.disabled ? "Connect your YouTube channel first (Optional · YouTube account)." : "Upload this clip with the creator credit.";
        pub.addEventListener("click", () => {
          if (pub.disabled) { openSettings("youtube"); ytMsg("Connect your YouTube channel first.", true); }
          else openPublish(idx);
        });
        yt.append(pub);
      }
      meta.append(yt);
      box.append(vid, meta); body.append(box);
    }
    card.append(score, body);
    return card;
  }

  function refreshCard(idx) { const old = $("clip-" + idx); if (old) old.replaceWith(buildCard(idx)); }
  function drawAll() {
    const list = $("clip-list"); list.innerHTML = "";
    state.clips.forEach((_, i) => list.append(buildCard(i))); updateBulk();
  }

  function setClips(cands) {
    state.clips = cands.map(c => Object.assign({}, c, { camera: { mode: null, zoom: 1, cx: null, cy: null, keyframes: null }, sub_style: "", rendered: null, edited: false }));
    state.selected.clear(); drawAll();
  }

  function saveActiveSet() {
    if (!state.format) return;
    state.sets[state.format] = { clips: state.clips, shown: state.shown };
    persistSets();
    syncRenders();
  }

  /* ---------- render manifest: which files the current clip sets actually use ---------- */
  const RENDER_SYNC = { busy: false, again: false };
  const VALID_TOKEN = t => typeof t === "string" && /^[0-9a-f]{32}$/.test(t);

  // Filenames shown on the Short and Landscape cards right now (state.sets is already up to date).
  function renderedFilesByFormat() {
    const out = {};
    ["vertical", "landscape"].forEach(f => {
      out[f] = [];
      const set = state.sets[f];
      ((set && set.clips) || []).forEach(c => {
        const name = c && c.rendered && c.rendered.filename;
        if (name && !out[f].includes(name)) out[f].push(name);
      });
    });
    return out;
  }

  function updateRecentRenderedBadge(uploadId, count) {
    const li = Array.from(document.querySelectorAll("#recent-list .recent-item")).find(x => x.dataset.uploadId === uploadId);
    if (!li) return;
    let badges = li.querySelector(".recent-badges");
    const chips = badges ? Array.from(badges.querySelectorAll(".chip")) : [];
    let chip = chips.find(x => /^\d+ rendered$/.test(x.textContent));
    if (!Number(count)) {
      if (chip) chip.remove();
      if (badges && !badges.childNodes.length) badges.remove();
      return;
    }
    if (!badges) { badges = el("span", "recent-badges"); li.querySelector(".recent-main").append(badges); }
    if (!chip) { chip = el("span", "chip"); badges.append(chip); }
    chip.textContent = `${Number(count)} rendered`;
  }

  // Tell the server which rendered files the current clip sets use. It updates the manifest,
  // deletes superseded files (unless the other format still uses them), and returns the true count.
  async function syncRenders() {
    if (RENDER_SYNC.busy) { RENDER_SYNC.again = true; return; }
    RENDER_SYNC.busy = true;
    try {
      do {
        RENDER_SYNC.again = false;
        const up = state.upload;
        if (!up || !up.upload_id || !state.format) break;
        const uploadId = up.upload_id, formats = renderedFilesByFormat();
        let data = null;
        try {
          const res = await fetch(`/api/uploads/${uploadId}/renders`, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ formats }) });
          data = await res.json();
        } catch (e) { data = null; }
        if (data && data.ok) updateRecentRenderedBadge(uploadId, data.rendered_clips);
      } while (RENDER_SYNC.again);
    } finally { RENDER_SYNC.busy = false; }
  }

  /* ---------- remember clip sets in this browser so a reload does not lose them ---------- */
  const SETS_PREFIX = "clipforge_sets_";
  const PENDING_KEY = "clipforge_pending";
  const pendingRenders = {};                      // upload_id -> rendered[] from a job finished after a reload
  let trackedJobs = [];
  try { trackedJobs = JSON.parse(localStorage.getItem("clipforge_jobs") || "[]"); } catch (e) { trackedJobs = []; }
  if (!Array.isArray(trackedJobs)) trackedJobs = [];
  trackedJobs = trackedJobs.filter(VALID_TOKEN);

  // POSTs that were sent but whose job ID has not been saved yet. The token is written
  // to localStorage before the request leaves, so a reload at any point can still find the job.
  let pendingJobs = [];
  try { pendingJobs = JSON.parse(localStorage.getItem(PENDING_KEY) || "[]"); } catch (e) { pendingJobs = []; }
  if (!Array.isArray(pendingJobs)) pendingJobs = [];
  pendingJobs = pendingJobs.filter(p => p && VALID_TOKEN(p.token));
  function saveTrackedJobs() { try { localStorage.setItem("clipforge_jobs", JSON.stringify(trackedJobs.slice(-6))); } catch (e) {} }
  function savePendingJobs() { try { localStorage.setItem(PENDING_KEY, JSON.stringify(pendingJobs.slice(-6))); } catch (e) {} }
  function trackJob(id) { if (id && !trackedJobs.includes(id)) { trackedJobs.push(id); saveTrackedJobs(); } }
  function untrackJob(id) { const n = trackedJobs.length; trackedJobs = trackedJobs.filter(x => x !== id); if (trackedJobs.length !== n) saveTrackedJobs(); }
  function newJobToken() {
    const bytes = new Uint8Array(16);
    if (window.crypto && window.crypto.getRandomValues) window.crypto.getRandomValues(bytes);
    else for (let i = 0; i < bytes.length; i++) bytes[i] = Math.floor(Math.random() * 256);
    return Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
  }
  function beginPendingJob(kind, uploadId) {
    const token = newJobToken();
    pendingJobs.push({ token, kind: kind || "job", upload_id: uploadId || "", started: Date.now() });
    savePendingJobs();
    return token;
  }
  function finishPendingJob(token) {
    const n = pendingJobs.length;
    pendingJobs = pendingJobs.filter(p => p.token !== token);
    if (pendingJobs.length !== n) savePendingJobs();
  }

  let pendingResolving = false;
  async function resolvePendingJobs() {
    if (pendingResolving || !pendingJobs.length) return;
    pendingResolving = true;
    try {
      for (const entry of pendingJobs.slice()) {
        if (!pendingJobs.some(p => p.token === entry.token)) continue;
        let data = null;
        try { data = await (await fetch("/api/jobs/by-token/" + entry.token)).json(); } catch (e) { continue; }
        if (!data || !data.ok) {
          // The POST may have been cut off by the reload before the server answered; keep
          // looking briefly, then forget a request that never created a job.
          if (Date.now() - Number(entry.started || 0) > 15000) finishPendingJob(entry.token);
          continue;
        }
        const job = data.job;
        if (!job || !job.id) continue;
        finishPendingJob(entry.token);
        if (["completed", "failed", "cancelled"].includes(job.status)) {
          if (!trackedJobs.includes(job.id)) handleBackgroundFinished(job);
        } else trackJob(job.id);
      }
    } finally { pendingResolving = false; }
  }

  function persistSets() {
    if (!state.upload || !state.upload.upload_id) return;
    try {
      const txt = JSON.stringify({ format: state.format, sets: state.sets });
      if (txt.length <= 1800000) localStorage.setItem(SETS_PREFIX + state.upload.upload_id, txt);
    } catch (e) { /* storage full or unavailable: clips still work for this visit */ }
  }

  // Attach finished render results to the matching clip (by rank) for the right upload.
  function applyRenderedResults(uploadId, rendered) {
    if (!state.upload || state.upload.upload_id !== uploadId || !state.clips.length) return false;
    let touched = false;
    (rendered || []).forEach(r => {
      const i = state.clips.findIndex(c => c.rank === r.index);
      if (i >= 0 && (!state.clips[i].rendered || state.clips[i].rendered.filename !== r.filename)) {
        state.clips[i].rendered = r; state.clips[i].youtube = null; touched = true;
      }
    });
    if (touched) { saveActiveSet(); drawAll(); }
    return true;
  }

  function hydrateSavedSet(uploadId) {
    if (!uploadId || state.clips.length) return;
    let data = null;
    try { data = JSON.parse(localStorage.getItem(SETS_PREFIX + uploadId) || "null"); } catch (e) {}
    if (!data || !data.sets) return;
    const sets = { vertical: null, landscape: null };
    ["vertical", "landscape"].forEach(f => {
      const s = data.sets[f];
      if (s && Array.isArray(s.clips) && s.clips.length) {
        s.clips.forEach(c => { if (!c.camera) c.camera = { mode: null, zoom: 1, cx: null, cy: null, keyframes: null }; });
        sets[f] = { clips: s.clips, shown: Array.isArray(s.shown) ? s.shown : [] };
      }
    });
    if (!sets.vertical && !sets.landscape) return;
    state.sets = sets;
    state.format = (data.format && sets[data.format]) ? data.format : (sets.vertical ? "vertical" : "landscape");
    document.querySelectorAll(".format").forEach(c => c.classList.toggle("selected", c.dataset.format === state.format));
    renderSettings();                              // updates layout fields for the restored format
    const set = state.sets[state.format];
    state.clips = set.clips; state.shown = set.shown || []; state.selected = new Set();
    $("results-section").hidden = false; $("render-status").hidden = true;
    drawAll(); prepareSourcePreview(); updateResultFormatUI(); updateSavedAnalysisUI();
    msg("Restored your clips from this browser. Tick the permission checkbox below before rendering, regenerating or getting more clips.", "info");
    if (pendingRenders[uploadId]) { applyRenderedResults(uploadId, pendingRenders[uploadId]); delete pendingRenders[uploadId]; }
    syncRenders();                                    // adopt old outputs into the manifest and prune superseded files
    // A render file may have been removed on disk since the last visit.
    const withFiles = state.clips.filter(c => c.rendered && c.rendered.url);
    if (withFiles.length) {
      Promise.all(withFiles.map(c => fetch(c.rendered.url, { method: "HEAD" }).then(r => r.ok).catch(() => false)))
        .then(oks => {
          if (!state.upload || state.upload.upload_id !== uploadId) return;
          let lost = false;
          oks.forEach((ok, i) => { if (!ok) { withFiles[i].rendered = null; withFiles[i].youtube = null; lost = true; } });
          if (lost) { saveActiveSet(); drawAll(); }
        });
    }
  }

  function updateResultFormatUI() {
    const seg = $("result-format-seg");
    if (!seg) return;
    const busy = state.running || state.rendering || state.generating || state.gettingMore;
    seg.querySelectorAll("button").forEach(b => {
      const f = b.dataset.resultFormat;
      const has = !!(state.sets[f] && state.sets[f].clips.length);
      b.classList.toggle("active", f === state.format);
      b.disabled = busy;
      b.title = has
        ? `Show the ${f === "vertical" ? "short 9:16" : "long 16:9"} clips already created from this video.`
        : `Create ${f === "vertical" ? "short 9:16" : "long 16:9"} clips from this same video using the saved analysis.`;
    });
    const hint = $("result-format-hint");
    if (hint) {
      const other = state.format === "vertical" ? "landscape" : "vertical";
      const hasOther = !!(state.sets[other] && state.sets[other].clips.length);
      hint.textContent = state.generating
        ? "Creating the other clip type from the saved analysis…"
        : hasOther
          ? "Both clip types are ready. Switching between them does not download or transcribe the video again."
          : `Tip: select ${other === "vertical" ? "Short clips" : "Long clips"} to create ${other === "vertical" ? "short 9:16" : "long 16:9"} clips from this same video — no re-download or re-transcription.`;
    }
  }

  function withinDurationSetting(cands) {
    const mn = Number(state.settings.min), mx = Number(state.settings.max);
    if (!Number.isFinite(mn) || !Number.isFinite(mx)) return { kept: cands, dropped: 0 };
    const kept = cands.filter(c => {
      const d = Number(c.duration != null ? c.duration : (Number(c.end) - Number(c.start)));
      return Number.isFinite(d) && d >= mn - 0.75 && d <= mx + 0.75;
    });
    return { kept, dropped: cands.length - kept.length };
  }

  function showCandidateSet(result) {
    const filtered = withinDurationSetting(result.candidates || []);
    state.shown = filtered.kept.map(c => [c.start, c.end]);
    $("render-status").hidden = true;
    setClips(filtered.kept);
    prepareSourcePreview();
    const notes = [].concat(result.notes || [], result.warnings || []);
    if (filtered.dropped) {
      notes.push(`${filtered.dropped} saved clip${filtered.dropped === 1 ? "" : "s"} fell outside the current ` +
                 `${state.settings.min}–${state.settings.max}s range and ${filtered.dropped === 1 ? "was" : "were"} hidden.`);
    }
    msg(notes.join(" "), "info");
    updateRail();
    updateResultFormatUI();
    saveActiveSet();
  }

  function loadSet(format) {
    const set = state.sets[format];
    if (!set) return false;
    state.clips = set.clips;
    state.shown = set.shown || [];
    state.selected = new Set();
    $("render-status").hidden = true;
    drawAll(); updateBulk();
    prepareSourcePreview();
    updateResultFormatUI();
    return true;
  }

  async function generateOtherSet(target) {
    const label = target === "vertical" ? "short 9:16" : "long 16:9";
    state.generating = true; renderSummary(); updateBulk();
    msg(`Creating ${label} suggestions from the same video. This reuses the saved transcript and signals, so nothing is downloaded or transcribed again.`);
    try {
      const res = await fetch(`/api/analysis/${state.upload.upload_id}/rerank`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ format: target, settings: apiSettings(), attribution: attribution(), exclude: [] }) });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "Could not create the other clip type.");
      if (!data.candidates || !data.candidates.length) {
        state.clips = []; state.shown = []; state.selected = new Set(); drawAll();
        state.sets[target] = null;
        msg("No clips fit the current duration settings for this clip type. Try a wider duration range or more clips, then press Regenerate suggestions.", true);
        return;
      }
      showCandidateSet(data);
      const extra = [].concat(data.notes || [], data.warnings || []).join(" ");
      msg(`Created ${label} clips from the same downloaded video. Your ${target === "vertical" ? "long" : "short"} clips are kept — switch back at any time.${extra ? " " + extra : ""}`, "ok");
    } catch (err) {
      msg(err.message, true);
    } finally {
      state.generating = false; renderSummary();
      drawAll(); updateBulk();          // cards were built while "generating" was true
    }
  }

  async function switchResultFormat(target) {
    if (!state.upload || (target !== "vertical" && target !== "landscape")) return;
    if (state.running || state.rendering || state.generating || state.gettingMore) {
      msg("Wait for the current job to finish before switching clip type.", true); return;
    }
    if (target === state.format) return;
    saveActiveSet();
    state.format = target;
    document.querySelectorAll(".format").forEach(c => c.classList.toggle("selected", c.dataset.format === target));
    applyPresetDurations(); saveSettings(); renderSettings();
    if (state.sets[target] && state.sets[target].clips.length) { loadSet(target); msg(""); return; }
    state.clips = []; state.shown = []; state.selected = new Set();
    drawAll(); updateBulk();
    await generateOtherSet(target);
  }

  function renderResults(result) {
    $("results-section").hidden = false;
    const a = result.analysis || {};
    if (state.upload && !state.upload.analysis) {
      state.upload.analysis = { duration: state.upload.video && state.upload.video.duration,
                                language: a.language, words: a.words, sentences: a.sentences };
      updateSavedAnalysisUI();
      loadRecentVideos();
    }
    const ai = a.ai || {};
    const aiText = ai.used ? `viral AI: ${ai.model} (${ai.reviewed} reviewed)` : "viral AI not configured";
    $("score-chip").textContent = ai.used ? "AI Viral Potential" : "AI Estimated Highlight";
    $("score-note-text").textContent = ai.used
      ? "These scores blend an AI virality estimate with local speech and audio analysis of this video. They are not real viewer statistics, and they only compare moments within this video."
      : "These scores come from speech and audio analysis of this video. They are not real viewer statistics, and they only compare moments within this video.";
    $("analysis-summary").textContent =
      `Language: ${a.language} · ${a.words} words in ${a.sentences} sentences · transcript: ${a.whisper_model} · ${aiText}`;
    const w = a.weights || {};
    $("weights-text").textContent = "Local score = " + Object.entries(w).map(([k, v]) => `${k} ${Math.round(v * 100)}%`).join(" + ") +
      ". Clips start and end on sentence boundaries (with a short lead-in), stay inside your chosen duration range, never overlap, and are spread about a minute apart when possible. Repeated content is skipped. " +
      (ai.used ? "Each AI-picked clip blends the AI viral estimate (65%) with the local score (35%). " : "") +
      "These are estimates, not real viewer statistics. Laughter/applause detection is a simple heuristic and can be wrong.";
    $("result-video").src = state.upload.preview_url;
    showCandidateSet(result);
    $("results-section").scrollIntoView({ behavior: "smooth" });
  }

  async function getMoreClips() {
    if (!state.upload || state.running || state.rendering || state.generating || state.gettingMore) return;
    const room = MAX_TOTAL_CLIPS - state.clips.length;
    if (room <= 0) { msg(`You already have ${state.clips.length} suggestions, which is the maximum. Remove some or press Regenerate suggestions.`, true); return; }
    const want = Math.min(MORE_COUNT, room);
    const btn = $("more-btn"); btn.disabled = true; btn.textContent = "Finding more…";
    const startRank = state.clips.reduce((m, c) => Math.max(m, Number(c.rank) || 0), 0);
    state.gettingMore = true; updateBulk(); msg("Looking for more moments in the same video. Nothing is downloaded or transcribed again.");
    try {
      const settings = Object.assign(apiSettings(), { count: want });
      const res = await fetch(`/api/analysis/${state.upload.upload_id}/rerank`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ format: state.format, settings, attribution: attribution(), exclude: state.shown }) });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "Could not find more clips.");
      const extra = data.candidates || [];
      if (!extra.length) {
        msg(`No more different moments fit these duration settings. Try a wider duration range, or press Regenerate suggestions.`, true);
        return;
      }
      const added = extra.map((c, i) => Object.assign({}, c, {
        rank: startRank + i + 1,
        camera: { mode: null, zoom: 1, cx: null, cy: null },
        sub_style: "", rendered: null, edited: false }));
      state.clips = state.clips.concat(added);
      state.shown = state.shown.concat(added.map(c => [c.start, c.end]));
      state.selected = new Set();
      drawAll();
      saveActiveSet();
      const notes = [].concat(data.notes || [], data.warnings || []).join(" ");
      msg(`Added ${added.length} more suggestion${added.length === 1 ? "" : "s"} from the same video (${state.clips.length} total).${notes ? " " + notes : ""}`);
    } catch (err) {
      msg(err.message, true);
    } finally {
      state.gettingMore = false; btn.textContent = "Get more clips"; updateBulk();
    }
  }

  async function regenerate() {
    const btn = $("regen-btn"); btn.disabled = true; btn.textContent = "Working…"; msg("");
    try {
      const res = await fetch(`/api/analysis/${state.upload.upload_id}/rerank`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ format: state.format, settings: apiSettings(), attribution: attribution(), exclude: state.shown }) });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error);
      if (!data.candidates.length) {
        msg("No more different suggestions fit these settings. Try a wider duration range or more clips.", true);
      } else {
        state.shown = state.shown.concat(data.candidates.map(c => [c.start, c.end]));
        setClips(data.candidates);
        saveActiveSet();
        if (data.notes.length) msg(data.notes.join(" "), "info");
      }
    } catch (err) { msg(err.message, true); }
    finally { btn.disabled = false; btn.textContent = "Regenerate suggestions"; updateBulk(); }
  }

  /* ---------- rendering ---------- */
  function startRender(indices) {
    if (!indices.length) { msg("Tick the clips you want to render first.", true); return; }
    // Renders are always tied to the creator credit and a fresh permission tick (also required after a reload).
    const a = attribution();
    if (!a.creator) {
      msg("Add the original creator's name in Step 1 before rendering. Every rendered clip carries that credit.", true);
      $("attr-creator").scrollIntoView({ behavior: "smooth", block: "center" }); $("attr-creator").focus({ preventScroll: true }); return;
    }
    if (!a.permission) {
      msg("Tick the permission checkbox in Step 1 to confirm you own this video or have permission to clip it, then render again.", true);
      $("attr-permission").scrollIntoView({ behavior: "smooth", block: "center" }); $("attr-permission").focus({ preventScroll: true }); return;
    }
    msg("");
    state.rendering = true; renderSummary(); drawAll();
    $("render-status").hidden = false; showError($("render-error"), "");
    $("render-message").textContent = "Starting…"; setBar($("render-bar"), 0);
    $("render-status").scrollIntoView({ behavior: "smooth", block: "nearest" });
    const clips = indices.map(i => { const c = state.clips[i];
      return { index: c.rank, start: c.start, end: c.end, camera: cameraForRender(c),
               sub_style: c.sub_style || null, pad_style: c.pad_style || null, title: c.title || "" }; });
    const done = () => { state.rendering = false; hideCancel("cancel-render-btn"); renderSummary(); drawAll(); };
    const apply = (job) => {
      (job.result.rendered || []).forEach(r => {
        const i = state.clips.findIndex(c => c.rank === r.index);
        if (i >= 0 && (!state.clips[i].rendered || state.clips[i].rendered.filename !== r.filename)) {
          state.clips[i].rendered = r; state.clips[i].youtube = null; refreshCard(i);
        }
      }); updateBulk();
      if (state.upload && state.clips.some(c => c.rendered)) saveActiveSet();
    };
    // Save the request token BEFORE sending, so a reload during the POST or render can still join this job.
    const token = beginPendingJob("render", state.upload.upload_id);
    fetch("/api/render", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ upload_id: state.upload.upload_id, format: state.format, settings: apiSettings(),
                             attribution: attribution(), clips, client_token: token }) })
      .then(r => r.json()).then(data => {
        if (!data.ok) throw new Error(data.error);
        finishPendingJob(token);
        clearTimeout(state.jobTimer); showCancel("cancel-render-btn", data.job_id); trackJob(data.job_id);
        pollJob(data.job_id, RENDER_IDS, apply, (job) => {
          if (job) { apply(job); const w = (job.result.warnings || []).join(" "); if (w) msg(w, true); }
          done(); loadRecentVideos();          // keep the "N rendered" badges in the recent list current
        });
      }).catch(err => { finishPendingJob(token); showError($("render-error"), err.message); done(); });
  }

  /* ---------- edit window ---------- */
  const E = { idx: null, cam: null, plan: null, dragStart: 0, dragStartY: 0, dragging: false, timer: null, keyTime: 0,
              win: null, playAbs: 0, cutDrag: null, resizing: false, frameTimer: null, pad: null, frameReq: 0 };
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

  function videoDuration() {
    return (state.upload && state.upload.video && state.upload.video.duration) || 0;
  }

  function clipDuration() {
    const s = Number($("edit-start").value), e = Number($("edit-end").value);
    return isFinite(s) && isFinite(e) && e > s ? e - s : 0;
  }
  function cutLabel(sec) {
    const m = Math.floor(sec / 60), s = sec - m * 60;
    return `${m}:${s < 10 ? "0" : ""}${s % 1 ? s.toFixed(1) : Math.round(s)}`;
  }
  function cutWindow(force) {                     // visible slice of the source around the clip
    const dur = videoDuration();
    let s = Number($("edit-start").value), e = Number($("edit-end").value);
    if (!isFinite(s) || s < 0) s = 0;
    if (!isFinite(e) || e <= s) e = Math.min(dur, s + 30);
    if (force || !E.win) {
      const pad = clamp((e - s) * 0.8, 8, 120);
      let ws = Math.max(0, s - pad), we = Math.min(dur, e + pad);
      if (we - ws < 8) { ws = Math.max(0, Math.min(s - 4, dur - 8)); we = Math.min(dur, ws + 8); }
      E.win = { ws, we };
    }
    return E.win;
  }
  function cutPct(t) {
    const w = cutWindow(false);
    return clamp((t - w.ws) / Math.max(0.01, w.we - w.ws), 0, 1) * 100;
  }
  function winToTime(clientX) {
    const r = $("edit-cut-track").getBoundingClientRect(), w = cutWindow(false);
    return clamp(w.ws + ((clientX - r.left) / Math.max(1, r.width)) * (w.we - w.ws), w.ws, w.we);
  }
  function drawCut() {
    const dur = videoDuration();
    const s = Number($("edit-start").value), e = Number($("edit-end").value);
    if (!isFinite(s) || !isFinite(e) || e <= s) return;
    const w = cutWindow(false);
    $("edit-cut-range").style.left = cutPct(s) + "%";
    $("edit-cut-range").style.width = Math.max(0, cutPct(e) - cutPct(s)) + "%";
    [["start", s], ["end", e]].forEach(([k, t]) => {
      const h = $("edit-cut-" + k);
      h.style.left = cutPct(t) + "%";
      h.setAttribute("aria-valuenow", t.toFixed(1));
      h.setAttribute("aria-valuemin", (k === "start" ? 0 : 3).toFixed(1));
      h.setAttribute("aria-valuemax", (k === "start" ? Math.max(0, dur - 3) : dur).toFixed(1));
      h.setAttribute("aria-valuetext", cutLabel(t));
    });
    const play = $("edit-cut-playhead"), p = clamp(E.playAbs, s, e);
    play.style.left = cutPct(p) + "%";
    play.setAttribute("aria-valuemin", s.toFixed(1));
    play.setAttribute("aria-valuemax", e.toFixed(1));
    play.setAttribute("aria-valuenow", p.toFixed(1));
    play.setAttribute("aria-valuetext", cutLabel(p));
    const pLabel = $("edit-cut-playhead-label");
    if (pLabel) pLabel.textContent = cutLabel(p);
    const marks = $("edit-cut-keys");
    if (marks) {
      marks.innerHTML = "";
      if (E.cam && E.cam.mode === "manual") {
        manualKeys().forEach((k) => {                 // one tick per camera keyframe
          const tick = el("i", "cut-key");
          tick.style.left = cutPct(s + k.t) + "%";
          tick.title = `Keyframe ${k.t.toFixed(1)}s`;
          tick.addEventListener("pointerdown", (ev) => { ev.stopPropagation(); setKeyTime(k.t); });
          marks.append(tick);
        });
      }
    }
    $("edit-cut-window-label").textContent = `${cutLabel(w.ws)} – ${cutLabel(w.we)} of ${cutLabel(dur)}`;
    $("edit-cut-duration").textContent = `${(e - s).toFixed(1)}s selected`;
  }
  function syncPlayhead() {                        // one playhead drives the frame, the cut, manual keyframes
    const s = Number($("edit-start").value), dur = clipDuration();
    if (!isFinite(s) || !isFinite(dur)) return;
    E.playAbs = clamp(isFinite(E.playAbs) ? E.playAbs : s, s, s + dur);
    E.keyTime = clamp(E.playAbs - s, 0, dur);
    $("edit-key-time").max = String(dur || 1);
    $("edit-key-time").value = String(E.keyTime);
    $("edit-key-time-val").textContent = `${E.keyTime.toFixed(1)}s / ${dur.toFixed(1)}s`;
    if (E.cam.mode === "manual") {
      const p = keyPositionAt(E.keyTime);
      E.cam.cx = p.cx; E.cam.cy = p.cy;
      setKeyZoomUI(p.z);
    } else {
      setKeyZoomUI(E.cam.zoom);
    }
    drawCut(); drawBox();
  }
  function setPlayhead(t, loadFrame = true) {
    const s = Number($("edit-start").value), dur = clipDuration();
    if (!isFinite(s) || !isFinite(dur)) return;
    E.playAbs = clamp(Number(t) || 0, s, s + dur);
    syncPlayhead();
    if (loadFrame) loadEditFrame();
  }
  function setTrim(which, t, dragging) {           // move one end of the clip, keeping it at least 3s
    const dur = videoDuration(), w = cutWindow(false);
    let s = Number($("edit-start").value), e = Number($("edit-end").value);
    if (!isFinite(s) || s < 0) s = 0;
    if (!isFinite(e) || e <= s) e = Math.min(dur, s + 30);
    t = clamp(t, 0, dur);
    if (which === "start") s = clamp(t, dragging ? w.ws : 0, e - 3);
    else e = clamp(t, s + 3, dragging ? w.we : dur);
    $("edit-start").value = s.toFixed(1);
    $("edit-end").value = e.toFixed(1);
    showError($("edit-error"), "");
    E.plan = null;
    E.playAbs = clamp(E.playAbs, s, e);
    syncPlayhead();
    if (dragging) queueFrame(); else loadEditFrame();
    scheduleFraming();
  }
  function queueFrame() {
    clearTimeout(E.frameTimer);
    E.frameTimer = setTimeout(loadEditFrame, 120);
  }
  function manualKeys() {
    if (!E.cam) return [];
    if (!Array.isArray(E.cam.keyframes)) E.cam.keyframes = [];
    return E.cam.keyframes;
  }
  function keyZoomOf(k) {                           // per-keyframe zoom, falling back to the clip zoom
    if (!E.cam) return 1;
    return k && k.z != null && isFinite(k.z) ? clamp(Number(k.z), 1, 4) : E.cam.zoom;
  }
  function keyPositionAt(t) {                       // eased position (and zoom) between hand-placed keyframes
    const keys = manualKeys();
    if (!keys.length) return Object.assign({ z: E.cam.zoom }, boxCenter());
    if (keys.length === 1) return { cx: keys[0].cx, cy: keys[0].cy, z: keyZoomOf(keys[0]) };
    if (t <= keys[0].t) return { cx: keys[0].cx, cy: keys[0].cy, z: keyZoomOf(keys[0]) };
    const last = keys[keys.length - 1];
    if (t >= last.t) return { cx: last.cx, cy: last.cy, z: keyZoomOf(last) };
    let i = 1;
    while (i < keys.length - 1 && keys[i].t < t) i++;
    const a = keys[i - 1], b = keys[i], u = clamp((t - a.t) / Math.max(0.001, b.t - a.t), 0, 1);
    const s = u * u * (3 - 2 * u);
    const za = keyZoomOf(a), zb = keyZoomOf(b);
    return { cx: a.cx + (b.cx - a.cx) * s, cy: a.cy + (b.cy - a.cy) * s, z: za + (zb - za) * s };
  }
  function setKeyZoomUI(z) {
    const slider = $("edit-key-zoom"), label = $("edit-key-zoom-val");
    if (!slider || !label) return;
    slider.value = String(Math.round(clamp(z, 1, 4) * 100));
    label.textContent = clamp(z, 1, 4).toFixed(2).replace(/0$/, "").replace(/\.$/, "") + "×";
  }
  function applyKeyZoom(z) {                         // set the zoom of the keyframe at the playhead
    z = clamp(Number(z) || 1, 1, 4);
    const keys = manualKeys(), t = Number(E.keyTime.toFixed(2));
    let near = keys.find(k => Math.abs(k.t - t) <= 0.2);
    if (!near) {
      const c = boxCenter();
      near = { t, cx: c.cx, cy: c.cy };
      keys.push(near); keys.sort((a, b) => a.t - b.t);
    }
    if (Math.abs(z - E.cam.zoom) <= 0.005) delete near.z;   // same as the clip zoom: follow it
    else near.z = Math.round(z * 100) / 100;
    renderKeyList(); setKeyZoomUI(keyZoomOf(near)); drawBox(); drawCut();
  }
  function setKeyTime(t, loadFrame = true) {
    const s = Number($("edit-start").value);
    setPlayhead((isFinite(s) ? s : 0) + (isFinite(t) ? t : 0), loadFrame);
  }
  function recordKeyframe() {
    const keys = manualKeys(), t = Number(E.keyTime.toFixed(2));
    const c = boxCenter();
    const near = keys.find(k => Math.abs(k.t - t) <= 0.3);
    if (near) { near.t = t; near.cx = c.cx; near.cy = c.cy; }   // keep any per-keyframe zoom
    else keys.push({ t, cx: c.cx, cy: c.cy });
    keys.sort((a, b) => a.t - b.t);
    renderKeyList(); drawCut(); drawPath();
  }
  function renderKeyList() {
    const wrap = $("edit-keys"), keys = manualKeys();
    wrap.innerHTML = "";
    if (!keys.length) { wrap.append(el("span", "muted small", "No keyframes yet - drag the box to add one.")); return; }
    keys.forEach((k, i) => {
      const chip = el("span", "key-chip");
      const z = keyZoomOf(k);
      const zoomTxt = Math.abs(z - E.cam.zoom) > 0.005 ? ` · ${z.toFixed(2).replace(/0$/, "").replace(/\.$/, "")}×` : "";
      const go = el("button", "", `${k.t.toFixed(1)}s${zoomTxt}`);
      go.type = "button"; go.title = "Jump to this keyframe";
      go.addEventListener("click", () => setKeyTime(k.t));
      const del = el("button", "key-del", "×");
      del.type = "button"; del.title = `Delete keyframe ${i + 1}`;
      del.addEventListener("click", () => {
        keys.splice(keys.indexOf(k), 1);
        if (E.cam.mode === "manual") {
          const p = keyPositionAt(E.keyTime);
          E.cam.cx = p.cx; E.cam.cy = p.cy;
        }
        renderKeyList(); drawBox(); drawCut();
      });
      chip.append(go, del); wrap.append(chip);
    });
  }

  function windowFrac(zoom) {                       // crop window as a fraction of the source picture
    const v = state.upload.video, target = state.format === "vertical" ? 9 / 16 : 16 / 9;
    const wh = v.width / v.height >= target ? 1 : (v.width / target) / v.height;
    const ww = v.width / v.height >= target ? (v.height * target) / v.width : 1;
    return { wn: ww / zoom, hn: wh / zoom, wn1: ww, hn1: wh };
  }
  function boxCenter() {
    const p = E.plan || {};
    return { cx: E.cam.cx != null ? E.cam.cx : (p.cx != null ? p.cx : 0.5), cy: E.cam.cy != null ? E.cam.cy : (p.cy != null ? p.cy : 0.5) };
  }
  function drawBox() {
    const effZoom = E.cam.mode === "manual" ? keyPositionAt(E.keyTime).z : E.cam.zoom;
    const { wn, hn } = windowFrac(effZoom); const c = boxCenter();
    const cx = clamp(c.cx, wn / 2, 1 - wn / 2), cy = clamp(c.cy, hn / 2, 1 - hn / 2), b = $("edit-crop-box");
    b.style.left = ((cx - wn / 2) * 100) + "%"; b.style.top = ((cy - hn / 2) * 100) + "%";
    b.style.width = (wn * 100) + "%"; b.style.height = (hn * 100) + "%";
    b.hidden = E.cam.mode === "stack";
    $("edit-zoom-val").textContent = E.cam.zoom.toFixed(2).replace(/0$/, "").replace(/\.$/, "") + "×";
    if (E.cam.mode === "manual") setKeyZoomUI(effZoom);
    $("edit-crop-size").textContent = E.cam.mode === "stack"
      ? "Stacked view – both speakers, no crop."
      : `Keeps ${Math.round(wn * 100)}% wide × ${Math.round(hn * 100)}% tall. Drag inside the box to move the crop, or drag a corner to resize it.`;
    $("edit-camera-row").hidden = false;
    $("edit-manual").hidden = E.cam.mode !== "manual";
    if (E.cam.mode === "manual") renderKeyList();
    drawPath();
  }
  function drawPath() {
    let pts = (E.plan && E.plan.path_preview) || [];
    let manual = false;
    if (E.cam && E.cam.mode === "manual") {
      const keys = manualKeys();
      if (keys.length > 1) {
        const dur = clipDuration(), step = Math.max(0.05, dur / 120);
        pts = [];
        for (let t = 0; t <= dur + 0.001; t += step) {
          const p = keyPositionAt(Math.min(t, dur));
          pts.push([Math.min(t, dur), p.cx]);
        }
        manual = true;
      }
    }
    const xs = pts.map(p => p[1]);
    const show = manual ? pts.length > 2 && (Math.max(...xs) - Math.min(...xs)) > 0.002
      : E.cam.mode === "track" && pts.length > 2 && (Math.max(...xs) - Math.min(...xs)) > 0.02 && E.cam.cx == null;
    $("edit-path-wrap").hidden = !show;
    if (!show) { $("edit-path").innerHTML = ""; return; }
    const tMax = Math.max(...pts.map(p => p[0])) || 1;
    const poly = pts.map(p => `${(p[0] / tMax * 200).toFixed(1)},${(34 - p[1] * 32).toFixed(1)}`).join(" ");
    const dots = manual ? manualKeys().map(k =>
      `<circle cx="${(k.t / Math.max(0.001, tMax) * 200).toFixed(1)}" cy="${(34 - k.cx * 32).toFixed(1)}" r="2.4"></circle>`).join("") : "";
    $("edit-path").innerHTML = `<polyline points="${poly}"></polyline>${dots}`;
  }
  function loadEditFrame() {
    const dur = videoDuration();
    const t = clamp(isFinite(E.playAbs) ? E.playAbs : 0, 0, Math.max(0, dur - 0.05));
    $("edit-frame").src = `/api/frame/${state.upload.upload_id}?t=${t.toFixed(1)}`;
  }
  function updateCropHelp() {
    const padding = state.format === "vertical" && !state.settings.reframe && E.cam.mode !== "stack"
      && !(E.cam.zoom > 1.001) && E.cam.cx == null && E.cam.cy == null
      && !(E.cam.keyframes && E.cam.keyframes.length);
    const bg = (E.pad || state.settings.padStyle) === "black" ? "black" : "blurred";
    $("edit-crop-help").textContent = E.cam.mode === "stack"
      ? "Stacked view: both speakers, one above the other — nothing is cropped out."
      : E.cam.mode === "manual"
      ? "Manual camera: move the playhead, then drag the box. Each position is saved as a keyframe and ClipForge pans smoothly between them."
      : padding
        ? `The whole picture is fitted on a ${bg} background. Move the box or drag a corner to cut out a part instead.`
        : "Drag the box to move the crop; drag a corner to resize it. Zoom in to cut off captions or text that are already burned into your video.";
  }
  function setMode(m) {
    E.cam.mode = m; $("edit-camera").value = m;
    if (m === "fixed" && E.cam.cx == null) E.cam.cx = boxCenter().cx;
    if (m === "manual") {
      if (!Array.isArray(E.cam.keyframes)) E.cam.keyframes = [];
      if (!E.cam.keyframes.length) {
        const c = boxCenter();
        E.cam.cx = c.cx; E.cam.cy = c.cy;
        recordKeyframe();
      } else {
        const p = keyPositionAt(E.keyTime);
        E.cam.cx = p.cx; E.cam.cy = p.cy;
      }
      setKeyTime(E.keyTime, true);
      $("edit-note").textContent = "Using your manual camera path.";
    } else if (m === "track") {
      E.cam.cx = null; E.cam.cy = null;
      $("edit-note").textContent = "Looking for the speaker…";
    } else if (m === "stack") {
      E.cam.cx = null; E.cam.cy = null;
      $("edit-note").textContent = "Stacked view: one speaker above the other, so the camera never moves.";
    } else if (m === "fixed") {
      $("edit-note").textContent = "Fixed crop: the frame stays where you put it.";
    }
    updateCropHelp();
    drawBox();
    drawCut();                      // keyframe ticks only belong to manual mode
  }
  async function runFraming() {
    if (!E.cam || E.idx == null) return;
    if (E.cam.mode === "manual") { $("edit-note").textContent = "Using your manual camera path."; return; }
    const s = Number($("edit-start").value), e = Number($("edit-end").value);
    if (!(e > s)) return;
    // Only the newest request may update the dialog: an older reply must never overwrite a
    // clip, cut or camera mode the user has changed since.
    const token = ++E.frameReq, uploadId = state.upload.upload_id, fmt = state.format;
    $("edit-note").textContent = "Looking for the speaker…";
    try {
      const res = await fetch("/api/framing", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ upload_id: uploadId, start: s, end: e, format: fmt, zoom: E.cam.zoom,
                               mode: E.cam.mode, panStyle: state.settings.panStyle || "natural" }) });
      const d = await res.json(); if (!d.ok) throw new Error(d.error);
      if (token !== E.frameReq || E.idx == null || E.cam.mode === "manual") return;
      const sNow = Number($("edit-start").value), eNow = Number($("edit-end").value);
      if (Math.abs(sNow - s) > 0.05 || Math.abs(eNow - e) > 0.05 || state.format !== fmt) return;
      if (E.cam.mode === "track" && E.cam.zoom <= 1.001 && d.zoom > 1.001) {
        E.cam.zoom = d.zoom; $("edit-zoom").value = Math.round(d.zoom * 100);
      }
      E.plan = d; $("edit-note").textContent = d.note; drawBox();
    } catch (err) {
      if (token !== E.frameReq || E.idx == null) return;
      $("edit-note").textContent = ""; showError($("edit-error"), err.message);
    }
  }
  function scheduleFraming() {
    clearTimeout(E.timer);
    E.frameReq += 1;                    // invalidate any reply still on its way for the old timings
    if (E.cam.mode === "manual") return;
    if (E.cam.mode === "track" || E.cam.cx == null) E.timer = setTimeout(runFraming, 700);
  }

  /* the preview can play the source video in place, while the crop box stays over it */
  function ensureEditVideo() {
    const v = $("edit-video");
    if (state.upload && v.dataset.uploadId !== state.upload.upload_id) {
      v.dataset.uploadId = state.upload.upload_id;
      v.src = state.upload.preview_url;
      v.load();
    }
    return v;
  }
  function showEditVideo(on) {
    const v = $("edit-video"), img = $("edit-frame");
    v.hidden = !on;
    img.style.visibility = on ? "hidden" : "";
  }
  function toggleEditPlayback() {
    if ($("edit-modal").hidden) return;
    const v = ensureEditVideo();
    if (!v.paused) { v.pause(); return; }
    const s = Number($("edit-start").value), e = Number($("edit-end").value);
    if (!(e > s)) return;
    if (v.currentTime < s + 0.01 || v.currentTime >= e - 0.05) v.currentTime = E.playAbs;
    showEditVideo(true);
    v.muted = true;
    v.play().catch(() => showEditVideo(false));
  }

  function openEdit(idx) {
    const c = state.clips[idx], dur = state.upload.video.duration;
    E.idx = idx; E.frameReq += 1;          // any framing request still in flight belongs to an older clip
    E.plan = c.framing ? { cx: c.framing.cx, cy: c.framing.cy, note: c.framing.note, path_preview: c.framing.path_preview } : null;
    const cam = c.camera || {};
    const keys = Array.isArray(cam.keyframes)
      ? cam.keyframes.map(k => {
          const item = { t: Math.max(0, Number(k.t) || 0), cx: clamp(Number(k.cx), 0, 1), cy: clamp(Number(k.cy), 0, 1) };
          const z = Number(k.z);
          if (k.z != null && isFinite(z)) item.z = clamp(z, 1, 4);
          return item;
        })
      : [];
    keys.sort((a, b) => a.t - b.t);
    E.cam = { mode: cam.mode || state.settings.cameraMode || "track", zoom: cam.zoom || 1,
              cx: cam.cx == null ? null : cam.cx, cy: cam.cy == null ? null : cam.cy, keyframes: keys };
    E.pad = c.pad_style || "";
    E.keyTime = 0;
    $("edit-title").textContent = "Edit clip " + c.rank;
    $("edit-start").value = c.start.toFixed(1); $("edit-end").value = c.end.toFixed(1);
    $("edit-times-hint").textContent = `Video length: ${fmtTime(dur)}. Drag the timeline handles to cut this clip, click the timeline to move the playhead, and use Split to make two clips. A clip must be 3–600 seconds.`;
    $("edit-style").value = c.sub_style || ""; $("edit-camera").value = E.cam.mode;
    $("edit-zoom").value = Math.round(E.cam.zoom * 100);
    E.win = null;
    E.playAbs = c.start + (E.cam.mode === "manual" ? 0 : (c.end - c.start) / 2);
    cutWindow(true);
    $("edit-key-time").max = String(Math.max(0.1, c.end - c.start));
    $("edit-key-time").value = "0";
    $("edit-key-time-val").textContent = `0.0s / ${(c.end - c.start).toFixed(1)}s`;
    showError($("edit-error"), "");
    $("edit-note").textContent = E.plan ? (E.plan.note || "") : "";
    updateCropHelp();
    $("edit-pad-row").hidden = !(state.format === "vertical" && !state.settings.reframe);
    $("edit-pad-style").value = E.pad;
    if (E.cam.mode === "manual") {               // show the camera at the start of the clip
      const p = keyPositionAt(0);
      E.cam.cx = p.cx; E.cam.cy = p.cy;
    }
    renderKeyList();
    const pv = ensureEditVideo();
    pv.pause(); showEditVideo(false);
    syncPlayhead(); loadEditFrame(); openModal($("edit-modal"));
    const body = $("edit-modal").querySelector(".modal-body"); if (body) body.scrollTop = 0;
    if (!E.plan && E.cam.mode !== "manual") runFraming();
  }
  function closeEdit() {
    const modal = $("edit-modal");
    if (modal.hidden) return;
    modal.hidden = true; E.idx = null; E.frameReq += 1;
    clearTimeout(E.timer); clearTimeout(E.frameTimer);
    const v = $("edit-video");
    if (v) { v.pause(); showEditVideo(false); }
    restoreModalFocus();
  }
  function focusCard(idx) {              // after a dialog rebuilt the card, keep keyboard focus on it
    const card = $("clip-" + idx), btn = card && card.querySelector("button");
    if (btn) btn.focus({ preventScroll: true });
  }

  function saveEdit() {
    const c = state.clips[E.idx], dur = state.upload.video.duration;
    const s = Number($("edit-start").value), e = Number($("edit-end").value);
    if (!isFinite(s) || !isFinite(e) || s < 0 || e > dur + 0.01 || e <= s) { showError($("edit-error"), "Start and end must be inside the video, with end after start."); return; }
    if (e - s < 3 || e - s > 600) { showError($("edit-error"), "A clip must be between 3 and 600 seconds long."); return; }
    if (E.cam.mode === "manual" && !manualKeys().length) {
      showError($("edit-error"), "Add at least one camera keyframe, or choose another camera mode."); return;
    }
    const style = $("edit-style").value;
    const padStyle = $("edit-pad-row").hidden ? (c.pad_style || null) : ($("edit-pad-style").value || null);
    let keys = null, simplified = 0;
    if (E.cam.mode === "manual") {                 // keep keyframes attached to the same moments after trimming
      const shift = s - c.start;
      const mapped = manualKeys().map(k => {
        const item = { t: clamp(k.t - shift, 0, e - s), cx: clamp(k.cx, 0, 1), cy: clamp(k.cy, 0, 1) };
        if (k.z != null && isFinite(k.z)) item.z = clamp(Number(k.z), 1, 4);
        return item;
      });
      const before = mapped.length;
      keys = simplifyKeys(mapped)
        .sort((a, b) => a.t - b.t)
        .filter((k, i, arr) => i === 0 || k.t - arr[i - 1].t > 0.04);
      simplified = before - keys.length;
    }
    const newCam = { mode: E.cam.mode, zoom: E.cam.zoom,
                     cx: E.cam.mode === "fixed" ? E.cam.cx : null,
                     cy: E.cam.mode === "manual" ? null : E.cam.cy,
                     keyframes: keys };
    const camChanged = JSON.stringify(newCam) !== JSON.stringify(c.camera);
    const padChanged = padStyle !== (c.pad_style || null);
    const changed = Math.abs(s - c.start) > 0.01 || Math.abs(e - c.end) > 0.01 || style !== (c.sub_style || "") || camChanged || padChanged;
    if (Math.abs(s - c.start) > 0.01 && c.description) c.description = c.description.replace(/&t=\d+s/, `&t=${Math.floor(s)}s`);
    if (Math.abs(s - c.start) > 0.01 || Math.abs(e - c.end) > 0.01) c.framing = null;     // old speaker analysis no longer fits
    c.start = s; c.end = Math.min(e, dur); c.sub_style = style; c.camera = newCam; c.pad_style = padStyle;
    if (changed) { c.edited = true; c.rendered = null; c.youtube = null; }
    const i = E.idx; closeEdit(); refreshCard(i); updateBulk(); saveActiveSet(); focusCard(i);
    if (simplified) msg(`Saved. Removed ${simplified} redundant keyframe${simplified === 1 ? "" : "s"} from the straight parts of the path.`);
  }

  function simplifyKeys(keys) {                     // drop points that sit on a straight line between neighbours
    const ks = (keys || []).map(k => Object.assign({}, k)).sort((a, b) => a.t - b.t);
    let changed = true;
    while (changed && ks.length > 2) {
      changed = false;
      for (let i = 1; i < ks.length - 1; i++) {
        const a = ks[i - 1], b = ks[i], c = ks[i + 1];
        const span = c.t - a.t;
        if (span <= 0.05) { ks.splice(i, 1); changed = true; break; }
        const u = (b.t - a.t) / span;
        if (u <= 0.12 || u >= 0.88) continue;
        const za = a.z != null ? a.z : E.cam.zoom, zb = b.z != null ? b.z : E.cam.zoom, zc = c.z != null ? c.z : E.cam.zoom;
        const dx = Math.abs(b.cx - (a.cx + (c.cx - a.cx) * u));
        const dy = Math.abs(b.cy - (a.cy + (c.cy - a.cy) * u));
        const dz = Math.abs(zb - (za + (zc - za) * u));
        if (dx <= 0.012 && dy <= 0.012 && dz <= 0.02) { ks.splice(i, 1); changed = true; break; }
      }
    }
    return ks;
  }

  function keysForPart(keys, offset, length, fallback) {
    const out = (keys || []).map(k => {
      const item = { t: clamp(k.t - offset, 0, length), cx: clamp(k.cx, 0, 1), cy: clamp(k.cy, 0, 1) };
      if (k.z != null && isFinite(k.z)) item.z = clamp(Number(k.z), 1, 4);
      return item;
    })
      .sort((a, b) => a.t - b.t)
      .filter((k, i, arr) => i === 0 || k.t - arr[i - 1].t > 0.04);
    if (!out.length && fallback) out.push({ t: 0, cx: clamp(fallback.cx, 0, 1), cy: clamp(fallback.cy, 0, 1) });
    return out;
  }
  function splitAtPlayhead() {                      // cut the clip into two clips at the playhead
    if (E.idx == null) return;
    showError($("edit-error"), "");
    const c = state.clips[E.idx];
    const s = Number($("edit-start").value), e = Number($("edit-end").value), t = E.playAbs;
    if (!isFinite(s) || !isFinite(e) || e <= s) {
      showError($("edit-error"), "Set a valid start and end first."); return;
    }
    if (t - s < 3 || e - t < 3) {
      showError($("edit-error"), "Move the playhead so each half is at least 3 seconds long."); return;
    }
    if (state.clips.length >= MAX_TOTAL_CLIPS) {
      showError($("edit-error"), `You already have ${MAX_TOTAL_CLIPS} clips, the maximum. Render or start a new set before splitting.`); return;
    }
    const rank = Math.max(...state.clips.map(x => Number(x.rank) || 0)) + 1;
    if (rank > 999) { showError($("edit-error"), "There are too many clips to number another one. Start a new set before splitting."); return; }
    const keys = E.cam.mode === "manual" ? manualKeys() : null;
    if (E.cam.mode === "manual" && !keys.length) {
      showError($("edit-error"), "Add at least one camera keyframe before splitting a manual-pan clip."); return;
    }
    const style = $("edit-style").value, center = boxCenter();
    const camFor = (offset, length) => ({
      mode: E.cam.mode, zoom: E.cam.zoom,
      cx: E.cam.mode === "fixed" ? E.cam.cx : null,
      cy: E.cam.mode === "manual" ? null : E.cam.cy,
      keyframes: keys ? keysForPart(keys, offset, length, center) : null
    });
    const second = Object.assign({}, c, {
      rank, start: t, end: e, camera: camFor(t - s, e - t), sub_style: style,
      framing: null, rendered: null, youtube: null, edited: true,
      description: c.description ? c.description.replace(/&t=\d+s/, `&t=${Math.floor(t)}s`) : c.description
    });
    c.start = s; c.end = t; c.camera = camFor(0, t - s); c.sub_style = style;
    c.framing = null; c.rendered = null; c.youtube = null; c.edited = true;
    state.clips.push(second);
    if (Array.isArray(state.shown)) state.shown.push([t, e]);
    state.selected.clear();
    const firstIdx = E.idx;
    saveActiveSet(); closeEdit(); drawAll();
    focusCard(firstIdx);
    msg(`Clip cut into two: Clip ${c.rank} runs ${fmtTime(s)}–${fmtTime(t)} and Clip ${rank} runs ${fmtTime(t)}–${fmtTime(e)}. Render each part separately.`);
  }

  function stagePoint(ev) {
    const r = $("edit-stage").getBoundingClientRect();
    return { nx: (ev.clientX - r.left) / r.width, ny: (ev.clientY - r.top) / r.height };
  }
  function cornerAt(nx, ny) {                      // pointer starts on a crop corner?
    if (!E.cam || E.cam.mode === "stack") return false;
    const b = $("edit-crop-box");
    if (b.hidden) return false;
    const l = parseFloat(b.style.left) / 100, t = parseFloat(b.style.top) / 100;
    const w = parseFloat(b.style.width) / 100, h = parseFloat(b.style.height) / 100;
    return [[l, t], [l + w, t], [l, t + h], [l + w, t + h]]
      .some(([cx, cy]) => Math.hypot(nx - cx, ny - cy) <= 0.045);
  }
  function resizeCrop(nx, ny) {                    // drag a corner towards the middle to crop tighter
    const { wn1, hn1 } = windowFrac(1), c = boxCenter();
    let z = 1;
    if (wn1 < 0.999) z = wn1 / Math.max(0.08, 2 * Math.abs(nx - c.cx));
    else if (hn1 < 0.999) z = hn1 / Math.max(0.08, 2 * Math.abs(ny - c.cy));
    z = clamp(z, 1, 4);
    if (E.cam.mode === "manual") {                  // resize changes this keyframe's zoom
      const q = Math.round(z * 20) / 20;
      applyKeyZoom(q);
      const { wn, hn } = windowFrac(q);
      if (E.cam.cx != null) E.cam.cx = clamp(E.cam.cx, wn / 2, 1 - wn / 2);
      if (E.cam.cy != null) E.cam.cy = clamp(E.cam.cy, hn / 2, 1 - hn / 2);
      recordKeyframe();
    } else {
      E.cam.zoom = Math.round(z * 20) / 20;
      $("edit-zoom").value = Math.round(E.cam.zoom * 100);
      const { wn, hn } = windowFrac(E.cam.zoom);
      if (E.cam.cx != null) E.cam.cx = clamp(E.cam.cx, wn / 2, 1 - wn / 2);
      if (E.cam.cy != null) E.cam.cy = clamp(E.cam.cy, hn / 2, 1 - hn / 2);
    }
    drawBox(); scheduleFraming();
  }
  function applyDrag(ev, first) {
    const { nx, ny } = stagePoint(ev), { wn, hn } = windowFrac(E.cam.zoom), cur = boxCenter();
    if (first) {
      E.dragStart = nx; E.dragStartY = ny;
      E.resizing = cornerAt(nx, ny);
      if (!E.resizing && E.cam.mode === "track" && wn < 0.999 && Math.abs(nx - cur.cx) > wn / 2) setMode("fixed");
    }
    if (E.resizing) { resizeCrop(nx, ny); return; }
    // Any deliberate drag (sideways or up/down) makes the crop fixed: the camera no longer follows the speaker.
    if (E.cam.mode === "track" && (wn < 0.999 || hn < 0.999)
        && (Math.abs(nx - E.dragStart) > 0.02 || Math.abs(ny - E.dragStartY) > 0.02)) setMode("fixed");
    if ((E.cam.mode === "fixed" || E.cam.mode === "manual") && wn < 0.999) E.cam.cx = clamp(nx, wn / 2, 1 - wn / 2);
    if (hn < 0.999) E.cam.cy = clamp(ny, hn / 2, 1 - hn / 2);
    if (E.cam.mode === "manual") recordKeyframe();       // dragging paints a keyframe at the playhead
    drawBox();
  }
  // Keyboard alternative to dragging: arrow keys move the crop box, Shift moves it faster.
  function nudgeCrop(dx, dy) {
    if (!E.cam || E.idx == null || E.cam.mode === "stack") return;
    const { wn, hn } = windowFrac(E.cam.zoom);
    if (E.cam.mode === "track") {
      if (wn >= 0.999 && hn >= 0.999) return;          // nothing to move at 1x
      setMode("fixed");                                 // same as a drag: the crop stays where you put it
    }
    if (E.cam.mode !== "fixed" && E.cam.mode !== "manual") return;
    const cur = boxCenter();
    if (wn < 0.999) E.cam.cx = clamp(cur.cx + dx, wn / 2, 1 - wn / 2);
    if (hn < 0.999) E.cam.cy = clamp(cur.cy + dy, hn / 2, 1 - hn / 2);
    if (E.cam.mode === "manual") recordKeyframe();
    drawBox();
  }
  function hideBand(frac, where) {                  // zoom just enough to push a band of the picture out of the crop
    const { hn1 } = windowFrac(1);
    const z = Math.min(4, Math.max(1, hn1 / (1 - frac)));
    if (E.cam.mode === "manual") applyKeyZoom(z);
    else { E.cam.zoom = z; $("edit-zoom").value = Math.round(z * 100); }
    const { hn } = windowFrac(z);
    E.cam.cy = where === "bottom" ? Math.max(hn / 2, (1 - frac) - hn / 2) : Math.min(1 - hn / 2, frac + hn / 2);
    if (E.cam.mode === "manual") recordKeyframe();
    drawBox(); scheduleFraming();
  }

  /* ---------- wiring ---------- */
  async function checkSystem() {
    try {
      const data = await (await fetch("/api/system")).json();
      state.ffmpegOk = !!data.ffmpeg.ok;
      if (data.problems && data.problems.length) { $("sys-banner").textContent = "⚠ " + data.problems.join("  ·  "); $("sys-banner").hidden = false; }
    } catch (e) { /* server unreachable: other calls will show errors */ }
    renderSummary();
  }

  function init() {
    loadSettings(); renderSettings(); checkSystem(); loadAI(); startActiveJobWatch();
    initCategories();
    loadYouTube().then(handleYouTubeQuery);
    loadRecentVideos();

    $("settings-open").addEventListener("click", () => openSettings());
    document.querySelectorAll("[data-settings-open]").forEach(b =>
      b.addEventListener("click", () => openSettings()));
    $("settings-close").addEventListener("click", closeSettings);
    const settingsBackdrop = document.querySelector("[data-settings-close]");
    if (settingsBackdrop) settingsBackdrop.addEventListener("click", closeSettings);
    const settingsDrawer = $("settings-drawer");
    settingsDrawer.addEventListener("keydown", (e) => {           // keep keyboard focus inside the drawer
      if (e.key === "Escape") { e.preventDefault(); closeSettings(); return; }
      if (e.key !== "Tab") return;
      const items = [...settingsDrawer.querySelectorAll(
        'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])'
      )].filter(el => el.offsetParent !== null);
      if (!items.length) return;
      const first = items[0], last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    });

    $("paste-btn").addEventListener("click", pasteLink);
    $("yt-url").addEventListener("keydown", (e) => { if (e.key === "Enter") pasteLink(); });
    $("yt-fetch-btn").addEventListener("click", startYoutubeJob);

    const dz = $("dropzone"), fi = $("file-input");
    dz.addEventListener("click", () => fi.click());
    dz.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fi.click(); } });
    fi.addEventListener("change", () => { if (fi.files[0]) uploadFile(fi.files[0]); fi.value = ""; });
    ["dragenter", "dragover"].forEach(ev => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("drag"); }));
    ["dragleave", "drop"].forEach(ev => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("drag"); }));
    dz.addEventListener("drop", (e) => { const f = e.dataTransfer.files[0]; if (f) uploadFile(f); });

    [["attr-creator", "creator"], ["attr-title", "title"], ["attr-url", "url"]].forEach(([id, key]) =>
      $(id).addEventListener("input", () => {
        state.edited[key] = true;
        // If the link no longer points at the Creative Commons video chosen in discovery,
        // drop the licence wording so another video is never described as CC by mistake.
        if (key === "url" && $("attr-license").value
            && (!state.youtubeLink || $("attr-url").value.trim() !== state.youtubeLink.url)) {
          $("attr-license").value = ""; updateLicenseUI();
        }
        refreshDescription(); renderSummary();
      }));
    $("attr-permission").addEventListener("change", renderSummary);

    const dq = $("discover-query");
    if (dq) dq.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); runDiscover(); } });
    if ($("discover-go")) $("discover-go").addEventListener("click", runDiscover);
    if ($("discover-settings")) $("discover-settings").addEventListener("click", () => openSettings("youtube"));
    // Views Engine: monetisation tracker, series builder, commentary studio
    if ($("mon-refresh")) $("mon-refresh").addEventListener("click", () => loadMonetisation(true));
    if ($("mon-goal-save")) $("mon-goal-save").addEventListener("click", saveMonetisationGoal);
    if ($("series-select")) $("series-select").addEventListener("change", () => {
      fillSeriesForm(currentSeries()); $("series-out").hidden = true; $("series-out").replaceChildren(); viewsMsg("series-msg", "");
    });
    if ($("series-save")) $("series-save").addEventListener("click", saveSeries);
    if ($("series-build")) $("series-build").addEventListener("click", buildSeriesEpisode);
    if ($("series-delete")) $("series-delete").addEventListener("click", deleteSeries);
    if ($("studio-current")) $("studio-current").addEventListener("click", studioUseCurrent);
    if ($("studio-rec-voice")) $("studio-rec-voice").addEventListener("click", () => startStudioRecording("voice"));
    if ($("studio-rec-face")) $("studio-rec-face").addEventListener("click", () => startStudioRecording("face"));
    if ($("studio-rec-stop")) $("studio-rec-stop").addEventListener("click", stopStudioRecording);
    if ($("studio-script-copy")) $("studio-script-copy").addEventListener("click", async () => {
      const text = (state.views.script && state.views.script.full_text) || "";
      if (!text) return;
      const ok = await copyText(text);
      const b = $("studio-script-copy"); b.textContent = ok ? "Copied ✓" : "Copy failed";
      setTimeout(() => { b.textContent = "Copy script"; }, 1500);
    });
    // Auto Create events
    if ($("auto-start")) $("auto-start").addEventListener("click", autoStart);
    if ($("auto-voice-mode")) $("auto-voice-mode").addEventListener("change", () => {
      viewsMsg("auto-msg", ""); renderAuto();
      if (state.views.auto && state.views.auto.script) ensureAutoVoices();
    });
    if ($("auto-voice-go")) $("auto-voice-go").addEventListener("click", autoVoiceGo);
    if ($("auto-rec-start")) $("auto-rec-start").addEventListener("click", autoStartRec);
    if ($("auto-rec-stop")) $("auto-rec-stop").addEventListener("click", autoStopRec);
    if ($("auto-script-save")) $("auto-script-save").addEventListener("click", () => autoScriptSave(false));
    if ($("auto-voice-toggle")) $("auto-voice-toggle").addEventListener("click", () => {
      const v = state.views;
      if (!v.auto) return;
      v.autoShowVoice = !v.autoShowVoice;
      renderAuto();
      if (v.autoShowVoice && $("auto-voice-choice")) {
        $("auto-voice-choice").scrollIntoView({ block: "nearest", behavior: "smooth" });
        ensureAutoVoices();
      }
    });
    ["auto-script", "auto-opinion"].forEach(id => {
      if ($(id)) $(id).addEventListener("input", () => {
        state.views.autoScriptDirty = true;
        viewsMsg("auto-script-msg", "Unsaved changes — press Save script & opinion.", false);
      });
    });
    if ($("auto-meta-save")) $("auto-meta-save").addEventListener("click", () => autoMetaSave(false));
    ["auto-meta-title", "auto-meta-desc"].forEach(id => {
      if ($(id)) $(id).addEventListener("input", () => {
        state.views.autoMetaDirty = true;
        viewsMsg("auto-meta-msg", "Unsaved changes — press Save title & description.", false);
      });
    });
    if ($("auto-approve")) $("auto-approve").addEventListener("click", autoApprove);
    if ($("auto-publish")) $("auto-publish").addEventListener("click", autoPublish);
    window.addEventListener("beforeunload", stopStudioTracks);
    window.addEventListener("beforeunload", autoStopRecTracks);
    $("copy-desc").addEventListener("click", async () => {
      try { await navigator.clipboard.writeText($("attr-preview").value); }
      catch (e) { $("attr-preview").select(); document.execCommand("copy"); }
      $("copy-desc").textContent = "Copied ✓"; setTimeout(() => ($("copy-desc").textContent = "Copy"), 1500);
    });

    document.querySelectorAll(".format").forEach(card => card.addEventListener("click", () => {
      if (state.running || state.rendering || state.generating) return;
      const target = card.dataset.format;
      if (state.upload && !$("results-section").hidden) { switchResultFormat(target); return; }
      state.format = target;
      document.querySelectorAll(".format").forEach(c => c.classList.toggle("selected", c === card));
      applyPresetDurations(); saveSettings(); renderSettings();
    }));
    $("count-seg").addEventListener("click", (e) => {
      if (!e.target.dataset.count) return;
      state.settings.count = e.target.dataset.count; saveSettings(); renderSettings();
    });
    $("count-custom").addEventListener("input", (e) => {
      state.settings.customCount = Math.min(30, Math.max(1, Number(e.target.value) || 1)); saveSettings(); renderSummary();
    });
    $("dur-seg").addEventListener("click", (e) => {
      if (!e.target.dataset.dur) return;
      state.settings.dur = e.target.dataset.dur; applyPresetDurations(); saveSettings(); renderSettings();
    });
    ["min-dur", "max-dur"].forEach(id => $(id).addEventListener("change", () => {
      let mn = Number($("min-dur").value) || 5, mx = Number($("max-dur").value) || 5;
      if (mn > mx) [mn, mx] = [mx, mn];
      state.settings.min = mn; state.settings.max = mx; saveSettings(); renderSettings();
    }));
    $("quality").addEventListener("change", (e) => { state.settings.quality = e.target.value; saveSettings(); renderSummary(); });
    $("download-quality").addEventListener("change", (e) => { state.settings.downloadQuality = e.target.value; saveSettings(); });
    $("camera-mode").addEventListener("change", (e) => { state.settings.cameraMode = e.target.value; saveSettings(); });
    $("pan-style").addEventListener("change", (e) => { state.settings.panStyle = e.target.value; saveSettings(); });
    $("whisper-model").addEventListener("change", (e) => { state.settings.whisperModel = e.target.value; saveSettings(); });
    $("language").addEventListener("change", (e) => { state.settings.language = e.target.value; saveSettings(); });
    $("sub-style").addEventListener("change", (e) => { state.settings.subStyle = e.target.value; saveSettings(); });
    $("opt-subs").addEventListener("change", (e) => { state.settings.subs = e.target.checked; saveSettings(); renderSettings(); });
    $("short-layout").addEventListener("change", (e) => {
      const v = e.target.value;
      state.settings.reframe = v === "fill";
      state.settings.padStyle = v === "black" ? "black" : "blur";
      saveSettings(); renderSettings();
    });
    $("opt-audio").addEventListener("change", (e) => { state.settings.audio = e.target.checked; saveSettings(); });
    $("opt-ai").addEventListener("change", (e) => { state.settings.aiPick = e.target.checked; saveSettings(); });

    $("ai-provider").addEventListener("change", updateAiFields);
    $("ai-preset").addEventListener("change", () => {
      const preset = state.ai && state.ai.presets ? state.ai.presets[$("ai-preset").value] : null;
      if (!preset) return;
      $("ai-provider").value = preset.provider;
      $("ai-base").value = preset.base_url || "";
      $("ai-model").value = preset.model || "";
      updateAiFields();
    });
    $("ai-save").addEventListener("click", () => saveAI(false));
    $("ai-test").addEventListener("click", testAI);
    $("ai-clear-key").addEventListener("click", () => {
      if (confirm("Remove the saved AI API key from this computer?")) saveAI(true);
    });

    $("yt-disconnect").addEventListener("click", async () => {
      if (!confirm("Disconnect YouTube? This removes the saved token from this computer. Rendered clips stay on disk.")) return;
      $("yt-disconnect").disabled = true;
      try {
        const d = await (await fetch("/api/youtube/disconnect", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" })).json();
        if (!d.ok) throw new Error(d.error);
        await loadYouTube(); ytMsg("YouTube disconnected.", false);
      } catch (err) { ytMsg(err.message, true); }
      finally { $("yt-disconnect").disabled = false; }
    });
    $("yt-publish-cancel").addEventListener("click", closePublish);
    $("yt-publish-go").addEventListener("click", publishToYouTube);
    // Originality meter: rescore as the title, description or declarations change.
    ["yt-publish-title-input", "yt-publish-desc-input"].forEach(id => {
      const e = $(id); if (e) e.addEventListener("input", scheduleOriginality);
    });
    ["orig-edits", "orig-text", "orig-series"].forEach(id => {
      const e = $(id); if (e) e.addEventListener("change", scheduleOriginality);
    });
    if ($("orig-comparison")) $("orig-comparison").addEventListener("change", () => {
      const on = $("orig-comparison").checked;
      $("orig-note-field").hidden = !on;
      if (on) $("orig-note").focus();
      scheduleOriginality();
    });
    if ($("orig-note")) $("orig-note").addEventListener("input", scheduleOriginality);
    $("yt-publish-modal").addEventListener("click", (e) => {
      if (e.target === $("yt-publish-modal")) closePublish();
    });

    const resultSeg = $("result-format-seg");
    if (resultSeg) resultSeg.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-result-format]");
      if (b) switchResultFormat(b.dataset.resultFormat);
    });
    $("find-btn").addEventListener("click", startJob);
    $("action-find-btn").addEventListener("click", actionFind);
    $("saved-clips-btn").addEventListener("click", startFromSavedAnalysis);
    $("more-btn").addEventListener("click", getMoreClips);
    $("regen-btn").addEventListener("click", regenerate);
    $("cancel-job-btn").addEventListener("click", () => cancelJob("cancel-job-btn"));
    $("cancel-render-btn").addEventListener("click", () => cancelJob("cancel-render-btn"));
    $("cleanup-btn").addEventListener("click", async () => {
      if (!confirm("Delete all uploaded videos, working files and rendered clips from this computer? Download anything you want to keep first.")) return;
      const out = $("cleanup-msg");
      try {
        const d = await (await fetch("/api/cleanup", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" })).json();
        if (!d.ok) throw new Error(d.error);
        // Forget the restored clip sets too: their videos and rendered files no longer exist.
        try {
          Object.keys(localStorage).filter(k => k.startsWith("clipforge_sets_") || k === "clipforge_jobs" || k === "clipforge_pending" || k === "clipforge_last_upload")
            .forEach(k => localStorage.removeItem(k));
        } catch (e) {}
        out.textContent = `Deleted ${d.removed} items, freed ${d.freed_mb} MB. Reloading…`; setTimeout(() => location.reload(), 1200);
      } catch (err) { out.textContent = err.message; }
    });
    $("render-selected-btn").addEventListener("click", () => startRender([...state.selected].sort((x, y) => x - y)));
    $("render-all-btn").addEventListener("click", () => {
      if (!state.clips.length) { msg("Find clips first, then render them all.", true); return; }
      if (state.clips.length > 30) {
        msg("A single render is limited to 30 clips. Tick up to 30 and use Render selected, or split this set.", true); return;
      }
      startRender(state.clips.map((_, i) => i));
    });
    $("zip-btn").addEventListener("click", () => {
      const files = [...state.selected].map(i => state.clips[i].rendered && state.clips[i].rendered.filename).filter(Boolean);
      if (files.length) window.location.href = `/api/zip/${state.upload.upload_id}?files=${encodeURIComponent(files.join(","))}`;
    });
    $("select-all").addEventListener("change", (e) => {
      state.selected.clear(); if (e.target.checked) state.clips.forEach((_, i) => state.selected.add(i));
      document.querySelectorAll("#clip-list input[type=checkbox]").forEach((cb, i) => { cb.checked = e.target.checked; });
      updateBulk();
    });
    $("edit-cancel").addEventListener("click", closeEdit);
    $("edit-save").addEventListener("click", saveEdit);
    $("edit-modal").addEventListener("click", (e) => { if (e.target === $("edit-modal")) closeEdit(); });
    // Keep keyboard focus inside an open dialog and restore it to the opener when it closes.
    [["edit-modal", closeEdit], ["yt-publish-modal", closePublish]].forEach(([id, close]) => {
      $(id).addEventListener("keydown", (e) => {
        if (e.key === "Tab") trapModalFocus($(id), e);
        else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(); }
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      if (!$("edit-modal").hidden) closeEdit();
      else if (!$("yt-publish-modal").hidden) closePublish();
    });
    ["edit-start", "edit-end"].forEach(id => $(id).addEventListener("change", () => {
      E.plan = null; E.win = null; showError($("edit-error"), "");
      const s = Number($("edit-start").value), e = Number($("edit-end").value);
      if (isFinite(s) && isFinite(e) && e > s) E.playAbs = clamp(E.playAbs, s, e);
      cutWindow(true); syncPlayhead(); loadEditFrame(); scheduleFraming();
    }));
    const cutTrack = $("edit-cut-track");
    cutTrack.addEventListener("pointerdown", (ev) => {
      if (E.idx == null) return;
      const handle = ev.target.closest(".cut-handle");
      const playhead = ev.target.closest(".cut-playhead");
      if (handle) E.cutDrag = handle.id === "edit-cut-start" ? "start" : "end";
      else if (playhead) E.cutDrag = "play";
      else { E.cutDrag = "play"; E.playAbs = winToTime(ev.clientX); syncPlayhead(); queueFrame(); }
      cutTrack.classList.add("dragging");
      cutTrack.setPointerCapture(ev.pointerId);
      ev.preventDefault();
    });
    cutTrack.addEventListener("pointermove", (ev) => {
      if (!E.cutDrag || E.idx == null) return;
      const t = winToTime(ev.clientX);
      if (E.cutDrag === "start") setTrim("start", t, true);
      else if (E.cutDrag === "end") setTrim("end", t, true);
      else { setPlayhead(t, false); queueFrame(); }
    });
    ["pointerup", "pointercancel"].forEach(n => cutTrack.addEventListener(n, () => {
      const wasTrim = E.cutDrag === "start" || E.cutDrag === "end";
      E.cutDrag = null;
      cutTrack.classList.remove("dragging");
      if (wasTrim) { cutWindow(true); drawCut(); }   // grow the view so another drag can go further
    }));
    const cutKeys = (which) => (ev) => {
      if (E.idx == null || (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight")) return;
      ev.preventDefault();
      const step = ev.shiftKey ? 5 : 0.5, d = ev.key === "ArrowLeft" ? -step : step;
      if (which === "play") setPlayhead(E.playAbs + d);
      else setTrim(which, Number(which === "start" ? $("edit-start").value : $("edit-end").value) + d, false);
    };
    $("edit-cut-start").addEventListener("keydown", cutKeys("start"));
    $("edit-cut-end").addEventListener("keydown", cutKeys("end"));
    $("edit-cut-playhead").addEventListener("keydown", cutKeys("play"));
    $("edit-set-start").addEventListener("click", () => setTrim("start", E.playAbs, false));
    $("edit-set-end").addEventListener("click", () => setTrim("end", E.playAbs, false));
    $("edit-split").addEventListener("click", splitAtPlayhead);
    const stage = $("edit-stage");
    stage.addEventListener("pointerdown", (ev) => { stage.setPointerCapture(ev.pointerId); E.dragging = true; applyDrag(ev, true); });
    stage.addEventListener("pointermove", (ev) => { if (E.dragging) applyDrag(ev, false); });
    ["pointerup", "pointercancel"].forEach(n => stage.addEventListener(n, () => { E.dragging = false; E.resizing = false; }));
    stage.addEventListener("keydown", (ev) => {
      const dirs = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
      const d = dirs[ev.key];
      if (!d || E.idx == null) return;
      ev.preventDefault(); ev.stopPropagation();       // do not also move the playhead
      const step = ev.shiftKey ? 0.05 : 0.01;
      nudgeCrop(d[0] * step, d[1] * step);
    });
    $("edit-camera").addEventListener("change", (ev) => { setMode(ev.target.value); scheduleFraming(); });
    $("edit-zoom").addEventListener("input", (ev) => { E.cam.zoom = Number(ev.target.value) / 100; drawBox(); scheduleFraming(); });
    $("edit-hide-bottom").addEventListener("click", () => hideBand(0.18, "bottom"));
    $("edit-hide-top").addEventListener("click", () => hideBand(0.15, "top"));
    $("edit-key-time").addEventListener("input", (ev) => setKeyTime(Number(ev.target.value)));
    $("edit-key-zoom").addEventListener("input", (ev) => {
      if (E.cam.mode !== "manual") setMode("manual");
      applyKeyZoom(Number(ev.target.value) / 100);
    });
    const editVideo = $("edit-video");
    editVideo.addEventListener("timeupdate", () => {
      if (editVideo.hidden) return;
      const s = Number($("edit-start").value), e = Number($("edit-end").value);
      if (isFinite(s) && isFinite(e) && e > s && editVideo.currentTime >= e - 0.02) { editVideo.pause(); return; }
      E.playAbs = editVideo.currentTime; syncPlayhead();
    });
    editVideo.addEventListener("pause", () => {
      if ($("edit-modal").hidden) return;
      setTimeout(() => {
        if (editVideo.paused && !$("edit-modal").hidden) { showEditVideo(false); loadEditFrame(); }
      }, 130);
    });
    editVideo.addEventListener("ended", () => { editVideo.pause(); });
    document.addEventListener("keydown", (e) => {
      if ($("edit-modal").hidden || e.defaultPrevented) return;
      const tag = (e.target.tagName || "").toLowerCase();
      if (["input", "select", "textarea", "button", "summary", "a"].includes(tag)) return;
      if (e.code === "Space" || e.key === " ") { e.preventDefault(); toggleEditPlayback(); }
      else if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        e.preventDefault();
        const step = e.shiftKey ? 5 : 0.5;
        setPlayhead(E.playAbs + (e.key === "ArrowLeft" ? -step : step));
      } else if (e.key === "k" || e.key === "K") {
        e.preventDefault();
        if (E.cam.mode !== "manual") setMode("manual"); else recordKeyframe();
      }
    });
    $("edit-key-add").addEventListener("click", () => {
      if (E.cam.mode !== "manual") setMode("manual");
      else recordKeyframe();
    });
    $("edit-key-reset").addEventListener("click", () => {
      E.cam.keyframes = [];
      if (E.cam.mode === "manual") {
        const c = boxCenter();
        E.cam.cx = c.cx; E.cam.cy = c.cy;
        recordKeyframe();
      }
      renderKeyList(); drawBox();
    });
    $("edit-reset-crop").addEventListener("click", () => {
      E.cam = { mode: state.settings.cameraMode || "track", zoom: 1, cx: null, cy: null, keyframes: [] };
      $("edit-zoom").value = 100; $("edit-camera").value = E.cam.mode;
      E.plan = null; renderKeyList(); drawBox(); scheduleFraming();
    });
    $("edit-detect").addEventListener("click", runFraming);
    $("result-video").addEventListener("timeupdate", () => {
      const v = $("result-video");
      if (state.previewEnd != null && v.currentTime >= state.previewEnd) { v.pause(); state.previewEnd = null; }
    });
  }
  init();
})();
