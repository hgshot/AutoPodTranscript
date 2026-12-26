const $ = (id) => document.getElementById(id);

let cfg = { apiBase: "", accessToken: "", provider: "auto" };
let currentResult = null;
let allHistory = [];

function detectPodcastUrl(url) {
  const u = (url || "").trim();
  if (/xiaoyuzhoufm\.com\/episode\/[a-zA-Z0-9]+/.test(u)) return { ok: true, label: "已识别：小宇宙单集" };
  if (/podcasts\.apple\.com\/.*\/id\d+/.test(u)) return { ok: true, label: "已识别：Apple Podcasts" };
  if (/\.(xml|rss)(\?|$)/i.test(u) || /\/feed(\/|\?|$)/i.test(u)) return { ok: true, label: "已识别：RSS 订阅源" };
  if (/\.(mp3|m4a|ogg|opus|aac|wav|flac)(\?|$)/i.test(u)) return { ok: true, label: "已识别：音频直链" };
  return { ok: false, label: "当前页非播客链接，请手动粘贴" };
}

function fmtDur(sec) {
  const n = Number(sec || 0);
  if (!n) return "未知";
  const m = Math.floor(n / 60);
  return `${m}:${String(n % 60).padStart(2, "0")}`;
}

function escapeHtml(s) {
  return String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function switchTab(name) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  ["parse", "history", "settings"].forEach((t) => $(`tab-${t}`).classList.toggle("hidden", t !== name));
  if (name === "history") loadHistory();
}

document.querySelectorAll(".tab").forEach((btn) => {
  btn.onclick = () => switchTab(btn.dataset.tab);
});

function updateConnBadge() {
  const ok = Boolean(cfg.apiBase && cfg.accessToken);
  $("connBadge").textContent = ok ? "● 已连接云端" : "请先配置";
  $("connBadge").classList.toggle("ok", ok);
}

function renderActiveJob(job) {
  if (!job) {
    $("progressCard").classList.add("hidden");
    $("doneCard").classList.add("hidden");
    $("errorBox").classList.add("hidden");
    $("submitBtn").disabled = false;
    return;
  }

  if (job.status === "processing" || job.status === "queued") {
    $("submitBtn").disabled = true;
    $("progressCard").classList.remove("hidden");
    $("doneCard").classList.add("hidden");
    $("errorBox").classList.add("hidden");
    const pct = Number(job.progress || 10);
    $("progressPct").textContent = `${pct}%`;
    $("progFill").style.width = `${pct}%`;
    $("progressDetail").textContent = `${job.detail || "处理中..."}（可关闭弹窗，完成后系统通知）`;

    const order = ["resolving", "downloading", "transcribing", "classifying", "saving"];
    const idxMap = { queued: -1, resolving: 0, downloading: 1, downloaded: 1, transcribing: 2, transcribed: 2, classifying: 3, saving: 4, syncing_doc: 4, completed: 5 };
    const cur = idxMap[job.stage] ?? 0;
    document.querySelectorAll("#stepList .step-row").forEach((row) => {
      const i = order.indexOf(row.dataset.step);
      const st = row.querySelector(".st");
      row.classList.toggle("done", i < cur);
      row.classList.toggle("active", i === cur);
      st.textContent = i < cur ? "已完成" : i === cur ? "处理中" : "等待中";
    });
    return;
  }

  $("submitBtn").disabled = false;
  $("progressCard").classList.add("hidden");

  if (job.status === "failed") {
    $("doneCard").classList.add("hidden");
    $("errorBox").classList.remove("hidden");
    $("errorBox").textContent = `❌ ${job.error || job.detail || "处理失败"}`;
    return;
  }

  if (job.status === "completed" && job.result) {
    currentResult = job.result;
    $("errorBox").classList.add("hidden");
    $("doneCard").classList.remove("hidden");
    $("doneTitle").textContent = currentResult.title || "Untitled";
    $("doneMeta").textContent = `${currentResult.podcast_title || "未知节目"} · ${fmtDur(currentResult.duration_seconds)} · ${currentResult.provider || ""}${currentResult.cached ? " · 命中缓存" : ""}`;
    const tags = [];
    if (currentResult.category) tags.push(`<span class="tag cat">${escapeHtml(currentResult.category)}</span>`);
    for (const t of (currentResult.all_topics || []).slice(0, 4)) tags.push(`<span class="tag">${escapeHtml(t)}</span>`);
    $("doneTags").innerHTML = tags.join("");
    $("openDocBtn").style.display = currentResult.drive_url ? "block" : "none";
  }
}

async function downloadMdByKey(cacheKey, titleFallback = "podcast", btnEl = null) {
  const orig = btnEl ? btnEl.textContent : "";
  if (btnEl) { btnEl.disabled = true; btnEl.textContent = "下载中..."; }
  try {
    const resp = await fetch(`${cfg.apiBase}/api/items/${encodeURIComponent(cacheKey)}/md`, {
      headers: { "X-API-Key": cfg.accessToken },
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${(titleFallback || cacheKey).replace(/[\\/*?:"<>|]/g, "_").slice(0, 60)}.md`;
    a.click();
    URL.revokeObjectURL(url);
    if (btnEl) {
      btnEl.textContent = "已下载 ✓";
      setTimeout(() => { btnEl.textContent = orig; btnEl.disabled = false; }, 1200);
    }
  } catch (err) {
    if (btnEl) {
      btnEl.textContent = "失败";
      setTimeout(() => { btnEl.textContent = orig; btnEl.disabled = false; }, 1500);
    }
    throw err;
  }
}

async function copyMdByKey(cacheKey) {
  const resp = await fetch(`${cfg.apiBase}/api/items/${encodeURIComponent(cacheKey)}`, {
    headers: { "X-API-Key": cfg.accessToken },
  });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  const data = await resp.json();
  await navigator.clipboard.writeText(data.markdown || data.transcript || "");
}

function renderHistoryList() {
  const q = ($("histSearch").value || "").trim().toLowerCase();
  const rows = allHistory.filter((item) => {
    if (!q) return true;
    const hay = `${item.title || ""} ${item.podcast_title || ""} ${item.category || ""} ${(item.hosts || []).join(" ")} ${(item.all_topics || []).join(" ")}`.toLowerCase();
    return hay.includes(q);
  });
  const listEl = $("histList");
  if (!rows.length) {
    listEl.innerHTML = `<div class="hint">暂无匹配记录</div>`;
    return;
  }
  listEl.innerHTML = rows.map((ep) => `
    <div class="hist-item">
      <div class="hist-title">${escapeHtml(ep.title || "Untitled")}</div>
      <div class="hist-meta">${escapeHtml(ep.podcast_title || "未知")} · ${fmtDur(ep.duration_seconds)} ${ep.drive_url ? "· <span style='color:var(--success)'>已存 Doc</span>" : ""}</div>
      <div>${ep.category ? `<span class="tag cat">${escapeHtml(ep.category)}</span>` : ""}${(ep.all_topics || []).slice(0, 3).map((t) => `<span class="tag">${escapeHtml(t)}</span>`).join("")}</div>
      <div class="hist-actions">
        ${ep.drive_url ? `<button class="btn btn-sm" data-doc="${escapeHtml(ep.drive_url)}" type="button">Doc ↗</button>` : ""}
        <button class="btn btn-sm" data-dl="${escapeHtml(ep.cache_key)}" data-title="${escapeHtml(ep.title || "")}" type="button">下载 .md</button>
        <button class="btn btn-sm" data-cp="${escapeHtml(ep.cache_key)}" type="button">复制</button>
      </div>
    </div>
  `).join("");

  listEl.querySelectorAll("[data-doc]").forEach((b) => {
    b.onclick = () => chrome.tabs.create({ url: b.dataset.doc });
  });
  listEl.querySelectorAll("[data-dl]").forEach((b) => {
    b.onclick = () => downloadMdByKey(b.dataset.dl, b.dataset.title, b).catch(() => {});
  });
  listEl.querySelectorAll("[data-cp]").forEach((b) => {
    b.onclick = async () => {
      const orig = b.textContent;
      b.disabled = true;
      b.textContent = "复制中...";
      try {
        await copyMdByKey(b.dataset.cp);
        b.textContent = "已复制 ✓";
      } catch {
        b.textContent = "失败";
      }
      setTimeout(() => { b.textContent = orig; b.disabled = false; }, 1200);
    };
  });
}

async function loadHistory() {
  const listEl = $("histList");
  if (!cfg.apiBase || !cfg.accessToken) {
    listEl.innerHTML = `<div class="hint">请先在「设置」Tab 填入云端地址和访问口令。</div>`;
    return;
  }
  // Render cached history immediately (0 ms), then refresh silently in background
  if (allHistory.length) {
    renderHistoryList();
  } else {
    listEl.innerHTML = `<div class="hint">正在读取云端历史...</div>`;
  }
  try {
    const resp = await fetch(`${cfg.apiBase}/api/items?limit=50`, {
      headers: { "X-API-Key": cfg.accessToken },
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    allHistory = data.items || [];
    chrome.storage.local.set({ historyCache: { items: allHistory, ts: Date.now(), apiBase: cfg.apiBase } });
    renderHistoryList();
  } catch (err) {
    if (!allHistory.length) {
      listEl.innerHTML = `<div class="err-text">读取失败：${escapeHtml(err.message)}</div>`;
    }
  }
}

$("histSearch").oninput = renderHistoryList;

$("saveSettingsBtn").onclick = async () => {
  cfg.apiBase = $("apiBase").value.trim().replace(/\/+$/, "");
  cfg.accessToken = $("accessToken").value.trim();
  await chrome.storage.local.set({ apiBase: cfg.apiBase, accessToken: cfg.accessToken });
  updateConnBadge();
  $("settingsStatus").textContent = "✅ 已保存至本机。";
};

$("submitBtn").onclick = async () => {
  const url = $("podUrl").value.trim();
  const provider = $("provider").value;
  if (!cfg.apiBase || !cfg.accessToken) {
    switchTab("settings");
    $("settingsStatus").textContent = "请先填写云端地址和访问口令。";
    return;
  }
  if (!url) {
    $("errorBox").classList.remove("hidden");
    $("errorBox").textContent = "请先粘贴小宇宙 / Apple Podcasts / RSS 链接或分享文案。";
    return;
  }
  cfg.provider = provider;
  await chrome.storage.local.set({ provider });
  chrome.runtime.sendMessage({
    type: "START_JOB",
    payload: { apiBase: cfg.apiBase, accessToken: cfg.accessToken, url, provider },
  });
};

$("openConsoleResultBtn").onclick = () => cfg.apiBase && chrome.tabs.create({ url: cfg.apiBase });
$("openConsoleHistBtn").onclick = () => cfg.apiBase && chrome.tabs.create({ url: cfg.apiBase });
$("openDocBtn").onclick = () => currentResult?.drive_url && chrome.tabs.create({ url: currentResult.drive_url });
$("downloadMdBtn").onclick = () => currentResult?.cache_key && downloadMdByKey(currentResult.cache_key, currentResult.title, $("downloadMdBtn")).catch(() => {});
$("copyMdBtn").onclick = async () => {
  if (!currentResult) return;
  await navigator.clipboard.writeText(currentResult.markdown || currentResult.transcript || "");
  $("copyMdBtn").textContent = "已复制 ✓";
  setTimeout(() => { $("copyMdBtn").textContent = "复制全文"; }, 1200);
};

$("podUrl").oninput = () => {
  const d = detectPodcastUrl($("podUrl").value);
  $("detectBadge").textContent = d.label;
  $("detectBadge").classList.toggle("warn", !d.ok);
};

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.activeJob) {
    renderActiveJob(changes.activeJob.newValue);
  }
});

async function init() {
  const saved = await chrome.storage.local.get(["apiBase", "accessToken", "provider", "activeJob", "historyCache"]);
  cfg.apiBase = (saved.apiBase || "").replace(/\/+$/, "");
  cfg.accessToken = saved.accessToken || "";
  cfg.provider = saved.provider || "auto";
  if (saved.historyCache && saved.historyCache.apiBase === cfg.apiBase && Array.isArray(saved.historyCache.items)) {
    allHistory = saved.historyCache.items;
  }
  $("apiBase").value = cfg.apiBase;
  $("accessToken").value = cfg.accessToken;
  $("provider").value = cfg.provider;
  updateConnBadge();
  renderActiveJob(saved.activeJob);

  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (tab && tab.url) {
    const det = detectPodcastUrl(tab.url);
    $("detectBadge").textContent = det.label;
    $("detectBadge").classList.toggle("warn", !det.ok);
    if (det.ok) $("podUrl").value = tab.url; // Only auto-fill actual podcast pages!
  }
}

init();
