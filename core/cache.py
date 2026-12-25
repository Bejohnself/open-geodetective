"""同一张图的结果缓存。

演示时会反复切同一批照片，每次都烧 60~90 秒不划算；评测调试时也一样。
内存 LRU 32 条，并落盘到 cache/ 下（一个条目一个 JSON）——答辩机器重启后
仍能秒回上一次的结果，界面可浏览与删除。缓存键包含端点、模型名、
是否开启裁剪、图片缩放尺寸和提示词版本，所以改配置或改提示词都不会误命中旧结果。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path

# 文件名只认这串十六进制（make_key 的产物），防目录穿越；也用来挑出残留的乱名文件
_NAME_RE = re.compile(r"^[0-9a-f]{16,64}$")


class ResultCache:
    def __init__(self, max_items: int = 32, directory: str | os.PathLike | None = None):
        self.max_items = max_items
        self.directory = Path(directory) if directory else None
        self._data: OrderedDict[str, dict] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        if self.directory is not None:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._load()

    @staticmethod
    def make_key(raw: bytes, cfg: dict, prompt_version: str = "") -> str:
        digest = hashlib.sha256(raw).hexdigest()
        # base_url 也要带上：同一张图换端点或换模型，
        # 结果完全可能不同，漏了就会命中上一家的旧结果。
        tag = "|".join([
            str(cfg.get("base_url", "")),
            str(cfg.get("model", "")),
            str(bool(cfg.get("zoom", True))),
            str(cfg.get("max_image_side", 1280)),
            str(bool(cfg.get("ocr", False))),
            str(cfg.get("ocr_model", "")),
            str(bool(cfg.get("sr", False))),
            str(cfg.get("sr_model", "")),
            str(bool(cfg.get("lookup", False))),
            str(bool(cfg.get("image_search", False))),
            str(cfg.get("search_model", "")),
            str(prompt_version),
        ])
        return hashlib.sha256(f"{digest}|{tag}".encode()).hexdigest()[:32]

    def _path(self, key: str) -> Path | None:
        if self.directory is None or not _NAME_RE.match(key):
            return None
        return self.directory / f"{key}.json"

    # ---------------- 落盘 ----------------

    def _load(self) -> None:
        """盘上有就捡回来，按上次写入时间排序后只留最近 max_items 条。

        单个文件坏了（截断、不是我们写的格式）直接忽略，不让一条坏数据拖垮启动。
        文件名、开关、原图存条目级（doc["name"] / doc["options"] / doc["image"]），
        不混进 payload。
        """
        items = []
        for p in self.directory.glob("*.json"):
            if not _NAME_RE.match(p.stem):
                continue
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                payload = doc["payload"]
                if not isinstance(payload, dict):
                    continue
                ts = float(doc.get("ts") or p.stat().st_mtime)
                name = doc.get("name") or ""
                opts = doc.get("options") or {}
                image = doc.get("image") or ""
                items.append((ts, p.stem, payload, name,
                              opts if isinstance(opts, dict) else {},
                              image if isinstance(image, str) else ""))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        items.sort(key=lambda it: it[0])
        for ts, key, payload, name, opts, image in items[-self.max_items:]:
            self._data[key] = {"payload": payload, "ts": ts, "name": name,
                               "options": opts, "image": image}

    def _persist(self, key: str, item: dict) -> None:
        path = self._path(key)
        if path is None:
            return
        tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps({
                "key": key, "ts": item["ts"], "name": item["name"],
                "options": item.get("options") or {},
                "image": item.get("image") or "", "payload": item["payload"],
            }, ensure_ascii=False), encoding="utf-8")
            # Windows 上目标被浏览器/杀毒短暂占用时 os.replace 会 PermissionError，重试一次
            try:
                os.replace(tmp, path)
            except PermissionError:
                time.sleep(0.05)
                os.replace(tmp, path)
        except OSError as e:
            print(f"  [缓存] 写盘失败：{e}")
            tmp.unlink(missing_ok=True)

    # ---------------- 内存 LRU ----------------

    def get(self, key: str) -> dict | None:
        """取出 payload；文件名/开关用 get_name/get_options 单独拿，不混进 payload。"""
        with self._lock:
            item = self._data.get(key)
            if item is None:
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return item["payload"]

    def get_name(self, key: str) -> str:
        with self._lock:
            item = self._data.get(key)
            return item["name"] if item else ""

    def get_options(self, key: str) -> dict:
        with self._lock:
            item = self._data.get(key)
            return dict(item.get("options") or {}) if item else {}

    def get_image(self, key: str) -> str:
        """原图的 dataURL（data:image/...;base64,...）；老条目没存就是空串。"""
        with self._lock:
            item = self._data.get(key)
            return (item.get("image") or "") if item else ""

    def put(self, key: str, value: dict, name: str = "", options: dict | None = None,
            image: str = "") -> None:
        item = {"payload": value, "ts": time.time(), "name": name or "",
                "options": dict(options or {}), "image": image or ""}
        evicted = []
        with self._lock:
            self._data[key] = item
            self._data.move_to_end(key)
            while len(self._data) > self.max_items:
                old_key, _ = self._data.popitem(last=False)
                evicted.append(old_key)
            self._persist(key, item)
        for old_key in evicted:
            self._drop_file(old_key)

    def _drop_file(self, key: str) -> None:
        path = self._path(key)
        if path is not None:
            path.unlink(missing_ok=True)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            if self.directory is not None:
                for p in self.directory.glob("*.json"):
                    if _NAME_RE.match(p.stem):
                        try:
                            p.unlink()
                        except OSError:
                            pass

    # ---------------- 浏览与删除（界面用） ----------------

    @staticmethod
    def _summary(payload: dict) -> dict:
        res = payload.get("result") or {}
        top = (res.get("top3") or [{}])[0]
        return {
            "top1": " / ".join(x for x in (top.get("country"), top.get("city")) if x),
            "summary": (res.get("summary") or "")[:80],
        }

    def entries(self) -> list[dict]:
        """按最近写入排序（新的在前），给缓存面板列表用。"""
        with self._lock:
            rows = [(k, v) for k, v in self._data.items()]
        rows.sort(key=lambda kv: kv[1]["ts"], reverse=True)
        out = []
        for key, item in rows:
            payload = item["payload"]
            meta = payload.get("meta") or {}
            size = None
            path = self._path(key)
            try:
                if path is not None:
                    size = path.stat().st_size
            except OSError:
                size = None
            out.append({
                "key": key,
                "name": item["name"],
                "ts": item["ts"],
                "size": size,
                "model": meta.get("model") or "",
                "options": item.get("options") or {},
                "image": item.get("image") or "",
                "has_image": bool(item.get("image")),
                **self._summary(payload),
            })
        return out

    def delete(self, key: str) -> bool:
        with self._lock:
            existed = self._data.pop(key, None) is not None
            path = self._path(key)
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    existed = False
            return existed

    def stats(self) -> dict:
        with self._lock:
            return {"items": len(self._data), "hits": self.hits, "misses": self.misses}
