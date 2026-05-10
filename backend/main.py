"""
VideoLens AI - 视频内容总结 SaaS 服务
FastAPI + Whisper + AI Summary + Stripe
"""

import os
from pathlib import Path

# !!! 必须在导入其他模块之前加载 .env，否则 database.py 等模块读不到环境变量 !!!
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env")
except ImportError:
    pass

import re
import uuid
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Dict, Any

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends, Request
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import subprocess
import requests

from database import init_db, get_setting, get_db, db_fetchone, db_execute, db_fetchall, DB_TYPE as _DB_TYPE
from auth import hash_password, verify_password, create_access_token, get_current_user
from payment import router as payment_router
from emailer import send_result_email

# ---------- 项目路径 ----------
BACKEND_DIR = Path(__file__).parent
PROJECT_DIR = BACKEND_DIR.parent
FRONTEND_DIR = PROJECT_DIR / "frontend"
UPLOAD_DIR = BACKEND_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)

# 自动检测 ffmpeg 路径
def _find_ffmpeg():
    """自动查找 ffmpeg 可执行文件"""
    import shutil
    # 优先从 PATH 查找
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        return ffmpeg_path
    # 从常见安装路径查找
    search_dirs = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Packages",
        Path("C:/ffmpeg/bin"),
        Path(os.environ.get("PROGRAMFILES", "")) / "ffmpeg/bin",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "ffmpeg/bin",
    ]
    for base in search_dirs:
        if base.exists():
            if "WinGet" in str(base):
                for pkg in base.iterdir():
                    if pkg.is_dir() and "ffmpeg" in pkg.name.lower():
                        for sub in pkg.iterdir():
                            bin_dir = sub / "bin" / "ffmpeg.exe"
                            if bin_dir.exists():
                                return str(bin_dir)
            else:
                exe = base / "ffmpeg.exe"
                if exe.exists():
                    return str(exe)
    return "ffmpeg"  # 回退到默认

FFMPEG_PATH = _find_ffmpeg()
_ffmpeg_dir = str(Path(FFMPEG_PATH).parent)
if _ffmpeg_dir not in os.environ.get("PATH", ""):
    os.environ["PATH"] = _ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")

# 初始化数据库
init_db()

app = FastAPI(title="VideoLens AI", version="2.0")
app.include_router(payment_router)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

FRAMES_DIR = BACKEND_DIR / "frames"
FRAMES_DIR.mkdir(exist_ok=True)

# ---------- API Key Helper ----------
def _get_deepseek_key():
    k = get_setting("deepseek_api_key") or os.getenv("DEEPSEEK_API_KEY", "")
    if not k:
        raise RuntimeError("DeepSeek API Key not configured")
    return k

def _get_openai_key():
    return get_setting("openai_api_key") or os.getenv("OPENAI_API_KEY", "")

def _get_deepseek_url():
    return get_setting("deepseek_base_url") or os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")

# ---------- Auth Routes ----------
@app.post("/api/auth/register")
def register(email: str = Form(...), password: str = Form(...)):
    if len(password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    with get_db() as db:
        if db_fetchone(db, "SELECT id FROM users WHERE email = ?", (email,)):
            raise HTTPException(400, "Email already registered")
        db_execute(db, "INSERT INTO users (email, hashed_password) VALUES (?, ?)",
                   (email, hash_password(password)))
        db.commit()
        user = db_fetchone(db, "SELECT * FROM users WHERE email = ?", (email,))
        if not user:
            raise HTTPException(500, "Registration failed, please try again")
        token = create_access_token({"sub": user["id"]})
        return {"token": token, "user": {"id": user["id"], "email": user["email"],
                                          "plan": user["plan"], "credits": user["credits"]}}

@app.post("/api/auth/login")
def login(email: str = Form(...), password: str = Form(...)):
    with get_db() as db:
        user = db_fetchone(db, "SELECT * FROM users WHERE email = ?", (email,))
        if not user or not verify_password(password, user["hashed_password"]):
            raise HTTPException(401, "Invalid email or password")
        token = create_access_token({"sub": user["id"]})
        return {"token": token, "user": {"id": user["id"], "email": user["email"],
                                          "plan": user["plan"], "credits": user["credits"]}}

@app.get("/api/auth/me")
def me(user=Depends(get_current_user)):
    return {"id": user["id"], "email": user["email"], "plan": user["plan"], "credits": user["credits"]}

# ---------- 忘记密码 ----------
@app.post("/api/auth/forgot-password")
def forgot_password(email: str = Form(...)):
    with get_db() as db:
        user = db_fetchone(db, "SELECT id, email FROM users WHERE email = ?", (email,))
        if not user:
            return {"ok": True, "msg": "If the email exists, a reset link has been sent."}
        import uuid as _uuid
        token = _uuid.uuid4().hex
        from datetime import datetime, timedelta, timezone
        expires = datetime.now(timezone.utc) + timedelta(hours=1)
        expires_str = expires.strftime("%Y-%m-%d %H:%M:%S")
        if _DB_TYPE == "mysql":
            cur = db.cursor()
            cur.execute("INSERT INTO password_resets (user_id, token, expires_at) VALUES (%s, %s, %s)",
                       (user["id"], token, expires_str))
            cur.close()
        else:
            db.execute("INSERT INTO password_resets (user_id, token, expires_at) VALUES (?, ?, ?)",
                      (user["id"], token, expires_str))
        db.commit()
        # 发邮件
        site_url = os.getenv("SITE_URL", "http://localhost:8000")
        reset_link = f"{site_url}/app.html?reset={token}"
        try:
            import smtplib
            from email.mime.text import MIMEText
            smtp_host = os.getenv("SMTP_HOST", "")
            if smtp_host:
                msg = MIMEText(f"Click to reset your password:\n\n{reset_link}\n\nThis link expires in 1 hour.", "plain", "utf-8")
                msg["Subject"] = "[VideoLens AI] Password Reset"
                msg["From"] = os.getenv("SMTP_FROM", os.getenv("SMTP_USER", ""))
                msg["To"] = email
                with smtplib.SMTP(smtp_host, int(os.getenv("SMTP_PORT", "587")), timeout=10) as s:
                    s.starttls()
                    s.login(os.getenv("SMTP_USER", ""), os.getenv("SMTP_PASSWORD", ""))
                    s.sendmail(msg["From"], [email], msg.as_string())
                print(f"[PASSWORD RESET] Email sent to {email}")
            else:
                print(f"[PASSWORD RESET] No SMTP configured. Reset link: {reset_link}")
        except Exception as ex:
            print(f"[PASSWORD RESET] Email failed: {ex}, link: {reset_link}")
        return {"ok": True, "msg": "If the email exists, a reset link has been sent."}

@app.post("/api/auth/reset-password")
def reset_password(token: str = Form(...), password: str = Form(...)):
    if len(password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    with get_db() as db:
        r = db_fetchone(db,
            "SELECT user_id, expires_at FROM password_resets WHERE token = ? AND used = 0", (token,))
        if not r:
            raise HTTPException(400, "Invalid or expired reset token")
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        if isinstance(r["expires_at"], str):
            exp = datetime.fromisoformat(r["expires_at"]).replace(tzinfo=timezone.utc)
        else:
            exp = r["expires_at"].replace(tzinfo=timezone.utc)
        if now > exp:
            raise HTTPException(400, "Reset token has expired")
        db_execute(db, "UPDATE users SET hashed_password = ? WHERE id = ?",
                   (hash_password(password), r["user_id"]))
        db_execute(db, "UPDATE password_resets SET used = 1 WHERE token = ?", (token,))
        db.commit()
        return {"ok": True, "msg": "Password has been reset. You may now log in."}

# ---------- Google OAuth ----------
@app.get("/api/auth/google")
def google_login():
    client_id = os.getenv("GOOGLE_CLIENT_ID", "")
    if not client_id:
        raise HTTPException(500, "Google login is not configured")
    redirect_uri = os.getenv("SITE_URL", "http://localhost:8000") + "/api/auth/google/callback"
    scope = "openid email profile"
    auth_url = (
        f"https://accounts.google.com/o/oauth2/v2/auth"
        f"?client_id={client_id}"
        f"&redirect_uri={redirect_uri}"
        f"&response_type=code"
        f"&scope={scope}"
        f"&access_type=offline"
        f"&prompt=select_account"
    )
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url=auth_url)

@app.get("/api/auth/google/callback")
def google_callback(code: str = "", error: str = ""):
    if error:
        site_url = os.getenv("SITE_URL", "http://localhost:8000")
        return RedirectResponse(url=f"{site_url}/app.html?error=google_denied")
    client_id = os.getenv("GOOGLE_CLIENT_ID", "")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "")
    redirect_uri = os.getenv("SITE_URL", "http://localhost:8000") + "/api/auth/google/callback"
    # 换 token
    try:
        token_resp = requests.post("https://oauth2.googleapis.com/token", data={
            "client_id": client_id, "client_secret": client_secret,
            "code": code, "grant_type": "authorization_code",
            "redirect_uri": redirect_uri
        }, timeout=10).json()
    except Exception:
        site_url = os.getenv("SITE_URL", "http://localhost:8000")
        return RedirectResponse(url=f"{site_url}/app.html?error=google_failed")
    access_token = token_resp.get("access_token")
    if not access_token:
        site_url = os.getenv("SITE_URL", "http://localhost:8000")
        return RedirectResponse(url=f"{site_url}/app.html?error=google_failed")
    # 拿用户信息
    try:
        user_info = requests.get("https://www.googleapis.com/oauth2/v2/userinfo",
                                 headers={"Authorization": f"Bearer {access_token}"}, timeout=10).json()
    except Exception:
        site_url = os.getenv("SITE_URL", "http://localhost:8000")
        return RedirectResponse(url=f"{site_url}/app.html?error=google_failed")
    google_id = user_info.get("id", "")
    email = user_info.get("email", "")
    avatar = user_info.get("picture", "")
    if not email:
        site_url = os.getenv("SITE_URL", "http://localhost:8000")
        return RedirectResponse(url=f"{site_url}/app.html?error=google_failed")
    # 创建或查找用户
    with get_db() as db:
        user = db_fetchone(db, "SELECT * FROM users WHERE google_id = ?", (google_id,))
        if not user:
            user = db_fetchone(db, "SELECT * FROM users WHERE email = ?", (email,))
            if user:
                # 已有邮箱账户，绑定 google_id
                db_execute(db, "UPDATE users SET google_id = ?, avatar_url = ? WHERE id = ?",
                          (google_id, avatar, user["id"]))
            else:
                # 新用户
                db_execute(db,
                    "INSERT INTO users (email, hashed_password, google_id, avatar_url) VALUES (?, '', ?, ?)",
                    (email, google_id, avatar))
            db.commit()
            user = db_fetchone(db, "SELECT * FROM users WHERE google_id = ?", (google_id,))
        if not user:
            site_url = os.getenv("SITE_URL", "http://localhost:8000")
            return RedirectResponse(url=f"{site_url}/app.html?error=google_failed")
        token = create_access_token({"sub": user["id"]})
    site_url = os.getenv("SITE_URL", "http://localhost:8000")
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url=f"{site_url}/app.html?token={token}&id={user['id']}")

# ---------- 页面路由 ----------
from fastapi.responses import Response

def _serve_html(filename: str):
    p = FRONTEND_DIR / filename
    if not p.exists(): return HTMLResponse("<h1>404</h1>", 404)
    return FileResponse(str(p), headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/app.html")
def app_page(): return _serve_html("index.html")

@app.get("/setup.html")
def setup_page(): return _serve_html("setup.html")

# 静态文件（JS/CSS/图片等）
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="frontend")

# 关键帧输出目录
FRAMES_DIR = BACKEND_DIR / "frames"
FRAMES_DIR.mkdir(exist_ok=True)

# 挂载关键帧目录（需要先存在再 mount）
@app.get("/frames/{path:path}")
async def serve_frames(path: str):
    """提供关键帧图片"""
    frame_path = FRAMES_DIR / path
    if not frame_path.exists():
        raise HTTPException(404, "图片不存在")
    return FileResponse(str(frame_path))

@app.get("/")
async def landing():
    lp = FRONTEND_DIR / "landing.html"
    if lp.exists(): return FileResponse(str(lp), headers={"Cache-Control": "no-cache"})
    return HTMLResponse("<h1>VideoLens AI</h1>")


# ---------- 核心功能 ----------

def extract_audio(video_path: str) -> str:
    """从视频中提取音频（使用 ffmpeg）"""
    audio_path = video_path.rsplit(".", 1)[0] + ".wav"
    cmd = [
        FFMPEG_PATH, "-i", video_path,
        "-vn",                   # 不要视频流
        "-acodec", "pcm_s16le",  # 16位PCM
        "-ar", "16000",          # 16kHz采样率(Whisper推荐)
        "-ac", "1",              # 单声道
        "-y",                    # 覆盖已存在文件
        audio_path
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"音频提取失败: {result.stderr}")
    return audio_path


def transcribe_with_whisper_api(audio_path: str) -> str:
    """使用 OpenAI Whisper API 转写"""
    if not OPENAI_API_KEY:
        raise RuntimeError("请设置 OPENAI_API_KEY 环境变量")

    from openai import OpenAI
    client = OpenAI(api_key=OPENAI_API_KEY)

    with open(audio_path, "rb") as f:
        transcript = client.audio.transcriptions.create(
            model="whisper-1",
            file=f,
            response_format="verbose_json",
            timestamp_granularities=["segment"]
        )

    # 构建带时间戳的文本
    segments = transcript.segments
    full_text = ""
    for seg in segments:
        start = str(timedelta(seconds=int(seg.start)))
        full_text += f"[{start}] {seg.text.strip()}\n"

    return full_text


def transcribe_with_local_whisper(audio_path: str) -> str:
    """使用本地 Whisper 模型转写（首次运行会下载模型）"""
    import whisper
    model = whisper.load_model("tiny")  # tiny 最快，速度是 base 的 3-4 倍
    result = model.transcribe(audio_path, language="zh")

    full_text = ""
    for seg in result["segments"]:
        start = str(timedelta(seconds=int(seg["start"])))
        full_text += f"[{start}] {seg['text'].strip()}\n"

    return full_text


def summarize_with_deepseek(text: str) -> str:
    """使用 DeepSeek 生成摘要"""
    from openai import OpenAI
    client = OpenAI(api_key=_get_deepseek_key(), base_url=_get_deepseek_url())

    prompt = f"""你是一个专业的视频内容分析助手。请根据以下视频转录文本，生成一份结构清晰的总结报告。

要求：
1. **核心主题**：用一句话概括视频主要内容
2. **关键要点**：列出 3-5 个最重要的观点或信息，用数字编号
3. **详细摘要**：用 200-300 字进行摘要，保留关键细节
4. **行动建议**：如果视频包含教程或建议，总结出可操作的步骤

请用中文输出，格式美观易读。

=== 视频转录文本 ===
{text[:14000]}"""

    response = client.chat.completions.create(
        model="deepseek-v4-flash",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=2000,
        temperature=0.7,
    )

    return response.choices[0].message.content


def extract_keyframes(video_path: str, output_dir: str) -> list:
    """
    使用 ffmpeg 场景检测提取关键帧，只保留画面变化明显的帧
    返回: [{"time": 0, "path": "xxx.jpg"}, ...]
    """
    frames_dir = Path(output_dir)
    frames_dir.mkdir(parents=True, exist_ok=True)
    video_stem = Path(video_path).stem

    # 先获取视频时长
    total_seconds = 180
    try:
        result = subprocess.run(
            [FFMPEG_PATH, "-i", video_path, "-f", "null", "-"],
            capture_output=True, text=True, timeout=15
        )
        m = re.search(r"Duration: (\d+):(\d+):(\d+)\.(\d+)", result.stderr or "")
        if m:
            total_seconds = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    except Exception:
        pass

    frames = []
    scene_threshold = 0.3 if total_seconds < 300 else 0.4  # 短视频敏感，长视频放宽

    try:
        # 用场景检测提取帧，输出为带编号的 jpg
        scene_cmd = [
            FFMPEG_PATH, "-i", video_path,
            "-vf", f"select='gt(scene,{scene_threshold})'",
            "-vsync", "vfr",
            "-q:v", "3",
            "-y",
            "-frames:v", "12",
            str(frames_dir / "scene_%03d.jpg")
        ]
        subprocess.run(scene_cmd, capture_output=True, text=True, timeout=30)
    except Exception:
        pass

    # 收集生成的帧文件
    jpg_files = sorted(frames_dir.glob("scene_*.jpg"))
    
    # 如果场景检测没提取到足够的帧（比如视频变化少），用定时截帧兜底
    if len(jpg_files) < 3:
        interval = max(15, total_seconds // 8)
        current_time = 0
        while current_time < total_seconds and len(jpg_files) < 12:
            frame_path = frames_dir / f"fallback_{current_time:04d}s.jpg"
            try:
                subprocess.run([
                    FFMPEG_PATH, "-ss", str(current_time),
                    "-i", video_path,
                    "-vframes", "1", "-q:v", "3", "-y",
                    str(frame_path)
                ], capture_output=True, text=True, timeout=10)
                if frame_path.exists() and frame_path.stat().st_size > 500:
                    jpg_files.append(frame_path)
            except Exception:
                pass
            current_time += interval

    # 按修改时间排序（更接近视频中的实际顺序）
    jpg_files = sorted(jpg_files, key=lambda p: p.stat().st_mtime)

    # 限制最多 10 张
    jpg_files = jpg_files[:10]

    for f in jpg_files:
        frames.append({
            "time": 0,  # 场景检测模式下时间戳不精确，不显示具体秒数
            "time_str": f"关键帧 {frames_dir.name}",
            "path": f"/frames/{video_stem}/{f.name}"
        })

    return frames


def generate_structured_note(text: str, frames: list) -> str:
    """生成结构化图文笔记"""
    from openai import OpenAI
    client = OpenAI(api_key=_get_deepseek_key(), base_url=_get_deepseek_url())

    # 构建帧时间信息
    frame_info = "\n".join([f"- 截图 #{i+1} @ {f['time_str']}" for i, f in enumerate(frames)])
    
    prompt = f"""你是一个专业的视频笔记整理助手。请根据以下视频转录文本，生成一份**结构化的图文笔记**。

这份笔记将会配合视频截图一起展示，每个章节应标注对应的时间范围。

格式要求：
## 📖 视频笔记

### 章节一：标题（时间范围 00:00 - XX:XX）
- 内容要点 1
- 内容要点 2
- 💡 补充说明

### 章节二：标题（时间范围 XX:XX - XX:XX）
...（以此类推，3-6 个章节）

### 🖼️ 关键画面索引
列出每个章节应该对应哪张截图：
- 章节一 → 截图 #1 (00:00)
- 章节二 → 截图 #4 (XX:XX)
...

可用的截图时间点：
{frame_info}

请用中文输出，格式美观清晰。

=== 视频转录文本 ===
{text[:14000]}"""

    response = client.chat.completions.create(
        model="deepseek-v4-flash",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=2500,
        temperature=0.7,
    )

    return response.choices[0].message.content


def generate_key_points(text: str) -> str:
    """生成重难点分析"""
    from openai import OpenAI
    client = OpenAI(api_key=_get_deepseek_key(), base_url=_get_deepseek_url())

    prompt = f"""你是一个专业的教学内容分析助手。请根据以下视频转录文本，分析其中的**重难点**。

要求：
1. **核心概念**：列出视频中最核心的 3-5 个概念/知识点
2. **难点解析**：对于每个难点，给出详细解释和通俗易懂的类比
3. **易错提醒**：如果内容涉及容易混淆或犯错的地方，特别标注
4. **记忆口诀**：如果适合，提供简短的记忆技巧或口诀
5. **难度评级**：对每个知识点用 ⭐（1-5星）标注难度

格式：
## 🔑 重难点分析

### 核心概念
| 知识点 | 难度 | 重要程度 |
|--------|------|----------|
| xxx    | ⭐⭐⭐ | 🔴 必掌握 |
...

### 难点详解
#### 1. 概念名称 ⭐⭐⭐⭐
**是什么**：...
**通俗理解**：...
**注意事项**：⚠️ ...

请用中文输出。

=== 视频转录文本 ===
{text[:14000]}"""

    response = client.chat.completions.create(
        model="deepseek-v4-flash",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=2500,
        temperature=0.7,
    )

    return response.choices[0].message.content


# ---------- 进度追踪 ----------
task_store: Dict[str, Dict[str, Any]] = {}

def _build_steps(gen_summary: bool, gen_note: bool, gen_keypoints: bool) -> list:
    """构建并行化后的步骤列表（音频+关键帧并行，AI调用并行）"""
    steps = [
        {"id": "extract", "weight": 2},      # 音频提取 + 关键帧（并行）
        {"id": "transcribe", "weight": 10},   # 语音转文字（最慢）
    ]
    ai_count = sum([gen_summary, gen_note, gen_keypoints])
    if ai_count > 0:
        steps.append({"id": "ai", "weight": 3 if ai_count == 1 else 3})  # AI 调用并行，耗时约等于单个
    return steps

def _process_video_task(task_id: str, video_path: Path, audio_path: Path, file_size: float,
                        gen_summary: bool, gen_note: bool, gen_keypoints: bool, user_id: int, user_email: str = ""):
    """后台线程：并行处理视频，大幅提速"""
    task = task_store.get(task_id)
    if not task:
        return

    start_time = time.time()
    try:
        # ====== 阶段1：并行提取音频 + 关键帧 ======
        task["current_step"] = 0
        frames = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            audio_future = pool.submit(extract_audio, str(video_path))
            keyframe_future = None
            if gen_note:
                keyframe_future = pool.submit(
                    extract_keyframes, str(video_path), str(FRAMES_DIR / task_id)
                )
            # 等待音频完成（必须等，后续依赖它）
            audio_path_str = audio_future.result()
            if keyframe_future:
                frames = keyframe_future.result()
                task["frames"] = frames

        # ====== 阶段2：语音转文字（瓶颈，用更快模型）====== 
        task["current_step"] = 1
        if OPENAI_API_KEY:
            full_text = transcribe_with_whisper_api(str(audio_path))
            engine = "OpenAI Whisper API"
        else:
            full_text = transcribe_with_local_whisper(str(audio_path))
            engine = "本地 Whisper (tiny·快速)"
        task["engine"] = engine

        # ====== 阶段3：并行 AI 调用（3 个请求同时发出）======
        task["current_step"] = 2
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = {}
            if gen_summary:
                futures["summary"] = pool.submit(summarize_with_deepseek, full_text)
            if gen_note:
                futures["note"] = pool.submit(generate_structured_note, full_text, frames)
            if gen_keypoints:
                futures["key_points"] = pool.submit(generate_key_points, full_text)

            for name, future in futures.items():
                task[name] = future.result()

        # ====== 完成 ======
        task["status"] = "done"
        task["current_step"] = 3
        task["gen_summary"] = gen_summary
        task["gen_note"] = gen_note
        task["gen_keypoints"] = gen_keypoints
        task["stats"] = {
            "transcript_length": len(full_text),
            "file_size_mb": round(file_size, 2),
            "video_id": task_id
        }

        # 扣额度 + 记录
        modules = ",".join([m for m, ok in [("summary", gen_summary), ("note", gen_note), ("keypoints", gen_keypoints)] if ok])
        result_brief = (task.get("summary", "") or "")[:200]
        with get_db() as db:
            u = db_fetchone(db, "SELECT * FROM users WHERE id = ?", (user_id,))
            credits_after = u["credits"] - 1 if (u and u["plan"] == "free" and u["credits"] > 0) else (u["credits"] if u else 0)
            if u and u["plan"] == "free" and u["credits"] > 0:
                db_execute(db, "UPDATE users SET credits = credits - 1 WHERE id = ?", (user_id,))
            db_execute(db,
                "INSERT INTO usage_logs (user_id, task_id, video_name, duration_sec, modules, result_summary) VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, task_id, task.get("file_name", ""), int(time.time() - start_time), modules, result_brief))
            # 写入消费明细
            db_execute(db,
                "INSERT INTO credit_usage (user_id, task_id, video_name, modules, credits_used, remaining_credits) VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, task_id, task.get("file_name", ""), modules, 1 if (u and u["plan"] == "free") else 0, credits_after))
            db.commit()

        # 发送邮件通知
        if task.get("send_email") and user_email:
            send_result_email(
                user_email,
                task.get("summary", ""),
                task.get("structured_note", ""),
                task.get("key_points", ""),
                task.get("file_name", "")
            )

    except Exception as e:
        task["status"] = "error"
        task["error"] = str(e)
    finally:
        video_path.unlink(missing_ok=True)
        audio_path.unlink(missing_ok=True)


# ---------- 路由 ----------

@app.post("/api/upload")
async def upload_video(
    file: UploadFile = File(...),
    gen_summary: bool = Form(True),
    gen_note: bool = Form(True),
    gen_keypoints: bool = Form(True),
    send_email: bool = Form(False),
    user=Depends(get_current_user),
):
    """上传视频，返回 task_id，后台开始处理"""
    # 额度检查
    if user["plan"] == "free" and user["credits"] <= 0:
        raise HTTPException(402, "Out of credits. Please buy more.")

    if not file.content_type or not file.content_type.startswith("video/"):
        raise HTTPException(400, "Please upload a video file")

    if not gen_summary and not gen_note and not gen_keypoints:
        raise HTTPException(400, "Select at least one module")

    ext = Path(file.filename).suffix or ".mp4"
    task_id = str(uuid.uuid4())[:8]
    video_name = f"{task_id}{ext}"
    video_path = UPLOAD_DIR / video_name
    audio_path = UPLOAD_DIR / f"{task_id}.wav"

    content = await file.read()
    with open(video_path, "wb") as f:
        f.write(content)

    file_size = len(content) / (1024 * 1024)
    if file_size > 500:
        video_path.unlink(missing_ok=True)
        raise HTTPException(400, "视频文件不能超过 500MB")

    steps = _build_steps(gen_summary, gen_note, gen_keypoints)
    total_weight = sum(s["weight"] for s in steps)

    # 初始化任务状态
    task_store[task_id] = {
        "status": "processing",
        "current_step": -1,
        "total_weight": total_weight,
        "steps": steps,
        "start_time": time.time(),
        "file_size_mb": round(file_size, 2),
        "file_name": file.filename,
        "gen_summary": gen_summary,
        "gen_note": gen_note,
        "gen_keypoints": gen_keypoints,
        "send_email": send_email,
    }

    # 启动后台处理线程
    thread = threading.Thread(
        target=_process_video_task,
        args=(task_id, video_path, audio_path, file_size, gen_summary, gen_note, gen_keypoints, user["id"], user["email"]),
        daemon=True
    )
    thread.start()

    return JSONResponse({
        "success": True,
        "task_id": task_id,
        "total_steps": len(steps),
    })


@app.post("/api/process-url")
def process_youtube_url(
    url: str = Form(...),
    gen_summary: bool = Form(True),
    gen_note: bool = Form(True),
    gen_keypoints: bool = Form(True),
    send_email: bool = Form(False),
    user=Depends(get_current_user),
):
    """通过 YouTube 链接处理视频"""
    if user["plan"] == "free" and user["credits"] <= 0:
        raise HTTPException(402, "Out of credits")

    if not gen_summary and not gen_note and not gen_keypoints:
        raise HTTPException(400, "Select at least one module")

    task_id = str(uuid.uuid4())[:8]
    video_filename = f"{task_id}.mp4"
    video_path = UPLOAD_DIR / video_filename
    audio_path = UPLOAD_DIR / f"{task_id}.wav"

    try:
        # yt-dlp 下载音频
        import shutil, sys
        ytdlp_path = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
        if not ytdlp_path:
            # 在 pip 用户目录中查找
            for d in [Path(sys.executable).parent, Path.home() / "AppData/Roaming/Python/Python39/Scripts"]:
                p = d / "yt-dlp.exe"
                if p.exists(): ytdlp_path = str(p); break
        if not ytdlp_path:
            ytdlp_path = "yt-dlp"
        dl_cmd = [
            ytdlp_path,
            "-f", "bestaudio/best",
            "-o", str(video_path),
            "--no-playlist",
            "--socket-timeout", "30",
            url
        ]
        result = subprocess.run(dl_cmd, capture_output=True, text=True, timeout=300)
        if not video_path.exists():
            # 回退：尝试下载完整视频
            dl_cmd = [ytdlp_path, "-f", "best", "-o", str(video_path), "--no-playlist", url]
            subprocess.run(dl_cmd, capture_output=True, text=True, timeout=600)

        if not video_path.exists() or video_path.stat().st_size < 1024:
            raise RuntimeError("Failed to download video. Check URL or try uploading the file directly.")

        file_size = video_path.stat().st_size / (1024 * 1024)
        video_title = url.split("v=")[-1].split("&")[0] if "youtube" in url or "youtu.be" in url else url[:50]

    except subprocess.TimeoutExpired:
        raise HTTPException(400, "Download timeout. Video may be too long.")
    except Exception as e:
        video_path.unlink(missing_ok=True)
        raise HTTPException(400, f"Download failed: {str(e)}")

    # 和上传一样的后续流程
    steps = _build_steps(gen_summary, gen_note, gen_keypoints)
    total_weight = sum(s["weight"] for s in steps)

    task_store[task_id] = {
        "status": "processing", "current_step": -1,
        "total_weight": total_weight, "steps": steps,
        "start_time": time.time(), "file_size_mb": round(file_size, 2),
        "file_name": video_title, "gen_summary": gen_summary,
        "gen_note": gen_note, "gen_keypoints": gen_keypoints,
        "send_email": send_email,
    }

    thread = threading.Thread(
        target=_process_video_task,
        args=(task_id, video_path, audio_path, file_size, gen_summary, gen_note, gen_keypoints, user["id"], user["email"]),
        daemon=True
    )
    thread.start()

    return JSONResponse({"success": True, "task_id": task_id, "total_steps": len(steps)})


@app.get("/api/progress/{task_id}")
async def get_progress(task_id: str):
    """获取任务进度"""
    task = task_store.get(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")

    if task["status"] == "error":
        return JSONResponse({"status": "error", "error": task.get("error", "处理失败")})

    steps = task.get("steps", [])
    total_weight = task.get("total_weight", 1)
    current_step = task.get("current_step", -1)
    
    completed_weight = 0
    for i in range(min(current_step, len(steps))):
        completed_weight += steps[i]["weight"]

    elapsed = time.time() - task.get("start_time", time.time())
    if completed_weight > 0 and current_step < len(steps):
        eta = int(elapsed / completed_weight * (total_weight - completed_weight))
    else:
        eta = -1

    # 阶段名称
    phase_names = {0: "提取音视频", 1: "语音转文字", 2: "AI 生成中"}
    phase = phase_names.get(current_step, "")

    return JSONResponse({
        "status": task["status"],
        "percent": min(99, int(completed_weight / total_weight * 100)) if task["status"] != "done" else 100,
        "phase": phase,
        "elapsed_sec": int(elapsed),
        "eta_sec": eta,
    })


@app.get("/api/result/{task_id}")
async def get_result(task_id: str):
    """获取处理结果"""
    task = task_store.get(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task["status"] == "error":
        raise HTTPException(500, task.get("error", "处理失败"))
    if task["status"] != "done":
        raise HTTPException(425, "处理尚未完成")

    return JSONResponse({
        "success": True,
        "summary": task.get("summary", ""),
        "structured_note": task.get("structured_note", ""),
        "key_points": task.get("key_points", ""),
        "frames": task.get("frames", []),
        "engine": task.get("engine", ""),
        "gen_summary": task.get("gen_summary", True),
        "gen_note": task.get("gen_note", True),
        "gen_keypoints": task.get("gen_keypoints", True),
        "stats": task.get("stats", {}),
    })

@app.get("/api/history")
def get_history(user=Depends(get_current_user)):
    with get_db() as db:
        rows = db_fetchall(db,
            "SELECT id, task_id, video_name, duration_sec, modules, result_summary, success, created_at "
            "FROM usage_logs WHERE user_id = ? ORDER BY created_at DESC LIMIT 50",
            (user["id"],))
    return {"history": [dict(r) for r in rows]}

@app.get("/api/history/{task_id}")
def get_history_detail(task_id: str, user=Depends(get_current_user)):
    task = task_store.get(task_id)
    if not task or task.get("status") != "done":
        raise HTTPException(404, "Result expired. View again after reprocessing.")
    return {"summary": task.get("summary",""), "structured_note": task.get("structured_note",""),
            "key_points": task.get("key_points",""), "frames": task.get("frames",[]),
            "stats": task.get("stats",{}), "engine": task.get("engine",""), "gen_summary": task.get("gen_summary",True),
            "gen_note": task.get("gen_note",True), "gen_keypoints": task.get("gen_keypoints",True)}

@app.post("/api/feedback")
def submit_feedback(message: str = Form(...), user=Depends(get_current_user)):
    with get_db() as db:
        db_execute(db, "INSERT INTO feedback (user_id, message) VALUES (?, ?)",
                   (user["id"], message[:2000]))
        db.commit()
    return {"ok": True, "message": "Thank you for your feedback!"}

# ─── 账单 / 消费明细 ───
@app.get("/api/billing")
def get_billing(user=Depends(get_current_user)):
    """返回用户的完整账单：购买记录 + 消费记录"""
    with get_db() as db:
        orders = db_fetchall(db,
            "SELECT id, paypal_order_id, pack_name, credits, amount, currency, status, refund_amount, created_at "
            "FROM orders WHERE user_id = ? ORDER BY created_at DESC", (user["id"],))
        usage = db_fetchall(db,
            "SELECT id, task_id, video_name, modules, credits_used, remaining_credits, created_at "
            "FROM credit_usage WHERE user_id = ? ORDER BY created_at DESC LIMIT 50", (user["id"],))
        total_spent = db_fetchone(db, "SELECT COALESCE(SUM(amount), 0) as total FROM orders WHERE user_id = ? AND status = 'completed'", (user["id"],))
        total_credits_bought = db_fetchone(db, "SELECT COALESCE(SUM(credits), 0) as total FROM orders WHERE user_id = ? AND status = 'completed'", (user["id"],))
        total_credits_used = db_fetchone(db, "SELECT COALESCE(SUM(credits_used), 0) as total FROM credit_usage WHERE user_id = ?", (user["id"],))
    return {
        "orders": [dict(r) for r in orders],
        "usage": [dict(r) for r in usage],
        "summary": {
            "total_spent": float(total_spent["total"]) if total_spent else 0,
            "credits_bought": int(total_credits_bought["total"]) if total_credits_bought else 0,
            "credits_used": int(total_credits_used["total"]) if total_credits_used else 0,
            "credits_left": user["credits"]
        }
    }


@app.get("/api/health")
async def health_check():
    checks = {"ffmpeg": False, "db": False, "deepseek": False}
    try:
        r = subprocess.run([FFMPEG_PATH, "-version"], capture_output=True)
        checks["ffmpeg"] = r.returncode == 0
    except Exception:
        pass
    try:
        with get_db() as db:
            db.execute("SELECT 1").fetchone()
        checks["db"] = True
    except Exception:
        pass
    try:
        checks["deepseek"] = bool(_get_deepseek_key())
    except Exception:
        pass
    return checks

# 管理员设置（需要 admin token）
import secrets as _secrets

def _verify_admin(request: Request):
    """验证管理员身份：header 中的 Admin-Token 或 .env 中的 ADMIN_TOKEN"""
    admin_token = os.getenv("ADMIN_TOKEN", "").strip()
    if not admin_token:
        # 首次使用自动生成并打印
        admin_token = _secrets.token_urlsafe(32)
        print(f"\n{'='*60}")
        print(f"[ADMIN] Auto-generated admin token: {admin_token}")
        print(f"[ADMIN] Add ADMIN_TOKEN={admin_token} to .env to persist it")
        print(f"[ADMIN] Or use this token in requests: Header 'Admin-Token: {admin_token}'")
        print(f"{'='*60}\n")
        os.environ["ADMIN_TOKEN"] = admin_token
    req_token = request.headers.get("Admin-Token", "")
    if req_token != admin_token:
        raise HTTPException(403, "Unauthorized: missing or invalid admin token")
    return True

@app.post("/api/admin/settings")
async def update_settings(request: Request, key: str = Form(...), value: str = Form(...)):
    _verify_admin(request)
    with get_db() as db:
        exists = db_fetchone(db, "SELECT id FROM settings WHERE `key` = ?", (key,))
        if exists:
            db_execute(db, "UPDATE settings SET value = ? WHERE `key` = ?", (value, key))
        else:
            db_execute(db, "INSERT INTO settings (`key`, value) VALUES (?, ?)", (key, value))
        db.commit()
    return {"ok": True}

@app.get("/api/admin/settings")
async def list_settings(request: Request):
    _verify_admin(request)
    with get_db() as db:
        rows = db_fetchall(db, "SELECT `key`, value FROM settings")
    return {r["key"]: r["value"] if "secret" not in r["key"].lower() and "key" not in r["key"].lower() else "***" for r in rows}

# ---------- 启动 ----------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
