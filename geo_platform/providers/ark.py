"""火山方舟 Responses API 的原生观测适配器。

该适配器只负责发送已批准的问题和保存原答、搜索信号、引用及用量；
不把企业事实库、目标标签或实验分组注入测量请求。API Key 不进入日志、
响应对象或错误文本。
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import Field

from geo_platform.core import ContractModel


class ArkTransportError(RuntimeError):
    pass


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes


class JsonTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        timeout: float,
    ) -> HttpResponse: ...


class UrllibTransport:
    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        timeout: float,
    ) -> HttpResponse:
        data = None if payload is None else json.dumps(
            payload, ensure_ascii=False
        ).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return HttpResponse(
                    status=response.status,
                    headers={
                        key.lower(): value
                        for key, value in response.headers.items()
                    },
                    body=response.read(),
                )
        except urllib.error.HTTPError as error:
            return HttpResponse(
                status=error.code,
                headers={
                    key.lower(): value
                    for key, value in error.headers.items()
                }
                if error.headers
                else {},
                body=error.read(),
            )
        except (urllib.error.URLError, socket.timeout, TimeoutError) as error:
            raise ArkTransportError(
                f"方舟请求失败：{type(error).__name__}"
            ) from error


class ArkAPIError(RuntimeError):
    def __init__(
        self,
        *,
        status: int,
        code: str,
        message: str,
        request_id: str = "",
    ):
        self.status = status
        self.code = code
        self.message = message
        self.request_id = request_id
        super().__init__(
            f"{status} {code}: {message}"
            + (f" (request_id={request_id})" if request_id else "")
        )


class ArkCitation(ContractModel):
    url: str = ""
    title: str = ""
    start_index: int | None = None
    end_index: int | None = None


class ArkUsage(ContractModel):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    web_search_requests: int = Field(default=0, ge=0)


class ArkResponse(ContractModel):
    response_id: str = ""
    request_id: str = ""
    model: str = ""
    status: str = ""
    answer: str = ""
    citations: tuple[ArkCitation, ...] = ()
    web_search_items: int = Field(default=0, ge=0)
    search_queries: tuple[str, ...] = ()
    usage: ArkUsage = Field(default_factory=ArkUsage)
    raw_response: dict[str, Any] = Field(default_factory=dict)

    @property
    def web_search_called(self) -> bool:
        return self.web_search_items > 0 or self.usage.web_search_requests > 0


def _int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and value >= 0 else 0


def _web_search_count(usage: dict[str, Any]) -> int:
    tool_usage = usage.get("tool_usage")
    if isinstance(tool_usage, dict):
        for key in ("web_search", "web_search_requests", "web_search_calls"):
            if key in tool_usage:
                return _int(tool_usage[key])
    tool_usage_details = usage.get("tool_usage_details")
    if isinstance(tool_usage_details, dict):
        web_search = tool_usage_details.get("web_search")
        if isinstance(web_search, dict):
            for key in ("web_search", "search_engine", "calls"):
                if key in web_search:
                    return _int(web_search[key])
    server_tool_use = usage.get("server_tool_use")
    if isinstance(server_tool_use, dict):
        for key in (
            "web_search_requests",
            "web_search_calls",
            "web_search",
        ):
            if key in server_tool_use:
                return _int(server_tool_use[key])
    for key in (
        "web_search_requests",
        "web_search_calls",
        "web_search",
    ):
        if key in usage:
            return _int(usage[key])
    return 0


def parse_ark_response(
    raw: dict[str, Any],
    *,
    request_id: str = "",
) -> ArkResponse:
    output = raw.get("output") or []
    if not isinstance(output, list):
        output = []
    text_parts: list[str] = []
    citations: list[ArkCitation] = []
    web_search_items = 0
    search_queries: list[str] = []
    for item in output:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type", "")
        if "web_search" in item_type:
            web_search_items += 1
            action = item.get("action") or {}
            if isinstance(action, dict):
                query = action.get("query") or action.get("q")
                if isinstance(query, str) and query.strip():
                    search_queries.append(query.strip())
            continue
        if item_type != "message":
            continue
        for content in item.get("content") or []:
            if not isinstance(content, dict):
                continue
            if content.get("type") == "output_text":
                text = content.get("text")
                if isinstance(text, str):
                    text_parts.append(text)
                for annotation in content.get("annotations") or []:
                    if not isinstance(annotation, dict):
                        continue
                    if annotation.get("type") != "url_citation":
                        continue
                    citations.append(
                        ArkCitation(
                            url=str(annotation.get("url") or ""),
                            title=str(annotation.get("title") or ""),
                            start_index=(
                                int(annotation["start_index"])
                                if isinstance(
                                    annotation.get("start_index"), int
                                )
                                else None
                            ),
                            end_index=(
                                int(annotation["end_index"])
                                if isinstance(annotation.get("end_index"), int)
                                else None
                            ),
                        )
                    )
    if not text_parts and isinstance(raw.get("output_text"), str):
        text_parts.append(raw["output_text"])
    usage_raw = raw.get("usage") or {}
    if not isinstance(usage_raw, dict):
        usage_raw = {}
    usage = ArkUsage(
        input_tokens=_int(usage_raw.get("input_tokens")),
        output_tokens=_int(usage_raw.get("output_tokens")),
        total_tokens=_int(usage_raw.get("total_tokens")),
        web_search_requests=_web_search_count(usage_raw),
    )
    unique_citations = {
        (item.url, item.title, item.start_index, item.end_index): item
        for item in citations
    }
    return ArkResponse(
        response_id=str(raw.get("id") or ""),
        request_id=request_id or str(raw.get("request_id") or ""),
        model=str(raw.get("model") or ""),
        status=str(raw.get("status") or ""),
        answer="".join(text_parts).strip(),
        citations=tuple(unique_citations.values()),
        web_search_items=web_search_items,
        search_queries=tuple(dict.fromkeys(search_queries)),
        usage=usage,
        raw_response=raw,
    )


class ArkClient:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://ark.cn-beijing.volces.com/api/v3",
        transport: JsonTransport | None = None,
        timeout: float = 120.0,
    ):
        if not api_key:
            raise ValueError("方舟 API Key 为空")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._transport = transport or UrllibTransport()
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"ArkClient(base_url={self.base_url!r}, api_key='[REDACTED]')"

    def _scrub(self, value: str) -> str:
        return value.replace(self._api_key, "[REDACTED]")

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": "Bearer " + self._api_key,
            "Content-Type": "application/json",
        }
        try:
            response = self._transport.request(
                method,
                self.base_url + path,
                headers,
                payload,
                self._timeout,
            )
        except ArkTransportError:
            raise
        request_id = response.headers.get("x-request-id", "")
        try:
            body = json.loads(response.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise ArkAPIError(
                status=response.status,
                code="InvalidJSON",
                message=self._scrub(response.body.decode("utf-8", "replace")[:300]),
                request_id=request_id,
            ) from error
        if response.status >= 400:
            error = body.get("error") if isinstance(body, dict) else {}
            error = error if isinstance(error, dict) else {}
            raise ArkAPIError(
                status=response.status,
                code=str(error.get("code") or "HTTPError"),
                message=self._scrub(
                    str(error.get("message") or "方舟请求失败")
                ),
                request_id=request_id or str(body.get("request_id") or ""),
            )
        if not isinstance(body, dict):
            raise ArkAPIError(
                status=response.status,
                code="InvalidPayload",
                message="方舟响应不是 JSON 对象",
                request_id=request_id,
            )
        return body

    def list_models(self) -> list[dict[str, Any]]:
        body = self._request("GET", "/models")
        models = body.get("data")
        if not isinstance(models, list):
            raise ArkAPIError(
                status=200,
                code="InvalidModelsPayload",
                message="方舟模型列表缺少 data",
            )
        return [item for item in models if isinstance(item, dict)]

    def create_response(
        self,
        *,
        model: str,
        question: str,
        max_output_tokens: int = 1200,
        store: bool = False,
    ) -> ArkResponse:
        payload = {
            "model": model,
            "input": question,
            "tools": [{"type": "web_search"}],
            "store": store,
            "max_output_tokens": max_output_tokens,
        }
        body = self._request("POST", "/responses", payload)
        return parse_ark_response(body)

    def model_ids(self) -> list[str]:
        return [str(item.get("id")) for item in self.list_models() if item.get("id")]
