"""执行过程记录：把每一步的输入、判断、耗时记成一条事件。

- 实时推给前端（on_event），前端据此画全量流程图
- 同时存进 events，随结果返回；缓存回放和非流式调用也能还原
- 落盘时剥掉 base64 图片，避免缓存体积翻倍

单独成文件是因为 agent.py 已经接近 800 行上限，而这块和流水线逻辑没有耦合。
"""
from __future__ import annotations


# 过程记录
# --------------------------------------------------------------------------

class Trace:
    """把每一步的输入、判断、耗时记成一条事件。

    - 实时推给前端（on_event），前端据此画全量流程图
    - 同时存进 events，随结果返回；缓存回放和非流式调用也能还原
    - 落盘时剥掉 base64 图片，避免缓存体积翻倍
    """

    def __init__(self, on_event=None):
        self.emit = on_event or (lambda ev: None)
        self.events: list[dict] = []

    def _send(self, ev: dict) -> None:
        stored = {k: v for k, v in ev.items() if k != "image"}
        self.events.append(stored)
        self.emit(ev)

    def stage(self, node: str, state: str, **kw) -> None:
        ev = {"ev": "stage", "id": node, "state": state}
        ev.update(kw)
        self._send(ev)

    def detail(self, node: str, facts) -> None:
        self._send({"ev": "detail", "id": node,
                    "facts": [[str(k), str(v)] for k, v in facts]})

    def call(self, node: str, **kw) -> None:
        ev = {"ev": "call", "id": node}
        ev.update(kw)
        self._send(ev)

    def decision(self, node: str, key: str, question: str, value: str, ok: bool) -> None:
        self._send({"ev": "decision", "id": node, "key": key,
                    "q": question, "value": value, "ok": bool(ok)})

    def branch(self, node: str, target: str, kind: str, label: str) -> None:
        self._send({"ev": "branch", "id": node, "to": target,
                    "kind": kind, "label": label})

    def fallback(self, node: str, target: str, reason: str) -> None:
        self._send({"ev": "fallback", "id": node, "to": target, "reason": reason})

    def note(self, node: str, text: str) -> None:
        """设计意图一句话：这步为什么这么做、信息在这里是丢了还是留到后面补。"""
        self._send({"ev": "note", "id": node, "text": text})

    def prompt(self, node: str, n: int, system: str, user: str) -> None:
        # 只存文本，图片走单独的 image_url 字段，不塞进提示词
        self._send({"ev": "prompt", "id": node, "n": n,
                    "system": system, "user": user})

    def raw(self, node: str, n: int, text: str, chars: int | None = None) -> None:
        """第 n 次调用的原始输出文本，进侧栏「提示词与原始返回」。

        截断由调用方做（它知道 RAW_CAP 的语义），这里只转发与留存；
        chars 传截断前的长度，前端据此说清「共多少字」。
        """
        text = text or ""
        self._send({"ev": "raw", "id": node, "n": n, "text": text,
                    "chars": len(text) if chars is None else int(chars)})

    def retry(self, node: str, attempt: int, wait: float, reason: str) -> None:
        self._send({"ev": "retry", "id": node, "attempt": attempt,
                    "wait": round(wait, 1), "reason": reason})

    def partial(self, payload: dict) -> None:
        """流程还在跑时推一版已有结果，只推送、不入 events。

        它每一步都会重发整份快照，存进 events 会让 trace 与缓存成倍变大；
        最终结果另有 result 事件，回放与非流式调用不依赖它。
        """
        self.emit({"ev": "partial", "payload": payload})


# --------------------------------------------------------------------------
