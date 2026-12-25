"""文字圈先验：从 OCR 文字判断大致区域，不判断具体地点。

为什么单独成文件：这是纯字符统计，与网络、流水线都无关，可以拿假数据单测。
只收「不能说谎」的结论：一个假名说明是日本，一个西里尔字母说明不了是俄乌保塞，
汉字说明不了是中还是日——所以汉字只在没有任何其他字母时给一个弱提示。
可移动文字（车牌）先剔掉：车牌说明车从哪来，不说明照片在哪拍。
"""
from __future__ import annotations

from .plate import country_hint

# 每种文字 →（区域说法，强度）。强度只区分能不能直接写进提示词。
SCRIPTS = (
    ("hangul", ((0xAC00, 0xD7A3), (0x1100, 0x11FF), (0x3130, 0x318F)), "朝鲜半岛", "strong"),
    ("kana", ((0x3040, 0x309F), (0x30A0, 0x30FF)), "日本", "strong"),
    ("thai", ((0x0E00, 0x0E7F),), "泰国", "strong"),
    ("hebrew", ((0x0590, 0x05FF),), "以色列", "strong"),
    ("greek", ((0x0370, 0x03FF),), "希腊", "strong"),
    ("armenian", ((0x0530, 0x058F),), "亚美尼亚", "strong"),
    ("georgian", ((0x10A0, 0x10FF),), "格鲁吉亚", "strong"),
    ("ethiopic", ((0x1200, 0x137F),), "埃塞俄比亚", "strong"),
    ("tamil", ((0x0B80, 0x0BFF),), "印度南部/斯里兰卡", "strong"),
    ("bengali", ((0x0980, 0x09FF),), "孟加拉/印度东部", "weak"),
    ("devanagari", ((0x0900, 0x097F),), "印度北部/尼泊尔", "weak"),
    ("cyrillic", ((0x0400, 0x04FF),), "俄语/西里尔字母区（俄乌保塞等，分不开）", "weak"),
    ("arabic", ((0x0600, 0x06FF), (0x0750, 0x077F)), "阿拉伯字母区（中东/北非，分不开）", "weak"),
    ("han", ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF)),
     "汉字文化圈（中日韩台港，单看汉字分不开）", "weak"),
)

# 拉丁字母的变音号能细分地区，比「有拉丁字母」值钱得多
LATIN_MARKS = (
    ("越南", "ạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹđơư"),
    ("土耳其", "ğışİ"),
    ("中欧（波兰/捷克等）", "ąćęłńřšťůž"),
    ("北欧", "þðåæø"),
)

MIN_CHARS = 3      # 弱证据（共用文字）少于 3 个字符就当噪声
MIN_CHARS_STRONG = 2   # 假名/谚文这类专属文字，2 个字符就够定性
MAX_SAMPLE = 24


def detect(lines, keep_plates: bool = False) -> dict | None:
    """OCR 行 → 文字圈先验。没有把握时返回 None。

    keep_plates=True 只给测试用；正常流程剔掉车牌，避免把「外来车辆」当成拍摄地。
    """
    texts = []
    for line in lines or []:
        text = str((line or {}).get("text") if isinstance(line, dict) else line or "").strip()
        if not text:
            continue
        if not keep_plates and country_hint(text):
            continue
        texts.append(text)
    if not texts:
        return None

    counts: dict[str, int] = {}
    samples: dict[str, str] = {}
    latin_marks: dict[str, int] = {}
    for text in texts:
        for ch in text:
            # 拉丁字母不属于任何专属文字，但要先记变音号，所以判断顺序不能反
            mark = _latin_mark(ch)
            if mark:
                latin_marks[mark] = latin_marks.get(mark, 0) + 1
                samples.setdefault(f"latin:{mark}", text)
            name = _script_of(ch)
            if not name:
                continue
            counts[name] = counts.get(name, 0) + 1
            samples.setdefault(name, text)

    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    # 拉丁变音号单独成条：它和「用的是拉丁字母」不是一回事；
    # 纯拉丁字母（如 Đường）不会进 counts，所以这里必须延后判空
    ranked.extend((f"latin:{m}", n) for m, n in
                  sorted(latin_marks.items(), key=lambda kv: -kv[1]))
    if not ranked:
        return None

    scripts = [{"script": name, "chars": n,
                "sample": samples.get(name, "")[:MAX_SAMPLE]}
               for name, n in ranked if n >= _min_for(name)]
    if not scripts:
        return None

    region, strength = _conclude(ranked, samples)
    return {"scripts": scripts, "region": region, "strength": strength,
            "chars": sum(counts.values()), "hint": format_hint(scripts, region, strength)}


def _conclude(ranked, samples) -> tuple[str, str]:
    """按文字表推出区域。只认第一个够格的结论，不叠加。

    专属文字（假名、谚文）优先于出现次数：日文招牌里汉字往往更多，
    按字数排序会把「日本」判成「汉字文化圈」。
    """
    for key, _ranges, region, strength in SCRIPTS:
        if strength != "strong":
            continue
        if any(name == key and n >= MIN_CHARS_STRONG for name, n in ranked):
            return region, "strong"
    for name, n in ranked:
        if name.startswith("latin:") and n >= MIN_CHARS_STRONG:
            return f"拉丁变音号指向{name.split(':', 1)[1]}", "weak"
    for name, n in ranked:
        if n < MIN_CHARS:
            continue
        for key, _ranges, region, strength in SCRIPTS:
            if key == name:
                return region, strength
    return "无法判断", "weak"


def format_hint(scripts, region: str, strength: str) -> str:
    """拼成提示词段落。措辞必须留退路：文字只缩小范围，不指认地点。"""
    rows = "、".join(f"{_label(s)} {s['chars']} 字"
                     + (f"（如 {s['sample']}）" if s["sample"] else "")
                     for s in scripts[:3])
    body = f"【OCR 文字圈】{rows} → {region}。"
    if strength != "strong":
        body += "这只是区域先验，同类文字可能跨国，不能单独定案。"
    return "\n\n" + body + "\n可移动物件上的文字（车牌、船名、行李牌）不算区域证据。"


def _label(script: dict) -> str:
    """latin:越南 只是内部键，给模型看要说人话。"""
    name = script["script"]
    return "拉丁变音号" if name.startswith("latin:") else name


# ── 字符归类 ──

def _min_for(name: str) -> int:
    for key, _ranges, _region, strength in SCRIPTS:
        if key == name:
            return MIN_CHARS_STRONG if strength == "strong" else MIN_CHARS
    return MIN_CHARS_STRONG


def _script_of(ch: str) -> str | None:
    cp = ord(ch)
    for name, ranges, _region, _strength in SCRIPTS:
        for lo, hi in ranges:
            if lo <= cp <= hi:
                return name
    return None


def _latin_mark(ch: str) -> str | None:
    ch = ch.lower()  # 大写变音号（Đ/Ạ/Ł）折成小写再查表
    for region, marks in LATIN_MARKS:
        if ch in marks:
            return region
    return None
