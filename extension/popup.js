const apiBaseInput = document.getElementById("apiBase");
const accessTokenInput = document.getElementById("accessToken");
const podUrlInput = document.getElementById("podUrl");
const providerSelect = document.getElementById("provider");
const processBtn = document.getElementById("processBtn");
const statusEl = document.getElementById("status");
const resultBox = document.getElementById("resultBox");
const markdownEl = document.getElementById("markdown");
const copyBtn = document.getElementById("copyBtn");
const openDriveBtn = document.getElementById("openDriveBtn");

let lastDriveUrl = "";

async function init() {
  const saved = await chrome.storage.local.get(["apiBase", "accessToken", "provider"]);
  if (saved.apiBase) apiBaseInput.value = saved.apiBase;
  if (saved.accessToken) accessTokenInput.value = saved.accessToken;
  if (saved.provider) providerSelect.value = saved.provider;

  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (tab && tab.url && /^https?:\/\//.test(tab.url)) {
    podUrlInput.value = tab.url;
  }
}

function setStatus(msg) {
  statusEl.textContent = msg;
}

function authHeaders(token, json = false) {
  const headers = { "X-API-Key": token };
  if (json) headers["Content-Type"] = "application/json";
  return headers;
}

async function pollJob(apiBase, token, jobId) {
  for (let i = 0; i < 90; i++) {
    await new Promise((r) => setTimeout(r, 2500));
    const resp = await fetch(`${apiBase}/api/jobs/${encodeURIComponent(jobId)}`, {
      headers: authHeaders(token),
    });
    if (!resp.ok) throw new Error(`查询任务失败: HTTP ${resp.status}`);
    const data = await resp.json();
    if (data.status === "completed" && data.result) {
      return data.result;
    }
    if (data.status === "failed") {
      throw new Error(data.error || "云端处理失败");
    }
    setStatus(`处理中... (${data.status})`);
  }
  throw new Error("等待超时，请稍后再试。");
}

processBtn.addEventListener("click", async () => {
  const apiBase = apiBaseInput.value.trim().replace(/\/+$/, "");
  const accessToken = accessTokenInput.value.trim();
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

  await chrome.storage.local.set({ apiBase, accessToken, provider });
  processBtn.disabled = true;
  resultBox.style.display = "none";
  openDriveBtn.style.display = "none";
  lastDriveUrl = "";
  setStatus("正在提交到云端解析...");

  try {
    const resp = await fetch(`${apiBase}/api/process`, {
      method: "POST",
      headers: authHeaders(accessToken, true),
      body: JSON.stringify({ url: podUrl, provider, async_mode: true }),
    });
    if (!resp.ok) {
      const errText = await resp.text();
      throw new Error(`HTTP ${resp.status}: ${errText}`);
    }
    const job = await resp.json();
    let result = job;
    if (job.job_id) {
      setStatus("任务已入队，正在解析音频并转录...");
      result = await pollJob(apiBase, accessToken, job.job_id);
    }
    markdownEl.value = result.markdown || "";
    resultBox.style.display = "block";
    if (result.drive_url) {
      lastDriveUrl = result.drive_url;
      openDriveBtn.style.display = "block";
    }
    setStatus(
      `✅ 完成！引擎: ${result.provider || "unknown"}${result.cached ? "（命中缓存）" : ""}`
    );
  } catch (err) {
    setStatus(`❌ ${err.message}`);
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
