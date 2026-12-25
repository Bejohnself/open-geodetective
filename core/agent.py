"""分析流水线：预处理 -> EXIF -> OCR -> 观察 -> 检索 -> 推断 -> 证伪循环 -> 汇总。

"智能"的部分是三段各管一件事：观察（只看画面）、检索（只找来源）、推断（只给候选），
外加最多两轮针对 falsifier 的证伪。
每次调用都记 Trace 事件，既推给前端画流程图，也随结果返回（流式 / 缓存回放都能还原）。

循环的设计原则：**没有新证据就不改结论**。模型写的引用要用工具真实返回的 URL 核对，
对不上的直接丢掉；这一轮没带来新来源就停，不为了多轮而多轮。
"""
from __future__ import annotations

import base64
import json
import re
import time
from io import BytesIO

from PIL import Image, ImageFilter, ImageOps

from .exif import read_exif
from .geonames import COUNTRY_ALIAS
from . import enhance
from . import loop as Loop
from .lang import detect as detect_lang
from .ocr import format_hint, read_text
from .plate import apply_guard
from .prompts import (BOX_PROMPT, INFER_PROMPT, INFER_REPAIR, INFER_SYSTEM,
                      MOCK_INFER, MOCK_OBSERVE, MOCK_ROUND1, MOCK_SEARCH,
                      OBSERVE_PROMPT, OBSERVE_REPAIR, OBSERVE_SYSTEM, RECHECK_PROMPT,
                      RECHECK_SYSTEM, ROUND_PROMPT,
                      SEARCH_FORCE, SEARCH_PROMPT, SEARCH_REPAIR, SEARCH_SYSTEM,
                      SEARCH_SYSTEM_IMAGE, VERIFY_SYSTEM)
from .provider import LLMError, responses_json
from .trace import Trace

# 提示词 / 流程版本。改了 prompts.py 或判定逻辑就 +1，缓存键会带上它。
PROMPT_VERSION = "2026-12-19c"

# 三段的接法由 config 决定（键名见 README「分段调优」），默认值写在这里：
#   stage_chain  检索续观察、推断续检索，一条会话走完三段（默认关：实测慢一倍以上）
#   infer_image  推断段也带原图，模型能再核对一次画面（默认开：难图靠它把关）
#   infer_search 推断段也能自己搜（默认开：这是「搜完回去找」的替代，难图靠它）
#   recheck      检索后带着来源再看一遍画面（默认关：实测反而把结论带偏）
#   think        三段都开思考（默认关：同一段提示词 48 s → 20 s，结构化抽取用不着）
#   image_search 检索段并行挂图搜（默认关；开时检索段换 search_model，其余仍用主模型）
STAGE_DEFAULTS = {"stage_chain": False, "infer_image": True, "infer_search": True,
                  "recheck": False, "think": False}

# 证伪循环的预算：轮次、每次调用最多几次搜索、总墙钟。
# 三个都是上限，任一耗尽就停，不追求把话说圆。
MAX_ROUNDS = 2
SEARCH_PER_CALL = 3
LOOP_BUDGET_MS = 150_000
# 结果里保留给前端看的模型原始返回上限：够读完整 JSON，又不至于让缓存翻倍
RAW_CAP = 8000

# 原裁切区小于这个尺寸才值得调云端超分（局部放大已下线，crop_zoom 保留给自检）
SR_MAX_CROP_SIDE = 400

# mock 模式下每一步假装花多久，让进度条看起来像真的
MOCK_LATENCY = {"prep": 0.0, "exif": 0.0, "ocr": 0.0, "observe": 0.5,
                "search": 0.5, "infer": 0.4,
                "zoom": 0.35, "verify": 0.3, "final": 0.0}


# --------------------------------------------------------------------------
# 本地工具
# --------------------------------------------------------------------------

TOOLS = {
    "read_exif": read_exif,
    "read_text": read_text,   # 云端 OCR，弱线索
    # 扩展点 2：颜色直方图 / CLIP 零样本场景分类，判断植被与地形
    # "scene_stats": scene_stats,
}


# --------------------------------------------------------------------------
# 图片预处理
# --------------------------------------------------------------------------

def prepare_image(raw: bytes, max_side: int = 1280):
    """等比缩放后转成 data URL。返回 (url, 统计信息)，统计信息用来画流程图。"""
    try:
        im = Image.open(BytesIO(raw))
        im = ImageOps.exif_transpose(im)  # 按 EXIF 摆正，否则模型会看到躺着的图
        im = im.convert("RGB")
    except Exception as e:
        raise LLMError(f"无法读取这张图片：{e}") from e

    src = im.size
    w, h = src
    scale = 1.0
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)

    buf = BytesIO()
    im.save(buf, "JPEG", quality=88, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    meta = {
        "src": src,
        "size": im.size,
        "scale": round(scale, 3),
        "kb": round(len(buf.getvalue()) / 1024),
    }
    return f"data:image/jpeg;base64,{b64}", meta


# --------------------------------------------------------------------------
# 输出解析
# --------------------------------------------------------------------------

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def _parse_json(text: str):
    """模型偶尔会包代码块或加废话，这里做三层兜底。返回 (dict, 用的哪一层)。"""
    text = (text or "").strip()

    m = _FENCE.search(text)
    if m:
        text = m.group(1).strip()
        how = "代码块剥离"
    else:
        how = "直接解析"

    try:
        return json.loads(text), how
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    if start >= 0:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1]), "括号配对"
                    except json.JSONDecodeError:
                        break

    raise LLMError(f"模型没有返回合法 JSON，原始输出开头为：{text[:300]}")


def _extract_json(text: str) -> dict:
    """兼容旧调用：只要结果，不关心走的是哪层兜底。"""
    return _parse_json(text)[0]


def _mock_urls(text: str) -> list:
    """mock 模式也要让引用对得上账，否则演示时整屏都是「丢弃引用」。
    把 mock 剧本里自己写的 sources 当成工具返回，等于自己给自己发白名单。
    """
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    return [str(x["url"]) for x in (data.get("sources") or [])
            if isinstance(x, dict) and x.get("url")]


def _clamp(v, lo, hi):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return lo


def _country_code(name, raw_code) -> str:
    """只认两位 ASCII 字母；否则按国名兜底，实在认不出就留空。"""
    code = str(raw_code or "").strip().upper()
    if re.fullmatch(r"[A-Z]{2}", code):
        return code
    n = str(name or "").strip()
    return COUNTRY_ALIAS.get(n) or COUNTRY_ALIAS.get(n.lower()) or ""


_BANDS = ("tropical", "subtropical", "temperate", "subarctic", "polar")


def _latitude_band(data: dict):
    """纬度带推断：模型给什么就收什么，但只留认识的枚举，剩下的当没有。"""
    raw = data.get("latitude_band")
    if not isinstance(raw, dict):
        return None

    hemi = str(raw.get("hemisphere") or "uncertain").lower()
    if hemi not in ("north", "south", "uncertain"):
        hemi = "uncertain"
    band = str(raw.get("band") or "uncertain").lower()
    if band not in _BANDS + ("uncertain",):
        band = "uncertain"

    rng = raw.get("lat_range")
    if isinstance(rng, (list, tuple)) and len(rng) == 2:
        lo = round(_clamp(rng[0], -90, 90), 1)
        hi = round(_clamp(rng[1], -90, 90), 1)
        if lo > hi:
            lo, hi = hi, lo
        rng = [lo, hi]
    else:
        rng = None

    cues = [str(c).strip() for c in (raw.get("cues") or []) if str(c).strip()][:4]
    if hemi == "uncertain" and band == "uncertain" and not cues:
        return None
    return {
        "hemisphere": hemi,
        "band": band,
        "lat_range": rng,
        "cues": cues,
        "confidence": round(_clamp(raw.get("confidence"), 0, 1), 3),
    }


def parsed_boxes_text(text: str) -> str:
    """_parse_json 只认对象；模型回的框是数组，包一层再交给它。"""
    t = (text or "").strip()
    if t.startswith("["):
        return '{"boxes": ' + t[t.index("["):] + "}"
    return t


def _falsifiers(data: dict) -> list:
    """取首个候选的证伪条件，统一成 [{"cond": str}]。

    模型有时给字符串、有时给对象，这里收口一次，循环里就不用再判类型。
    """
    try:
        item = (data.get("top3") or [])[0]
    except IndexError:
        return []
    if not isinstance(item, dict):
        return []
    out = []
    for f in item.get("falsifiers") or []:
        cond = f.get("cond") if isinstance(f, dict) else f
        cond = str(cond or "").strip()
        if cond:
            out.append({"cond": cond[:200]})
    return out[:2]


def _lookalike(item: dict) -> dict | None:
    look = item.get("lookalike") if isinstance(item.get("lookalike"), dict) else None
    if not look or not str(look.get("place") or "").strip():
        return None
    return {"place": str(look.get("place"))[:80],
            "why": str(look.get("why") or "")[:200]}


def _set_top1_conf(data: dict, conf: float) -> None:
    """只改首个候选的置信度，顺序不动——排序是模型的事，代码只做归一化。"""
    try:
        data["top3"][0]["confidence"] = round(_clamp(conf, 0, 1), 3)
    except (KeyError, IndexError, TypeError):
        pass


def _normalize(data: dict) -> dict:
    """把模型的自由发挥压回固定结构，前端才好渲染。"""
    top3 = data.get("top3") or []
    out = []
    for item in top3[:3]:
        if not isinstance(item, dict):
            continue
        reasons = item.get("reasons") or []
        if isinstance(reasons, str):
            reasons = [reasons]
        out.append({
            "country": str(item.get("country") or "未知"),
            "country_code": _country_code(item.get("country"), item.get("country_code")),
            "city": str(item.get("city") or ""),
            "lat": _clamp(item.get("lat"), -90, 90),
            "lng": _clamp(item.get("lng"), -180, 180),
            "confidence": round(_clamp(item.get("confidence"), 0, 1), 3),
            "reasons": [str(r) for r in reasons][:4],
            "falsifiers": [f["cond"] for f in _falsifiers({"top3": [item]})][:2],
            "lookalike": _lookalike(item),
        })

    if not out:
        raise LLMError("模型没给出任何地点候选")

    out.sort(key=lambda x: x["confidence"], reverse=True)

    clues = []
    for c in (data.get("clues") or [])[:12]:
        if not isinstance(c, dict):
            continue
        box = Loop.valid_box(c.get("box"))
        source = str(c.get("source") or "visual").lower()
        if source not in ("visual", "ocr", "exif"):
            source = "visual"
        clues.append({
            "type": str(c.get("type") or "object"),
            "text": str(c.get("text") or "").strip(),
            "source": source,
            "box": box,
        })

    return {
        "top3": out,
        "clues": [c for c in clues if c["text"]],
        "summary": str(data.get("summary") or "").strip(),
        "latitude_band": _latitude_band(data),
    }


# --------------------------------------------------------------------------


def _assemble(data: dict, ocr_info: dict, verdicts: list, ledger: list,
              falsified_hit: dict | None):
    """把模型原始返回拼成前端结果：归一化 → 车牌降权 → 证伪台账。

    流式中途的快照和最终结果都走这里，两者结构一致，前端只写一套渲染。
    """
    result = _normalize(data)
    result, warnings = apply_guard(result, (ocr_info.get("lines") or []))
    result["falsifiers"] = [{"cond": v["cond"], "status": v["status"],
                             "reason": v["reason"]} for v in verdicts]
    result["evidence"] = ledger
    if falsified_hit:
        warnings = warnings + [{
            "kind": "falsified",
            "text": falsified_hit["cond"][:200],
            "message": "首选地点有一条证伪条件被推翻，结论未自动改动，请看证据台账",
        }]
    return result, warnings


def crop_zoom(raw: bytes, box, target: int = 1200, cfg: dict | None = None):
    """按归一化框裁剪、放大、锐化，返回 (data URL, 统计信息)。

    放大这一步是"帮模型凑近看"，用 LANCZOS + UnsharpMask 就够，
    不需要超分模型（装了也跑不动）。
    """
    im = Image.open(BytesIO(raw))
    im = ImageOps.exif_transpose(im).convert("RGB")
    w_img, h_img = im.size

    x, y, w, h = [float(v) for v in box]
    left, top = int(x * w_img), int(y * h_img)
    right, bottom = int((x + w) * w_img), int((y + h) * h_img)

    left, top = max(0, left), max(0, top)
    right, bottom = min(w_img, right), min(h_img, bottom)

    if right - left < 40 or bottom - top < 40:
        raise LLMError("裁剪框太小，模型给的位置可能不准")

    crop = im.crop((left, top, right, bottom))
    cw, ch = crop.size
    factor = max(1.0, min(4.0, target / max(cw, ch)))
    if factor > 1.0:
        crop = crop.resize((int(cw * factor), int(ch * factor)), Image.LANCZOS)
    crop = crop.filter(ImageFilter.UnsharpMask(radius=2, percent=140, threshold=3))

    buf = BytesIO()
    crop.save(buf, "JPEG", quality=90, optimize=True)
    meta = {
        "px": f"({left},{top})–({right},{bottom})",
        "crop": (cw, ch),
        "factor": round(factor, 2),
        "out": crop.size,
        "kb": round(len(buf.getvalue()) / 1024),
    }

    # 超分只增强这张裁切图；失败就用上面的 LANCZOS 结果，不影响复核。
    # 只对“小到真的看不清”的原裁切区触发：大裁切区放大已够清晰，
    # 再调一次云端只会白烧额度（实测清晰度也没有提升）。
    if cfg and cfg.get("sr"):
        if max(cw, ch) >= SR_MAX_CROP_SIDE:
            meta["sr"] = {"skip": f"裁切区已够大（{max(cw, ch)}px），省掉一次超分"}
        else:
            sr = enhance.upscale(buf.getvalue(), cfg, target)
            meta["sr"] = {k: v for k, v in sr.items() if k != "jpeg"}
            if sr.get("jpeg"):
                buf = BytesIO(sr["jpeg"])
                try:
                    meta["out"] = Image.open(BytesIO(sr["jpeg"])).size
                    meta["kb"] = round(len(sr["jpeg"]) / 1024)
                except Exception:
                    pass

    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii"), meta


def _first_confidence(data: dict) -> float:
    try:
        return float(data["top3"][0]["confidence"])
    except (KeyError, IndexError, TypeError, ValueError):
        return 0.0


def _top1(data: dict) -> dict | None:
    try:
        item = data["top3"][0]
        return {
            "city": str(item.get("city") or ""),
            "conf": round(float(item.get("confidence") or 0), 3),
            "reasons": [str(r) for r in (item.get("reasons") or [])],
        }
    except (KeyError, IndexError, TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# 主入口
# --------------------------------------------------------------------------

def analyze(raw: bytes, cfg: dict, filename: str = "",
            on_event=None) -> dict:
    """跑完整条流水线。

    on_event 是可选的进度回调，签名为 on_event(dict)：
        {"ev": "stage", "id": "infer", "state": "start"|"done"|"skip"|"warn"|"error"}
        {"ev": "detail", "id": "infer", "facts": [["键", "值"], ...]}
        {"ev": "call", "id": "infer", "n": 1, "phase": "start"|"done", ...}
        {"ev": "decision", "id": "gate", "key": "box", "q": "...", "value": "...", "ok": true}
        {"ev": "branch", "id": "gate", "to": "zoom", "kind": "model", "label": "..."}
        {"ev": "fallback", "id": "verify", "to": "infer", "reason": "..."}
        {"ev": "retry", "id": "infer", "attempt": 1, "wait": 1.5, "reason": "HTTP 503"}
    不传就退化成空操作，eval 脚本和命令行调用完全不受影响。
    """
    tr = Trace(on_event)
    started = time.time()
    mocked = bool(cfg.get("mock"))
    calls = 0          # 成功的模型调用次数
    attempts = 0       # 实际 HTTP 请求次数（含重试）
    seq = 0            # 调用序号：全局递增。按「步数公式」算会和重发、补框撞号
    ctx = {"node": "prep"}

    def _next_no() -> int:
        """每次真正发一次模型请求就领一个号，编号与卡片上的「调用 #N」一一对应。"""
        nonlocal seq
        seq += 1
        return seq

    def _on_retry(attempt, wait, reason):
        tr.retry(ctx["node"], attempt, wait, reason)

    exif: dict = {}
    ocr_info: dict = {}

    def _partial(result=None, warnings=None, clues=None):
        """把已经拿到的部分结果推给前端：图片区不必等整条流程跑完才有东西看。

        没有 result 就是还没到推断段，只推 exif / OCR / 已看出的线索。
        clues 单独成字段：观察段出线索时还没有候选，图片区的绿框可以先画上去。
        """
        payload = {"exif": exif, "ocr": ocr_info}
        if clues:
            payload["clues"] = clues
        if result is not None:
            payload["result"] = result
            payload["warnings"] = warnings or []
        tr.partial(payload)

    try:
        # ---- ① 预处理 ----
        tr.stage("prep", "start")
        t = time.time()
        max_side = int(cfg.get("max_image_side", 1280))
        data_url, pm = prepare_image(raw, max_side)

        scaled = pm["scale"] < 0.999
        tr.detail("prep", [
            ["原始文件", f"{len(raw) / 1024:.0f} KB"],
            ["摆正后", f"{pm['src'][0]}×{pm['src'][1]}"],
            ["缩放", f"{pm['scale']:.2f}× → {pm['size'][0]}×{pm['size'][1]}" if scaled
                     else f"不缩放 · {pm['size'][0]}×{pm['size'][1]}"],
            ["上传体积", f"{pm['kb']} KB（JPEG q88）"],
            ["长边上限", str(max_side)],
        ])
        tr.note("prep", (
            f"长边压到 {max_side}px 是刻意的：整图这轮只判断大方向，"
            f"小字细节留给第 3 步 OCR（发原图字节）和局部放大（从原图 raw 上裁）"
        ) if scaled else f"这张图长边没超过 {max_side}px，按原尺寸送出，不缩放")
        tr.stage("prep", "done", ms=int((time.time() - t) * 1000))
    except LLMError as e:
        tr.stage("prep", "error", message=str(e))
        tr.branch("prep", "abort", "error", "图片无法解码，流程中止")
        raise

    # ---- ② EXIF ----
    tr.stage("exif", "start")
    t = time.time()
    exif = TOOLS["read_exif"](raw)
    exif_hint = ""
    if exif:
        parts = [f"{k}={v}" for k, v in exif.items()]
        exif_hint = "\n\n【相机 EXIF 元数据】\n" + "\n".join(parts)
        exif_hint += (
            "\n怎么用这几条："
            "\n- gps_lat / gps_lng 存在时优先作为候选坐标，confidence 不因元数据直接拉满，"
            "仍要用画面线索确认城市级地点"
            "\n- 时间可推断季节、昼夜、所在时区；机型 / 软件可推断市场区域与是否二次编码"
            "\n- EXIF 可被伪造或清除，与画面冲突时以画面为准，并在 summary 里写明冲突"
        )
        exif_facts = [[k, str(v)] for k, v in exif.items()]
        exif_facts.append(["用途", "拼进提示词；与画面冲突时以画面为准"])
    else:
        exif_facts = [["结果", "没有 EXIF 字段"],
                      ["用途", "提示词里不附加 EXIF 段"]]
    tr.detail("exif", exif_facts)
    tr.note("exif", "EXIF 直接读原始字节，不经过缩放；它只作提示，与画面冲突时以画面为准")
    tr.stage("exif", "done", ms=int((time.time() - t) * 1000))
    _partial()

    # ---- ③ OCR：把招牌文字当线索（云端，可失败）----
    tr.stage("ocr", "start")
    t = time.time()
    ocr_hint = ""
    if not cfg.get("ocr"):
        tr.stage("ocr", "skip")
        tr.detail("ocr", [["开关", "未开启（config.ocr = false）"]])
        tr.note("ocr", "OCR 是可选的弱线索，关掉不影响主流程")
    elif mocked:
        tr.stage("ocr", "skip")
        tr.detail("ocr", [["开关", "mock 模式不调云端 OCR"]])
        tr.note("ocr", "mock 模式跳过 OCR，只验证链路")
    else:
        ocr_info = TOOLS["read_text"](raw, cfg)
        if ocr_info.get("error"):
            tr.stage("ocr", "error", message=ocr_info["error"])
            tr.detail("ocr", [["失败", ocr_info["error"]],
                              ["处理", "跳过 OCR，只靠画面与 EXIF"]])
            tr.note("ocr", "OCR 失败只降级，主流程继续，不影响结论")
        else:
            lines = ocr_info.get("lines") or []
            if lines:
                ocr_hint = format_hint(lines)
                # 文字圈先验：只缩小范围，不指认地点；车牌已按可移动文字剔除
                lang = detect_lang(lines)
                if lang:
                    ocr_info["lang"] = lang
                    ocr_hint += lang["hint"]
                top = sorted(lines, key=lambda x: -x.get("score", 0))[:4]
                tr.detail("ocr", [["模型", ocr_info.get("model", "")],
                                  ["识别行数", str(len(lines))],
                                  ["文字圈", (f"{lang['region']}（{lang['strength']}）"
                                              if lang else "无结论（文字不足或全为车牌）")],
                                  ["采信", "score ≥ 0.55，提示词只取前 20 条"],
                                  ["耗时", f"{ocr_info.get('ms', 0)} ms"]]
                         + [["文字", x["text"]] for x in top])
                tr.note("ocr", "OCR 发的是原图字节、没有缩放；识别出的文字圈拼进观察之后的三段提示词")
                tr.stage("ocr", "done", ms=int((time.time() - t) * 1000))
            else:
                tr.stage("ocr", "skip")
                tr.detail("ocr", [["结果", "没有可信文字（全被分数过滤）"]])
                tr.note("ocr", "有文字但都低于采信阈值，等于没有 OCR")

    _partial()

    web_tools = [{"type": "web_search"}] if cfg.get("search", True) else None
    image_search = bool(cfg.get("image_search", False)) and web_tools is not None
    search_tools = list(web_tools or [])
    if image_search:
        search_tools.append({"type": "image_search"})
    search_tools = search_tools or None
    max_rounds = max(0, int(cfg.get("max_rounds", MAX_ROUNDS)))
    chain = bool(cfg.get("stage_chain", STAGE_DEFAULTS["stage_chain"]))
    infer_image = bool(cfg.get("infer_image", STAGE_DEFAULTS["infer_image"]))
    infer_search = bool(cfg.get("infer_search", STAGE_DEFAULTS["infer_search"]))
    # 推断段自搜保持纯网页：图搜只加在检索段与证伪轮
    infer_tools = web_tools if infer_search else None
    # 图搜只有部分模型支持：只让检索段换检索模型，证伪轮与推断段仍用主模型
    search_model = ((str(cfg.get("search_model") or "").strip() or cfg["model"])
                    if image_search else cfg["model"])
    think = None if cfg.get("think", STAGE_DEFAULTS["think"]) else False
    extra = exif_hint + ocr_hint
    # 证据台账从检索段就开始记：先记下「外部到底说了什么」，再由证伪轮往上叠
    ledger: list[dict] = []
    dropped: list[dict] = []

    def _round_call(node, n, text, image_url, tools_, prev, max_tools, mock_text,
                    system="", think=None, model=""):
        """三段与证伪轮共用：走 /responses，拿文本 + 工具真实返回的 URL。

        image_url 为空表示续上一轮（previous_response_id），不重传图——这是第二轮
        便宜的原因：实测 input 里 cached_tokens 会命中。
        system 走 instructions 字段；空字符串表示这条调用自带完整格式（圈框、证伪）。
        """
        nonlocal calls, attempts
        ctx["node"] = node
        use_model = model or cfg["model"]
        tr.call(node, n=n, phase="start", model=use_model, temp=0,
                chars_in=len(text), mocked=mocked, prompt=text[:240],
                tools=[str(t.get("type")) for t in (tools_ or []) if t.get("type")])
        tr.prompt(node, n=n, system=system, user=text)
        t0 = time.time()
        if mocked:
            time.sleep(MOCK_LATENCY.get(node, 0.4))
            urls = _mock_urls(mock_text)
            out = {"text": mock_text, "id": "", "urls": urls,
                   "searches": 1 if urls else 0}
            st = {"attempts": 0, "retries": 0, "statuses": []}
        else:
            stats: dict = {}
            out = responses_json(cfg, text, image_url, tools=tools_,
                                 previous_response_id=prev, max_tool_calls=max_tools,
                                 on_retry=_on_retry, stats=stats,
                                 instructions=system, think=think, model=use_model)
            calls += 1
            attempts += stats.get("attempts", 1)
            st = stats
        ms = int((time.time() - t0) * 1000)
        called = out.get("text") or ""
        tr.call(node, n=n, phase="done", ms=ms, chars_out=len(called),
                attempts=st.get("attempts", 0), retries=st.get("retries", 0),
                statuses=st.get("statuses", []), searches=out.get("searches", 0))
        # 侧栏要能看出「这一轮问了什么、模型回了什么」，所以按调用号存一份原文
        tr.raw(node, n, called[:RAW_CAP], len(called))
        return out, ms

    def _json_stage(node, text, image_url, tools_, prev, max_tools, mock_text,
                    system, ok, repair_text, what, think=None, model=""):
        """一次调用 + 一次「只要 JSON」的续发，三段都走这里。

        带图或带工具的调用最容易写成散文、或自创一套结构；续发的代价是一次便宜的
        纯文本调用，比整条中止划算。续发不带图、不带工具，只把上一轮重排成 JSON。
        """
        out, ms = _round_call(node, _next_no(), text, image_url, tools_, prev,
                              max_tools, mock_text, system=system, think=think, model=model)
        try:
            data, how = _parse_json(out["text"])
            if ok(data):
                return data, out, ms, how
            raise LLMError(f"字段不符合约定（缺 {what}）")
        except LLMError as e:
            tr.detail(node, [["JSON 解析", f"失败 · {e} · 请模型重发"]])
        try:
            fix, _fix_ms = _round_call(node, _next_no(), repair_text, "", None,
                                       out["id"], 0, "{}", system=system, think=think,
                                       model=model)
            data, how = _parse_json(fix["text"])
            if not ok(data):
                raise LLMError(f"重发后仍缺 {what}")
        except (LLMError, KeyError) as e:
            tr.detail(node, [["JSON 解析", f"重发仍失败：{e}"]])
            tr.stage(node, "error", message=f"模型没有返回合法的 {what} JSON")
            tr.branch(node, "abort", "error", f"{what}解析失败，流程中止")
            raise
        return data, fix, _fix_ms, f"重发后解析成功（{how}）"

    # ---- ④ 观察：只看画面，不搜、不下结论 ----
    tr.stage("observe", "start")
    t = time.time()
    obs, obs_out, obs_ms, how_obs = _json_stage(
        "observe", OBSERVE_PROMPT.format(extra=extra), data_url, None, "", 0,
        json.dumps(MOCK_OBSERVE, ensure_ascii=False), OBSERVE_SYSTEM,
        lambda d: isinstance(d.get("clues"), list) and bool(d["clues"]),
        OBSERVE_REPAIR, "clues", think=think)
    clues = [c for c in obs["clues"] if isinstance(c, dict)]
    # 整图印象：单看几条线索会丢掉的"这像什么地方"，检索与推断都要带上
    impression = str(obs.get("impression") or "").strip()[:200] or "（没给）"
    band = obs.get("latitude_band") if isinstance(obs.get("latitude_band"), dict) else None

    # 观察段只做一件事，框本该一次给全；仍漏就单独问一次，只补框、不重新观察
    missing = Loop.missing_boxes(clues)
    taken = 0
    if missing and not mocked and cfg.get("clue_boxes", True):
        lines = "\n".join(f"{x['i']}. {x['text']}" for x in missing[:8])
        try:
            boxr, _box_ms = _round_call("observe", _next_no(), BOX_PROMPT.format(lines=lines),
                                        data_url, None, "", 0, "[]")
            wrapped, _how_box = _parse_json(parsed_boxes_text(boxr["text"]))
            taken = Loop.apply_boxes(clues, wrapped.get("boxes") or [])
        except (LLMError, KeyError, TypeError, AttributeError):
            taken = 0
    boxed = sum(1 for c in clues if Loop.valid_box(c.get("box")))
    tr.detail("observe", [
        ["JSON 解析", how_obs],
        ["整图印象", impression],
        ["线索", f"{len(clues)} 条 · 有框 {boxed} 条" + (f" · 补框 {taken} 条" if missing else "")],
        ["纬度带", (f"{band.get('hemisphere')} · {band.get('band')}" if band else "没给")],
    ])
    tr.note("observe", "这一步只允许描述看到的东西：同一轮里既看图又给结论，线索会变成结论的补丁")
    tr.stage("observe", "done", ms=obs_ms)
    # 线索一出来就推给页面：图和绿框不必等到推断段
    _partial(clues=clues)

    # ---- ⑤ 检索：只把线索翻成来源，不出结论 ----
    tr.stage("search", "start")
    t = time.time()
    clue_text = Loop.clue_lines(clues)
    kept_src: list[dict] = []
    hints: list[str] = []
    tool_urls: set[str] = set()
    searched = 0
    stage_id = obs_out["id"]   # 串会话时后一段续这一段的结果；检索跳过就续观察
    if not search_tools:
        tr.stage("search", "skip")
        tr.detail("search", [["开关", "检索未开启（config.search = false）"],
                             ["处理", "跳过检索，推断只用画面线索"]])
        tr.note("search", "检索关掉时没有来源可对账，推断只能靠画面，结论会明显更弱")
    else:
        srch, srch_out, srch_ms, how_srch = _json_stage(
            "search", SEARCH_PROMPT.format(clues=clue_text, impression=impression,
                                            extra=extra),
            data_url, search_tools,
            obs_out["id"] if chain else "", SEARCH_PER_CALL,
            json.dumps(MOCK_SEARCH, ensure_ascii=False),
            SEARCH_SYSTEM_IMAGE if image_search else SEARCH_SYSTEM,
            lambda d: isinstance(d.get("queries"), list), SEARCH_REPAIR, "queries",
            think=think, model=search_model)
        stage_id = srch_out["id"] or stage_id
        searched += srch_out["searches"]
        tool_urls |= set(srch_out["urls"])
        # 写了检索词却一次工具都没调，是这个模型最常见的失手：整段检索等于没做。
        # 补一次「必须真的搜」，续上文让它看到自己刚写了什么；再失败就照实往下走。
        if not mocked and srch_out["searches"] == 0:
            tr.detail("search", [["补检", "上一轮没真的检索，强制再搜一次"]])
            try:
                srch, srch_out, again_ms, how_srch = _json_stage(
                    "search", SEARCH_FORCE, "", search_tools, srch_out["id"], SEARCH_PER_CALL,
                    json.dumps(MOCK_SEARCH, ensure_ascii=False),
                    SEARCH_SYSTEM_IMAGE if image_search else SEARCH_SYSTEM,
                    lambda d: isinstance(d.get("queries"), list), SEARCH_REPAIR,
                    "queries", think=think, model=search_model)
                srch_ms += again_ms
                stage_id = srch_out["id"] or stage_id
                searched += srch_out["searches"]
                tool_urls |= set(srch_out["urls"])
                tr.detail("search", [["补检结果", f"搜索 {srch_out['searches']} 次 · "
                                                  f"返回 {len(srch_out['urls'])} 个 URL"]])
            except LLMError:
                tr.detail("search", [["补检", "再搜一次仍然空手，照实往下走"]])
        # 无据不改：检索段当场对账，编的链接在这一步就进不了推断
        kept_src, drop_src = Loop.validate_sources(srch.get("sources") or [],
                                                   srch_out["urls"], tool_urls)
        dropped.extend(drop_src)
        # 未通过引用校验的 fact 不丢：和模型自述的补充一起降级为未核验线索
        hints = Loop.collect_hints(srch.get("model_hints"), drop_src)
        quota = " ｜ ".join(str(q) for q in (srch.get("queries") or [])[:4]) or "—"
        tr.detail("search", [
            ["JSON 解析", how_srch],
            ["检索词", quota],
            ["来源", f"采信 {len(kept_src)} 条 · 丢弃 {len(drop_src)} 条"],
            ["模型补充", f"{len(hints)} 条（未核验，不进引用台账）"],
            ["工具", f"搜索 {srch_out['searches']} 次 · 返回 {len(srch_out['urls'])} 个 URL"],
            ["图搜", (f"开 · 模型 {search_model}" if image_search else "关")],
            ["看图", "带原图检索（对齐画面里的实物）"],
        ])
        tr.note("search", "检索段只出检索词与来源；对不上工具返回的链接不进事实台账，只降级进未经核验的模型补充")
        tr.stage("search", "done", ms=srch_ms)
    # ---- ⑤b 回看：带着刚检索到的外部事实再看一遍画面 ----
    # 把三段串成直线时丢掉的关键动作：合并成一次调用时，模型会「搜到 A 就回去找 A」；
    # 拆开后不显式补这一步，它就只能拿着第一遍的三条线索走到黑。
    added = fixed = 0
    if kept_src and not mocked and cfg.get("recheck", True):
        brief = "\n".join(f"- {x['fact']}" for x in kept_src[:6])
        try:
            re_out, re_ms = _round_call(
                "search", _next_no(),
                RECHECK_PROMPT.format(clues=clue_text, impression=impression, sources=brief),
                data_url, None, "", 0, "{}", system=RECHECK_SYSTEM, think=think)
            again, _how = _parse_json(re_out["text"])
            clues, added = Loop.merge_clues(clues, again.get("add") or [])
            fixed = Loop.apply_fixes(clues, again.get("fix") or [])
            new_imp = str(again.get("impression") or "").strip()
            if new_imp:
                impression = new_imp[:200]
            clue_text = Loop.clue_lines(clues)
            tr.detail("search", [
                ["回看", f"带着 {min(len(kept_src), 6)} 条检索事实重看画面："
                         f"新增 {added} 条 · 修正 {fixed} 条"],
                ["回看点", str(again.get("note") or "—")[:80]],
            ])
            tr.note("search", "只在拿到来源后才回看：没有外部事实可对照时，重看等于再猜一遍")
        except (LLMError, KeyError, TypeError):
            tr.detail("search", [["回看", "失败，沿用第一遍的线索"]])

    Loop.add_ledger(ledger, kept_src, "首轮检索", 0, "context")

    # ---- ⑥ 推断：不给工具，只读画面上面的证据 ----
    tr.stage("infer", "start")
    t = time.time()
    src_text = ("\n".join(f"- {s['fact']}（{s['url']}）" for s in kept_src)
                or "（没有检索来源，只能靠画面线索）")
    hints_text = "\n".join(f"- {h}" for h in hints) or "（没有）"
    infer_prev = stage_id if chain else ""
    first, inf_out, infer_ms, how_inf = _json_stage(
        "infer", INFER_PROMPT.format(clues=clue_text, impression=impression,
                                      sources=src_text, hints=hints_text, extra=extra),
        data_url if infer_image else "", infer_tools, infer_prev,
        SEARCH_PER_CALL if infer_tools else 0,
        json.dumps(MOCK_INFER, ensure_ascii=False), INFER_SYSTEM,
        lambda d: isinstance(d.get("top3"), list) and bool(d["top3"]),
        INFER_REPAIR, "top3", think=think)
    # 线索与纬度带来自观察段，推断段不许改写它们——否则又回到自己补线索
    first["clues"] = clues
    first["latitude_band"] = band
    # 推断段能引的：检索段拿回来的来源 + 它自己这一轮搜到的
    searched += inf_out["searches"]
    tool_urls |= set(inf_out["urls"])
    kept_inf, drop_inf = Loop.validate_sources(first.get("sources") or [],
                                               tool_urls, tool_urls)
    dropped.extend(drop_inf)

    infer_raw_text = inf_out["text"]
    t1 = _top1(first) or {"city": "", "conf": 0.0, "reasons": []}
    falsifiers = _falsifiers(first)
    tr.detail("infer", [
        ["JSON 解析", how_inf],
        ["输入", f"线索 {len(clues)} 条 · 来源 {len(kept_src)} 条 · 模型补充 {len(hints)} 条"],
        ["top1", f"{t1['city'] or '—'} · {t1['conf'] * 100:.0f}%"],
        ["证伪条件", f"{len(falsifiers)} 条"],
        ["引用", f"采信 {len(kept_inf)} · 丢弃 {len(drop_inf)}"],
    ])
    tr.note("infer", "这一步手里没有工具，能引用的只有上一步拿回来的来源；引用对不上就丢，不重搜")
    tr.stage("infer", "done", ms=infer_ms)
    _partial(*_assemble(first, ocr_info, [], ledger, None))

    # ---- ⑤ 判定门：有没有可验证的证伪条件（纯本地规则，不调模型）----
    tr.stage("gate", "start")
    t = time.time()
    go = bool(falsifiers) and max_rounds > 0 and bool(search_tools)
    tr.decision("gate", "falsifiers", "有没有可验证的证伪条件",
                f"{len(falsifiers)} 条 · 预算 {max_rounds} 轮", go)
    if go:
        # 走了哪条边必须发出来，否则前端三个端口会全部停在「未走」
        tr.branch("gate", "zoom", "model", "有证伪条件 → 进循环")
    else:
        why = ("检索开关关着" if not search_tools else
               "轮次预算为 0" if max_rounds <= 0 else "模型没给证伪条件")
        tr.branch("gate", "final", "skip", f"跳过证伪循环：{why}")
    tr.stage("gate", "done", ms=int((time.time() - t) * 1000))
    if not go:
        # 09 是循环的产物：循环没跑就得明说跳过，否则它一直停在「待执行」，
        # 和 05 卡片上的「跳过」自相矛盾
        tr.stage("verify", "skip", ms=0)
        tr.detail("verify", [["结果", "循环被跳过，没有可核实的证伪条件"]])

    # ---- ⑦ 证伪循环 + 引用对账（校验在每轮内，不是循环后的一步）----
    verdicts: list[dict] = []
    round_no = 0
    last_id = inf_out["id"]
    falsified_hit = None
    t_loop = time.time()

    if go:
        tr.stage("zoom", "start")
        while round_no < max_rounds:
            v = Loop.pick_falsifier(falsifiers, {x["cond"] for x in verdicts})
            if v is None:
                break
            if (time.time() - t_loop) * 1000 > LOOP_BUDGET_MS:
                tr.detail("zoom", [["停止", f"超过墙钟预算 {LOOP_BUDGET_MS // 1000}s"]])
                break
            round_no += 1
            cond = v["cond"]
            try:
                resp, rms = _round_call("zoom", _next_no(), ROUND_PROMPT.format(cond=cond),
                                        "", web_tools, last_id, SEARCH_PER_CALL,
                                        json.dumps(MOCK_ROUND1, ensure_ascii=False),
                                        system=VERIFY_SYSTEM, think=think)
            except LLMError as e:
                # 证伪失败不该拖垮主流程：保留已有结论，把原因写进流程图
                tr.stage("zoom", "warn", message=str(e))
                tr.fallback("zoom", "final", "证伪调用失败，沿用现有结论")
                break

            last_id = resp["id"] or last_id
            searched += resp["searches"]
            fresh = Loop.has_new_evidence(resp["urls"], tool_urls)
            try:
                rd, _how = _parse_json(resp["text"])
            except LLMError:
                tr.detail("zoom", [["JSON 解析", "失败 · 本轮按无结论处理"]])
                rd = {"status": "inconclusive", "sources": []}

            status = str(rd.get("status") or "inconclusive").lower()
            if status not in ("survived", "falsified", "inconclusive"):
                status = "inconclusive"
            kept, drop = Loop.validate_sources(rd.get("sources") or [],
                                               resp["urls"], tool_urls)
            dropped.extend(drop)
            tool_urls |= set(resp["urls"])
            Loop.add_ledger(ledger, kept, cond, round_no,
                            "refute" if status == "falsified" else "support")
            verdicts.append({"cond": cond, "status": status,
                             "reason": str(rd.get("reason") or "")[:160],
                             "kept": len(kept), "dropped": len(drop)})

            facts = [[f"第 {round_no} 轮", cond],
                     ["判定", status],
                     ["引用", f"采信 {len(kept)} · 丢弃 {len(drop)}"],
                     ["新增来源", "有" if fresh else "无"]]
            conf = rd.get("confidence")
            # 无据不改：本轮没采信任何引用，就不让模型动置信度
            if kept and conf is not None:
                new_conf = _clamp(conf, 0, 1)
                if abs(new_conf - t1["conf"]) >= 0.01:
                    facts.append(["置信度", f"{t1['conf']:.2f} → {new_conf:.2f}"])
                    t1["conf"] = new_conf
                    _set_top1_conf(first, new_conf)
            tr.detail("zoom", facts)

            if status == "falsified":
                falsified_hit = {"cond": cond,
                                 "fact": (kept[0]["fact"] if kept else "")[:200]}
            _partial(*_assemble(first, ocr_info, verdicts, ledger, falsified_hit))
            pending = max(0, len(falsifiers) - len(verdicts))
            stop, why = Loop.should_stop([x["status"] for x in verdicts], pending,
                                         round_no, max_rounds, fresh,
                                         int((time.time() - t_loop) * 1000),
                                         LOOP_BUDGET_MS)
            if stop:
                tr.detail("zoom", [["停止", why]])
                break

        tr.note("zoom", "每轮只问一条证伪条件；引用必须和工具返回的 URL 对得上，对不上的直接丢")
        tr.stage("zoom", "done" if round_no else "skip",
                 ms=int((time.time() - t_loop) * 1000))
        # 引用校验在每轮循环里做，不是循环之后的一步：这里只把总数挂到同一张卡上
        tr.detail("zoom", [["引用合计", f"采信 {len(ledger)} · 丢弃 {len(dropped)}"]])
        tr.detail("verify", [[f"第 {i + 1} 条", f"{v['status']} · {v['reason']}"]
                             for i, v in enumerate(verdicts)] or [["结果", "无结论"]])
        tr.stage("verify", "done", ms=0)
        tr.branch("zoom", "final", "ok", f"跑了 {round_no} 轮证伪")

    # ---- ⑦ 归一化：不再动候选顺序 ----
    tr.stage("final", "start")
    t = time.time()
    # 与中途推给前端的那几版走同一处组装，结构完全一致
    result, warnings = _assemble(first, ocr_info, verdicts, ledger, falsified_hit)

    band = result.get("latitude_band") or {}
    tr.detail("final", [
        ["候选", f"{len(result['top3'])} 条 · 按置信度降序"],
        ["纬度带", ("{} · {}".format(band.get("hemisphere"), band.get("band"))
                    if band else "模型没给")],
        ["证伪", (f"{len(verdicts)} 条 · "
                  + "、".join(v["status"] for v in verdicts)) if verdicts else "未进行"],
        ["引用", f"采信 {len(ledger)} · 丢弃 {len(dropped)}"],
        ["可移动物件", f"{len(warnings)} 处冲突已降权" if warnings else "未触发"],
        ["调用", ("MOCK 数据" if mocked
                  else f"{calls} 次成功 / {attempts} 次 HTTP · 搜索 {searched} 次")],
        ["总耗时", f"{time.time() - started:.1f}s"],
    ])
    tr.note("final", "只做归一化：坐标 clamp、置信度归一到 0~1、可移动物件降权；顺序与置信度都来自模型")
    tr.stage("final", "done", ms=int((time.time() - t) * 1000))

    return {
        "result": result,
        "exif": exif,
        "ocr": ocr_info,
        "warnings": warnings,
        "trace": tr.events,
        "meta": {
            "model": cfg["model"],
            "search_model": search_model,
            "mock": mocked,
            "calls": calls,
            "attempts": attempts,
            "rounds": round_no,
            "searches": searched,
            "dropped": len(dropped),
            "elapsed_ms": int((time.time() - started) * 1000),
            "filename": filename,
            "raw": infer_raw_text[:RAW_CAP] if infer_raw_text else "",
            "raw_chars": len(infer_raw_text),
        },
    }