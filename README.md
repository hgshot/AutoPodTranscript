# 🎙️ 播客逐字稿转换器 (AutoPodTranscript v2)

AutoPodTranscript 是一套面向**个人自部署、默认私有鉴权**的播客解析与逐字稿服务，支持直接传入 **小宇宙 / Apple Podcasts / RSS / 音频直链**，跳过手动找 RSS 与慢速本地转录，同时打通：
- **MCP Agent**（内置 `POST /mcp` JSON-RPC 端点：Antigravity / Claude / Cursor 等）
- **浏览器插件**（`extension/` Manifest V3 一键解析、复制 Markdown / 打开 Google Doc）
- **手机端 Gemini App**（快捷指令调用你的私有服务 → 自动备份到 Google Drive / Google Doc → 在 Gemini App 中 `@Google Drive` 讨论）
- **双免费层 AI 转录后端**：Google AI Studio (`GEMINI_API_KEY`) + Groq Whisper (`GROQ_API_KEY`)，支持单后端运行或自动回退。

> 🔒 **隐私与安全说明**：本仓库与 `index.html` 介绍页仅作项目说明与自部署模板使用，**不提供任何公开可调用的在线服务入口**。所有 `/api/*` 与 `/mcp` 接口默认启用 Fail-Closed 访问口令校验（`AUTOPOD_ACCESS_TOKEN`），未配置口令时服务拒绝业务请求（HTTP `503`），口令错误时返回 HTTP `401`；同时已关闭 `/docs`、`/redoc`、`/openapi.json` 及通配 CORS。
>
> 下方完整保留了原有的本地批量 RSS 下载脚本（`autopod.py`）说明。

## 🚀 v2 私有云端架构与接口

| 接口 | 鉴权 | 说明 |
| :--- | :--- | :--- |
| `GET /health` | 公开（仅状态） | 健康检查及鉴权/后端配置布尔状态（不含密钥或业务数据） |
| `POST /api/resolve` | `X-API-Key` 或 Bearer | 解析小宇宙 / Apple Podcasts / RSS 链接，提取标题、Shownotes、音频直链 |
| `POST /api/process` | `X-API-Key` 或 Bearer | 单集解析 + 官方字幕短路 / AI 转录 + 缓存 + 可选 Google Drive / Doc 备份（支持 `async_mode: true`） |
| `GET /api/jobs/{job_id}` | `X-API-Key` 或 Bearer | 查询异步任务状态与结果 |
| `GET /api/items` | `X-API-Key` 或 Bearer | 列出最近已缓存的单集记录 |
| `POST /mcp` | `X-API-Key` 或 Bearer | 内置 MCP HTTP 端点（工具：`resolve_podcast`、`get_podcast_transcript`、`list_recent_podcasts`） |

### 环境变量（生产环境建议放入 Secret Manager）
- `AUTOPOD_ACCESS_TOKEN`（**必填**）：你的私有访问口令，建议用 `secrets.token_urlsafe(32)` 生成
- `GEMINI_API_KEY`：Google AI Studio API Key（支持原生音频理解，适合长播客，可单独使用）
- `GROQ_API_KEY`（可选）：Groq API Key（`whisper-large-v3-turbo` 极速逐字稿，≤24MB 优先走 Groq）
- `GEMINI_MODEL`（可选，默认 `gemini-3.5-flash-lite`，404 时自动回退 `gemini-flash-latest`）
- `GROQ_WHISPER_MODEL`（可选，默认 `whisper-large-v3-turbo`）
- `DRIVE_FOLDER_ID`（可选，默认备份目录）

### 三种使用场景

#### 1. MCP Agent（Antigravity / Claude / Cursor）
```json
{
  "mcpServers": {
    "autopod": {
      "url": "https://<your-service>/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_AUTOPOD_ACCESS_TOKEN>"
      }
    }
  }
}
```

#### 2. 浏览器插件使用
1. 打开 Chrome / Edge 的 `chrome://extensions/`，开启「开发者模式」。
2. 点击「加载已解压的扩展程序」，选择本仓库的 `extension/` 目录。
3. 在插件弹窗填写你自己的服务地址与 `AUTOPOD_ACCESS_TOKEN`（仅保存于本机 `chrome.storage.local`），打开小宇宙 / Apple Podcasts 单集页即可一键解析。

#### 3. 手机端 Gemini App（快捷指令 → Google Doc）
1. 在小宇宙 / Apple Podcasts 点击「分享」。
2. 快捷指令向 `https://<your-service>/api/process` 发送 `POST`：
   - Header：`X-API-Key: <YOUR_AUTOPOD_ACCESS_TOKEN>`（如需写入 Google Doc，再附加 `X-Google-Access-Token: <GOOGLE_OAUTH_TOKEN>`）
   - Body：`{ "url": "<分享的链接>", "save_to_drive": true, "as_google_doc": true }`
3. 完成后自动写入 Google Doc，在手机 Gemini App 中 `@Google Drive` 选中该文档即可讨论。

### 本地运行云端服务
```bash
pip install -r requirements-cloud.txt
export AUTOPOD_ACCESS_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export GEMINI_API_KEY="your-key"   # 可选同时配置 GROQ_API_KEY
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8080
```

---

## 原有本地批量流水线 (v1 `autopod.py`)
AutoPodTranscript 是一套自动化播客处理流水线工具。支持通过 RSS 源批量提取并高速下载播客音频至本地硬盘，构建个人数字资产库。通过高度模块化设计，下载完成后可选择自动同步至 Google Drive 进行云端备份，或接入本地 AI 模型生成逐字稿，作为构建“听觉笔记系统”的前置引擎。

### 核心特性
- **本地优先归档**：音频文件持久化保存至本地硬盘，目录结构清晰，支持各类本地播放器或 NAS 归档。
- **模块化**：下载、云端同步、AI 转录解耦，可实现仅下载、下载+同步+转录、下载+本地转录。
- **极速并发**：支持多线程并发下载，充分利用网络带宽。
- **智能增量更新**：内置本地与云端双重查重机制，每次运行自动跳过已存在文件，节省时间与流量。
- **代理兼容**：针对国内网络环境优化，支持配置代理（如 Clash）连通海外源和 Google 服务。

### 运行说明
```bash
pip install -r requirements.txt
python autopod.py
```

### 🔒 安全声明
严禁将 `client_secrets.json`、`token.json`、`GEMINI_API_KEY`、`GROQ_API_KEY`、`AUTOPOD_ACCESS_TOKEN` 或你的私有线上部署地址提交至公开的代码仓库。本项目 `.gitignore` 已默认排除凭证与缓存文件。