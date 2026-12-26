🎙️ 播客逐字稿转换器 (AutoPodTranscript v2)
AutoPodTranscript 已升级为**云端优先**的播客解析与逐字稿服务，支持直接丢入 **小宇宙 / Apple Podcasts / RSS / 音频直链**，跳过手动找 RSS 与慢速本地转录，同时打通：
- **MCP Agent**（内置 `POST /mcp` JSON-RPC 端点：Antigravity / Claude / Cursor 等）
- **浏览器插件**（`extension/` Manifest V3 一键解析、复制 Markdown / 打开 Google Doc）
- **手机端 Gemini App**（iOS 快捷指令 / 分享调用云端 → 自动备份到 Google Drive / Google Doc → 在 Gemini App 中 `@Google Drive` 讨论）
- **双免费层 AI 转录后端**：Google AI Studio (`GEMINI_API_KEY`) + Groq Whisper (`GROQ_API_KEY`)，`auto` 模式自动切换与回退。

> 下方完整保留了原有的本地批量 RSS 下载脚本（`autopod.py`）说明。

## 🌐 在线服务地址
- **主域名**：`https://autopod-transcript.cloud.run`
- **默认备用域名**：`https://autopod-transcript-498523907656.asia-south1.run.app`
- **MCP 端点**：`https://autopod-transcript.cloud.run/mcp`
- **健康检查**：`https://autopod-transcript.cloud.run/health`

## 🚀 v2 云端架构与接口

| 接口 | 说明 |
| :--- | :--- |
| `GET /health` | 健康检查与转录后端配置状态 |
| `POST /api/resolve` | 解析小宇宙 / Apple Podcasts / RSS 链接，提取标题、Shownotes、音频直链（免 Key） |
| `POST /api/process` | 单集解析 + 官方字幕短路 / AI 转录 + 缓存 + 可选 Google Drive / Doc 备份（支持 `async_mode: true`） |
| `GET /api/jobs/{job_id}` | 查询异步任务状态与结果 |
| `GET /api/items` | 列出最近已缓存的单集记录 |
| `POST /mcp` | 内置 MCP HTTP 端点（工具：`resolve_podcast`、`get_podcast_transcript`、`list_recent_podcasts`） |

### 环境变量
- `GEMINI_API_KEY`：Google AI Studio API Key（支持原生音频理解，适合长播客）
- `GROQ_API_KEY`：Groq API Key（`whisper-large-v3-turbo` 极速逐字稿，≤24MB 优先走 Groq）
- `GEMINI_MODEL`（可选，默认 `gemini-2.5-flash`）
- `GROQ_WHISPER_MODEL`（可选，默认 `whisper-large-v3-turbo`）
- `DRIVE_FOLDER_ID`（可选，默认备份目录）

### 三种使用场景

#### 1. MCP Agent（Antigravity / Claude / Cursor）
```json
{
  "mcpServers": {
    "autopod": {
      "url": "https://autopod-transcript.cloud.run/mcp"
    }
  }
}
```

#### 2. 浏览器插件使用
1. 打开 Chrome / Edge 的 `chrome://extensions/`，开启「开发者模式」。
2. 点击「加载已解压的扩展程序」，选择本仓库的 `extension/` 目录。
3. 在插件弹窗填写 `https://autopod-transcript.cloud.run`，打开小宇宙 / Apple Podcasts 单集页即可一键解析。

#### 3. 手机端 Gemini App（快捷指令 → Google Doc）
1. 在小宇宙 / Apple Podcasts 点击「分享」。
2. 快捷指令向 `https://autopod-transcript.cloud.run/api/process` 发送 `POST`，请求体：
   ```json
   { "url": "<分享的链接>", "save_to_drive": true, "as_google_doc": true }
   ```
   并在 Header 传入你的 Google OAuth Bearer Token。
3. 完成后自动写入 Google Doc，在手机 Gemini App 中 `@Google Drive` 选中该文档即可讨论。

### 本地运行云端服务
```bash
pip install -r requirements-cloud.txt
export GEMINI_API_KEY="your-key"   # 或 GROQ_API_KEY
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8080
```

---

## 原有本地批量流水线 (v1 `autopod.py`)
AutoPodTranscript 是一套自动化播客处理流水线工具。支持通过 RSS 源批量提取并高速下载播客音频至本地硬盘，构建个人数字资产库。通过高度模块化设计，下载完成后可选择自动同步至 Google Drive 进行云端备份，或接入本地 AI 模型生成逐字稿，作为构建“听觉笔记系统”的前置引擎。

✨ 核心特性
💾 本地优先归档：音频文件持久化保存至本地硬盘，目录结构清晰，支持各类本地播放器或 NAS 归档。

🧩 模块化：下载、云端同步、AI 转录解耦，可实现仅下载、下载+同步+转录、下载+本地转录。

⚡️ 极速并发：支持多线程并发下载，充分利用网络带宽。

🔄 智能增量更新：内置本地与云端双重查重机制，每次运行自动跳过已存在文件，节省时间与流量。

🔗 代理兼容：针对国内网络环境优化，支持配置代理（如 Clash）连通海外源和 Google 服务。

🛠️ 准备工作
1. 基础环境
需安装 Python 3.7 或更高版本。

2. [可选] 配置 Google Drive 云端同步
若需开启自动云端备份（便于后续使用 Colab 免费转录），需配置 Google API：

访问 Google Cloud Console，创建项目并启用 Google Drive API。

配置 OAuth 同意屏幕，创建应用类型为桌面应用的 OAuth 客户端 ID。

下载生成的 JSON 文件，重命名为 client_secrets.json，放置于本项目根目录。

获取目标 Google Drive 文件夹的 ID（提取自浏览器 URL 末尾的字符串）。
(注：若不开启云端同步功能，可跳过此步)

📦 安装与配置
1. 克隆项目与安装依赖
将项目下载到本地后，在终端中运行以下命令安装依赖库：

Bash
git clone https://github.com/YourUsername/AutoPodTranscript.git
cd AutoPodTranscript
pip install -r requirements.txt
2. 核心配置
编辑核心代码文件（如 autopod.py），在顶部的 === 用户配置区 === 根据需求调整参数：

Python
# === 用户配置区 ===

# 1. 基础设置
RSS_FEED_URL = "" # 播客 RSS 源地址
LOCAL_SAVE_DIR = "./Podcast_Downloads"                # 本地音频保存路径

# 2. 流水线开关 (True开启 / False关闭)
ENABLE_GDRIVE_SYNC = True       # 下载完成后，是否同步到 Google Drive
ENABLE_LOCAL_TRANSCRIPT = False # 下载完成后，是否触发本地 AI 转录 (预留接口)

# 3. Google Drive 配置 (开启同步时需填写)
DRIVE_FOLDER_ID = "请在这里填入你的_Folder_ID"

# 4. 下载策略
CHECK_LIMIT = 10     # 每次扫描最新 N 集 (填 0 表示全量扫描)
MAX_WORKERS = 4      # 并发下载线程数
PROXY_URL = "http://127.0.0.1:7890" # 代理地址 (直连请留空 "")
🚀 运行说明
在终端中执行以下命令启动工具：

Bash
python autopod.py
运行逻辑：

脚本读取 RSS 源，比对 LOCAL_SAVE_DIR 目录，仅下载本地缺失的最新集数。

若开启 ENABLE_GDRIVE_SYNC，脚本采用断点续传方式同步文件至 Google Drive（首次运行需通过浏览器完成 Google 账号授权，后续依赖本地 token.json 静默运行）。

若开启 ENABLE_LOCAL_TRANSCRIPT，脚本将触发预设的本地转录模型接口。

💡 逐字稿转录方案
完成音频获取后，提供以下几种转录思路：

方案 A：☁️ 云端零成本转录 (Google Colab + Whisper) [推荐]
若已开启 ENABLE_GDRIVE_SYNC，音频文件已同步至 Google Drive。可利用 Google 提供的免费 GPU 算力进行极速转录，完全不消耗本地电脑性能：

新建笔记本：使用 Google 账号访问 Google Colab 并新建 Notebook。

切换至 GPU：点击菜单栏的 代码执行程序 -> 更改运行时类型，硬件加速器选择 T4 GPU。

挂载云盘：在代码块中运行以下代码，将 Google Drive 挂载至当前环境：

Python
from google.colab import drive
drive.mount('/content/drive')
安装开源转录模型 Whisper：

Bash
!pip install -U openai-whisper
一键转录：读取云盘中的音频文件并输出逐字稿：

Bash
# 替换为网盘内具体的音频路径
!whisper "/content/drive/MyDrive/你的播客文件夹/xxx.mp3" --model large --language zh
获取输出：生成的 .txt 文本及 .srt 字幕文件会自动保存在 Colab 当前目录中。可直接下载，或使用 Python 代码将其移动回 Google Drive 保存。

方案 B：💻 自动化本地插件转录
开启 ENABLE_LOCAL_TRANSCRIPT = True 后，可在代码预留接口中对接本地部署的 faster-whisper，实现“下载 -> 转录 -> 文本输出”的自动化闭环。适用于具备较高性能显卡或 Apple Silicon (M系列) 芯片的设备。

方案 C：📁 第三方工具处理
作为纯粹的“播客批量下载器”使用。将下载至本地 LOCAL_SAVE_DIR 的音频文件，批量导入 MacWhisper、飞书妙记、通义听悟等商业工具或平台进行处理。

🔒 安全声明
使用云端同步功能时，严禁将 client_secrets.json 和 token.json 上传至公开的代码仓库。
本项目已在 .gitignore 文件中默认排除上述文件。在执行 Git 提交时，请务必检查确认，以免造成个人数据泄露。

---

📋 更新日志

## 2026-03-08

### 修复
- **移除全局超时限制**：删除 `socket.setdefaulttimeout(None)` 全局调用，避免影响 OAuth 等其他网络连接；上传函数内部已针对性处理大文件长连接。
- **修复裸异常捕获**：将 `check_file_in_gdrive` 中的裸 `except:` 改为 `except Exception`，防止意外吞掉 `KeyboardInterrupt` 等系统信号。
- **修复 Google Drive token 过期问题**：新增 `_refresh_creds_if_needed()` 方法，在查询和上传前统一刷新已过期凭证，解决多线程场景下出现 401 错误的问题。
- **修复文件扩展名硬编码**：新增 `get_audio_ext()` 方法，从 `enclosure` 的 `type` 属性和 URL 中提取真实扩展名，支持 `.mp3 / .m4a / .ogg / .opus / .aac / .flac / .wav` 等格式，不再一律写死为 `.mp3`。
- **修复剧集排序逻辑**：移除依赖标题字符串猜测顺序的启发式逻辑，改用 RSS `<pubDate>` 字段解析时间戳后降序排列，确保任意播客源均能正确排序。