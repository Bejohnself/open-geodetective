"""地标识别：百度图像识别（AK/SK 换 access_token，再查地标）。

只做一件事：给一张图，返回一个地名。命中就返回地标名，认不出就返回空串。

为什么不做成流水线里的必经步骤：它只认 12 万个知名地标，认的是"这栋建筑是什么"，
不是"照片在哪拍的"。深圳世界之窗的仿埃菲尔、哈工大深圳校区的主楼都会被答成
原产地名（深圳的图答"哈尔滨工业大学"），直接进结论就是把模型带偏。
所以它只作为按钮给用户按，结果单独展示，不参与候选排序。
"""
from __future__ import annotations

import base64
import threading
import time
from io import BytesIO

import requests
from PIL import Image

from .provider import LLMError

TOKEN_URL = "https://aip.baidubce.com/oauth/2.0/token"
LANDMARK_URL = "https://aip.baidubce.com/rest/2.0/image-classify/v1/landmark"

# access_token 有效期 30 天，进程内缓存一份就够，避免每张图都换一次票
_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE: dict[str, tuple[str, float]] = {}
TOKEN_TTL = 24 * 3600  # 保守取 1 天，远小于官方的 30 天


def access_token(cfg: dict) -> str:
    ak = str(cfg.get("imgsearch_api_key") or "")
    sk = str(cfg.get("imgsearch_secret_key") or "")
    if not ak or not sk:
        raise LLMError("没配置 imgsearch_api_key / imgsearch_secret_key，无法调用地标识别")

    with _TOKEN_LOCK:
        hit = _TOKEN_CACHE.get(ak)
        if hit and hit[1] > time.time():
            return hit[0]

    try:
        r = requests.post(TOKEN_URL, params={
            "grant_type": "client_credentials",
            "client_id": ak,
            "client_secret": sk,
        }, timeout=10)
        token = str((r.json() or {}).get("access_token") or "")
    except requests.RequestException as e:
        raise LLMError(f"地标识别换 token 失败：{e}") from e
    except ValueError as e:
        raise LLMError(f"地标识别换 token 返回的不是 JSON：{r.text[:200]}") from e

    if not token:
        raise LLMError(f"地标识别换 token 被拒：{r.text[:200]}")

    with _TOKEN_LOCK:
        _TOKEN_CACHE[ak] = (token, time.time() + TOKEN_TTL)
    return token


def _prepare(raw: bytes) -> bytes:
    """长边压到 1024 再送。

    实测同一张图：2.8MB 原图返回空，压到 157KB 稳定命中「哈尔滨工业大学」。
    官方没写这条，但按图幅压一下更准也更快（3.3s → 0.7s）。
    """
    try:
        im = Image.open(BytesIO(raw))
        im = im.convert("RGB")
        if max(im.size) > 1024:
            im.thumbnail((1024, 1024))
        buf = BytesIO()
        im.save(buf, "JPEG", quality=88)
        return buf.getvalue()
    except Exception:
        return raw  # 解不开就原样送，让服务端去报错


def landmark(raw: bytes, cfg: dict) -> dict:
    """识别地标。返回 {"landmark", "ms"}；认不出时 landmark 为空串，不当错误。

    失败返回 {"error"}，由调用方决定怎么降级——按钮点下去至少要有个回话。
    """
    if not cfg.get("imgsearch_api_key") or not cfg.get("imgsearch_secret_key"):
        return {"error": "未配置地标识别 AK/SK"}

    timeout = float(cfg.get("landmark_timeout", 8))
    t0 = time.time()
    try:
        token = access_token(cfg)
        r = requests.post(f"{LANDMARK_URL}?access_token={token}",
                          headers={"Content-Type": "application/x-www-form-urlencoded"},
                          data={"image": base64.b64encode(_prepare(raw)).decode("ascii")},
                          timeout=timeout)
        body = r.json()
    except requests.Timeout:
        return {"error": f"地标识别超时（{timeout:.0f}s）", "ms": int((time.time() - t0) * 1000)}
    except requests.RequestException as e:
        return {"error": f"地标识别请求失败：{e}", "ms": int((time.time() - t0) * 1000)}
    except (ValueError, LLMError) as e:
        return {"error": str(e), "ms": int((time.time() - t0) * 1000)}

    ms = int((time.time() - t0) * 1000)
    if r.status_code != 200 or (body.get("error_code") if isinstance(body, dict) else None):
        detail = ""
        if isinstance(body, dict):
            detail = str(body.get("error_msg") or body.get("error") or "")[:120]
        return {"error": f"地标识别返回 {r.status_code} {detail}".strip(), "ms": ms}

    name = ""
    if isinstance(body, dict):
        res = body.get("result")
        if isinstance(res, dict):
            name = str(res.get("landmark") or "").strip()
    return {"landmark": name, "ms": ms}
