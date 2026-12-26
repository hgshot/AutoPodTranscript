<p align="center">
  <img src="assets/icon.svg" alt="AutoPodTranscript" width="84" height="84" />
</p>

<h1 align="center">AutoPodTranscript v3</h1>

<p align="center">
  <strong>把小宇宙 / Apple Podcasts / RSS 分享链接，一键变成带时间戳完整逐字稿 + Google Docs 归档 + MCP Agent 工具。</strong><br />
  <sub>Self-hosted, strictly private podcast transcription workbench powered by Gemini Transcribe 1, Firestore & Cloud Run.</sub>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/FastAPI-Cloud_Run-009688?logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/ASR-Gemini_Transcribe_1-E8A84A" alt="Gemini Transcribe 1" />
  <img src="https://img.shields.io/badge/MCP-Ready-6C5CE7" alt="MCP Ready" />
  <img src="https://img.shields.io/badge/Chrome-Extension_MV3-4285F4?logo=googlechrome&logoColor=white" alt="Chrome MV3" />
  <img src="https://img.shields.io/badge/Auth-Private_Allowlist-2EA043" alt="Private Allowlist" />
</p>

---

## 为什么做这个项目？

平时听完一期喜欢的播客，想把内容丢给 Gemini / Claude / ChatGPT 深入讨论或做笔记，往往卡在三件事：
1. **小宇宙** App 有文字稿但**无法导出/分享**；
2. **Apple Podcasts / RSS** 很难直接找音频直链，动辄 1~2 小时音频下载慢、转写耗时；
3. 普通大模型一次生成长音频文字稿时经常**跳段、总结、提前跳到结尾甚至陷入复读**。

**AutoPodTranscript v3** 把整个链路搬到了个人私有轻量云端：**粘贴链接 → 完整逐字稿入库 → 自动生成带真实时间戳的摘要与 AI 分类 → 按节目归档 Google Docs → 直接被 MCP Agent 调用。**

---

## 架构总览

```mermaid
flowchart LR
    A["小宇宙 / Apple Podcasts / RSS / 分享文案"] --> B["网页控制台 / Chrome 插件 v3 / 手机快捷指令 / MCP Agent"]
    B -->|"私有鉴权 (Firebase 白名单 / Access Token)"| C["Cloud Run (FastAPI)"]
    C --> D["Gemini Transcribe 1 (最长 8 小时逐字 ASR)"]
    C --> E["Groq Whisper (可选, ≤24MB)"]
    D --> F["Gemini 3.5 Flash-Lite (摘要 + 分类 + 主题词)"]
    E --> F
    F --> G["Firestore 永久分片存储 (180KB/片)"]
    F --> H["Google Docs (播客文字稿 / 节目名称 / 文档)"]
```

---

## 核心特性

- **🎯 多平台一键识别**：支持小宇宙单集、Apple Podcasts、RSS 订阅源（优先直读官方 `<podcast:transcript>`）、音频直链，直接粘贴 App 复制的整段分享文案也能自动提取链接。
- **📝 长音频完整逐字不跳段**：默认调用 `gemini-transcribe-1`（Interactions API `background: true` 异步轮询），支持最长 **8 小时**音频与**词级时间戳**自动分段，附带 `gemini-3.5-transcribe`（≤~55 分钟）容灾与真实时间戳结构化摘要。
- **⚡ 永久分片存储 + 极速工作台**：元数据与 `180 KB` UTF-8 正文分片解耦，突破 Firestore `1 MiB` 单文档限制；内置连接池、TTL/LRU 缓存、GZip 压缩、前端本地实时筛选与悬停预加载，详情页切换流畅不卡顿。
- **🗂 多维筛选 + 开放式 AI 主题词**：按时间 / 节目 / 主播&嘉宾 / 小宇宙风格分类浏览，支持自定义任意关注主题词（如 `Agent`、`出海`），一键批量 AI 归拢历史与新单集。
- **📄 Google Docs 分目录原地同步**：按 **`播客文字稿 / <节目名称> / <单集文档>`** 自动建夹归档；工作台修改正文/摘要保存后原地更新同一份 Doc（链接不变），也支持从 Doc 反向拉回编辑内容。支持可选的**服务端永久 OAuth**，一次授权后网页 / 插件 / 手机 / MCP 全端自动写 Doc。
- **🔌 内置私有 MCP 端点 (`POST /mcp`)**：直接接入 Antigravity / Claude / Cursor 等 Agent，内置工具：
  - `resolve_podcast`：提取标题、Shownotes、主播与音频直链
  - `get_podcast_transcript`：转录/读取完整逐字稿与摘要（永久缓存）
  - `list_recent_podcasts`：浏览云端最近归档单集
- **🧩 Chrome / Edge 浏览器插件 v3 (`extension/`)**：`解析 / 历史 / 设置` 三 Tab，智能识别当前播客页、分步进度条、后台完成桌面通知、本地缓存秒开历史列表、`.md` 下载与一键复制。
- **🔗 可撤销只读分享页**：单集可一键生成带 `X-Robots-Tag: noindex, nofollow` 的只读分享链接（`/s/<token>`），随时撤销。
- **🔒 默认严格私有鉴权**：公开页面仅展示静态项目介绍；`/docs`、`/redoc`、`/openapi.json` 及通配 CORS 均默认关闭；所有 API 与 MCP 接口强制要求白名单 Google 登录或 `AUTOPOD_ACCESS_TOKEN`。

---

## 快速开始

### 1. 本地开发与测试

```bash
git clone https://github.com/hgshot/AutoPodTranscript.git
cd AutoPodTranscript
pip install -r requirements-cloud.txt

# 运行单元测试
python3 -m unittest discover -s tests -v

# 启动本地服务（默认本地 JSON 存储）
export AUTOPOD_ACCESS_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export GEMINI_API_KEY="your-google-ai-studio-key"
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8080
```

### 2. 环境变量说明

| 变量 | 必填 | 说明 |
|---|---|---|
| `AUTOPOD_ACCESS_TOKEN` | 是 | 供浏览器插件 / MCP / 手机快捷指令使用的私有口令 |
| `GEMINI_API_KEY` | 是 | Google AI Studio Key（`gemini-transcribe-1` + `gemini-3.5-flash-lite`） |
| `GROQ_API_KEY` | 否 | Groq Whisper API Key（音频 ≤24 MB 时可优先走极速通道） |
| `GCP_PROJECT_ID` / `FIRESTORE_DATABASE_ID` | 云端 | Firestore 持久化与 Cloud Monitoring 用量面板 |
| `CLOUD_RUN_REGION` | 否 | 用量指标展示区域（推荐 `us-central1`，长音频 `gemini-transcribe-1` 极稳） |
| `AUTOPOD_ALLOWED_EMAILS` | 否 | 控制台允许登录的 Google 邮箱白名单（逗号分隔） |
| `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` | 否 | 可选：配置后支持服务端 `refresh_token` 永久授权，全端自动归档 Google Docs |

### 3. 安装浏览器插件 v3

1. 打开 `chrome://extensions/`（或 `edge://extensions/`），开启右上角「开发者模式」。
2. 点击「加载已解压的扩展程序」，选择仓库中的 `extension/` 目录。
3. 打开插件 →「设置」Tab，填入你的私有服务地址和 `AUTOPOD_ACCESS_TOKEN`（仅保存在本机 `chrome.storage.local`）。

### 4. 配置 MCP Agent

```json
{
  "mcpServers": {
    "autopod": {
      "url": "https://<your-cloud-run-url>/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_AUTOPOD_ACCESS_TOKEN>"
      }
    }
  }
}
```

### 5. （可选）部署至 Google Cloud Run

推荐部署在 **`us-central1`**（具备免费额度且 `gemini-transcribe-1` 长音频稳定性极佳），并使用 Secret Manager 托管 `GEMINI_API_KEY`、`AUTOPOD_ACCESS_TOKEN` 及可选的 `GOOGLE_OAUTH_CLIENT_SECRET`：

```bash
gcloud run deploy autopod-transcript \
  --source . --region=us-central1 --allow-unauthenticated \
  --max=1 --timeout=600 \
  --set-env-vars GCP_PROJECT_ID=<PROJECT_ID>,FIRESTORE_DATABASE_ID=<DB_ID>,CLOUD_RUN_REGION=us-central1 \
  --set-secrets GEMINI_API_KEY=gemini-api-key:latest,AUTOPOD_ACCESS_TOKEN=autopod-access-token:latest
```

---

## 隐私与安全说明

- 本仓库**不包含**任何真实线上域名、API Key、OAuth 密钥、`firebase-applet-config.json` 或个人数据。
- 若启用服务端 Google Drive OAuth，仅申请最小权限 `drive.file`（仅读写本应用自己创建的文件夹与文档，无法读取网盘中的其他私人文件），且在回调时再次校验白名单邮箱。
- 原有的本地批量 RSS 下载脚本 `autopod.py` 依然完整保留在根目录。

---

## License

MIT