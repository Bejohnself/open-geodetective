#!/usr/bin/env python3
"""GeoDetective · 单图定位 agent（最小骨架）

零额外依赖：只用标准库 + requests + Pillow（Anaconda base 已自带）。

启动：
    python app.py            # 默认 http://127.0.0.1:7860
    python app.py --port 8000
    python app.py --mock     # 强制 mock，不调模型
"""
from __future__ import annotations

import argparse
import base64
import json
import socket
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
sys.path.insert(0, str(ROOT))

from core.agent import PROMPT_VERSION, analyze  # noqa: E402
from core.cache import ResultCache       # noqa: E402
from core.provider import LLMError, load_config, responses_json  # noqa: E402
from core.vision import landmark          # noqa: E402

# 前端允许 20MB 的文件，base64 后约 27MB，再留一点 JSON 余量。
# 如果这里只给 20MB，15MB 以上的照片会在上传阶段被 413 挡掉。
MAX_BODY = 32 * 1024 * 1024

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def _stamp(path: Path):
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


class Handler(BaseHTTPRequestHandler):
    config: dict = {}
    cache: "ResultCache" = None
    protocol_version = "HTTP/1.1"

    # ---------------- 基础工具 ----------------

    def _send(self, body: bytes, content_type: str, status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: dict, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(body, "application/json; charset=utf-8", status)

    def _static(self, rel: str):
        # 防目录穿越：用路径语义判断，别用字符串前缀（../static2 能骗过 startswith）
        target = (STATIC / rel).resolve()
        if not target.is_relative_to(STATIC.resolve()) or not target.is_file():
            self._json({"ok": False, "error": "文件不存在"}, 404)
            return
        self._send(target.read_bytes(), MIME.get(target.suffix, "application/octet-stream"))

    def log_message(self, fmt, *args):
        # 默认日志太吵，只留一行简版
        sys.stdout.write("  %s %s\n" % (self.command, self.path))
        sys.stdout.flush()

    # ---------------- 路由 ----------------

    def do_GET(self):
        path = urlparse(self.path).path

        if path in ("/", "/index.html"):
            self._static("index.html")
        elif path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path.startswith("/static/"):
            self._static(unquote(path[len("/static/"):]))
        elif path == "/api/cache":
            self._cache_list()
        elif path == "/api/health":
            cfg = self._cfg()
            self._json({
                "ok": True,
                "model": cfg["model"],
                "search_model": cfg.get("search_model") or "",
                "timeout": int(cfg.get("timeout", 180)),
                "mock": bool(cfg.get("mock")),
                "has_key": bool(cfg.get("api_key")),
                "cache": cfg.get("cache", True),
                "search": cfg.get("search", True),
                "image_search": bool(cfg.get("image_search", False)),
                "ocr": bool(cfg.get("ocr")) and bool(cfg.get("ocr_api_key")),
                # ready 只表示「配没配 key」：页面据此决定开关能不能点，
                # 不能拿当前开关值判断，否则服务端关着时用户就点不开了
                "ocr_ready": bool(cfg.get("ocr_api_key")),
                "landmark_ready": bool(cfg.get("imgsearch_api_key")
                                       and cfg.get("imgsearch_secret_key")),
                "ocr_model": cfg.get("ocr_model", ""),
            })
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    # 页面上的开关：只认这几个键，其它一律忽略；没传就沿用服务端配置
    BOOL_OPTIONS = ("cache", "ocr", "search", "image_search")
    STR_OPTIONS = ("model", "search_model")
    INT_OPTIONS = {"timeout": (10, 600)}
    ALLOWED_OPTIONS = BOOL_OPTIONS + STR_OPTIONS + tuple(INT_OPTIONS)

    def _cfg(self) -> dict:
        """config.json 改过就重读一次：调参不用反复重启服务。

        写了一半的 JSON 会让服务起不来，所以这里失败就沿用上一份，
        命令行传的 --mock/--no-ocr 之类也要在下一次重载后仍然生效。
        """
        path = getattr(self, "config_path", None)
        if path is None:
            return self.config
        stamp = _stamp(path)
        if stamp and stamp != getattr(self, "config_stamp", None):
            try:
                fresh = load_config(path)
            except LLMError as e:
                print(f"  · config.json 解析失败，继续用上一份：{e}")
                return self.config
            fresh.update(getattr(self, "cli_overrides", {}) or {})
            self.config = fresh
            self.config_stamp = stamp
            print("  · config.json 已改动，已重新加载")
        return self.config

    def _with_options(self, raw) -> dict:
        cfg = dict(self._cfg())
        if not isinstance(raw, dict):
            return cfg
        for key in self.BOOL_OPTIONS:
            if key in raw:
                cfg[key] = bool(raw[key])
        for key in self.STR_OPTIONS:
            if key not in raw:
                continue
            value = str(raw[key] or "").strip()
            if value:
                cfg[key] = value[:120]
        for key, (lo, hi) in self.INT_OPTIONS.items():
            if key not in raw:
                continue
            try:
                value = int(float(raw[key]))
            except (TypeError, ValueError):
                continue
            cfg[key] = max(lo, min(hi, value))
        return cfg

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/cache/delete":
            self._cache_delete()
            return
        if path not in ("/api/analyze", "/api/landmark", "/api/ping"):
            self._json({"ok": False, "error": "not found"}, 404)
            return

        # 读 body
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._json({"ok": False, "error": "请求为空"}, 400)
            return
        if length > MAX_BODY:
            self._json({"ok": False, "error": "图片过大，请压缩到 20MB 以内"}, 413)
            return

        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
            return

        # 模型名连通性测试：不带图，只发一条最短的文本请求
        if path == "/api/ping":
            self._ping(payload)
            return

        data_url = payload.get("image") or ""
        filename = str(payload.get("name") or "")
        if "," in data_url and data_url.startswith("data:"):
            data_url = data_url.split(",", 1)[1]
        image_data_url = payload.get("image") or ""

        try:
            raw = base64.b64decode(data_url, validate=False)
        except Exception:
            self._json({"ok": False, "error": "图片编码无法解析"}, 400)
            return

        if len(raw) < 128:
            self._json({"ok": False, "error": "图片数据为空"}, 400)
            return

        # 地标识别是按钮触发的一次性调用：不进主流程、不影响候选排序
        if path == "/api/landmark":
            sys.stdout.write(f"  地标识别：{filename or '(未命名)'}\n")
            sys.stdout.flush()
            out = landmark(raw, self._cfg())
            out["ok"] = not out.get("error")
            if out.get("error"):
                out["error"] = str(out["error"])
            self._json(out)
            return

        sys.stdout.write(f"  分析中：{filename or '(未命名)'} {len(raw) / 1024:.0f} KB\n")
        sys.stdout.flush()

        # 前端要流式就用流式，否则照旧一次性返回（eval / 脚本走这条）
        accept = self.headers.get("Accept") or ""
        streaming = "text/event-stream" in accept

        # 页面上的四个开关按请求生效：只覆盖本次分析，不改服务端配置
        cfg = self._with_options(payload.get("options"))

        # 同一张图 + 同一套配置，直接回放上次的结果
        use_cache = bool(cfg.get("cache", True)) and self.cache is not None
        ckey = (ResultCache.make_key(raw, cfg, PROMPT_VERSION)
                if use_cache else None)

        if ckey:
            hit = self.cache.get(ckey)
            if hit is not None:
                print("  命中缓存，跳过模型调用")
                payload = dict(hit, ok=True)
                payload["meta"] = dict(hit.get("meta", {}), cached=True)
                if streaming:
                    self._stream_cached(payload)
                else:
                    self._json(payload)
                return

        if streaming:
            self._stream_analyze(raw, filename, ckey, cfg, image_data_url)
            return

        try:
            out = analyze(raw, cfg, filename)
            if ckey:
                self.cache.put(ckey, out, filename, self._cache_options(cfg), image_data_url)
            out["ok"] = True
            self._json(out)
        except LLMError as e:
            self._json({"ok": False, "error": str(e)})
        except Exception as e:  # 兜底，避免服务直接挂掉
            traceback.print_exc()
            self._json({"ok": False, "error": f"内部错误：{type(e).__name__}: {e}"})

    # ---------------- 缓存浏览与回放 ----------------

    @staticmethod
    def _cache_options(cfg: dict) -> dict:
        """只存影响缓存键的开关，回放时前端拿它还原页面开关。"""
        return {k: cfg.get(k) for k in ("cache", "ocr", "search", "image_search",
                                        "model", "search_model", "timeout")}

    def _cache_list(self) -> None:
        """缓存列表；界面点击条目后走 /api/analyze 用原图重新命中缓存。"""
        self._json({"ok": True,
                    "items": self.cache.entries() if self.cache is not None else []})

    def _cache_delete(self):
        """删除缓存：带 key 删一条，带 all 清空。"""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_BODY:
            self._json({"ok": False, "error": "请求为空"}, 400)
            return
        try:
            payload = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
            return
        if not isinstance(payload, dict):
            self._json({"ok": False, "error": "请求体必须是对象"}, 400)
            return
        if self.cache is None:
            self._json({"ok": True, "removed": 0})
            return
        if payload.get("all"):
            self.cache.clear()
            self._json({"ok": True, "removed": "all"})
        elif payload.get("key"):
            self._json({"ok": True, "removed": int(self.cache.delete(str(payload["key"])))})
        else:
            self._json({"ok": False, "error": "缺少 key"}, 400)

    def _ping(self, payload: dict):
        """测试一个模型名能不能用：只发最短文本请求，失败返回 error 不抛。"""
        model = str(payload.get("model") or "").strip()[:120]
        raw_opts = {}
        if "timeout" in payload:
            raw_opts["timeout"] = payload.get("timeout")
        cfg = self._with_options(raw_opts)
        if model:
            cfg["model"] = model
        if cfg.get("mock"):
            self._json({"ok": True, "model": cfg["model"], "ms": 0, "mocked": True})
            return
        # 测试连通性别跟着演示超时干等，也不重试；最多 60 秒
        cfg = dict(cfg, retries=0)
        timeout = min(60, max(10, int(cfg.get("timeout", 180))))
        t = time.time()
        try:
            out = responses_json(cfg, "只回复 OK", timeout=timeout, think=False)
            self._json({"ok": True, "model": cfg["model"],
                        "ms": int((time.time() - t) * 1000),
                        "reply": (out.get("text") or "")[:80]})
        except LLMError as e:
            self._json({"ok": False, "model": cfg["model"], "error": str(e)})
        except Exception as e:
            self._json({"ok": False, "model": cfg["model"],
                        "error": f"内部错误：{type(e).__name__}: {e}"})

    # ---------------- 流式（SSE） ----------------

    def _sse(self, obj: dict):
        line = "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"
        self._write_raw(line.encode("utf-8"))

    def _write_raw(self, data: bytes):
        """两个线程（主流程 + 心跳）都可能写，必须串行化。"""
        lock = getattr(self, "_wlock", None)
        if lock is None:
            self.wfile.write(data)
            self.wfile.flush()
            return
        with lock:
            self.wfile.write(data)
            self.wfile.flush()

    def _stream_analyze(self, raw: bytes, filename: str, ckey: str | None = None,
                        cfg: dict | None = None, image_data_url: str = ""):
        """把 analyze 的阶段事件实时推给前端。

        HTTP/1.1 下不带 Content-Length，所以必须 Connection: close，
        让浏览器以连接关闭作为结束信号；每条事件后立刻 flush，否则会攒到最后一起到。
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        # 模型推理有 15~55s 完全静默，浏览器/反向代理可能判定连接已死。
        # 每 10s 写一行 SSE 注释（前端 `data:` 前缀不匹配，会自动忽略）。
        self._wlock = threading.Lock()
        stop_beat = threading.Event()

        def _heartbeat():
            while not stop_beat.wait(10):
                try:
                    self._write_raw(b": ping\n\n")
                except Exception:
                    return

        threading.Thread(target=_heartbeat, daemon=True).start()

        try:
            cfg = cfg or self._cfg()
            out = analyze(raw, cfg, filename, on_event=self._sse)
            if ckey:
                self.cache.put(ckey, out, filename, self._cache_options(cfg), image_data_url)
            out["ok"] = True
            self._sse({"ev": "result", "payload": out})
        except (BrokenPipeError, ConnectionResetError):
            print("  前端提前断开，已停止推送。")
        except LLMError as e:
            self._safe_sse({"ev": "error", "message": str(e)})
        except Exception as e:
            traceback.print_exc()
            self._safe_sse({"ev": "error", "message": f"内部错误：{type(e).__name__}: {e}"})
        finally:
            stop_beat.set()

    def _stream_cached(self, payload: dict):
        """缓存命中：一条事件把所有节点直接点亮。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self._sse({"ev": "cached", "payload": payload})

    def _safe_sse(self, obj: dict):
        try:
            self._sse(obj)
        except (BrokenPipeError, ConnectionResetError):
            pass


def port_available(host: str, port: int) -> bool:
    """探测端口是否已被占用。

    Windows 的 SO_REUSEADDR 允许两个进程绑同一端口，HttpServer 默认开着它，
    所以直接 bind 不会报错，必须用 SO_EXCLUSIVEADDRUSE 先探一次。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def main():
    # 不要硬把 stdout 改成 utf-8：默认 GBK 控制台里那样反而乱码。
    # 只放宽错误处理，编码跟随控制台（run.bat 里已经 chcp 65001）。
    try:
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="GeoDetective 单图定位 agent")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--mock", action="store_true", help="强制 mock 模式，不调用模型")
    ap.add_argument("--config", default=None, help="指定 config.json 路径")
    ap.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    ap.add_argument("--no-zoom", action="store_true", help="关闭主动裁剪，只做一次模型调用")
    ap.add_argument("--no-cache", action="store_true", help="关闭单图结果缓存")
    ap.add_argument("--ocr", action="store_true", help="强制开启云端 OCR")
    ap.add_argument("--no-ocr", action="store_true", help="强制关闭云端 OCR")
    args = ap.parse_args()

    cfg = load_config(Path(args.config) if args.config else None)
    if args.mock:
        cfg["mock"] = True
    if args.ocr:
        cfg["ocr"] = True
    if args.no_ocr:
        cfg["ocr"] = False
    if args.no_zoom:
        cfg["zoom"] = False
    if args.no_cache:
        cfg["cache"] = False
    port = args.port or int(cfg.get("port", 7860))

    Handler.config = cfg
    Handler.config_path = Path(args.config) if args.config else (ROOT / "config.json")
    Handler.config_stamp = _stamp(Handler.config_path)
    # 命令行开关要能跨热重载存活，否则改一次 config.json 就把 --no-ocr 冲掉了
    overrides = {}
    if args.mock:
        overrides["mock"] = True
    if args.ocr:
        overrides["ocr"] = True
    if args.no_ocr:
        overrides["ocr"] = False
    if args.no_zoom:
        overrides["zoom"] = False
    if args.no_cache:
        overrides["cache"] = False
    Handler.cli_overrides = overrides
    Handler.cache = ResultCache(directory=ROOT / "cache")

    print()
    print("  GeoDetective · 单图定位 agent")
    print("  " + "-" * 46)
    print(f"  端点     : {cfg['base_url'] or '（未配置）'}")
    print(f"  模型     : {cfg['model'] or '（未配置）'}")
    print(f"  状态     : {'MOCK（未配置 API Key，返回示例数据）' if cfg['mock'] else '就绪'}")
    print(f"  地址     : http://{args.host}:{port}")
    print("  " + "-" * 46)
    if cfg["mock"]:
        print("  提示：在 config.json 填入 api_key，或设置环境变量 API_KEY=你的key")
    print()

    if not port_available(args.host, port):
        print(f"  启动失败：{args.host}:{port} 已被占用")
        print(f"  可能已经开着一个窗口了，直接访问 http://127.0.0.1:{port}")
        print(f"  或者换个端口：python app.py --port 8000")
        print()
        sys.exit(1)

    try:
        srv = ThreadingHTTPServer((args.host, port), Handler)
    except OSError as e:
        print(f"  启动失败：{args.host}:{port} 无法监听（{e}）")
        print(f"  换个端口试试：python app.py --port 8000")
        print()
        sys.exit(1)

    # 服务已经绑上端口，再延迟一点开浏览器，避免打开还是"无法访问"
    if not args.no_browser:
        host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
        url = f"http://{host}:{port}"
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  已停止。")
        srv.shutdown()


if __name__ == "__main__":
    main()
