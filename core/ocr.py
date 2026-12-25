"""PaddleOCR 云端 OCR：提交 job → 轮询 → 拉 JSONL → 取文字行。

为什么单独成文件：轮询与结果解析和流水线无关，agent.py 只该拿到「若干条文字 + 耗时」。
失败一律返回 {"error": ...}，由调用方降级，这里不抛异常。
"""
from __future__ import annotations

import json
import time

import requests

# 默认端点；config.ocr_base_url 可覆盖
DEFAULT_BASE_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
POLL_INTERVAL = 1.0
MIN_SCORE = 0.55      # 实测照片上的 OCR 噪声很大，低分文本会把模型带偏
MAX_LINES = 40
MAX_LINE_CHARS = 80
OPTIONAL_PAYLOAD = {
    "useDocOrientationClassify": False,
    "useDocUnwarping": False,
    "useChartRecognition": False,
}


def read_text(raw: bytes, cfg: dict) -> dict:
    """对一张图跑一次 OCR。返回 {lines, model, ms} 或 {error}。"""
    if not cfg.get("ocr"):
        return {}
    token = cfg.get("ocr_api_key") or ""
    if not token:
        return {"error": "未配置 ocr_api_key / PADDLEOCR_ACCESS_TOKEN"}

    model = cfg.get("ocr_model") or "PP-OCRv5"
    job_url = str(cfg.get("ocr_base_url") or DEFAULT_BASE_URL).rstrip("/")
    deadline = time.time() + float(cfg.get("ocr_timeout", 8))
    started = time.time()
    try:
        job_id = _submit(raw, token, model, job_url, _remaining(deadline))
        json_url = _wait(job_id, token, job_url, deadline)
        lines = _fetch_lines(json_url, _remaining(deadline))
    except Exception as e:  # 网络/协议/解析都可能出错，统一降级
        return {"error": f"{type(e).__name__}: {e}"[:200]}

    return {"lines": lines, "model": model,
            "ms": int((time.time() - started) * 1000)}


# ── 提交 ──

def _submit(raw: bytes, token: str, model: str, job_url: str,
            timeout: float) -> str:
    r = requests.post(
        job_url,
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("image.jpg", raw, "image/jpeg")},
        data={"model": model, "optionalPayload": json.dumps(OPTIONAL_PAYLOAD)},
        timeout=timeout,
    )
    body = _json(r, "提交 OCR job")
    job_id = (body.get("data") or {}).get("jobId")
    if not job_id:
        raise RuntimeError(f"没有返回 jobId：{str(body)[:120]}")
    return str(job_id)


# ── 轮询 ──

def _wait(job_id: str, token: str, job_url: str, deadline: float) -> str:
    last = ""
    while True:
        remaining = _remaining(deadline)
        body = _json(requests.get(f"{job_url}/{job_id}",
                                  headers={"Authorization": f"Bearer {token}"},
                                  timeout=remaining), "查询 OCR job")
        data = body.get("data") or {}
        state = data.get("state") or ""
        last = state or last
        if state == "done":
            url = (data.get("resultUrl") or {}).get("jsonUrl")
            if not url:
                raise RuntimeError("done 但没有 jsonUrl")
            return url
        if state == "failed":
            raise RuntimeError(f"job 失败：{data.get('errorMsg') or '未知原因'}")
        if remaining <= POLL_INTERVAL:
            raise TimeoutError(f"OCR 超时（最后状态 {last or '未知'}）")
        time.sleep(POLL_INTERVAL)


# ── 解析 ──

def _fetch_lines(json_url: str, timeout: float) -> list[dict]:
    r = requests.get(json_url, timeout=timeout)
    r.raise_for_status()
    first = next((ln for ln in r.text.splitlines() if ln.strip()), "")
    if not first:
        return []
    result = (json.loads(first).get("result") or {})
    return _lines_from_ocr(result) if "ocrResults" in result else _lines_from_vl(result)


def _lines_from_ocr(result: dict) -> list[dict]:
    """PP-OCR 流水线：rec_texts / rec_scores / rec_boxes + dataInfo 宽高。"""
    info = result.get("dataInfo") or {}
    width, height = float(info.get("width") or 0), float(info.get("height") or 0)
    pages = result.get("ocrResults") or []
    if not pages:
        return []
    pruned = pages[0].get("prunedResult") or {}
    texts = pruned.get("rec_texts") or []
    scores = pruned.get("rec_scores") or []
    boxes = pruned.get("rec_boxes") or []
    out: list[dict] = []
    for i, text in enumerate(texts):
        item = _clean_line(text, scores[i] if i < len(scores) else 1.0)
        if not item:
            continue
        box = boxes[i] if i < len(boxes) else None
        if box and width and height:
            try:
                x1, y1, x2, y2 = (float(v) for v in box)
                item["box"] = [round(x1 / width, 4), round(y1 / height, 4),
                               round((x2 - x1) / width, 4), round((y2 - y1) / height, 4)]
            except (TypeError, ValueError):
                pass
        out.append(item)
    return out


def _lines_from_vl(result: dict) -> list[dict]:
    """PaddleOCR-VL：只有 markdown 文本，没有坐标。实测 90 s 还没出结果，只做兜底。"""
    pages = result.get("layoutParsingResults") or []
    out: list[dict] = []
    for page in pages:
        text = ((page.get("markdown") or {}).get("text") or "")
        for line in text.splitlines():
            # 去掉 markdown 的 #、*、| 等标记，只留正文
            item = _clean_line(line.strip().strip("#*-| \t"), 1.0)
            if item:
                out.append(item)
    return out


def _clean_line(text, score) -> dict | None:
    text = str(text or "").strip()
    try:
        score = float(score)
    except (TypeError, ValueError):
        score = 0.0
    if len(text) < 2 or score < MIN_SCORE:
        return None
    return {"text": text[:MAX_LINE_CHARS], "score": round(score, 3)}


# ── 小工具 ──

def _remaining(deadline: float) -> float:
    return max(1.0, deadline - time.time())


def _json(r, action: str) -> dict:
    if r.status_code != 200:
        raise RuntimeError(f"{action} HTTP {r.status_code}：{r.text[:120]}")
    body = r.json()
    if body.get("code") not in (0, None):
        raise RuntimeError(f"{action} code={body.get('code')}：{body.get('msg')}")
    return body


def format_hint(lines: list[dict], limit: int = 20) -> str:
    """把 OCR 行拼成提示词段落；按分数取前几条，别把噪声全塞进去。"""
    rows = sorted(lines, key=lambda x: -x.get("score", 0))[:limit]
    if not rows:
        return ""
    body = "\n".join(f"- {x['text']}（{x.get('score', 0):.2f}）" for x in rows)
    return ("\n\n【OCR 识别到的文字】\n" + body
            + "\n注意：OCR 会漏读、错读，低分条目尤其不可信；冲突时以画面为准。")
