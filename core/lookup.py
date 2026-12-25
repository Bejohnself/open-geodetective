"""外部图库核验：把检索词换成一张对照图，并决定核验结论怎么落地。

只取图、不下判断——判断由模型做，且只在有图时调用一次。
为什么单独成文件：网络、解析、图片校验、检索词对齐都和流水线无关，
agent 只该拿到「若干张对照图 + 出处」或一个 error。

零 key：Wikimedia Commons 开放 API，图片是 CC 许可，出处随结果返回。
失败一律返回 {"error": ...}，由调用方降级，这里不抛异常。
"""
from __future__ import annotations

import base64
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import requests
from PIL import Image

API = "https://commons.wikimedia.org/w/api.php"
UA = "GeoDetective/0.1 (course project; one query per candidate)"
THUMB_PX = 512
MAX_BYTES = 4 * 1024 * 1024
MAX_QUERY_CHARS = 40
LOOKUP_BOOST = 0.05      # 一致时只小幅上调：检索图证明「像」，不证明「是」

CATEGORY_WORDS = {"风景", "山", "湖", "街", "城市", "小镇", "海滩", "海边", "森林", "街道"}

# 探测结果按进程缓存：不可达时别让每张照片都等一次超时
_STATE: dict = {"ok": None, "error": ""}


def probe(cfg: dict) -> dict:
    """第一次用到时探一次网；不可达就整步降级。"""
    if _STATE["ok"] is not None:
        return dict(_STATE)
    try:
        r = requests.get(API, params={"action": "query", "format": "json",
                                      "meta": "siteinfo"},
                         headers={"User-Agent": UA}, timeout=4)
        r.raise_for_status()
        _STATE.update(ok=True, error="")
    except Exception as e:
        _STATE.update(ok=False, error=f"{type(e).__name__}: {e}"[:160])
    return dict(_STATE)


def reset_probe() -> None:
    """测试用：清掉进程内的探测缓存。"""
    _STATE.update(ok=None, error="")


def clean_query(text) -> str:
    """检索词只留一行、截断长度；类别词单独用会搜到同名不同地，直接拒掉。"""
    q = " ".join(str(text or "").split())
    if len(q) < 2 or q in CATEGORY_WORDS:
        return ""
    return q[:MAX_QUERY_CHARS]


def fetch(query: str, cfg: dict) -> dict:
    """搜一个词，取回第一张可用图。返回 {query,title,page,image,bytes,tries,ms} 或 {error}。"""
    q = clean_query(query)
    if not q:
        return {"error": "检索词为空或是类别词"}
    timeout = float(cfg.get("lookup_timeout", 12))
    started = time.time()
    last = ""
    for i, attempt in enumerate(_candidates(q), 1):
        try:
            url, title, page = _pick(_search(attempt, timeout))
            raw = _download(url, timeout)
            return {"query": attempt, "title": title, "page": page,
                    "image": _thumb(raw), "bytes": len(raw), "tries": i,
                    "ms": int((time.time() - started) * 1000)}
        except Exception as e:  # 网络、解析、图片格式都可能出错，统一降级
            last = f"{type(e).__name__}: {e}"
    return {"error": last[:160] or "没有可用图片"}


# ── 搜索与挑选 ──

def _candidates(query: str):
    """Commons 是多词求交：中英混写直接 0 命中（实测「Reynisdrangar 黑沙滩 海蚀柱」
    0 命中，「Reynisdrangar」5 命中）。检索词由模型写、专名总在最前，
    所以失败时退到首个词、再退到前两个词，最多 3 轮。"""
    words = query.split()
    seen = set()
    for cand in (query, words[0], " ".join(words[:2])):
        if cand and cand not in seen:
            seen.add(cand)
            yield cand


def _search(query: str, timeout: float) -> dict:
    r = requests.get(API, params={
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": query, "gsrnamespace": 6, "gsrlimit": 5,
        "prop": "imageinfo", "iiprop": "url|mime|size", "iiurlwidth": THUMB_PX,
    }, headers={"User-Agent": UA}, timeout=timeout)
    r.raise_for_status()
    return (r.json().get("query") or {}).get("pages") or {}


def _pick(pages: dict) -> tuple[str, str, str]:
    """挑第一张 jpeg/png；gif、svg、tiff 一律不要，别让下游去猜格式。"""
    for page in pages.values():
        info = (page.get("imageinfo") or [{}])[0]
        url = info.get("thumburl") or ""
        mime = (info.get("mime") or "").lower()
        if url and mime in ("image/jpeg", "image/png"):
            title = str(page.get("title") or "").replace("File:", "")
            link = f"https://commons.wikimedia.org/wiki/{page.get('title', '')}"
            return url, title, link
    raise RuntimeError("这条检索词在图库里没有可用图片")


def _download(url: str, timeout: float) -> bytes:
    r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout, stream=True)
    r.raise_for_status()
    buf = b""
    for chunk in r.iter_content(65536):
        buf += chunk
        if len(buf) > MAX_BYTES:
            raise RuntimeError(f"图片超过 {MAX_BYTES // 1024 // 1024} MB")
    Image.open(BytesIO(buf)).verify()  # 防盗链常返回 HTML，verify 会抛
    return buf


def _thumb(raw: bytes) -> str:
    im = Image.open(BytesIO(raw)).convert("RGB")
    w, h = im.size
    if max(w, h) > THUMB_PX:
        k = THUMB_PX / max(w, h)
        im = im.resize((max(1, int(w * k)), max(1, int(h * k))), Image.LANCZOS)
    buf = BytesIO()
    im.save(buf, "JPEG", quality=82)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


# --------------------------------------------------------------------------
# 检索词对齐 / 并行取图 / 结论落地（纯逻辑，便于单测）
# --------------------------------------------------------------------------

def lookup_pairs(data: dict, round1_queries) -> list[dict]:
    """模型写的检索词按 top1..top3 对齐；缺失就退到候选城市名（仍是具体地名）。"""
    raw = data.get("search_queries") or round1_queries or []
    out = []
    for i, cand in enumerate((data.get("top3") or [])[:3]):
        if not isinstance(cand, dict):
            continue
        query, source = "", "模型"
        for item in raw:
            if isinstance(item, dict) and str(item.get("for") or "") == f"top{i + 1}":
                query = str(item.get("q") or "").strip()
                break
        if not query:
            query, source = str(cand.get("city") or "").strip(), "城市名兜底"
        if query:
            out.append({"for": f"top{i + 1}", "query": query, "source": source,
                        "city": str(cand.get("city") or "")})
    return out


def fetch_all(pairs: list[dict], cfg: dict) -> list[dict]:
    """并行取图：串行三个候选要 25 s 以上，并行只等最慢那个。"""
    if not pairs:
        return []
    items = [dict(x) for x in pairs]
    with ThreadPoolExecutor(max_workers=len(items)) as ex:
        futures = [ex.submit(fetch, x["query"], cfg) for x in items]
        for item, fut in zip(items, futures):
            try:
                got = fut.result()
            except Exception as e:  # fetch 内部已兜底，这里只防线程自身异常
                got = {"error": f"{type(e).__name__}: {e}"[:120]}
            for k in ("title", "page", "image", "tries", "ms", "error"):
                if got.get(k) is not None:
                    item[k] = got[k]
    return items


def apply_lookup(result: dict, lookup_info: dict):
    """只动 top1：一致小幅上调、不一致只记 warning。绝不重排、绝不下调。"""
    verdicts = (lookup_info or {}).get("verdicts") or []
    items = (lookup_info or {}).get("items") or []
    if not verdicts or not result.get("top3"):
        return result, []
    top = result["top3"][0]
    # 归一化按置信度重排过，模型写的 for 是它自己的顺序，所以按城市名对齐
    target = next((x["for"] for x in items
                   if top.get("city") and x.get("city") == top.get("city")), "top1")
    v = next((x for x in verdicts if x["for"] == target), None)
    if not v or v["verdict"] == "unknown":
        return result, []

    if v["verdict"] in ("match", "partial"):
        top["reasons"] = list(top.get("reasons") or [])
        if v["verdict"] == "match":
            top["confidence"] = round(
                min(0.95, float(top.get("confidence") or 0.0) + LOOKUP_BOOST), 3)
        if v["reason"]:
            top["reasons"] = (top["reasons"] + [f"[图库] {v['reason']}"])[:4]
        return result, []

    warn = {"kind": "lookup_mismatch", "country": top.get("country"),
            "text": v["reason"],
            "message": f"图库核验与首选不一致（{v['reason'] or '对照图明显不同'}），"
                       "置信度未调整、候选未改动"}
    return result, [warn]
