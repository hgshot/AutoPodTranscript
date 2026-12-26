const apiBaseInput = document.getElementById("apiBase");
const accessTokenInput = document.getElementById("accessToken");
const googleTokenInput = document.getElementById("googleToken");
const podUrlInput = document.getElementById("podUrl");
const providerSelect = document.getElementById("provider");
const processBtn = document.getElementById("processBtn");
const statusEl = document.getElementById("status");
const resultBox = document.getElementById("resultBox");
const markdownEl = document.getElementById("markdown");
const copyBtn = document.getElementById("copyBtn");
const openDriveBtn = document.getElementById("openDriveBtn");

let lastDriveUrl = "";

function setStatus(msg) {
  statusEl.textContent = msg;
}

function showResult(result) {
  const md = result.markdown || "";
  markdownEl.value = md;
  resultBox.style.display = md ? "block" : "none";
  if (result.drive_url) {
    lastDriveUrl = result.drive_url;
    openDriveBtn.style.display = "block";
  } else {
    lastDriveUrl = "";
    openDriveBtn.style.display = "none";
  }
}

async function init() {
  const saved = await chrome.storage.local.get([
    "apiBase",
    "accessToken",
    "googleToken",
    "provider",
    "lastResult",
    "lastStatus",
  ]);
  if (saved.apiBase) apiBaseInput.value = saved.apiBase;
  if (saved.accessToken) accessTokenInput.value = saved.accessToken;
  if (saved.googleToken) googleTokenInput.value = saved.googleToken;
  if (saved.provider) providerSelect.value = saved.provider;
  if (saved.lastResult) showResult(saved.lastResult);
  if (saved.lastStatus) setStatus(saved.lastStatus);

  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (tab && tab.url && /^https?:\/\//.test(tab.url)) {
    podUrlInput.value = tab.url;
  }
}

processBtn.addEventListener("click", async () => {
  const apiBase = apiBaseInput.value.trim().replace(/\/+$/, "");
  const accessToken = accessTokenInput.value.trim();
  const googleToken = googleTokenInput.value.trim();
  const podUrl = podUrlInput.value.trim();
  const provider = providerSelect.value;

  if (!apiBase) {
    setStatus("请先填写你的私有云端服务地址。");
    return;
  }
  if (!accessToken) {
    setStatus("请先填写访问口令 (AUTOPOD_ACCESS_TOKEN)。");
    return;
  }
  if (!podUrl) {
    setStatus("请填写或打开一个播客链接。");
    return;
  }

  await chrome.storage.local.set({ apiBase, accessToken, googleToken, provider });
  processBtn.disabled = true;
  resultBox.style.display = "none";
  openDriveBtn.style.display = "none";
  lastDriveUrl = "";
  setStatus("正在云端解析并转录（请保持弹窗打开，约 30~120 秒）...");

  const headers = {
    "X-API-Key": accessToken,
    "Content-Type": "application/json",
  };
  if (googleToken) {
    headers["X-Google-Access-Token"] = googleToken;
  }

  try {
    // Use synchronous mode so Cloud Run allocates full CPU throughout audio upload & transcription
    const resp = await fetch(`${apiBase}/api/process`, {
      method: "POST",
      headers,
      body: JSON.stringify({
        url: podUrl,
        provider,
        async_mode: false,
        save_to_drive: Boolean(googleToken),
        as_google_doc: true,
      }),
    });
    const text = await resp.text();
    let result = {};
    try {
      result = JSON.parse(text);
    } catch {
      throw new Error(`HTTP ${resp.status}: ${text.slice(0, 300)}`);
    }
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}: ${result.detail || text.slice(0, 300)}`);
    }
    showResult(result);
    let msg = `✅ 完成！引擎: ${result.provider || "unknown"} (${result.model || ""})${result.cached ? " · 命中缓存" : ""}`;
    if (result.drive_url) {
      msg += "\n📄 已同步生成 Google Doc，可点击下方按钮打开。";
    } else if (result.drive_error) {
      msg += `\n⚠️ Google Doc 未写入：${result.drive_error}`;
    } else if (!googleToken) {
      msg += "\n💡 未填 Google Token，文稿已显示在下方，点击「复制 Markdown」即可使用。";
    }
    setStatus(msg);
    await chrome.storage.local.set({ lastResult: result, lastStatus: msg });
  } catch (err) {
    const errMsg = `❌ ${err.message}`;
    setStatus(errMsg);
    await chrome.storage.local.set({ lastStatus: errMsg });
  } finally {
    processBtn.disabled = false;
  }
});

copyBtn.addEventListener("click", async () => {
  await navigator.clipboard.writeText(markdownEl.value);
  setStatus("✅ 已复制 Markdown，可直接粘贴到 Gemini / 其他 Agent 讨论。");
});

openDriveBtn.addEventListener("click", () => {
  if (lastDriveUrl) chrome.tabs.create({ url: lastDriveUrl });
});

init();
