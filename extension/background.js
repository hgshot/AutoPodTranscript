let pollHandle = null;

function stopPoll() {
  if (pollHandle) {
    clearInterval(pollHandle);
    pollHandle = null;
  }
}

async function saveActiveJob(patch) {
  const { activeJob = {} } = await chrome.storage.local.get(["activeJob"]);
  const next = { ...activeJob, ...patch, updatedAt: Date.now() };
  await chrome.storage.local.set({ activeJob: next });
  return next;
}

function notifyDone(title, message, apiBase) {
  chrome.notifications.create({
    type: "basic",
    iconUrl: "data:image/svg+xml;utf8," + encodeURIComponent(
      '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><rect width="64" height="64" rx="14" fill="#e8a84a"/><text x="50%" y="56%" font-size="34" text-anchor="middle" dominant-baseline="middle">🎙</text></svg>'
    ),
    title,
    message,
  });
  if (apiBase) {
    chrome.storage.local.set({ lastNotifyUrl: apiBase });
  }
}

chrome.notifications.onClicked.addListener(async () => {
  const { lastNotifyUrl } = await chrome.storage.local.get(["lastNotifyUrl"]);
  if (lastNotifyUrl) chrome.tabs.create({ url: lastNotifyUrl });
});

async function runJob({ apiBase, accessToken, url, provider }) {
  const jobId = `ext_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
  await saveActiveJob({
    jobId,
    url,
    status: "processing",
    stage: "resolving",
    progress: 10,
    detail: "已提交到云端，正在解析链接...",
    error: "",
    result: null,
  });

  stopPoll();
  pollHandle = setInterval(async () => {
    try {
      const r = await fetch(`${apiBase}/api/jobs/${encodeURIComponent(jobId)}`, {
        headers: { "X-API-Key": accessToken },
      });
      if (r.ok) {
        const j = await r.json();
        if (j.status === "processing" || j.status === "queued") {
          await saveActiveJob({ stage: j.stage, progress: j.progress, detail: j.detail });
        }
      }
    } catch {}
  }, 2200);

  try {
    // Synchronous call ensures Cloud Run allocates full CPU throughout transcription
    const resp = await fetch(`${apiBase}/api/process`, {
      method: "POST",
      headers: {
        "X-API-Key": accessToken,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        url,
        provider,
        job_id: jobId,
        async_mode: false,
        save_to_drive: false,
      }),
    });
    stopPoll();
    const raw = await resp.text();
    let data = {};
    try { data = JSON.parse(raw); } catch {}
    if (!resp.ok) {
      const errMsg = data.detail || `HTTP ${resp.status}: ${raw.slice(0, 200)}`;
      await saveActiveJob({ status: "failed", stage: "failed", progress: 100, error: errMsg, detail: errMsg });
      notifyDone("AutoPodTranscript 解析失败", errMsg.slice(0, 120), apiBase);
      return;
    }
    await saveActiveJob({
      status: "completed",
      stage: "completed",
      progress: 100,
      detail: data.cached ? "命中云端永久缓存！" : "已永久存入云端工作台！",
      result: data,
      error: "",
    });
    notifyDone(
      "播客文稿已完成 ✅",
      `${data.podcast_title ? `《${data.podcast_title}》` : ""}${data.title || "点击打开控制台查看或同步 Google Doc"}`,
      apiBase
    );
  } catch (err) {
    stopPoll();
    const errMsg = err?.message || String(err);
    await saveActiveJob({ status: "failed", stage: "failed", progress: 100, error: errMsg, detail: errMsg });
    notifyDone("AutoPodTranscript 网络异常", errMsg.slice(0, 120), apiBase);
  }
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.type === "START_JOB") {
    runJob(msg.payload);
    sendResponse({ ok: true });
    return true;
  }
  return false;
});
