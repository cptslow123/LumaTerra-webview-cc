from __future__ import annotations

import json
import copy
import threading
import time
from typing import Any, Callable

import httpx

from .config import AppConfig

MAX_TOOL_STEPS = 50

ToolExecutor = Callable[[str, dict[str, Any]], Any]
TextCallback = Callable[[str], None]
NoticeCallback = Callable[[str], None]


class LLMError(Exception):
    pass


def text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def image_block(name: str, mime_type: str, data_b64: str, path: str | None = None) -> dict[str, Any]:
    return {"type": "image", "name": name, "mime_type": mime_type, "data_b64": data_b64, "path": path}


def make_user_message(text: str, images: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = []
    if text:
        blocks.append(text_block(text))
    if images:
        blocks.extend(images)
    if not blocks:
        blocks.append(text_block(""))
    return {"role": "user", "content": blocks}


def make_assistant_message(text: str, tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": text}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return msg


def make_tool_message(tool_call_id: str, name: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": tool_call_id, "name": name, "content": content}


def message_plain_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def message_has_images(msg: dict[str, Any]) -> bool:
    content = msg.get("content")
    return isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "image" for p in content)


def sanitize_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    clean: list[dict[str, Any]] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        clean.append(msg)
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            tool_ids = [tc["id"] for tc in msg["tool_calls"]]
            answered: set[str] = set()
            i += 1
            while i < len(messages) and messages[i].get("role") == "tool":
                tmsg = messages[i]
                clean.append(tmsg)
                answered.add(str(tmsg.get("tool_call_id")))
                i += 1
            for tc_id in tool_ids:
                if tc_id not in answered:
                    clean.append(make_tool_message(tc_id, "cancelled", "该工具调用已被用户中断或取消。"))
            continue
        i += 1
    return clean


def _openai_user_content(msg: dict[str, Any]) -> Any:
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    parts: list[dict[str, Any]] = []
    for block in content:
        if block.get("type") == "text":
            parts.append({"type": "text", "text": block.get("text", "")})
        elif block.get("type") == "image":
            mime = block.get("mime_type", "image/png")
            b64 = block.get("data_b64", "")
            parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    if len(parts) == 1 and parts[0]["type"] == "text":
        return parts[0]["text"]
    return parts


def _anthropic_user_content(msg: dict[str, Any]) -> list[dict[str, Any]]:
    content = msg.get("content", "")
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else [{"type": "text", "text": " "}]
    parts: list[dict[str, Any]] = []
    for block in content:
        if block.get("type") == "text":
            if block.get("text"):
                parts.append({"type": "text", "text": block["text"]})
        elif block.get("type") == "image":
            parts.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": block.get("mime_type", "image/png"),
                        "data": block.get("data_b64", ""),
                    },
                }
            )
    return parts or [{"type": "text", "text": " "}]


def to_openai_messages(messages: list[dict[str, Any]], system_prompt: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if system_prompt:
        out.append({"role": "system", "content": system_prompt})
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            out.append({"role": "user", "content": _openai_user_content(msg)})
        elif role == "assistant":
            item: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or None}
            tool_calls = msg.get("tool_calls") or []
            if tool_calls:
                item["tool_calls"] = [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc.get("arguments", {}), ensure_ascii=False),
                        },
                    }
                    for tc in tool_calls
                ]
            if item["content"] is None and not tool_calls:
                item["content"] = ""
            out.append(item)
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": msg.get("tool_call_id", ""), "content": str(msg.get("content", ""))})
    return out


def to_anthropic_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        role = msg.get("role")
        if role == "tool":
            tool_results: list[dict[str, Any]] = []
            while i < len(messages) and messages[i].get("role") == "tool":
                tm = messages[i]
                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tm.get("tool_call_id", ""),
                        "content": str(tm.get("content", "")),
                    }
                )
                i += 1
            out.append({"role": "user", "content": tool_results})
            continue
        if role == "user":
            out.append({"role": "user", "content": _anthropic_user_content(msg)})
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            text = message_plain_text(msg)
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in msg.get("tool_calls") or []:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tc["id"],
                        "name": tc["name"],
                        "input": tc.get("arguments") or {},
                    }
                )
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": " "}]})
        i += 1
    return out


def _openai_tools_payload(tool_specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": spec["name"],
                "description": spec.get("description", ""),
                "parameters": spec.get("parameters", {"type": "object", "properties": {}}),
            },
        }
        for spec in tool_specs
    ]


def _anthropic_tools_payload(tool_specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "name": spec["name"],
            "description": spec.get("description", ""),
            "input_schema": spec.get("parameters", {"type": "object", "properties": {}}),
        }
        for spec in tool_specs
    ]


def _iter_sse_data(response: httpx.Response) -> Any:
    data_lines: list[str] = []
    for line in response.iter_lines():
        if line == "" or line == "\r":
            if data_lines:
                yield "\n".join(data_lines)
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        yield "\n".join(data_lines)


class OpenAIStreamState:
    def __init__(self) -> None:
        self.text_parts: list[str] = []
        self.tool_acc: dict[int, dict[str, Any]] = {}
        self.finish_reason: str | None = None

    def feed_payload(
        self,
        payload: dict[str, Any],
        on_text: TextCallback | None,
        on_thinking: TextCallback | None = None,
        on_tool_progress: Callable[[int, str, str, int], None] | None = None,
    ) -> None:
        choices = payload.get("choices") or []
        if not choices:
            return
        choice = choices[0]
        if choice.get("finish_reason"):
            self.finish_reason = choice["finish_reason"]
        delta = choice.get("delta") or choice.get("message") or {}
        rc = delta.get("reasoning_content")
        if isinstance(rc, str) and rc:
            self.reasoning_chars = getattr(self, "reasoning_chars", 0) + len(rc)
            if on_thinking:
                on_thinking(rc)
        content = delta.get("content")
        if isinstance(content, str) and content:
            self.text_parts.append(content)
            if on_text:
                on_text(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                    self.text_parts.append(part["text"])
                    if on_text:
                        on_text(part["text"])
        for tc in delta.get("tool_calls") or []:
            idx = int(tc.get("index", len(self.tool_acc)))
            entry = self.tool_acc.setdefault(idx, {"id": "", "name": "", "arguments_json": ""})
            if tc.get("id"):
                entry["id"] = tc["id"]
            func = tc.get("function") or {}
            if func.get("name"):
                # OpenAI first chunk carries name; some compatible gateways repeat full name in every chunk
                if not entry["name"]:
                    entry["name"] = func["name"]
                elif not entry["name"].endswith(func["name"]) and len(entry["name"]) < len(func["name"]) and func["name"].startswith(entry["name"]):
                    entry["name"] = func["name"]
            if func.get("arguments"):
                entry["arguments_json"] += func["arguments"]
            if on_tool_progress and (func.get("name") or func.get("arguments")):
                on_tool_progress(idx, entry.get("name", ""), entry.get("arguments_json", ""), len(entry.get("arguments_json", "")))

    def tool_calls(self) -> list[dict[str, Any]]:
        result = []
        for idx in sorted(self.tool_acc.keys()):
            entry = self.tool_acc[idx]
            raw_args = entry.get("arguments_json") or "{}"
            try:
                args = json.loads(raw_args)
                if not isinstance(args, dict):
                    args = {"raw": args}
            except json.JSONDecodeError:
                args = {"_raw": raw_args}
            result.append(
                {
                    "id": entry.get("id") or f"call_{idx}",
                    "name": entry.get("name") or "unknown",
                    "arguments": args,
                }
            )
        return result


class AnthropicStreamState:
    def __init__(self) -> None:
        self.text_parts: list[str] = []
        self.blocks: dict[int, dict[str, Any]] = {}

    def feed_payload(
        self,
        payload: dict[str, Any],
        on_text: TextCallback | None,
        on_thinking: TextCallback | None = None,
        on_tool_progress: Callable[[int, str, str, int], None] | None = None,
    ) -> None:
        etype = payload.get("type")
        if etype == "error":
            err = payload.get("error") or {}
            raise LLMError(f"Anthropic 流式错误：{err.get('type', '')} {err.get('message', err)}")
        if etype == "content_block_start":
            idx = int(payload.get("index", 0))
            block = payload.get("content_block") or {}
            btype = block.get("type")
            if btype == "tool_use":
                self.blocks[idx] = {
                    "type": "tool_use",
                    "id": block.get("id") or f"toolu_{idx}",
                    "name": block.get("name") or "",
                    "partial_json": "",
                    "initial_input": block.get("input") or {},
                }
                if on_tool_progress:
                    on_tool_progress(idx, block.get("name") or "", "", 0)
            else:
                self.blocks[idx] = {"type": btype or "text"}
                initial_text = block.get("text") or block.get("thinking")
                if initial_text:
                    if btype == "thinking" and on_thinking:
                        on_thinking(initial_text)
                    else:
                        self.text_parts.append(initial_text)
                        if on_text:
                            on_text(initial_text)
        elif etype == "content_block_delta":
            idx = int(payload.get("index", 0))
            delta = payload.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta" and delta.get("text"):
                self.text_parts.append(delta["text"])
                if on_text:
                    on_text(delta["text"])
            elif dtype == "thinking_delta" and delta.get("thinking") and on_thinking:
                on_thinking(delta["thinking"])
            elif dtype == "input_json_delta":
                blk = self.blocks.setdefault(idx, {"type": "tool_use", "id": f"toolu_{idx}", "name": "", "partial_json": ""})
                blk["partial_json"] += delta.get("partial_json", "")
                if on_tool_progress:
                    on_tool_progress(idx, blk.get("name", ""), blk.get("partial_json", ""), len(blk.get("partial_json", "")))

    def tool_calls(self) -> list[dict[str, Any]]:
        result = []
        for idx in sorted(self.blocks.keys()):
            blk = self.blocks[idx]
            if blk.get("type") != "tool_use":
                continue
            raw = blk.get("partial_json") or ""
            if raw.strip():
                try:
                    args = json.loads(raw)
                except json.JSONDecodeError:
                    args = {"_raw": raw}
            else:
                args = blk.get("initial_input") or {}
            result.append({"id": blk["id"], "name": blk.get("name", "unknown"), "arguments": args})
        return result


def _format_api_error(status: int, body_text: str, has_images: bool) -> LLMError:
    detail = body_text[:600]
    try:
        payload = json.loads(body_text)
        err = payload.get("error")
        if isinstance(err, dict):
            detail = err.get("message") or str(err)
        elif isinstance(err, str):
            detail = err
        elif payload.get("message"):
            detail = str(payload["message"])
    except (ValueError, AttributeError):
        pass

    if status in (401, 403):
        msg = f"API 鉴权失败（HTTP {status}）：请检查 API Key、接口地址或权限。\n详情：{detail}"
    elif status == 429:
        msg = f"API 触发限流或额度不足（HTTP 429）：\n详情：{detail}"
    elif status == 404:
        msg = f"接口或模型不存在（HTTP 404）：请检查 BASE_URL 与模型名。\n详情：{detail}"
    elif status == 400:
        msg = f"请求参数被模型接口拒绝（HTTP 400）：\n详情：{detail}"
        lowered = detail.lower()
        if has_images and any(k in lowered for k in ("image", "vision", "multimodal", "modal", "content")):
            msg += "\n提示：当前模型可能不支持图片输入，请切换到支持视觉的模型。"
    else:
        msg = f"模型接口返回错误（HTTP {status}）：\n详情：{detail}"
    return LLMError(msg)


class LLMClient:
    def __init__(self, config: AppConfig, http_client: httpx.Client | None = None) -> None:
        self.config = config
        self._external_client = http_client
        self._client = http_client or httpx.Client()
        self.last_finish_reason: str | None = None
        self.last_reasoning_chars: int = 0
        self.on_retry = None

    @staticmethod
    def _interruptible_sleep(seconds: float, cancel_event: threading.Event | None) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return True
            time.sleep(min(0.2, max(0.01, deadline - time.monotonic())))
        return cancel_event is not None and cancel_event.is_set()

    def close(self) -> None:
        if self._external_client is None:
            self._client.close()

    def _headers(self) -> dict[str, str]:
        key = "".join(str(self.config.api_key or "").split())
        if self.config.provider == "anthropic":
            return {
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }
        return {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }

    def _request_once(
        self,
        messages: list[dict[str, Any]],
        tool_specs: list[dict[str, Any]] | None,
        stream: bool,
        on_text: TextCallback | None,
        cancel_event: threading.Event | None,
        on_thinking: TextCallback | None = None,
        on_tool_progress: Callable[[int, str, str, int], None] | None = None,
        context_injector: Callable[[], str] | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        if not self.config.api_key:
            raise LLMError("未设置模型 API Key。请点击左下角“设置”填写 API Key 与接口地址。")

        url = self.config.endpoint
        specs = tool_specs or []
        if self.config.provider == "anthropic":
            payload: dict[str, Any] = {
                "model": self.config.model,
                "max_tokens": self.config.max_tokens,
                "system": self._system_with_context(context_injector),
                "messages": to_anthropic_messages(messages),
                "stream": stream,
            }
            if self.config.temperature is not None:
                payload["temperature"] = self.config.temperature
            if specs:
                payload["tools"] = _anthropic_tools_payload(specs)
        else:
            payload = {
                "model": self.config.model,
                "messages": to_openai_messages(messages, self._system_with_context(context_injector)),
                "max_tokens": self.config.max_tokens,
                "stream": stream,
            }
            if self.config.temperature is not None:
                payload["temperature"] = self.config.temperature
            if specs:
                payload["tools"] = _openai_tools_payload(specs)

        has_images = any(message_has_images(m) for m in messages)
        timeout = httpx.Timeout(self.config.timeout, connect=20.0)

        max_attempts = 5  # Up to 5 retries on transient errors
        last_err: Exception | None = None
        for attempt in range(max_attempts + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise LLMError("已取消请求")
            try:
                self._apply_effort(payload)
                with self._client.stream("POST", url, headers=self._headers(), json=payload, timeout=timeout) as response:
                    if response.status_code >= 400:
                        raw_body = response.read().decode("utf-8", errors="replace")
                        if response.status_code == 400 and self.config.effort != "default" and self._is_effort_unsupported(raw_body):
                            cur_eff = (self.config.effort or "").lower()
                            if cur_eff in ("xhigh", "max"):
                                orig_eff = self.config.effort
                                self.config.effort = "high"
                                payload = copy.deepcopy(payload)
                                self._apply_effort(payload)
                                with self._client.stream("POST", url, headers=self._headers(), json=payload, timeout=timeout) as high_resp:
                                    if high_resp.status_code < 400:
                                        self._last_effort_fallback = "high"
                                        return self._consume_response(high_resp, stream, on_text, cancel_event, on_thinking, on_tool_progress)
                                    raw_high = high_resp.read().decode("utf-8", errors="replace")
                                self.config.effort = orig_eff
                            payload = self._strip_effort(payload)
                            with self._client.stream("POST", url, headers=self._headers(), json=payload, timeout=timeout) as retry_resp:
                                if retry_resp.status_code >= 400:
                                    raw_body2 = retry_resp.read().decode("utf-8", errors="replace")
                                    raise _format_api_error(retry_resp.status_code, raw_body2, has_images)
                                return self._consume_response(retry_resp, stream, on_text, cancel_event, on_thinking, on_tool_progress)
                        # Retry on rate limits (429) and 5xx server errors only
                        if response.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts:
                            last_err = _format_api_error(response.status_code, raw_body, has_images)
                            retry_after_hdr = response.headers.get("retry-after")
                            delay = min(20.0, float(retry_after_hdr) if (retry_after_hdr and retry_after_hdr.isdigit()) else (2 ** attempt))
                            if self.on_retry is not None:
                                self.on_retry(attempt + 1, max_attempts, delay, str(last_err))
                            if self._interruptible_sleep(delay, cancel_event):
                                raise LLMError("已取消重试")
                            continue
                        raise _format_api_error(response.status_code, raw_body, has_images)

                    return self._consume_response(response, stream, on_text, cancel_event, on_thinking, on_tool_progress)
            except LLMError as exc:
                # Mid-stream network disconnect (before tokens finished) is also retryable if message contains connection error marker
                msg = str(exc)
                if ("网络连接失败" in msg or "请求超时" in msg) and attempt < max_attempts:
                    last_err = exc
                    delay = 2 ** attempt
                    if self.on_retry is not None:
                        self.on_retry(attempt + 1, max_attempts, delay, msg[:60])
                    if self._interruptible_sleep(delay, cancel_event):
                        raise LLMError("已取消重试") from exc
                    continue
                raise
            except httpx.TimeoutException as exc:
                last_err = LLMError(f"模型请求超时（>{self.config.timeout:.0f}s）")
                if attempt < max_attempts:
                    delay = 2 ** attempt
                    if self.on_retry is not None:
                        self.on_retry(attempt + 1, max_attempts, delay, "请求超时")
                    if self._interruptible_sleep(delay, cancel_event):
                        raise LLMError("已取消重试") from exc
                    continue
                raise last_err from exc
            except httpx.HTTPError as exc:
                last_err = LLMError(f"模型接口网络连接失败：{exc}")
                if attempt < max_attempts:
                    delay = 2 ** attempt
                    if self.on_retry is not None:
                        self.on_retry(attempt + 1, max_attempts, delay, "网络连接波动")
                    if self._interruptible_sleep(delay, cancel_event):
                        raise LLMError("已取消重试") from exc
                    continue
                raise last_err from exc
        raise last_err or LLMError("请求失败")

    def _system_with_context(self, context_injector: Callable[[], str] | None) -> str:
        base = self.config.system_prompt or ""
        if context_injector:
            extra = (context_injector() or "").strip()
            if extra:
                return (base + "\n\n" if base else "") + extra
        return base

    @staticmethod
    def _is_effort_unsupported(body_text: str) -> bool:
        lowered = body_text.lower()
        return any(k in lowered for k in ("reasoning_effort", "reasoning", "thinking", "budget_tokens"))

    def _apply_effort(self, payload: dict[str, Any]) -> None:
        effort = (self.config.effort or "default").lower()
        if effort == "default":
            return
        if self.config.provider == "anthropic":
            if effort == "off":
                payload.pop("thinking", None)
            else:
                budget = {"low": 1024, "medium": 4096, "high": 16384, "xhigh": 32768, "max": 65536}.get(effort, 4096)
                payload["max_tokens"] = max(int(self.config.max_tokens), budget + 1024)
                payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        else:
            if effort == "off":
                payload.pop("reasoning_effort", None)
                payload["thinking"] = {"type": "disabled"}
            else:
                payload.pop("thinking", None)
                payload["reasoning_effort"] = effort

    def _strip_effort(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.config.effort = "default"
        payload.pop("reasoning_effort", None)
        payload.pop("thinking", None)
        return payload

    def _consume_response(
        self,
        response: httpx.Response,
        stream: bool,
        on_text: TextCallback | None,
        cancel_event: threading.Event | None,
        on_thinking: TextCallback | None = None,
        on_tool_progress: Callable[[int, str, str, int], None] | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        content_type = response.headers.get("content-type", "")
        if stream and ("text/event-stream" in content_type or not content_type or "application/json" not in content_type):
            if self.config.provider == "anthropic":
                state_a = AnthropicStreamState()
                for data_str in _iter_sse_data(response):
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    data_str = data_str.strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        obj = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    state_a.feed_payload(obj, on_text, on_thinking, on_tool_progress)
                return "".join(state_a.text_parts), state_a.tool_calls()
            state_o = OpenAIStreamState()
            for data_str in _iter_sse_data(response):
                if cancel_event is not None and cancel_event.is_set():
                    break
                data_str = data_str.strip()
                if not data_str:
                    continue
                if data_str == "[DONE]":
                    break
                try:
                    obj = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("error"):
                    err = obj["error"]
                    detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise LLMError(f"模型接口流式返回错误：{detail}")
                state_o.feed_payload(obj, on_text, on_thinking, on_tool_progress)
            self.last_finish_reason = state_o.finish_reason
            self.last_reasoning_chars = getattr(state_o, "reasoning_chars", 0)
            return "".join(state_o.text_parts), state_o.tool_calls()

        raw_body = response.read().decode("utf-8", errors="replace")
        try:
            obj = json.loads(raw_body)
        except ValueError as exc:
            raise LLMError(f"模型接口返回非 JSON 内容：{raw_body[:300]}") from exc
        if self.config.provider == "anthropic":
            state_a = AnthropicStreamState()
            for blk in obj.get("content") or []:
                if blk.get("type") == "text":
                    txt = blk.get("text", "")
                    state_a.text_parts.append(txt)
                    if on_text:
                        on_text(txt)
                elif blk.get("type") == "thinking" and blk.get("thinking") and on_thinking:
                    on_thinking(blk["thinking"])
                elif blk.get("type") == "tool_use":
                    idx = len(state_a.blocks)
                    state_a.blocks[idx] = {
                        "type": "tool_use",
                        "id": blk.get("id", f"toolu_{idx}"),
                        "name": blk.get("name", ""),
                        "partial_json": json.dumps(blk.get("input") or {}, ensure_ascii=False),
                    }
            return "".join(state_a.text_parts), state_a.tool_calls()
        state_o = OpenAIStreamState()
        state_o.feed_payload(obj, on_text, on_thinking, on_tool_progress)
        self.last_finish_reason = state_o.finish_reason
        return "".join(state_o.text_parts), state_o.tool_calls()


    def fetch_models(self, base_url: str | None = None, api_key: str | None = None, provider: str | None = None) -> list[str]:
        """Fetch available model IDs from /models endpoint, optionally for a different provider config."""
        base = (str(base_url or self.config.base_url)).strip().rstrip("/")
        if not base:
            raise LLMError("请先填写 Base URL")
        prov = (provider or self.config.provider).lower()
        key = "".join(str(api_key if api_key is not None else self.config.api_key).split())
        if not key:
            raise LLMError("未检测到 API Key：请先填入 Key（或先保存当前接口配置）后再拉取模型")
        if prov == "anthropic":
            url = (base[:-3] if base.endswith("/v1") else base) + "/v1/models"
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        else:
            url = (base if base.endswith("/v1") else base + "/v1") + "/models"
            headers = {"Authorization": f"Bearer {key}"}
        try:
            resp = self._client.get(url, headers=headers, timeout=15.0)
        except httpx.HTTPError as exc:
            raise LLMError(f"拉取模型网络错误：{type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            raise LLMError(f"拉取模型列表失败（HTTP {resp.status_code}）：{resp.text[:200]}")
        data = resp.json()
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise LLMError("模型列表返回格式无法识别")
        ids = sorted(str(m.get("id")) for m in items if isinstance(m, dict) and m.get("id"))
        return ids

    def complete_once(self, messages: list[dict[str, Any]], timeout_override: float | None = None) -> str:
        """Non-streaming short completion used for connection test / quick prompts."""
        original_timeout = self.config.timeout
        if timeout_override is not None:
            self.config.timeout = timeout_override
        try:
            text, _ = self._request_once(messages, None, False, None, None)
            return text
        finally:
            self.config.timeout = original_timeout

    def run_agent_turn(
        self,
        messages: list[dict[str, Any]],
        tool_specs: list[dict[str, Any]],
        tool_executor: Callable[[str, dict[str, Any]], str],
        on_text: TextCallback | None = None,
        on_thinking: TextCallback | None = None,
        on_tool_progress: Callable[[int, str, str, int], None] | None = None,
        on_tool_start: Callable[[str, str, dict[str, Any]], None] | None = None,
        on_tool_end: Callable[[str, str, dict[str, Any], str, bool], None] | None = None,
        on_message: Callable[[dict[str, Any]], None] | None = None,
        on_notice: NoticeCallback | None = None,
        on_step: Callable[[int, int], None] | None = None,
        cancel_event: threading.Event | None = None,
        max_steps: int = MAX_TOOL_STEPS,
        context_injector: Callable[[], str] | None = None,
        before_request: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Run an agentic loop up to max_steps tool calls. Returns new messages produced."""
        working = sanitize_history(messages)
        new_messages: list[dict[str, Any]] = []
        steps_used = 0
        if on_step:
            on_step(steps_used, max_steps)

        def cancelled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        while True:
            if cancelled():
                break
            if before_request is not None:
                try:
                    before_request(working)
                except Exception as exc:  # noqa: BLE001
                    if on_notice:
                        on_notice(f"自动压缩上下文未完成（继续执行）：{exc}")
            if steps_used >= max_steps:
                if on_notice:
                    on_notice(f"已达到最大工具步数 {max_steps}，正在让模型基于已有结果总结…")
                text, _ = self._request_once(working, None, True, on_text, cancel_event, on_thinking, on_tool_progress, context_injector)
                msg = make_assistant_message(text)
                new_messages.append(msg)
                if on_message:
                    on_message(msg)
                break

            text, tool_calls = self._request_once(
                working,
                tool_specs if steps_used < max_steps else None,
                True,
                on_text,
                cancel_event,
                on_thinking,
                on_tool_progress,
                context_injector,
            )
            assistant_msg = make_assistant_message(text, tool_calls)
            working.append(assistant_msg)
            new_messages.append(assistant_msg)
            if on_message:
                on_message(assistant_msg)

            if cancelled():
                break
            if self.last_finish_reason == "length" and not tool_calls:
                # Model hit token budget during reasoning or partial text: continue seamlessly
                length_retries = getattr(self, "_length_retries", 0)
                if length_retries < 3:
                    self._length_retries = length_retries + 1
                    cont_msg = make_user_message("（系统提示：上一轮输出因 max_tokens 长度限制被截断，请精简思考，直接继续输出未完成的正文或工具调用。）")
                    working.append(cont_msg)
                    if on_notice:
                        on_notice("输出达到 token 长度上限，正在自动续写…")
                    continue
            self._length_retries = 0
            if not tool_calls:
                break

            # Execute all tool calls of this assistant turn so protocol pairing stays complete
            for tc in tool_calls:
                tc_id = tc["id"]
                name = tc["name"]
                args = tc.get("arguments") or {}
                if cancelled():
                    skipped = make_tool_message(tc_id, name, "用户停止了生成，该工具未执行。")
                    working.append(skipped)
                    new_messages.append(skipped)
                    if on_message:
                        on_message(skipped)
                    if on_tool_end:
                        on_tool_end(tc_id, name, args, "已取消", True)
                    continue

                steps_used += 1
                if on_step:
                    on_step(steps_used, max_steps)
                if on_tool_start:
                    on_tool_start(tc_id, name, args)
                is_err = False
                try:
                    result_str = tool_executor(name, args)
                    if result_str.startswith("工具 ") and "执行失败" in result_str[:40]:
                        is_err = True
                except Exception as exc:  # noqa: BLE001
                    result_str = f"工具执行异常：{type(exc).__name__}: {exc}"
                    is_err = True
                tool_msg = make_tool_message(tc_id, name, result_str)
                working.append(tool_msg)
                new_messages.append(tool_msg)
                if on_message:
                    on_message(tool_msg)
                if on_tool_end:
                    on_tool_end(tc_id, name, args, result_str, is_err)

        return new_messages
