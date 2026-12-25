"""可移动物件识别：车牌只说明「车从哪来」，不说明照片在哪拍。

只做识别与降权提示，不参与判定。正则只覆盖特征明显的中/日/韩车牌，
宁可漏判，也不把普通文字误当车牌（误判会让正常场景的置信度变低）。
"""
from __future__ import annotations

import re

# 车牌样式 → 国家名。名字要和模型输出的 country 字段对得上。
PLATE_PATTERNS = (
    ("中国", re.compile(
        r"[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼]"
        r"[A-Z][·\s\-]?[A-Z0-9]{4,6}")),
    ("日本", re.compile(r"[一-龥]{2,4}\s?\d{2,3}\s?[ぁ-ん]\s?\d{2,4}")),
    ("韩国", re.compile(r"\d{2,3}\s?[가-힣]\s?\d{4}")),
)

GUARD_FACTOR = 0.8  # 只降不移除：车牌能提示方向，但不该单独定案


def country_hint(text: str) -> str | None:
    """这段文字像哪个国家的车牌？不像就返回 None。"""
    text = str(text or "").strip()
    if len(text) < 5:
        return None
    for country, pattern in PLATE_PATTERNS:
        if pattern.search(text):
            return country
    return None


def plate_hits(lines) -> list[dict]:
    """从 OCR 行里挑出车牌，按国家去重，保留第一条。"""
    hits: list[dict] = []
    seen = set()
    for line in lines or []:
        text = str((line or {}).get("text") if isinstance(line, dict) else line).strip()
        country = country_hint(text)
        if country and country not in seen:
            seen.add(country)
            hits.append({"kind": "plate", "country": country, "text": text})
    return hits


def apply_guard(result: dict, ocr_lines, factor: float = GUARD_FACTOR):
    """车牌国别与画面 top1 冲突时下调置信度，并返回 warnings。

    只在冲突时动手：中国照片里读到的粤A车牌属于正常证据，不该降权。
    """
    hits = plate_hits([l for l in (ocr_lines or [])])
    if not hits or not result.get("top3"):
        return result, []

    top = result["top3"][0]
    conflicts = [h for h in hits if h["country"] and h["country"] != top.get("country")]
    if not conflicts:
        return result, []

    first = conflicts[0]
    top["confidence"] = round(max(0.0, float(top.get("confidence") or 0.0) * factor), 3)
    note = (f"[OCR] {first['text']} 是可移动车牌（{first['country']}），"
            "可能为外来车辆，已下调置信度")
    top["reasons"] = ([note] + list(top.get("reasons") or []))[:4]
    result["top3"].sort(key=lambda x: x.get("confidence", 0), reverse=True)

    warnings = [{
        "kind": "movable_vehicle_text",
        "country": h["country"],
        "text": h["text"],
        "message": (f"OCR 读到{h['country']}车牌「{h['text']}」，"
                    "车辆可能为外来车辆，不能单独当作拍摄地"),
    } for h in conflicts]
    return result, warnings
