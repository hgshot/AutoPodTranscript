<p align="center"><img src="assets/icon.svg" alt="AutoPodTranscript" width="76" height="76" /></p>

# 播客逐字稿工作台 (AutoPodTranscript v3)

AutoPodTranscript 是一套面向**个人自部署、严格私有鉴权**的播客链接解析与逐字稿工作台：
- **双 Tab 网页端**：公开静态 `关于 (About)` Tab + 仅限白名单 Google 账号登录的 `控制台 (Console)` Tab
- **Firestore 永久分片存储**：元数据与 180KB UTF-8 正文分片解耦，无惧单文档 `1 MiB` 上限
- **多维度分类 + 开放式 AI 主题词集纳**：按时间 / 节目 / 主播&嘉宾 / 小宇宙风格分类，并支持手动添加任意自定义主题词一键批量归拢
- **工作台编辑 + Google Docs 原地同步 + 只读分享链接**：支持编辑保存、单集可撤销分享页（`/s/<token>`，`noindex`）、一键创建或原地更新 Google Doc 并按 `播客文字稿/<节目名称>/` 分目录归档
- **真实 GCP 资源用量面板**：读取 Firestore 聚合与 Cloud Monitoring 实时指标
- **浏览器插件 v3 (`extension/`)**：`解析 / 历史 / 设置` 三 Tab，智能识别播客页、分步进度条、后台完成桌面通知、云端历史与 `.md` 下载
- **内置私有 MCP 端点 (`POST /mcp`)**：支持 Antigravity / Claude / Cursor 等 Agent

> 🔒 **隐私与安全声明**：本仓库不包含任何真实线上域名、密钥或凭证文件；`/docs`、`/redoc`、`/openapi.json` 及通配 CORS 均已关闭；所有 API 与 MCP 接口均强制要求白名单 Firebase Google 登录或 `AUTOPOD_ACCESS_TOKEN`。

## 环境变量与配置
- `AUTOPOD_ACCESS_TOKEN`（必填）：供浏览器插件 / MCP / 快捷指令使用的私有访问口令
- `GEMINI_API_KEY`：Google AI Studio Key（默认优先调用 `gemini-transcribe-1` 进行长音频逐字转录与词级时间戳分段，摘要与分类使用 `gemini-3.5-flash-lite`；异常自动回退）
- `GROQ_API_KEY`（可选）：Groq Whisper Key（≤24MB 优先走 Groq）
- `GCP_PROJECT_ID` / `FIRESTORE_DATABASE_ID`（或使用本地未提交的 `firebase-applet-config.json`）

## 浏览器插件 v3 安装
1. Chrome / Edge 打开 `chrome://extensions/` → 开启「开发者模式」。
2. 加载（或刷新）本仓库的 `extension/` 目录。
3. 在「设置」Tab 填入你的私有服务地址与 `AUTOPOD_ACCESS_TOKEN`（仅保存于本机 `chrome.storage.local`）。

## MCP 配置示例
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

## 本地开发与测试
```bash
pip install -r requirements-cloud.txt
python3 -m unittest discover -s tests -v
export AUTOPOD_ACCESS_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export GEMINI_API_KEY="your-key"
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8080
```

> 原有的本地批量 RSS 下载脚本 `autopod.py` 依然完整保留在根目录。