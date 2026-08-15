#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量自动化视频流水线（GPT Image2 -> omni-flash -> 音乐 -> OpenMontage 成片）

一条龙把一个（或多个）电商故事板批量做成 16:9 的 20 秒亚马逊宣传视频：

    故事板 HTML / 参考图
        -> GPT Image2 逐镜头生成 16:9 高清静帧（锁定同一产品）
        -> omni-flash 逐镜头图生视频（每段 6 秒，按画板镜头语言）
        -> Suno v4.5 生成一条连续纯音乐（或复用已有音乐）
        -> OpenMontage 裁剪/拼接/调色/混音 -> outputs/<成片.mp4>

最简用法（只需故事板）：
    # 单个故事板
    python batch_video_pipeline.py "D:/boards/我的包包_分镜画板.html"

    # 批量：一个文件夹里的所有故事板 / 通配符
    python batch_video_pipeline.py "D:/boards/*.html"
    python batch_video_pipeline.py "D:/boards"

高级用法（可选配置文件）：
    # 2) 用 jobs.json 精细控制（产品描述、时间轴、音乐复用等）
    python batch_video_pipeline.py --config jobs.json

    # 3) 只跑指定任务 / 指定步骤 / 强制重跑
    python batch_video_pipeline.py --config jobs.json --jobs 包A,包B --steps images,clips
    python batch_video_pipeline.py --config jobs.json --force

    # 4) 只检查配置和计划，不发请求
    python batch_video_pipeline.py --config jobs.json --dry-run

输入故事板后，脚本会自动解析 8 个镜头、产品描述、时间轴和参考图，
依次执行 GPT Image2 出图 -> omni-flash 出视频 -> 生成音乐 -> OpenMontage 成片。
配置字段说明见同目录 README.md 与 jobs.example.json。
"""

from __future__ import annotations

import argparse
import base64
import glob
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    from PIL import Image
except ImportError:
    Image = None  # type: ignore

# ---------------------------------------------------------------------------
# 平台 / 路径常量
# ---------------------------------------------------------------------------

PLATFORM_BASE = "https://api.lk888.ai/api"
GENERATE_URL = f"{PLATFORM_BASE}/v1/media/generate"
STATUS_URL = f"{PLATFORM_BASE}/v1/skills/task-status"
BALANCE_URL = f"{PLATFORM_BASE}/v1/skills/balance"

OPENMONTAGE_HOME = Path(
    os.environ.get("OPENMONTAGE_HOME", r"C:\Users\LENOVO\Documents\Codex\OpenMontage")
)
DEFAULT_FFMPEG = r"C:\Users\LENOVO\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-8.1.2-full_build\bin\ffmpeg.exe"

HTTP_TIMEOUT = 300

NO_TEXT = (
    "No text, no watermark, no logo, no caption, no subtitles, no narration, no "
    "dialogue. Photorealistic cinematic 16:9 commercial footage style."
)

PRODUCT_LOCK = (
    "The product must remain exactly the same as in the reference images: same shape, "
    "proportion, material, texture, color, stitching, hardware and structure; never "
    "redesign it, never add logos or decorations, only change camera angle, framing, "
    "environment and how it is carried."
)


# ---------------------------------------------------------------------------
# 平台 API（标准库实现，含 Windows TLS/代理修复）
# ---------------------------------------------------------------------------

def _ssl_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _opener():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=_ssl_ctx()),
    )


def load_api_key() -> str:
    """读取 API Key：环境变量 -> .env 文件 -> 运行时交互输入（无需额外创建文件）。"""
    key = (os.environ.get("API_KEY") or os.environ.get("LK666_API_KEY") or "").strip()
    if key:
        return key
    for env_file in (Path.cwd() / ".env", Path(__file__).resolve().parent / ".env"):
        if not env_file.is_file():
            continue
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("API_KEY="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return val
    # 运行时交互输入（无需创建任何文件；普通可见输入，兼容双击运行的 cmd 窗口）
    print("② 请输入你的 API Key（AI大模型聚合平台，https://mu.lk666.ai 获取）:", flush=True)
    for attempt in range(3):
        try:
            if sys.stdin.isatty():
                key = input("API Key: ")
            else:
                # 非交互环境（管道/脚本调用）也支持从 stdin 读一行
                key = input()
        except (EOFError, OSError):
            key = ""
        key = (key or "").strip()
        if key:
            return key
        print("API Key cannot be empty. Please try again.", flush=True)
    raise SystemExit(
        "No API Key provided. Please type your API Key when prompted, "
        "or set the environment variable API_KEY."
    )


def api_request(method: str, url: str, api_key: str, payload: dict | None = None) -> dict:
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _opener().open(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        try:
            err = json.loads(body).get("error", {})
            msg = err.get("message") or body
            etype = err.get("type") or "http_error"
        except json.JSONDecodeError:
            msg, etype = body or str(e), "http_error"
        raise RuntimeError(f"[{e.code}] {etype}: {msg}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"网络请求失败: {e.reason}") from e


def check_balance(api_key: str) -> dict:
    return api_request("GET", BALANCE_URL, api_key)


def submit_task(api_key: str, model: str, prompt: str, params: dict, notify_url: str | None = None) -> int:
    body: dict = {"model": model, "prompt": prompt, "params": params}
    if notify_url:
        body["notify_url"] = notify_url
    resp = api_request("POST", GENERATE_URL, api_key, payload=body)
    if resp.get("code") != 200:
        msg = resp.get("msg") or resp.get("error", {}).get("message", "未知错误")
        if resp.get("code") == 402:
            msg += "（算力余额不足，请到 https://mu.lk666.ai 充值）"
        raise RuntimeError(f"提交任务失败 code={resp.get('code')}: {msg}")
    tid = (resp.get("data") or {}).get("task_id")
    if tid is None:
        raise RuntimeError(f"响应缺少 data.task_id: {json.dumps(resp, ensure_ascii=False)}")
    return int(tid)


def get_task_status(api_key: str, task_id: int) -> dict:
    return api_request("GET", f"{STATUS_URL}?task_id={task_id}", api_key)


def poll_task(api_key: str, task_id: int, interval: int = 8, timeout: int = 3600,
              log: bool = True) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        try:
            st = get_task_status(api_key, task_id)
        except Exception as e:
            print(f"  [poll retry] task={task_id}: {e}", flush=True)
            time.sleep(interval)
            continue
        if log:
            print(f"[任务 {task_id}] state={st.get('state')} progress={st.get('progress')} "
                  f"cost={st.get('cost')}", flush=True)
        if st.get("is_final"):
            return st
        if time.monotonic() >= deadline:
            return st
        time.sleep(interval)


def download_result(result_url: str, save_dir: Path, tag: str, attempts: int = 4) -> Path:
    save_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(result_url.split("?")[0]).suffix or ".mp4"
    out = save_dir / f"{tag}{suffix}"
    last_err = None
    for n in range(1, attempts + 1):
        try:
            with _opener().open(result_url, timeout=HTTP_TIMEOUT) as r, open(out, "wb") as f:
                while True:
                    chunk = r.read(1 << 16)
                    if not chunk:
                        break
                    f.write(chunk)
            if out.stat().st_size < 10240:
                raise ValueError(f"下载文件过小: {out.stat().st_size} 字节")
            return out
        except Exception as e:
            last_err = e
            print(f"[download retry {n}/{attempts}] {e}", flush=True)
            time.sleep(10 * n)
    raise last_err


def to_b64_data(path: Path, max_edge: int = 1280, quality: int = 88) -> str:
    img = Image.open(path).convert("RGB")
    if max(img.size) > max_edge:
        ratio = max_edge / max(img.size)
        img = img.resize((int(img.size[0] * ratio), int(img.size[1] * ratio)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return f"data:image/jpeg;base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def find_ffmpeg() -> str:
    cand = os.environ.get("FFMPEG", "")
    if cand and Path(cand).exists():
        return cand
    if Path(DEFAULT_FFMPEG).exists():
        return DEFAULT_FFMPEG
    which = shutil.which("ffmpeg")
    if which:
        return which
    raise SystemExit("未找到 ffmpeg，请设置环境变量 FFMPEG 指向 ffmpeg.exe")


def strip_tags(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s).strip()


def load_json(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_timeline_from_badges(shots: list[dict]) -> list[float]:
    """从画板时间轴徽标（如 '镜头2 · 00:02–00:04.2'）解析每段时长。"""
    out: list[float] = []
    for s in shots:
        # 标准格式：00:02–00:04.2
        m = re.search(r"(\d+):(\d+(?:\.\d+)?)\s*[-–—~]\s*(\d+):(\d+(?:\.\d+)?)", s.get("badge", ""))
        if m:
            h1, m1, h2, m2 = int(m.group(1)), float(m.group(2)), int(m.group(3)), float(m.group(4))
            start, end = h1 * 60 + m1, h2 * 60 + m2
            out.append(round(end - start, 1))
            continue
        # 简洁格式：镜头 1｜0–2s / 8–12s
        m = re.search(r"(\d+)\s*[-–—~]\s*(\d+)\s*s", s.get("badge", ""))
        if m:
            out.append(float(int(m.group(2)) - int(m.group(1))))
    return out or [2.0, 2.2, 2.3, 2.2, 2.2, 3.0, 3.0, 3.1]


# ---------------------------------------------------------------------------
# 故事板解析 / 自动提示词
# ---------------------------------------------------------------------------

def extract_storyboard(html_path: Path, refs_dir: Path) -> dict:
    """解析画板 HTML：8 个镜头（标题/描述/镜头语言/提示词/缩略图）+ 内嵌参考图 + 全局提示词。"""
    html = html_path.read_text(encoding="utf-8")
    clean = re.sub(r"<(style|script)\b[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    refs_dir.mkdir(parents=True, exist_ok=True)

    def text_of(block: str, cls: str) -> str:
        m = re.search(rf'<div class="{re.escape(cls)}">(.*?)</div>', block, flags=re.S)
        return strip_tags(m.group(1)) if m else ""

    def attr(block: str, tag: str, name: str) -> str:
        m = re.search(rf"<{tag}\b[^>]*\b{re.escape(name)}=\"([^\"]*)\"", block, flags=re.S)
        return m.group(1) if m else ""

    shots = []
    for i, block in enumerate(re.findall(r'<article class="shot">(.*?)</article>', clean, flags=re.S), start=1):
        title_m = re.search(r'<div class="shot-title">(.*?)</div>', block, flags=re.S)
        title = strip_tags(title_m.group(1)) if title_m else ""
        thumb = attr(block, "img", "src")
        img_file = None
        if thumb.startswith("data:"):
            mime = re.search(r"data:([^;]+)", thumb).group(1)
            ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}.get(mime, ".bin")
            img_file = refs_dir / f"shot{i:02d}{ext}"
            img_file.write_bytes(base64.b64decode(thumb.split(",", 1)[1]))
        shots.append({
            "id": f"shot{i:02d}",
            "badge": text_of(block, "badge"),
            "title": title,
            "desc": text_of(block, "shot-desc"),
            "camera": text_of(block, "camera"),
            "prompt": text_of(block, "prompt"),
            "thumb": str(img_file) if img_file else None,
        })

    # 兼容第二种画板模板：<div class="shot"><b>镜头 1｜0–2s</b><span>描述</span></div>
    if not shots:
        for i, block in enumerate(
            re.findall(r'<div class="shot">(.*?)</div>', clean, flags=re.S), start=1
        ):
            bm = re.search(r"<b>(.*?)</b>", block, flags=re.S)
            title = strip_tags(bm.group(1)) if bm else ""
            sm = re.search(r"<span>(.*?)</span>", block, flags=re.S)
            desc = strip_tags(sm.group(1)) if sm else ""
            shots.append({
                "id": f"shot{i:02d}",
                "badge": title,
                "title": title,
                "desc": desc,
                "camera": "",
                "prompt": desc,
                "thumb": None,
            })

    # 信息卡（主题/主角/场景/色调…）与页脚（产品外观锁定原则）
    cards = {}
    for cm in re.finditer(
        r'<div class="card"><div class="label">(.*?)</div><div class="value">(.*?)</div></div>',
        clean, flags=re.S,
    ):
        cards[strip_tags(cm.group(1))] = strip_tags(cm.group(2))

    # 其余内嵌图（人物/环境参考）按出现顺序保存
    extras = []
    for i, m in enumerate(re.finditer(r'<img src="(data:[^"]+)"[^>]*>', clean), start=1):
        uri = m.group(1)
        head, b64 = uri.split(",", 1)
        mime = re.search(r"data:([^;]+)", head).group(1)
        ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}.get(mime, ".bin")
        f = refs_dir / f"ref{i:02d}{ext}"
        f.write_bytes(base64.b64decode(b64))
        extras.append(str(f))
    g = re.search(r'<section class="global">(.*?)</section>', clean, flags=re.S)
    global_prompt = strip_tags(g.group(1)) if g else ""
    foot = re.search(r'<div class="footer">(.*?)</div>', clean, flags=re.S)
    footer = strip_tags(foot.group(1)) if foot else ""
    if footer and "产品" in footer:
        global_prompt = (global_prompt + "\n" + footer).strip()
    if cards:
        global_prompt = (
            global_prompt + "\n" + "；".join(f"{k}：{v}" for k, v in cards.items())
        ).strip()
    return {
        "shots": shots,
        "extra_refs": extras,
        "global_prompt": global_prompt,
        "cards": cards,
    }


def auto_product_desc(board: dict) -> str:
    """从画板全局提示词自动提取产品描述（产品是……。）。"""
    gp = board.get("global_prompt", "")
    m = re.search(r"产品是[^。]*。", gp)
    if m:
        desc = m.group(0).strip()
        return re.sub(r"（[^）]*）$", "", desc).strip()
    m = re.search(r"产品外观锁定原则[:：]?\s*(.*?)(?:；|。|$)", gp)
    if m:
        return m.group(1).strip()
    m2 = re.search(r"产品[^。]{8,120}。", gp)
    return m2.group(0).strip() if m2 else ""


DEFAULT_IMAGE_BOARD_TIMELINE = [2.0, 2.2, 2.3, 2.2, 2.2, 3.0, 3.0, 3.1]


def default_image_board_shots() -> list[dict]:
    """图片画板识别失败时的通用 8 镜头模板（针对女包/箱包类产品）。"""
    tmpl = [
        ("镜头 1｜英雄产品", "暖调影棚中产品正面独立呈现，建立轮廓与质感。", "35mm，低机位微推近，轻微横移，产品居中。"),
        ("镜头 2｜材质特写", "微距特写产品表面材质与纹理，强调触感与细节。", "85mm 微距，缓慢横向滑轨，浅景深。"),
        ("镜头 3｜容量展示", "俯拍打开包口，手机、钱包等日常物品自然摆放，体现容量。", "俯拍 90°，轻微下压，构图干净。"),
        ("镜头 4｜内部结构", "手部自然打开包口，展示内里、分区与收纳结构。", "50mm 近景，镜头向内缓慢推进。"),
        ("镜头 5｜功能特写", "侧袋/小口袋放入随身小物，展示快速取放。", "70mm 特写，侧前方 45°，短距推近。"),
        ("镜头 6｜街头生活", "欧美女性秋冬街头通勤，单肩/斜挎自然行走。", "50mm 跟拍，轻微手持感，背景虚化。"),
        ("镜头 7｜穿搭适配", "欧美女性秋冬穿搭，产品与大衣针织搭配自然。", "35mm 中景，侧前方缓慢环绕。"),
        ("镜头 8｜收尾定格", "高级生活方式收尾，产品近景稳定定格，留下品牌感。", "50mm 轻微推近，最后稳定定格。"),
    ]
    shots = []
    for i, (title, desc, camera) in enumerate(tmpl, start=1):
        shots.append({
            "id": f"shot{i:02d}", "badge": title, "title": title,
            "desc": desc, "camera": camera, "prompt": desc, "thumb": None,
            "duration": DEFAULT_IMAGE_BOARD_TIMELINE[i - 1],
        })
    return shots


def extract_storyboard_from_image(image_path: Path) -> dict:
    """识别图片画板：产品描述 + 镜头 JSON。失败返回 {}。

    优先走云端视觉模型（OpenAI 兼容接口，默认聚合平台 qwen3.7-plus，
    与出图/出视频共用同一个 API Key）；没有 Key 时回退本地 Ollama。
    可用环境变量覆盖：VISION_MODEL / VISION_API_BASE / VISION_API_KEY。
    """
    model = os.environ.get("VISION_MODEL", "qwen3.7-plus")
    try:
        import requests

        img = Image.open(image_path).convert("RGB")
        img.thumbnail((1280, 1280), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        b64 = base64.b64encode(buf.getvalue()).decode()
        prompt = (
            "这是一张电商产品的故事板/分镜画板图片。请仔细观察后只输出一个 JSON，"
            "不要任何其他文字、不要 markdown 代码块。格式："
            '{"product":"一句话产品外观描述（颜色/材质/结构/五金）",'
            '"shots":[{"title":"镜头标题","desc":"画面内容描述","camera":"镜头语言","duration":时长秒数}]}'
            "要求：shots 提取画面中可见的镜头（通常 8 个），duration 从画板时间轴读取"
            "（读不到就给 2-3 之间的数）；如果图片只是产品图没有分镜，"
            "product 写产品描述，shots 给空数组 []。"
        )

        api_key = (
            os.environ.get("VISION_API_KEY")
            or os.environ.get("API_KEY")
            or os.environ.get("LK666_API_KEY")
            or ""
        ).strip()
        if api_key:
            base = os.environ.get(
                "VISION_API_BASE", "https://api.lk888.ai/v1"
            ).rstrip("/")
            payload = {
                "model": model,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "image_url",
                         "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        {"type": "text", "text": prompt},
                    ],
                }],
                "stream": False,
            }
            resp = requests.post(
                f"{base}/chat/completions", json=payload, timeout=600,
                headers={"Authorization": f"Bearer {api_key}"},
                proxies={"http": None, "https": None},
            )
            resp.raise_for_status()
            text = resp.json()["choices"][0]["message"]["content"]
        else:
            # 本地 Ollama 回退（VISION_MODEL 形如 qwen2.5vl:3b）
            payload = {
                "model": model if ":" in model else "qwen2.5vl:3b",
                "messages": [{"role": "user", "content": prompt, "images": [b64]}],
                "stream": False,
                "options": {"num_ctx": 8192},
            }
            resp = requests.post(
                "http://localhost:11434/api/chat", json=payload, timeout=600,
                proxies={"http": None, "https": None},
            )
            resp.raise_for_status()
            text = resp.json()["message"]["content"]

        m = re.search(r"\{.*\}", text, re.S)
        data = json.loads(m.group(0)) if m else {}
        shots = []
        for i, s in enumerate(data.get("shots") or [], start=1):
            if not isinstance(s, dict):
                continue
            desc = str(s.get("desc") or "").strip()
            if not desc:
                continue
            title = str(s.get("title") or f"镜头 {i}").strip()
            camera = str(s.get("camera") or "").strip()
            try:
                dur = max(1.0, min(4.0, float(s.get("duration") or 2.0)))
            except (TypeError, ValueError):
                dur = 2.0
            shots.append({
                "id": f"shot{i:02d}", "badge": title, "title": title,
                "desc": desc, "camera": camera, "prompt": desc, "thumb": None,
                "duration": dur,
            })
        return {"product_desc": str(data.get("product") or "").strip(), "shots": shots}
    except Exception as e:
        print(f"[vision] 图片画板识别失败: {e}", flush=True)
        return {}


def auto_jobs_from_storyboards(paths: list[Path]) -> list[dict]:
    """只给故事板路径，自动生成任务定义（其余字段由 assemble_shots 自动补齐）。"""
    jobs = []
    for f in paths:
        title = clean_storyboard_title(f.stem)
        jid = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", title).strip("-")
        job = {
            "id": jid,
            "title": title,
            "output_filename": f"{title}-亚马逊宣传视频-16x9-20s.mp4",
        }
        if f.suffix.lower() == ".html":
            job["storyboard_html"] = str(f.resolve())
        else:
            job["storyboard_image"] = str(f.resolve())
        jobs.append(job)
    return jobs


def clean_storyboard_title(stem: str) -> str:
    """把画板文件名清理成产品名：去掉 Amazon20秒 / GPT-Image2 / 电影级分镜画板 等模板后缀。"""
    for pat in (
        r"Amazon\s*\d+\s*秒.*$",
        r"Amazon\s*\d+\s*s.*$",
        r"亚马逊\s*\d+\s*秒.*$",
        r"GPT-?[Ii]mage\s*2.*$",
        r"电影级.*$",
        r"电影级分镜画板.*$",
        r"分镜画板.*$",
        r"Storyboard.*$",
        r"Production\s*Board.*$",
        r"[_\-]+$",
    ):
        stem = re.sub(pat, "", stem).strip()
    stem = re.sub(r"[\s_\-]+", "-", stem).strip("-")
    return stem or "我的产品"


def is_lifestyle_shot(shot: dict) -> bool:
    text = shot.get("title", "") + shot.get("desc", "") + shot.get("prompt", "")
    scene = any(k in text for k in ("街头", "街道", "生活", "穿搭", "收尾", "办公楼", "办公室", "林荫", "城市"))
    person = any(k in text for k in ("女性", "人物", "女士", "女人", "穿着", "她"))
    return scene and person


def auto_image_prompt(shot: dict, product_desc: str | None = None) -> str:
    base = shot.get("prompt", "") or shot.get("desc", "")
    base = re.sub(r"^画面生成提示词[:：]?\s*", "", base).strip()
    lock = (f"【产品锁定】{product_desc}。{PRODUCT_LOCK}" if product_desc else PRODUCT_LOCK)
    return f"电影级高级秋冬电商广告分镜，16:9 横版：{base} {lock} {NO_TEXT}"


def auto_video_prompt(shot: dict, product_desc: str | None = None) -> str:
    desc = re.sub(r"^描述[:：]?\s*", "", shot.get("desc", "")).strip()
    cam = re.sub(r"^镜头语言[:：]?\s*", "", shot.get("camera", "")).strip()
    lock = (f"Keep the exact product from the reference images: {product_desc}. {PRODUCT_LOCK}" if product_desc else PRODUCT_LOCK)
    return (
        "Single continuous shot, no cuts, 16:9 cinematic commercial footage: "
        f"{desc} Camera: {cam}. {lock} {NO_TEXT}"
    )


def mutate_video_prompt(original: str, attempt: int) -> str:
    """视频生成失败时按尝试次数自动改写提示词。

    attempt 0 = 原提示词；1 = 简化动作；2 = 通用兜底（更易成功）。
    """
    if attempt <= 0:
        return original
    if attempt == 1:
        return (
            original.rstrip()
            + " Simplify the motion: use a slower and gentler camera move, "
            "less movement in the scene, keep the product sharp and stable, "
            "avoid fast action, crowds, faces close-up or complex reflections."
        )
    return (
        "Static cinematic 16:9 commercial shot: keep the exact product from the "
        "reference images clearly visible and sharp, slow gentle camera drift only, "
        "warm autumn tones, shallow depth of field, premium product advertising "
        "look. No text, no subtitles, no watermark, no narration."
    )


def prompt_output_dir(default: Path) -> str:
    """运行时让用户选择成片输出目录：优先图形化文件夹选择，其次手动输入。

    返回空字符串表示使用默认目录。非交互环境（管道/脚本调用）直接返回空。
    """
    if not sys.stdin.isatty():
        return ""
    if not os.environ.get("VIDEO_PIPELINE_NO_GUI"):
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            sel = filedialog.askdirectory(
                title="选择成片输出文件夹（点取消则用默认 outputs）"
            )
            root.destroy()
            if sel:
                return sel.strip().strip('"').strip("'")
        except Exception:
            pass
    try:
        ans = input(f"① 成片输出目录（直接回车用默认 {default}）: ").strip()
        return ans.strip('"').strip("'")
    except (EOFError, OSError):
        return ""


def resolve_output_dir(jobs: list[dict], cli_dir: str) -> None:
    """确定成片目录：--output-dir > 环境变量 OUTPUT_DIR > 配置 output_dir > 交互选择 > 默认。"""
    out_dir = cli_dir.strip() or os.environ.get("OUTPUT_DIR", "").strip()
    if out_dir:
        for j in jobs:
            j["output_dir"] = out_dir
        return
    cfg_dirs = {str(j.get("output_dir", "")).strip() for j in jobs} - {""}
    if cfg_dirs:
        return  # 配置里已显式指定，尊重配置不弹窗
    chosen = prompt_output_dir(Path(__file__).resolve().parent / "outputs")
    if chosen:
        for j in jobs:
            j["output_dir"] = chosen


def fmt_cost(v: float) -> str:
    """算力显示：去掉多余的 0（0.5635 / 0.5 / 0）。"""
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return s or "0"


def print_cost_summary(job_id: str, costs: dict) -> None:
    parts = []
    if costs.get("images"):
        parts.append(f"图片 {fmt_cost(costs['images'])}")
    if costs.get("clips"):
        parts.append(f"视频 {fmt_cost(costs['clips'])}")
    if costs.get("music"):
        parts.append(f"音乐 {fmt_cost(costs['music'])}")
    total = sum(v for k, v in costs.items() if k != "music_usd")
    line = f"[{job_id}] 本次消耗算力: {fmt_cost(total)}"
    if parts:
        line += "（" + " + ".join(parts) + "）"
    if costs.get("music_usd"):
        line += f"；OpenMontage 音乐另计约 ${fmt_cost(costs['music_usd'])}"
    print(line, flush=True)


# ---------------------------------------------------------------------------
# 步骤 1：GPT Image2 生成静帧
# ---------------------------------------------------------------------------

def step_images(job: dict, work_dir: Path, api_key: str, force: bool = False,
                costs: dict | None = None) -> dict:
    costs = costs if costs is not None else {}
    stills_dir = work_dir / "stills"
    stills_dir.mkdir(parents=True, exist_ok=True)
    report_path = work_dir / "report.json"
    report = load_json(report_path) if report_path.exists() else {}
    shots = job["shots"]
    product_desc = job.get("product_desc", "")

    def already(name: str) -> bool:
        return bool(report.get("images", {}).get(name, {}).get("file")
                    and Path(report["images"][name]["file"]).exists())

    def submit_one(shot: dict):
        name = shot["id"]
        if already(name) and not force:
            return name, None
        params = {
            "size": job.get("image_size", "1920x1088"),
            "quality": job.get("image_quality", "high"),
            "n": 1,
            "response_format": "url",
            "images": [to_b64_data(Path(p), max_edge=1536, quality=90) for p in shot["image_refs"]],
        }
        return name, submit_task(api_key, "gpt-image-2", shot["image_prompt"], params)

    print(f"[{job['id']}] STEP images: 提交 {len(shots)} 张静帧", flush=True)
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(submit_one, s) for s in shots]
        pending = {}
        for fut in as_completed(futs):
            try:
                name, tid = fut.result()
                if tid:
                    pending[name] = tid
            except Exception as e:
                print(f"[images] 提交失败: {e}", flush=True)
    if pending:
        print(f"[{job['id']}] STEP images: 轮询 {len(pending)} 个任务", flush=True)

    def poll_one(item):
        name, tid = item
        final = poll_task(api_key, tid)
        if final.get("state") == "success" and final.get("result_url"):
            url = final["result_url"]
            if isinstance(url, list):
                url = url[0] if url else ""
            elif isinstance(url, dict):
                url = url.get("url", "")
            p = download_result(url, stills_dir, name)
            ext = p.suffix
            target = stills_dir / f"{name}{ext}"
            if p != target:
                p.rename(target)
            return name, {"task_id": tid, "file": str(target), "cost": final.get("cost")}
        print(f"[images] {name} 失败: {json.dumps(final, ensure_ascii=False)[:300]}", flush=True)
        return name, None

    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(poll_one, item) for item in pending.items()]
        for fut in as_completed(futs):
            try:
                name, rec = fut.result()
                if rec:
                    report.setdefault("images", {})[name] = rec
                    save_json(report_path, report)
                    costs["images"] = costs.get("images", 0.0) + float(rec.get("cost") or 0)
            except Exception as e:
                print(f"[images] 轮询异常: {e}", flush=True)

    ok = sum(1 for s in shots if already(s["id"]))
    print(f"[{job['id']}] STEP images: {ok}/{len(shots)}", flush=True)
    if ok == 0 and len(shots) > 0:
        raise SystemExit(f"[{job['id']}] 静帧全部生成失败，已停止（避免继续花费生成视频/音乐）")
    return report.get("images", {})


# ---------------------------------------------------------------------------
# 步骤 2：omni-flash 生成视频片段
# ---------------------------------------------------------------------------

def step_clips(job: dict, work_dir: Path, api_key: str, force: bool = False,
               costs: dict | None = None) -> dict:
    costs = costs if costs is not None else {}
    stills_dir = work_dir / "stills"
    report_path = work_dir / "report.json"
    report = load_json(report_path) if report_path.exists() else {}
    shots = job["shots"]
    anchor = job.get("video_anchor")
    if not anchor:
        raise SystemExit(f"[{job['id']}] 缺少 video_anchor（用于 omni-flash 产品锚点）")
    proj = OPENMONTAGE_HOME / "projects" / job["openmontage_project"] / "assets" / "video"
    proj.mkdir(parents=True, exist_ok=True)
    clip_dur = str(job.get("clip_duration", 4))

    def already(name: str) -> bool:
        return bool(report.get("clips", {}).get(name, {}).get("result_path")
                    and Path(report["clips"][name]["result_path"]).exists())

    def generate_clip(shot: dict) -> tuple[str, dict]:
        """单个镜头最多尝试 3 次：失败自动改提示词重试，仍失败则标记跳过。"""
        name = shot["id"]
        if already(name) and not force:
            return name, {"result_path": report["clips"][name]["result_path"]}
        if report.get("clips", {}).get(name, {}).get("skipped") and not force:
            print(f"[clips] {name} 上次已放弃（3次失败），本次跳过；用 --force 可重新尝试",
                  flush=True)
            return name, {"skipped": True}
        still = list(stills_dir.glob(name + ".*"))
        if not still:
            raise SystemExit(f"[{job['id']}] 缺少静帧 {name}，请先执行 images 步骤")
        refs = [to_b64_data(still[0]), to_b64_data(Path(anchor), max_edge=1280)]
        params = {"aspect_ratio": job.get("aspect_ratio", "16:9"),
                  "duration": clip_dur, "images": refs}
        if job.get("enhance_prompt"):
            params["enhance_prompt"] = "true"
        last_err = ""
        for attempt in range(1, 4):
            prompt = mutate_video_prompt(shot["video_prompt"], attempt - 1)
            if attempt > 1:
                print(f"[clips] {name} 第 {attempt}/3 次尝试：已自动简化提示词", flush=True)
            try:
                tid = submit_task(api_key, "omni-flash", prompt, params)
                final = poll_task(api_key, tid)
            except Exception as e:
                last_err = str(e)
                print(f"[clips] {name} 第 {attempt}/3 次异常: {last_err}", flush=True)
                time.sleep(3)
                continue
            if final.get("state") == "success" and final.get("result_url"):
                out = proj / f"{name}.mp4"
                p = download_result(final["result_url"], proj, f"tmp_{name}")
                if p != out:
                    p.rename(out)
                print(f"[clips] {name} 成功（第 {attempt}/3 次）-> {out}", flush=True)
                costs["clips"] = costs.get("clips", 0.0) + float(final.get("cost") or 0)
                return name, {
                    "task_id": tid, "result_path": str(out),
                    "cost": final.get("cost"), "attempts": attempt, "prompt": prompt,
                }
            last_err = json.dumps(final, ensure_ascii=False)[:300]
            print(f"[clips] {name} 第 {attempt}/3 次失败: {last_err}", flush=True)
            time.sleep(3)
        print(f"[clips] {name} 3 次均失败，放弃该镜头（其余镜头正常继续）", flush=True)
        return name, {"skipped": True, "failed_attempts": 3, "error": last_err}

    print(f"[{job['id']}] STEP clips: 开始生成 {len(shots)} 段视频（每段最多尝试 3 次）",
          flush=True)

    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(generate_clip, s): s["id"] for s in shots}
        for fut in as_completed(futs):
            try:
                name, rec = fut.result()
            except Exception as e:
                print(f"[clips] 生成异常: {e}", flush=True)
                continue
            report.setdefault("clips", {})[name] = rec
            save_json(report_path, report)

    ok = sum(1 for s in shots if already(s["id"]))
    skipped = sum(1 for s in shots if report.get("clips", {}).get(s["id"], {}).get("skipped"))
    print(f"[{job['id']}] STEP clips: 成功 {ok}/{len(shots)}，放弃 {skipped}",
          flush=True)
    if ok == 0 and len(shots) > 0:
        raise SystemExit(
            f"[{job['id']}] 视频片段全部生成失败（成功 0/{len(shots)}，放弃 {skipped}），"
            "已停止（避免继续花费生成音乐）"
        )
    return report.get("clips", {})


# ---------------------------------------------------------------------------
# 步骤 3：音乐
# ---------------------------------------------------------------------------

def step_music(job: dict, work_dir: Path, api_key: str, force: bool = False,
               costs: dict | None = None) -> Path:
    costs = costs if costs is not None else {}
    music_dir = work_dir / "music"
    music_dir.mkdir(parents=True, exist_ok=True)
    report_path = work_dir / "report.json"
    report = load_json(report_path) if report_path.exists() else {}
    cached = report.get("music", {}).get("file")
    if cached and Path(cached).exists() and not force:
        return Path(cached)

    reuse = (job.get("music") or {}).get("reuse")
    if reuse and Path(reuse).exists():
        src = Path(reuse)
        dest = music_dir / f"music{src.suffix}"
        if not dest.exists() or force:
            shutil.copy2(src, dest)
        report["music"] = {"file": str(dest), "reuse": str(src)}
        save_json(report_path, report)
        return dest

    provider = (job.get("music") or {}).get("provider", "platform")
    if provider == "openmontage":
        return openmontage_music(job, music_dir, report_path, force, costs)

    prompt = (job.get("music") or {}).get("prompt") or (
        "Warm cozy autumn lifestyle commercial background music, gentle acoustic piano "
        "melody, soft warm strings, light music-box accents, elegant premium fashion "
        "film score, calm refined and unobtrusive, cinematic, no vocals, instrumental only"
    )
    model = (job.get("music") or {}).get("model", "suno-v4.5")
    if model == "suno-v4.5":
        params = {"mv": "chirp-v4-5", "make_instrumental": "instrumental",
                  "sample_rate": "44100", "bitrate": "192000"}
    else:
        params = {"is_instrumental": "instrumental", "sample_rate": "44100", "bitrate": "256000"}
    print(f"[{job['id']}] STEP music: 生成纯音乐 ({model})", flush=True)
    tid = submit_task(api_key, model, prompt, params)
    final = poll_task(api_key, tid)
    if final.get("state") != "success" or not final.get("result_url"):
        raise SystemExit(f"[{job['id']}] 音乐生成失败: {json.dumps(final, ensure_ascii=False)[:400]}")
    p = download_result(final["result_url"], music_dir, "music")
    report["music"] = {"task_id": tid, "file": str(p), "cost": final.get("cost")}
    save_json(report_path, report)
    costs["music"] = costs.get("music", 0.0) + float(final.get("cost") or 0)
    return p


def openmontage_music(job: dict, music_dir: Path, report_path: Path, force: bool,
                      costs: dict | None = None) -> Path:
    costs = costs if costs is not None else {}
    """通过 OpenMontage 生成音乐：优先 suno_music，回退 music_gen。

    需要先在 OpenMontage/.env 里填好 SUNO_API_KEY 或 ELEVENLABS_API_KEY。
    也可用 job.music.tool 指定 "suno_music" / "music_gen" / "pixabay_music"。
    """
    sys.path.insert(0, str(OPENMONTAGE_HOME))
    from tools.tool_registry import registry  # noqa: E402

    registry.discover()
    wanted = (job.get("music") or {}).get("tool")
    candidates = [wanted] if wanted else ["suno_music", "music_gen"]
    tool = None
    for name in candidates:
        t = registry.get(name)
        if t and t.get_status().value == "available":
            tool = t
            break
        if t:
            print(f"[music] OpenMontage 工具 {name} 不可用（请检查 OpenMontage/.env 对应 API Key）", flush=True)
    if tool is None:
        raise SystemExit(
            f"[{job['id']}] OpenMontage 音乐工具均不可用。请在 OpenMontage/.env 填写 "
            "SUNO_API_KEY 或 ELEVENLABS_API_KEY（也可配置 music.tool=pixabay_music 用免费曲库）。"
        )

    total_sec = int(sum(job.get("timeline") or [20]) or 20)
    dest = music_dir / "openmontage_music.mp3"
    if dest.exists() and not force:
        return dest
    inputs: dict = {
        "prompt": (job.get("music") or {}).get("prompt") or (
            "Warm cozy autumn lifestyle commercial background music, gentle acoustic "
            "piano melody, soft warm strings, elegant premium fashion film score, "
            "calm refined and unobtrusive, cinematic, instrumental only, no vocals"
        ),
        "instrumental": True,
        "force_instrumental": True,
        "output_path": str(dest),
    }
    if tool.name == "music_gen":
        inputs["duration_seconds"] = total_sec
    elif tool.name == "suno_music":
        inputs["model"] = (job.get("music") or {}).get("model", "V4_5")
        inputs["track_index"] = 0
    elif tool.name == "pixabay_music":
        inputs["query"] = inputs.pop("prompt")
        inputs["duration"] = total_sec

    print(f"[{job['id']}] STEP music: OpenMontage 工具 {tool.name}", flush=True)
    r = tool.execute(inputs)
    if not r.success:
        raise SystemExit(f"[{job['id']}] OpenMontage {tool.name} 生成失败: {r.error}")
    if not dest.exists():
        out = (r.data or {}).get("output")
        if out and Path(out).exists():
            dest = Path(out)
    save_json(report_path, {
        **(load_json(report_path) if report_path.exists() else {}),
        "music": {"provider": "openmontage", "tool": tool.name, "file": str(dest)},
    })
    if getattr(r, "cost_usd", None):
        costs["music_usd"] = costs.get("music_usd", 0.0) + float(r.cost_usd)
    print(f"[{job['id']}] STEP music: -> {dest}", flush=True)
    return dest


# ---------------------------------------------------------------------------
# 步骤 4：OpenMontage 剪辑成片
# ---------------------------------------------------------------------------

def step_compose(job: dict, work_dir: Path, music_file: Path) -> Path:
    proj = OPENMONTAGE_HOME / "projects" / job["openmontage_project"]
    vid = proj / "assets" / "video"
    trimmed = vid / "trimmed"
    renders = proj / "renders"
    trimmed.mkdir(parents=True, exist_ok=True)
    renders.mkdir(parents=True, exist_ok=True)

    sys.path.insert(0, str(OPENMONTAGE_HOME))
    from tools.tool_registry import registry  # noqa: E402

    registry.discover()
    trimmer = registry.get("video_trimmer")
    stitcher = registry.get("video_stitch")
    if not trimmer or not stitcher or trimmer.get_status().value != "available":
        raise SystemExit("OpenMontage video_trimmer/video_stitch 不可用，请检查 OPENMONTAGE_HOME")

    shots = job["shots"]
    timeline = job.get("timeline")
    if not timeline:
        timeline = parse_timeline_from_badges(shots)
    if len(timeline) != len(shots):
        timeline = [2.0] * len(shots)
    in_point = float(job.get("in_point", 0.8))
    clip_len = float(job.get("clip_duration", 4))

    available: list[tuple[Path, float]] = []
    skipped_ids: list[str] = []
    for i, shot in enumerate(shots):
        clip = vid / f"{shot['id']}.mp4"
        if clip.exists():
            available.append((clip, timeline[i]))
        else:
            skipped_ids.append(shot["id"])
            print(f"[compose] 跳过缺失片段 {shot['id']}（生成失败已放弃）", flush=True)
    if not available:
        raise SystemExit(f"[{job['id']}] 所有片段均未生成成功，无法剪辑")
    total_dur = round(sum(dur for _, dur in available), 2)
    print(f"[compose] 使用 {len(available)}/{len(shots)} 段，总时长约 {total_dur}s"
          + (f"，跳过: {', '.join(skipped_ids)}" if skipped_ids else ""), flush=True)

    segs = []
    for i, (clip, dur) in enumerate(available, start=1):
        out = trimmed / f"seg{i:02d}.mp4"
        # 4 秒片段防溢出：取片段起点时保证能裁出整段时长
        start_s = min(in_point, max(0.0, clip_len - dur - 0.05))
        end_s = min(start_s + dur, clip_len - 0.05)
        if end_s <= start_s:
            start_s, end_s = 0.0, clip_len
        if not out.exists():
            r = trimmer.execute({
                "operation": "cut", "input_path": str(clip), "output_path": str(out),
                "start_seconds": round(start_s, 3), "end_seconds": round(end_s, 3),
                "codec": "libx264",
            })
            if not r.success:
                raise SystemExit(f"trim 失败 {clip}: {r.error}")
            print(f"[trim] {clip.name} -> {out.name}", flush=True)
        segs.append(str(out))

    v = stitcher.execute({"operation": "validate", "clips": segs})
    print("[validate]", json.dumps(v.data, ensure_ascii=False)[:300] if v.success else v.error, flush=True)

    stitch_out = renders / "final_stitch.mp4"
    s = stitcher.execute({
        "operation": "stitch", "clips": segs, "output_path": str(stitch_out),
        "transition": "cut", "auto_normalize": True,
        "target_resolution": job.get("target_resolution", "1920x1080"),
        "target_fps": job.get("target_fps", 25),
        "crf": 18, "preset": "medium",
    })
    if not s.success:
        raise SystemExit(f"stitch 失败: {s.error}")

    ffmpeg = find_ffmpeg()
    probe = subprocess.run([ffmpeg, "-i", str(music_file), "-hide_banner"],
                           capture_output=True, text=True, errors="replace")
    dur_s = 180.0
    for ln in probe.stderr.splitlines():
        if "Duration:" in ln:
            try:
                h, m, s_ = ln.split("Duration:")[1].split(",")[0].strip().split(":")
                dur_s = int(h) * 3600 + int(m) * 60 + float(s_)
            except ValueError:
                pass
            break
    ss = 15.0 if dur_s > 40 else 2.0

    music20 = renders / "music20.wav"
    if not music20.exists() or music20.stat().st_size < 100_000:
        fade_out_st = max(0.0, total_dur - 2.0)
        subprocess.run([
            ffmpeg, "-y", "-ss", str(ss), "-t", str(total_dur), "-i", str(music_file),
            "-af", "volume=0.92,loudnorm=I=-16:TP=-1.5:LRA=11,"
                   f"afade=t=in:st=0:d=1.2,afade=t=out:st={fade_out_st:.2f}:d=2",
            "-ar", "48000", "-ac", "2", str(music20),
        ], check=True)

    grade = job.get("grade", "warm")
    fade_v_st = max(0.0, total_dur - 0.5)
    if grade == "warm":
        vf = (f"eq=saturation=1.04:contrast=1.02,"
              f"colorbalance=rs=0.03:gs=-0.01:bs=-0.02:rm=0.02:bm=-0.02:rh=0.02:bh=-0.03,"
              f"fade=t=in:st=0:d=0.4,fade=t=out:st={fade_v_st:.2f}:d=0.5,format=yuv420p")
    else:
        vf = f"fade=t=in:st=0:d=0.4,fade=t=out:st={fade_v_st:.2f}:d=0.5,format=yuv420p"

    final = renders / "final.mp4"
    subprocess.run([
        ffmpeg, "-y", "-i", str(stitch_out), "-i", str(music20),
        "-map", "0:v:0", "-map", "1:a:0", "-vf", vf,
        "-c:v", "libx264", "-crf", "17", "-preset", "medium",
        "-c:a", "aac", "-b:a", "192k", "-shortest",
        "-movflags", "+faststart", str(final),
    ], check=True)

    out_dir = Path(job.get("output_dir", Path(__file__).resolve().parent / "outputs"))
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / job.get("output_filename", f"{job['title']}-亚马逊宣传视频-16x9-20s.mp4")
    shutil.copy2(final, out)
    print(f"[publish] {out} ({out.stat().st_size} bytes)", flush=True)
    return out


# ---------------------------------------------------------------------------
# 配置加载 / 任务装配
# ---------------------------------------------------------------------------

def normalize_jobs(cfg: dict) -> list[dict]:
    global_cfg = cfg.get("global", {})
    jobs = []
    for raw in cfg.get("jobs", []):
        job = dict(global_cfg)
        job.update(raw)
        jid = job["id"] = str(job.get("id") or job.get("title") or "job")
        job.setdefault("title", jid)
        job.setdefault("openmontage_project", re.sub(r"[^\w-]+", "-", jid).strip("-"))
        job.setdefault("aspect_ratio", "16:9")
        job.setdefault("clip_duration", 4)
        job.setdefault("image_size", "1920x1088")
        job.setdefault("image_quality", "high")
        job.setdefault("in_point", 0.8)
        job.setdefault("target_resolution", "1920x1080")
        job.setdefault("target_fps", 25)
        work_root = Path(job.get("work_dir", Path(__file__).resolve().parent / "work"))
        job["_work"] = work_root / jid
        job["_work"].mkdir(parents=True, exist_ok=True)
        jobs.append(job)
    return jobs


def assemble_shots(job: dict) -> dict:
    """把 job 里的故事板/参考图/镜头定义整合成可直接执行的 shot 列表。"""
    refs_dir = job["_work"] / "refs"
    refs_dir.mkdir(parents=True, exist_ok=True)

    if job.get("shots"):
        shots = job["shots"]
    elif job.get("storyboard_html") and Path(job["storyboard_html"]).exists():
        board = extract_storyboard(Path(job["storyboard_html"]), refs_dir)
        shots = board["shots"]
        job["_board_extras"] = board["extra_refs"]
        if not job.get("product_desc"):
            job["product_desc"] = auto_product_desc(board)
        if not job.get("timeline"):
            job["timeline"] = parse_timeline_from_badges(shots)
    elif job.get("storyboard_image") and Path(job["storyboard_image"]).exists():
        img_path = Path(job["storyboard_image"])
        ref01 = refs_dir / f"ref01{img_path.suffix.lower()}"
        shutil.copy2(img_path, ref01)
        job["_board_extras"] = [str(ref01)]
        parsed = extract_storyboard_from_image(img_path)
        if parsed.get("shots"):
            shots = parsed["shots"]
        else:
            print("[vision] 未识别到镜头，使用通用 8 镜头模板（图片作为产品参考图）",
                  flush=True)
            shots = default_image_board_shots()
        if parsed.get("product_desc"):
            print(f"[vision] 识别产品: {parsed['product_desc'][:80]}；镜头 {len(shots)} 个",
                  flush=True)
            if re.match(r"^(ref|img)\d+$|^(screenshot|截图|画板|board)$",
                        job.get("title", ""), re.I):
                title = parsed["product_desc"][:20]
                job["title"] = title
                job["output_filename"] = f"{title}-亚马逊宣传视频-16x9-20s.mp4"
        if not job.get("product_desc"):
            job["product_desc"] = parsed.get("product_desc", "")
        if not job.get("timeline"):
            job["timeline"] = [float(s.get("duration", 2.0)) for s in shots]
    else:
        raise SystemExit(f"[{job['id']}] 缺少 shots / storyboard_html / storyboard_image")
    if not shots:
        raise SystemExit(
            f"[{job['id']}] 画板解析出 0 个镜头，无法生成视频。"
            "请使用标准分镜画板（含 8 个镜头描述），或在 jobs.json 里手动提供 shots。"
        )

    # 参考图来源：优先显式 refs，其次画板内嵌图，最后 reference_dir
    anchor = job.get("product_anchor")
    character = job.get("character_ref")
    extra_refs = job.get("_board_extras", [])
    if not character and extra_refs:
        # 画板内嵌图的第一张通常是「主角设定」人物参考
        character = extra_refs[0]
    if not anchor and shots and shots[0].get("thumb"):
        # 首选第一镜头缩略图（英雄产品图）作为产品锚点
        anchor = shots[0]["thumb"]
    if not anchor and extra_refs:
        anchor = extra_refs[0]
    if not anchor and job.get("reference_dir"):
        files = sorted(Path(job["reference_dir"]).glob("*"))
        if files:
            anchor = str(files[0])
    if not anchor:
        raise SystemExit(f"[{job['id']}] 无法确定产品参考图（product_anchor）")

    ref_pool = {"anchor": anchor}
    if character:
        ref_pool["character"] = character

    for s in shots:
        s.setdefault("image_refs", [])
        if not s["image_refs"]:
            refs = [anchor]
            if s.get("thumb"):
                refs.insert(0, s["thumb"])
            if is_lifestyle_shot(s) and character:
                refs.append(character)
            seen: set[str] = set()
            s["image_refs"] = [r for r in refs if not (r in seen or seen.add(r))]
        s.setdefault("image_prompt", auto_image_prompt(s, job.get("product_desc")))
        s.setdefault("video_prompt", auto_video_prompt(s, job.get("product_desc")))

    job["video_anchor"] = anchor
    job["shots"] = shots
    return job


# ---------------------------------------------------------------------------
# 任务执行器
# ---------------------------------------------------------------------------

def run_job(job: dict, steps: set[str], force: bool, api_key: str) -> dict:
    job = assemble_shots(job)
    result: dict = {"id": job["id"], "title": job.get("title"), "steps": {}}
    costs: dict = {"images": 0.0, "clips": 0.0, "music": 0.0}
    work_dir = job["_work"]

    try:
        if "images" in steps:
            result["steps"]["images"] = step_images(job, work_dir, api_key, force, costs)
        if "clips" in steps:
            result["steps"]["clips"] = step_clips(job, work_dir, api_key, force, costs)
        if "music" in steps:
            music_file = step_music(job, work_dir, api_key, force, costs)
            result["steps"]["music"] = str(music_file)
        else:
            report = load_json(work_dir / "report.json") if (work_dir / "report.json").exists() else {}
            music_file = Path(report.get("music", {}).get("file", "")) if report.get("music") else None
            if not music_file or not music_file.exists():
                music_file = step_music(job, work_dir, api_key, force, costs)

        if "compose" in steps:
            out = step_compose(job, work_dir, music_file)
            result["steps"]["compose"] = {"output": str(out), "size": out.stat().st_size}
    except Exception:
        print_cost_summary(job["id"], costs)
        raise
    result["cost"] = costs
    print_cost_summary(job["id"], costs)
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def scan_storyboards(pattern: str, out_path: Path, global_cfg: dict | None = None) -> None:
    files = sorted(Path(p) for p in glob.glob(pattern, recursive=True) if Path(p).suffix.lower() == ".html")
    if not files:
        raise SystemExit(f"未找到故事板 HTML: {pattern}")
    cfg: dict = {"global": global_cfg or {}, "jobs": []}
    for f in files:
        jid = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", f.stem).strip("-")
        cfg["jobs"].append({
            "id": jid,
            "title": f.stem,
            "storyboard_html": str(f.resolve()),
            "output_filename": f"{f.stem}-亚马逊宣传视频-16x9-20s.mp4",
        })
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已生成配置 {out_path}，共 {len(files)} 个任务：")
    for j in cfg["jobs"]:
        print("  -", j["id"], "->", j["storyboard_html"])
    print("\n提示：可手动编辑该文件补充 product_desc / product_anchor / character_ref / timeline 等字段。")


def main() -> None:
    ap = argparse.ArgumentParser(description="批量自动化视频流水线")
    ap.add_argument("storyboards", nargs="*",
                    help="故事板 HTML 文件 / 文件夹 / 通配符；传入后无需 --config，自动生成视频")
    ap.add_argument("--config", default="jobs.json", help="任务配置 JSON（默认 jobs.json）")
    ap.add_argument("--jobs", default="", help="只跑指定任务 id，逗号分隔；默认全部")
    ap.add_argument("--steps", default="images,clips,music,compose",
                    help="要执行的步骤，逗号分隔；默认全部")
    ap.add_argument("--output-dir", default="",
                    help="成片输出目录（覆盖配置中的 output_dir；也支持环境变量 OUTPUT_DIR）")
    ap.add_argument("--force", action="store_true", help="强制重跑（默认跳过已完成步骤）")
    ap.add_argument("--dry-run", action="store_true", help="只检查配置与计划，不调用任何付费接口")
    ap.add_argument("--scan-storyboards", help="扫描故事板 HTML 生成配置（支持通配符，如 D:/boards/*.html）")
    ap.add_argument("--write-config", help="--scan-storyboards 的配置文件输出路径（默认 jobs.json）")
    ap.add_argument("--balance", action="store_true", help="只查询余额")
    args = ap.parse_args()

    if args.scan_storyboards:
        scan_storyboards(args.scan_storyboards, Path(args.write_config or args.config))
        return

    if args.balance:
        api_key = load_api_key()
        bal = check_balance(api_key)
        print(f"当前算力余额: {bal.get('balance')} {bal.get('unit', '')}")
        return

    if args.storyboards:
        image_exts = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
        paths: list[Path] = []
        for s in args.storyboards:
            expanded = glob.glob(s, recursive=True) if any(ch in s for ch in "*?[") else [s]
            for e in expanded:
                p = Path(e)
                if p.is_dir():
                    files = sorted(p.glob("*.html"))
                    for ext in image_exts:
                        files.extend(sorted(p.glob(f"*{ext}")))
                    paths.extend(files)
                elif p.suffix.lower() == ".html":
                    paths.append(p)
                elif p.suffix.lower() in image_exts:
                    paths.append(p)
        paths = sorted({p.resolve() for p in paths})
        if not paths:
            raise SystemExit(f"未找到故事板 HTML: {args.storyboards}")
        print(f"输入故事板 {len(paths)} 个，自动生成任务", flush=True)
        cfg = {"global": {}, "jobs": auto_jobs_from_storyboards(paths)}
    else:
        cfg_path = Path(args.config)
        if not cfg_path.exists():
            raise SystemExit(
                f"未找到任务配置 {args.config}。\n"
                "日常使用请把画板 HTML 直接拖到「一键出片.bat」图标上，"
                "或把画板放进 D:\\boards，再运行脚本；"
                "也可以直接运行: python batch_video_pipeline.py \"你的画板.html\""
            )
        cfg = load_json(cfg_path)
    jobs = normalize_jobs(cfg)
    if args.jobs:
        wanted = set(x.strip() for x in args.jobs.split(",") if x.strip())
        jobs = [j for j in jobs if j["id"] in wanted]
    if not jobs:
        raise SystemExit("没有可执行的任务，请检查 --config / --jobs")

    steps = set(x.strip() for x in args.steps.split(",") if x.strip())

    if args.dry_run:
        for job in jobs:
            assemble_shots(job)
            print(f"  [计划] {job['id']}: {len(job['shots'])} 镜头 -> "
                  f"project={job['openmontage_project']} -> {job.get('output_filename')}")
        print("dry-run 完成（未调用任何接口）")
        return

    resolve_output_dir(jobs, args.output_dir)
    shown_out = jobs[0].get("output_dir") or str(Path(__file__).resolve().parent / "outputs")
    print(f"成片输出目录: {shown_out}", flush=True)
    api_key = load_api_key()
    bal = check_balance(api_key)
    print(f"当前算力余额: {bal.get('balance')} {bal.get('unit', '')}")
    print(f"任务数: {len(jobs)}，步骤: {sorted(steps)}，force={args.force}")

    if Image is None:
        raise SystemExit("缺少 Pillow，请先执行: pip install pillow")

    summary = []
    total_costs: dict = {"images": 0.0, "clips": 0.0, "music": 0.0}
    for job in jobs:
        print(f"\n========== 开始任务: {job['id']} ==========", flush=True)
        try:
            r = run_job(job, steps, args.force, api_key)
            summary.append(r)
            for k in total_costs:
                total_costs[k] += float(r.get("cost", {}).get(k, 0) or 0)
            print(f"========== 完成: {job['id']} ==========", flush=True)
        except Exception as e:
            print(f"========== 失败: {job['id']}: {e} ==========", flush=True)
            summary.append({"id": job["id"], "error": str(e)})

    print("\n========== 汇总 ==========")
    for r in summary:
        if r.get("error"):
            print(f"  FAIL  {r['id']}: {r['error']}")
        else:
            out = r.get("steps", {}).get("compose", {}).get("output")
            print(f"  OK    {r['id']} -> {out}")
    total = sum(total_costs.values())
    if total:
        print(f"本次运行共消耗算力: {fmt_cost(total)}")
    try:
        bal = check_balance(api_key)
        print(f"当前算力余额: {bal.get('balance')} {bal.get('unit', '')}")
    except Exception as e:
        print(f"查询余额失败: {e}")


if __name__ == "__main__":
    main()
