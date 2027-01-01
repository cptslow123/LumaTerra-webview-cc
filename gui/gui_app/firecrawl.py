from __future__ import annotations

from typing import Any

import httpx

MAX_TOOL_RESULT_CHARS = 18_000
MAX_SCRAPE_HEAD_CHARS = 12_000
MAX_SCRAPE_TAIL_CHARS = 4_000


class FirecrawlError(Exception):
    pass


def truncate_text(text: str, head_chars: int = MAX_SCRAPE_HEAD_CHARS, tail_chars: int = MAX_SCRAPE_TAIL_CHARS) -> str:
    limit = head_chars + tail_chars
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return text[:head_chars] + f"\n\n...[中间省略约 {omitted} 字符]...\n\n" + text[-tail_chars:]


def format_search_results(payload: dict[str, Any], limit: int = 5) -> tuple[str, list[dict[str, str]]]:
    data = payload.get("data")
    results: list[dict[str, Any]] = []
    if isinstance(data, list):
        results = [r for r in data if isinstance(r, dict)]
    elif isinstance(data, dict):
        for key in ("web", "news"):
            sub = data.get(key)
            if isinstance(sub, list):
                results.extend(r for r in sub if isinstance(r, dict))
    if not results and isinstance(payload.get("web"), list):
        results = [r for r in payload["web"] if isinstance(r, dict)]

    lines: list[str] = []
    ui_items: list[dict[str, str]] = []
    for idx, item in enumerate(results[: max(1, limit)], start=1):
        title = str(item.get("title") or item.get("url") or "(无标题)")
        url = str(item.get("url") or "")
        desc = str(item.get("description") or "")
        markdown = str(item.get("markdown") or "")
        snippet = desc if desc else (markdown[:300] + "..." if len(markdown) > 300 else markdown)
        block = f"[{idx}] {title}\n    URL: {url}" + (f"\n    摘要: {snippet}" if snippet else "")
        lines.append(block)
        ui_items.append({"title": title, "url": url, "snippet": snippet[:240]})
    if not lines:
        return "未搜索到结果。", []
    return "\n\n".join(lines), ui_items


class FirecrawlClient:
    def __init__(self, api_key: str, base_url: str = "https://api.firecrawl.dev", http_client: httpx.Client | None = None) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._external_client = http_client
        self._client = http_client or httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0))

    def close(self) -> None:
        if self._external_client is None:
            self._client.close()

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise FirecrawlError("未配置 FIRECRAWL_API_KEY，无法联网搜索。请设置环境变量或在 gui/.env 中配置后重启。")
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def _post(self, path: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        try:
            resp = self._client.post(f"{self.base_url}{path}", headers=self._headers(), json=body, timeout=timeout)
        except httpx.TimeoutException as exc:
            raise FirecrawlError(f"Firecrawl 请求超时：{path}") from exc
        except httpx.HTTPError as exc:
            raise FirecrawlError(f"Firecrawl 网络错误：{exc}") from exc

        try:
            payload = resp.json()
        except ValueError as exc:
            raise FirecrawlError(f"Firecrawl 返回非 JSON 响应（HTTP {resp.status_code}）：{resp.text[:300]}") from exc

        if resp.status_code >= 400:
            detail = payload.get("error") or payload.get("message") or str(payload)[:300]
            raise FirecrawlError(f"Firecrawl 请求失败（HTTP {resp.status_code}）：{detail}")
        if isinstance(payload, dict) and payload.get("success") is False:
            raise FirecrawlError(f"Firecrawl 操作失败：{payload.get('error') or payload}")
        return payload if isinstance(payload, dict) else {"data": payload}

    def search(self, query: str, limit: int = 5) -> tuple[str, list[dict[str, str]]]:
        query = query.strip()
        if not query:
            raise FirecrawlError("搜索关键词不能为空")
        limit = max(1, min(int(limit), 10))
        payload = self._post("/v2/search", {"query": query, "limit": limit}, timeout=30.0)
        text, items = format_search_results(payload, limit=limit)
        return truncate_text(text, head_chars=MAX_TOOL_RESULT_CHARS, tail_chars=0), items

    def scrape(self, url: str) -> str:
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        payload = self._post(
            "/v2/scrape",
            {"url": url, "formats": ["markdown"], "onlyMainContent": True},
            timeout=60.0,
        )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        metadata = data.get("metadata") if isinstance(data, dict) and isinstance(data.get("metadata"), dict) else {}
        title = metadata.get("title") or ""
        source_url = metadata.get("sourceURL") or metadata.get("url") or url
        markdown = (data.get("markdown") or data.get("content") or "") if isinstance(data, dict) else ""
        if not markdown.strip():
            raise FirecrawlError(f"网页未返回可提取的正文：{source_url}")
        return f"网页标题：{title}\n来源 URL：{source_url}\n\n正文（Markdown）：\n{truncate_text(markdown)}"
