"""OpenAI 兼容的视觉模型客户端。

只依赖 requests（Anaconda base 环境自带），不需要安装 SDK。
所有国内主流厂商都提供 OpenAI 兼容端点，所以一套代码可以切换。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent


class LLMError(Exception):
    """调用模型失败时抛出，信息会原样显示到前端。"""


DEFAULT_CONFIG = {
    "base_url": "",
    "model": "",
    "api_key": "",
    "port": 7860,
    "mock": False,
    "timeout": 180,
    "max_image_side": 1280,
    "search": True,
    "image_search": False,
    "search_model": "",
    "max_rounds": 2,
    "landmark_timeout": 8,
    "zoom": True,
    "retries": 2,
    "cache": True,
    "ocr": False,
    "ocr_model": "",
    "ocr_api_key": "",
    "ocr_base_url": "",
    "ocr_timeout": 8,
}

# 这些状态码值得重试；4xx 里只有 429 是临时的
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


def load_config(path: Path | None = None) -> dict:
    """读取 config.json，缺省字段用默认值补齐。

    base_url 必填：没有预置厂商，填自己的 OpenAI 兼容端点。
    API Key 建议放环境变量，避免误传。
    """
    path = path or (ROOT / "config.json")
    cfg = dict(DEFAULT_CONFIG)

    if path.exists():
        try:
            user = json.loads(path.read_text(encoding="utf-8") or "{}")
            if isinstance(user, dict):
                cfg.update(user)
        except json.JSONDecodeError as e:
            raise LLMError(f"config.json 不是合法 JSON：{e}") from e

    cfg["base_url"] = str(cfg.get("base_url") or "").strip().rstrip("/")
    cfg["model"] = str(cfg.get("model") or "").strip()

    # key 优先 config，其次环境变量
    cfg["api_key"] = cfg.get("api_key") or os.environ.get("API_KEY", "")
    # OCR 是独立服务，env 名单独一个，不跟主模型混
    cfg["ocr_api_key"] = (cfg.get("ocr_api_key")
                          or os.environ.get("PADDLEOCR_ACCESS_TOKEN", ""))

    # 没有 key 就自动进 mock，保证第一次启动一定能看到界面
    if not cfg["api_key"]:
        cfg["mock"] = True

    return cfg


def _post(url: str, headers: dict, payload: dict, timeout: int):
    try:
        return requests.post(url, headers=headers, json=payload, timeout=timeout)
    except requests.Timeout as e:
        raise LLMError(f"请求模型超时（{timeout}s），网络不稳或图片过大") from e
    except requests.RequestException as e:
        raise LLMError(f"网络请求失败：{e}") from e


def chat_json(cfg: dict, messages: list, temperature: float = 0.2,
              on_retry=None, stats: dict | None = None) -> str:
    """发一次 chat completion，返回模型输出的纯文本。

    - 支持 response_format=json_object，厂商不支持（400）就自动降级
    - 429 / 5xx / 超时会重试，默认 2 次，间隔 1.5s、3s
    - on_retry(attempt, wait, reason) 可选，用来把重试事件透给前端
    - stats 可选，调用方传一个空 dict 进来，会被填上
      {"attempts": HTTP 次数, "retries": 重试次数, "statuses": [每次的状态码]}
      流程图里"重试了几次、最后什么状态"就靠它
    """
    st = stats if stats is not None else {}
    st.setdefault("attempts", 0)
    st.setdefault("retries", 0)
    st.setdefault("statuses", [])

    url = f"{cfg['base_url']}/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    timeout = int(cfg.get("timeout", 180))
    retries = max(0, int(cfg.get("retries", 2)))

    payload = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "response_format": {"type": "json_object"},
    }

    attempt = 0
    while True:
        st["attempts"] += 1
        try:
            resp = _post(url, headers, payload, timeout)
        except LLMError:
            st["statuses"].append("timeout")
            # 超时 / 网络错误：只给一次补救机会，别把演示拖到几分钟
            if attempt >= min(retries, 1):
                raise
            attempt += 1
            st["retries"] += 1
            wait = 1.5 * attempt
            if on_retry:
                on_retry(attempt, wait, "网络异常")
            time.sleep(wait)
            continue

        st["statuses"].append(resp.status_code)

        # 有些厂商不认 response_format，去掉再试一次（不计入重试次数）
        if resp.status_code == 400 and "response_format" in payload:
            payload.pop("response_format")
            continue

        # 端点不认 enable_thinking（不是所有兼容实现都支持）：去掉它重发，别让优化变成障碍
        if resp.status_code == 400 and payload.pop("enable_thinking", None) is not None:
            continue
        # 图搜只有部分模型支持（实测 deepseek 直接 400）：去掉它降级，网页检索照常
        if resp.status_code == 400 and any(
                t.get("type") == "image_search" for t in (payload.get("tools") or [])):
            rest = [t for t in payload["tools"] if t.get("type") != "image_search"]
            if rest:
                payload["tools"] = rest
            else:
                payload.pop("tools", None)
                payload.pop("max_tool_calls", None)
            continue
        if resp.status_code in RETRYABLE_STATUS and attempt < retries:
            attempt += 1
            st["retries"] += 1
            wait = _retry_after(resp) or 1.5 * attempt
            if on_retry:
                on_retry(attempt, wait, f"HTTP {resp.status_code}")
            time.sleep(wait)
            continue

        if resp.status_code != 200:
            detail = resp.text[:600].replace("\n", " ")
            raise LLMError(
                f"模型返回 {resp.status_code}：{detail}\n"
                f"（当前 base_url={cfg['base_url']} model={cfg['model']}）"
            )
        break

    try:
        data = resp.json()
        return data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError) as e:
        raise LLMError(f"无法解析模型响应：{resp.text[:400]}") from e


def responses_json(cfg: dict, text: str, image_url: str = "", tools: list | None = None,
                   previous_response_id: str = "", max_tool_calls: int = 0,
                   on_retry=None, stats: dict | None = None, timeout: int = 0,
                   instructions: str = "", think: bool | None = None,
                   model: str = "") -> dict:
    """走 Responses API：可以带搜索工具，也能用 previous_response_id 续上下文。

    返回 {"text", "id", "urls", "searches", "usage", "attempts", "statuses"}。
    urls 是工具真实返回的来源，调用方拿它校验模型自己写的引用。
    这是多轮检索的唯一通道：chat/completions 没有工具事件，也拿不到来源列表。
    instructions 是系统提示，走 Responses 的 instructions 字段；用户文本里只说
    「按 System 输出」，真正的 JSON 契约必须靠它送到模型，否则模型会自造结构。
    think=False 显式关掉思考：结构化抽取用不着长推理，实测同一段提示词 48 s → 20 s；
    端点不认这个字段时自动去掉重发。默认 None 表示不动厂商的默认行为。
    """
    st = stats if stats is not None else {}
    st.setdefault("attempts", 0)
    st.setdefault("retries", 0)
    st.setdefault("statuses", [])

    url = f"{cfg['base_url']}/responses"
    headers = {"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"}
    tout = int(timeout or cfg.get("timeout", 180))
    retries = max(0, int(cfg.get("retries", 2)))

    content = [{"type": "input_text", "text": text}]
    if image_url:
        content.append({"type": "input_image", "image_url": image_url})
    payload = {"model": model or cfg["model"], "input": [{"role": "user", "content": content}]}
    if instructions:
        payload["instructions"] = instructions
    if tools:
        payload["tools"] = tools
    if previous_response_id:
        payload["previous_response_id"] = previous_response_id
    if tools and max_tool_calls > 0:
        payload["max_tool_calls"] = max_tool_calls
    if think is False:
        payload["enable_thinking"] = False

    attempt = 0
    while True:
        st["attempts"] += 1
        try:
            resp = _post(url, headers, payload, tout)
        except LLMError:
            st["statuses"].append("timeout")
            # 搜索型调用本身就慢，超时只补一次，别把演示拖成几分钟
            if attempt >= min(retries, 1):
                raise
            attempt += 1
            st["retries"] += 1
            wait = 1.5 * attempt
            if on_retry:
                on_retry(attempt, wait, "网络异常")
            time.sleep(wait)
            continue

        st["statuses"].append(resp.status_code)
        # 不是所有兼容端点都认 instructions：去掉字段、把系统提示并进用户文本重发。
        # 不能简单丢掉——三段的 JSON 契约全靠这段，丢了模型就自造结构。
        if resp.status_code == 400 and payload.pop("instructions", None):
            payload["input"][0]["content"][0]["text"] = f"{instructions}\n\n{text}"
            continue
        # 端点不认 enable_thinking（不是所有兼容实现都支持）：去掉它重发，别让优化变成障碍
        if resp.status_code == 400 and payload.pop("enable_thinking", None) is not None:
            continue
        # 图搜只有部分模型支持（实测 deepseek 直接 400）：去掉它降级，网页检索照常
        if resp.status_code == 400 and any(
                t.get("type") == "image_search" for t in (payload.get("tools") or [])):
            rest = [t for t in payload["tools"] if t.get("type") != "image_search"]
            if rest:
                payload["tools"] = rest
            else:
                payload.pop("tools", None)
                payload.pop("max_tool_calls", None)
            continue
        if resp.status_code in RETRYABLE_STATUS and attempt < retries:
            attempt += 1
            st["retries"] += 1
            wait = _retry_after(resp) or 1.5 * attempt
            if on_retry:
                on_retry(attempt, wait, f"HTTP {resp.status_code}")
            time.sleep(wait)
            continue
        if resp.status_code != 200:
            raise LLMError(
                f"模型返回 {resp.status_code}：{resp.text[:500]}\n"
                f"（当前 base_url={cfg['base_url']} model={cfg['model']}）"
            )
        break

    try:
        data = resp.json()
    except ValueError as e:
        raise LLMError(f"无法解析模型响应：{resp.text[:300]}") from e

    return {
        "text": _responses_text(data),
        "id": str(data.get("id") or ""),
        "urls": _responses_urls(data),
        "searches": _responses_searches(data),
        "usage": data.get("usage") or {},
        "attempts": st["attempts"],
        "statuses": st["statuses"],
    }


def _responses_text(data: dict) -> str:
    """把 output 里所有 output_text 拼起来；reasoning 段一律不要。"""
    out = []
    for item in data.get("output") or []:
        if item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if part.get("type") == "output_text" and part.get("text"):
                out.append(part["text"])
    return "\n".join(out)


def _responses_urls(data: dict) -> list:
    """工具真实返回过的来源 URL。引用校验拿它当白名单。"""
    urls = []
    for item in data.get("output") or []:
        kind = item.get("type")
        if kind == "web_search_call":
            for s in (item.get("action") or {}).get("sources") or []:
                if s.get("url"):
                    urls.append(s["url"])
        elif kind in ("image_search_call", "image_search"):
            hits = item.get("output")
            if isinstance(hits, str):
                try:
                    hits = json.loads(hits)
                except ValueError:
                    hits = []
            for hit in hits if isinstance(hits, list) else []:
                if isinstance(hit, dict) and hit.get("url"):
                    urls.append(hit["url"])
    return urls


def _responses_searches(data: dict) -> int:
    """搜索次数：网页与图搜合计，平台计次与事件数取大（qwen4-max 不报 x_tools）。"""
    xt = (data.get("usage") or {}).get("x_tools") or {}
    platform = 0
    for name in ("web_search", "image_search"):
        info = xt.get(name)
        if isinstance(info, dict):
            platform += int(info.get("count") or 0)
    items = sum(1 for it in (data.get("output") or [])
                if it.get("type") in ("web_search_call", "image_search_call", "image_search"))
    return max(platform, items)


def _retry_after(resp) -> float | None:
    """服务端给了 Retry-After 就听它的，但要掐个上限。"""
    raw = resp.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return min(10.0, max(0.5, float(raw)))
    except ValueError:
        return None
