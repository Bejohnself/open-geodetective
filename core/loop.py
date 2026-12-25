"""证伪循环的纯逻辑：挑下一条、校验引用、维护台账、判停。

这里一行网络请求都没有，全是可单测的规则。循环本身的调度在 agent.py。
判断原则只有一条：**没有新证据就不改结论**——引用必须能被工具返回值核对上。
"""
from __future__ import annotations


def _norm_url(u: str) -> str:
    s = str(u or "").strip()
    if not s:
        return ""
    s = s.split("#", 1)[0]
    if s.endswith("/"):
        s = s[:-1]
    return s.lower()


def valid_box(box):
    """归一化并校验线索框。整图框、退化框一律不要——实测模型会甩 [1,1,1,1] 占位。"""
    if not (isinstance(box, list) and len(box) == 4):
        return None
    try:
        vals = [float(v) for v in box]
    except (TypeError, ValueError):
        return None
    if any(v < 0 or v > 1 for v in vals):
        return None
    x, y, w, h = vals
    if w * h >= 0.9 or w < 0.02 or h < 0.02:
        return None
    return [round(v, 3) for v in vals]


def missing_boxes(clues) -> list:
    """挑出「画面里能看到、但没给框」的线索，下标 1-based，和给模型看的编号对齐。

    提示词里要求每条 visual 线索都给框，但实测模型经常整片留空；
    与其把要求塞进已经很长的系统提示，不如单独问一次。
    """
    out = []
    for i, c in enumerate(clues or []):
        if not isinstance(c, dict):
            continue
        if str(c.get("source") or "visual") != "visual":
            continue
        if valid_box(c.get("box")):
            continue
        text = str(c.get("text") or "").strip()
        if text:
            out.append({"i": i + 1, "text": text[:80]})
    return out


def clue_lines(clues, limit: int = 8) -> str:
    """把观察段的线索摊成编号文本，检索段与推断段共用同一份措辞。

    编号沿用线索在原数组里的下标（1-based），和补框提示里的编号是同一套，
    免得「第 2 条」在两处指的不是同一条。
    """
    out = []
    for i, c in enumerate(clues or []):
        if not isinstance(c, dict):
            continue
        text = str(c.get("text") or "").strip()
        if not text:
            continue
        kind = str(c.get("type") or "object")
        out.append(f"{i + 1}. [{kind}] {text[:120]}")
        if len(out) >= limit:
            break
    return "\n".join(out) or "（没有可用的画面线索）"


def _text_key(text: str) -> str:
    return "".join(str(text or "").split()).lower()


def merge_clues(old: list, new: list, limit: int = 8) -> tuple[list, int]:
    """把第二遍观察补到的线索并进第一遍的，按文字去重。

    返回 (合并后的线索, 实际新增条数)。第二遍常常重复一遍第一遍已经写过的东西，
    不去重就会让「线索」面板翻倍，还给推断段重复证据。
    """
    out = [dict(c) for c in (old or []) if isinstance(c, dict)]
    seen = {_text_key(c.get("text")) for c in out}
    added = 0
    for c in (new or []):
        if not isinstance(c, dict):
            continue
        text = str(c.get("text") or "").strip()
        key = _text_key(text)
        if not key or key in seen:
            continue
        if len(out) >= limit:
            break
        seen.add(key)
        out.append({**c, "text": text})
        added += 1
    return out, added


def apply_fixes(clues: list, fixes: list) -> int:
    """按 1-based 编号改写线索文字（第二遍观察修正读法用）。返回改了几条。"""
    changed = 0
    for f in fixes or []:
        if not isinstance(f, dict):
            continue
        try:
            idx = int(f.get("i")) - 1
        except (TypeError, ValueError):
            continue
        text = str(f.get("text") or "").strip()
        if not (0 <= idx < len(clues or [])) or not text:
            continue
        if isinstance(clues[idx], dict) and clues[idx].get("text") != text:
            clues[idx]["text"] = text
            changed += 1
    return changed


def apply_boxes(clues, boxes) -> int:
    """把 [{i, box}] 按 1-based 下标贴回线索。返回采纳条数（就地改）。"""
    taken = 0
    for item in boxes or []:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("i")) - 1
        except (TypeError, ValueError):
            continue
        if idx < 0 or idx >= len(clues or []):
            continue
        box = valid_box(item.get("box"))
        if box and isinstance(clues[idx], dict):
            clues[idx]["box"] = box
            taken += 1
    return taken


def pick_falsifier(falsifiers: list, done: set) -> dict | None:
    """挑一条还没结论的证伪条件，按原顺序。

    不让模型挑，是因为它一定挑对自己有利的那条；顺序挑最省也最诚实。
    """
    for f in falsifiers or []:
        cond = str((f or {}).get("cond") or "").strip()
        if cond and cond not in done:
            return f
    return None


def validate_sources(claimed: list, tool_urls, known: set) -> tuple[list, list]:
    """只留下工具真的返回过的 URL。

    返回 (kept, dropped)。known 是历史白名单（前几轮搜到过的），
    这样第二轮引用第一轮的来源不会被误判成编造。
    """
    allow = {_norm_url(u) for u in (tool_urls or [])} | {_norm_url(u) for u in known or []}
    kept, dropped = [], []
    for s in claimed or []:
        if not isinstance(s, dict):
            continue
        url = _norm_url(s.get("url"))
        fact = str(s.get("fact") or "").strip()
        if not fact:
            continue
        if url and url in allow:
            kept.append({"fact": fact[:300], "url": str(s.get("url")).strip()[:400]})
        else:
            dropped.append({"fact": fact[:300], "url": str(s.get("url") or "")[:200]})
    return kept, dropped


def collect_hints(raw_hints, dropped, hint_limit: int = 4) -> list[str]:
    """收未核验补充：被 URL 校验丢弃的来源 fact 全部保留，再补 model_hints。

    dropped 来自模型写的 sources，是已经丢失的现状信息，不能因条数限制再丢一次；
    model_hints 是模型主动补的，按 hint_limit 设上限即可。
    """
    out, seen = [], set()

    def take(item) -> bool:
        if isinstance(item, dict):
            item = item.get("fact")
        text = str(item or "").strip()
        key = _text_key(text)
        if not key or key in seen:
            return False
        seen.add(key)
        out.append(text[:300])
        return True

    if isinstance(dropped, list):
        for item in dropped:
            take(item)
    if isinstance(raw_hints, list):
        added = 0
        for item in raw_hints:
            if take(item):
                added += 1
                if added >= hint_limit:
                    break
    return out


def add_ledger(ledger: list, kept: list, cond: str, round_no: int, effect: str) -> list:
    """台账按 (cond, url) 去重：同一句话搜两次不该占两条。

    effect 用本轮结论：survived 的证据是"支持"，falsified 的证据是"反驳"；
    检索段的来源还没有结论可对照，标 context。
    """
    seen = {(x.get("cond"), _norm_url(x.get("url"))) for x in ledger}
    for s in kept or []:
        key = (cond, _norm_url(s.get("url")))
        if key in seen:
            continue
        seen.add(key)
        ledger.append({
            "cond": cond, "fact": s["fact"], "url": s["url"],
            "round": round_no, "effect": effect,
        })
    return ledger


def has_new_evidence(urls, known: set) -> bool:
    """这一轮有没有带来没见过的来源。没有就说明再搜也是重复，该停了。"""
    fresh = {_norm_url(u) for u in (urls or []) if u} - {_norm_url(u) for u in known or []}
    return bool(fresh)


def should_stop(statuses: list, pending: int, round_no: int, max_rounds: int,
                fresh: bool, elapsed_ms: int, budget_ms: int) -> tuple[bool, str]:
    """四条终止条件，先到先停；顺序即优先级。

    pending 是还没判定的证伪条件数：只看 statuses 会把"第一轮判完"误当成
    "全部判完"，导致轮次预算永远用不到第二轮。
    """
    if pending <= 0:
        return True, "所有证伪条件都有结论"
    if not fresh:
        return True, "本轮没有新来源，再搜也是重复"
    if round_no >= max_rounds:
        return True, f"轮次用完（{max_rounds} 轮）"
    if elapsed_ms > budget_ms:
        return True, f"超过墙钟预算（{budget_ms // 1000}s）"
    return False, ""


def flatten_top3(data: dict) -> list:
    """把模型给的 top3 压成前端认的形状，顺带把 falsifiers / lookalike 带下去。

    排序在这里做一次，之后任何代码都不许再改顺序或改置信度。
    """
    out = []
    for item in (data.get("top3") or [])[:3]:
        if not isinstance(item, dict):
            continue
        fals = []
        for f in item.get("falsifiers") or []:
            if isinstance(f, str) and f.strip():
                fals.append(f.strip()[:200])
            elif isinstance(f, dict) and str(f.get("cond") or "").strip():
                fals.append(str(f["cond"]).strip()[:200])
        look = item.get("lookalike") if isinstance(item.get("lookalike"), dict) else None
        out.append({
            "country": item.get("country") or "",
            "country_code": item.get("country_code") or "",
            "city": item.get("city") or "",
            "lat": item.get("lat"),
            "lng": item.get("lng"),
            "confidence": item.get("confidence"),
            "reasons": list(item.get("reasons") or []),
            "falsifiers": fals[:2],
            "lookalike": ({"place": str(look.get("place") or "")[:80],
                           "why": str(look.get("why") or "")[:200]} if look else None),
        })
    return out
