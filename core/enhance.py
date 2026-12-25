"""云端超分：只给「局部放大」的裁切图用，失败就退回 LANCZOS。

为什么单独成文件：HTTP 调用与降级策略和流水线无关，agent.py 只该拿到
「一张更清晰的裁切图」。注意超分可能编造细节，所以只用于看结构，
不把超分图的文字写回 clues，OCR 也始终跑原图。
"""
from __future__ import annotations

import base64
import time
from io import BytesIO

import requests
from PIL import Image

BASE = "https://api.free.ai"
PATH = "/v1/image/enhance/"
DEFAULT_MODEL = "Clarity Upscaler"
MAX_SIDE = 2400  # 超分结果先解码再用 LANCZOS 压回目标尺寸，token 才不会涨


def upscale(jpeg: bytes, cfg: dict, target: int) -> dict:
    """超分一张 JPEG，返回 {jpeg, scale, ms} 或 {error}。

    调用方永远拿到原图或增强图，不该因为这里失败而中断复核。
    """
    if not cfg.get("sr"):
        return {}
    key = cfg.get("sr_api_key") or ""
    if not key:
        return {"error": "未配置 sr_api_key"}

    base = (cfg.get("sr_base_url") or BASE).rstrip("/")
    model = cfg.get("sr_model") or DEFAULT_MODEL
    timeout = float(cfg.get("sr_timeout", 40))
    started = time.time()
    try:
        # 实测：这个端点只认 multipart 的 image 文件；JSON 里塞 image 会回
        # 400 "No image provided"（JSON 用 image_url 传 data URI 要慢 6 倍）
        resp = requests.post(
            base + PATH,
            headers={"Authorization": f"Bearer {key}"},
            data={"model": model},
            files={"image": ("crop.jpg", jpeg, "image/jpeg")},
            timeout=timeout,
        )
        raw = _extract_image(resp)
        out, factor = _shrink(raw, target)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"[:200]}

    return {"jpeg": out, "scale": factor, "ms": int((time.time() - started) * 1000),
            "model": model}


# ── 请求/响应 ──

def _extract_image(resp) -> bytes:
    """兼容三种返回：直接给图片字节，或 JSON 里的 base64 / url。"""
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if resp.status_code != 200:
        raise RuntimeError(f"超分 HTTP {resp.status_code}：{resp.text[:120]}")
    if "image/" in ctype:
        return resp.content

    body = resp.json()
    if isinstance(body.get("error"), dict):
        raise RuntimeError(f"超分失败：{str(body['error'])[:120]}")
    node = body
    for key in ("data", "images", "output"):
        if isinstance(node.get(key), list) and node[key]:
            node = node[key][0]
        elif isinstance(node.get(key), (dict, str)):
            node = node[key]
    if isinstance(node, str) and node.startswith("http"):
        img = requests.get(node, timeout=30)
        if img.status_code != 200:
            raise RuntimeError(f"下载超分结果 HTTP {img.status_code}")
        return img.content
    if isinstance(node, str) and len(node) > 200:  # 裸 base64
        return base64.b64decode(node)
    for key in ("b64_json", "base64", "image", "url"):
        val = node.get(key) if isinstance(node, dict) else None
        if isinstance(val, str) and val:
            if val.startswith("http"):
                img = requests.get(val, timeout=30)
                if img.status_code != 200:
                    raise RuntimeError(f"下载超分结果 HTTP {img.status_code}")
                return img.content
            if val.startswith("data:"):
                return base64.b64decode(val.split(",", 1)[1])
            return base64.b64decode(val)
    raise RuntimeError(f"认不出超分返回结构：{str(body)[:120]}")


def _shrink(raw: bytes, target: int):
    """解码后压回目标长边；超分只负责补细节，不能让 token 跟着涨。"""
    im = Image.open(BytesIO(raw)).convert("RGB")
    w, h = im.size
    if max(w, h) > MAX_SIDE:
        s = MAX_SIDE / max(w, h)
        im = im.resize((int(w * s), int(h * s)), Image.LANCZOS)
        w, h = im.size
    scale = target / max(1, max(w, h))
    if abs(scale - 1.0) > 0.01:  # 大了要缩回去，小了才补
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    buf = BytesIO()
    im.save(buf, "JPEG", quality=90, optimize=True)
    return buf.getvalue(), round(scale, 2)
