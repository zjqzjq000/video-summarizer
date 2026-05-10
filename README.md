# 视频内容AI总结

## 项目简介

用户上传视频 → 自动提取音频 → 语音转文字 → AI 智能总结

## 项目结构

```
├── backend/
│   ├── main.py           # FastAPI 后端
│   └── requirements.txt  # Python 依赖
├── frontend/
│   └── index.html        # 前端页面
└── README.md
```

## 环境要求

| 工具 | 说明 |
|------|------|
| Python 3.10+ | 后端运行环境 |
| ffmpeg | 音视频处理（必需） |
| DeepSeek API Key | AI 总结 |
| OpenAI API Key | Whisper 转写（可选） |

### 安装 ffmpeg

**Windows:**
```powershell
# 方式1：scoop
scoop install ffmpeg

# 方式2：choco
choco install ffmpeg

# 方式3：手动下载
# https://ffmpeg.org/download.html  → 添加到系统 PATH
```

**macOS:**
```bash
brew install ffmpeg
```

**Linux:**
```bash
sudo apt install ffmpeg
```

### 安装 Python 依赖

```bash
cd backend
pip install -r requirements.txt
```

## 配置 API Key

```powershell
# 必填：DeepSeek API Key
set DEEPSEEK_API_KEY=sk-xxxxxxxxxxxxxxxx

# 可选：OpenAI Key（使用 Whisper API 转写）
set OPENAI_API_KEY=sk-xxxxxxxxxxxxxxxx
```

不设置 OPENAI_API_KEY 时，将自动使用本地 Whisper 模型（首次运行会下载 `base` 模型，约 140MB）。

## 启动项目

### 1. 启动后端
```bash
cd backend
python main.py
# 服务启动在 http://localhost:8000
```

### 2. 打开前端
直接用浏览器打开 `frontend/index.html`

## API 接口

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/` | 欢迎页 |
| POST | `/api/upload` | 上传视频并处理 |
| GET | `/api/health` | 健康检查 |

### 处理流程

1. **上传视频** → 保存到 `uploads/`
2. **提取音频** → ffmpeg 转为 16kHz WAV
3. **语音转文字** → Whisper（API/本地）
4. **AI 总结** → DeepSeek V4
5. **返回结果** → 转录文本 + 总结报告

## 技术栈

- **后端**: FastAPI + ffmpeg + Whisper + DeepSeek API
- **前端**: 纯 HTML/CSS/JS（零依赖）
- **API 格式**: OpenAI 兼容
