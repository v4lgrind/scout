import json
import re
import time
from collections.abc import Callable
from typing import Any, Protocol

import httpx
from pydantic import ValidationError

from scout.models import Recommendation, RecommendationList


class LLMError(Exception):
    pass


class LLMBatchFailed(LLMError):
    """The model failed one request twice (looping or invalid output): skip it, the server is up."""


class LLMTimeout(LLMError):
    """One call streamed for longer than the deadline (e.g. a model stuck in a thinking loop)."""


# A normal call takes ~2 min; a model looping in its reasoning keeps the stream alive forever,
# so the per-read timeout never fires. Cap the whole call instead.
DEFAULT_DEADLINE = 900
# Reasoning included. A normal answer takes ~3k tokens; a reasoning loop is cut much sooner
# than by the deadline (the truncated answer is invalid and retried once).
MAX_TOKENS = 8192


RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["recommendations"],
    "properties": {
        "recommendations": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["seed", "artist", "country", "active_decade", "titles", "reason", "confidence"],
                "properties": {
                    "seed": {"type": "string"},
                    "artist": {"type": "string"},
                    "country": {"type": "string"},
                    "active_decade": {"type": "string"},
                    "titles": {
                        "type": "array",
                        "maxItems": 2,
                        "items": {
                            "type": "object",
                            "required": ["title", "album"],
                            "properties": {"title": {"type": "string"}, "album": {"type": "string"}},
                        },
                    },
                    "reason": {"type": "string"},
                    "confidence": {"enum": ["high", "medium", "low"]},
                },
            },
        }
    },
}

_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {"name": "recommendations", "schema": RESPONSE_SCHEMA, "strict": True},
}
# Tool calls allowed in one request before the model is made to answer.
MAX_TOOL_CALLS = 10
_PROTECTED_KEYS = {"model", "messages", "tools", "tool_choice", "response_format", "stream"}
FINAL_ANSWER = "Now give your final answer, using what the checks returned."


class Tools(Protocol):
    schemas: list[dict[str, Any]]

    def run(self, name: str, arguments: str) -> str: ...


def _parses(content: str) -> bool:
    try:
        RecommendationList.model_validate(json.loads(_strip_fences(content)))
    except (ValueError, ValidationError):
        return False
    return True


_FENCE = re.compile(r"^```[a-zA-Z]*\s*\n?(.*?)\n?```$", re.DOTALL)


def _strip_fences(text: str) -> str:
    text = text.strip()
    m = _FENCE.match(text)
    return m.group(1).strip() if m else text


class LLMClient:
    def __init__(
        self,
        http: httpx.Client,
        base_url: str,
        model: str,
        api_key: str | None = None,
        temperature: float = 0.5,
        timeout: float = 300,
        stream: bool = False,
        deadline: float = DEFAULT_DEADLINE,
        clock: Callable[[], float] = time.monotonic,
        extra_body: dict[str, Any] | None = None,
    ) -> None:
        self._http = http
        self._base = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._temperature = temperature
        self._timeout = timeout
        # Streaming keeps the connection busy, so proxies such as Cloudflare
        # (100 s idle cut-off) don't drop long generations.
        self._stream = stream
        self._deadline = deadline
        self._clock = clock
        # Server-specific options added to every request, e.g. {"chat_template_kwargs":
        # {"enable_thinking": false}}; they never replace what Scout itself controls.
        self._extra = {k: v for k, v in (extra_body or {}).items() if k not in _PROTECTED_KEYS}

    @property
    def model(self) -> str:
        return self._model

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}

    def _call(self, system: str, user: str, tools: Tools | None = None) -> str:
        """One answer. With ``tools``, the model may first call them (without the JSON schema,
        which would forbid tool calls); the final answer is always asked under the schema."""
        base = {"model": self._model, "temperature": self._temperature, "max_tokens": MAX_TOKENS}
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        url = f"{self._base}/chat/completions"
        started = self._clock()
        try:
            if tools is not None:
                done = 0
                while done < MAX_TOOL_CALLS:
                    if self._clock() - started > self._deadline:
                        raise LLMTimeout(f"LLM call exceeded {self._deadline:.0f} s")
                    content, calls = self._complete(url, {**base, "messages": messages, "tools": tools.schemas})
                    if not calls:
                        if _parses(content):
                            return content  # answered directly, already valid
                        # Usually "DONE"; a free-form answer is kept so the final call only
                        # has to put it in shape instead of writing it again.
                        if content.strip():
                            messages.append({"role": "assistant", "content": content})
                        messages.append({"role": "user", "content": FINAL_ANSWER})
                        break
                    messages.append(
                        {
                            "role": "assistant",
                            "content": content,
                            "tool_calls": [
                                {"id": c["id"], "type": "function",
                                 "function": {"name": c["name"], "arguments": c["arguments"]}}
                                for c in calls
                            ],
                        }
                    )
                    for c in calls:
                        done += 1
                        messages.append(
                            {"role": "tool", "tool_call_id": c["id"], "content": tools.run(c["name"], c["arguments"])}
                        )
            final: dict[str, Any] = {**base, "messages": messages, "response_format": _RESPONSE_FORMAT}
            if tools is not None:
                final.update(tools=tools.schemas, tool_choice="none")
            content, _ = self._complete(url, final)
            return content
        except (httpx.HTTPError, httpx.InvalidURL) as exc:  # InvalidURL: malformed base URL
            raise LLMError(f"LLM request failed: {exc}") from exc
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected LLM response shape: {exc}") from exc

    def _complete(self, url: str, body: dict[str, Any]) -> tuple[str, list[dict[str, str]]]:
        """One request: the answer text and the tool calls it asks for."""
        body = {**self._extra, **body}
        if self._stream:
            return self._call_streaming(url, {**body, "stream": True})
        resp = self._http.post(url, json=body, headers=self._headers(), timeout=self._timeout)
        resp.raise_for_status()
        message = resp.json()["choices"][0]["message"]
        calls = [
            {"id": c.get("id") or f"call_{i}", "name": c["function"]["name"],
             "arguments": c["function"].get("arguments") or "{}"}
            for i, c in enumerate(message.get("tool_calls") or [])
        ]
        return message.get("content") or "", calls

    def _call_streaming(self, url: str, body: dict) -> tuple[str, list[dict[str, str]]]:
        """Read an OpenAI-style SSE stream: the concatenated answer and the tool calls.

        Only `delta.content` is kept as the answer: `reasoning_content` (thinking models) is not.
        """
        parts: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        started = self._clock()
        with self._http.stream("POST", url, json=body, headers=self._headers(), timeout=self._timeout) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if self._clock() - started > self._deadline:
                    raise LLMTimeout(f"LLM call exceeded {self._deadline:.0f} s")
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                for choice in json.loads(data).get("choices") or []:
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        parts.append(delta["content"])
                    for tc in delta.get("tool_calls") or []:
                        slot = calls.setdefault(
                            int(tc.get("index", len(calls))), {"id": "", "name": "", "arguments": ""}
                        )
                        fn = tc.get("function") or {}
                        slot["id"] = tc.get("id") or slot["id"]
                        slot["name"] = fn.get("name") or slot["name"]
                        slot["arguments"] += fn.get("arguments") or ""
        out = [calls[i] for i in sorted(calls)]
        for i, c in enumerate(out):
            c["id"] = c["id"] or f"call_{i}"
        return "".join(parts), out

    def recommend(self, system: str, user: str, tools: Tools | None = None) -> list[Recommendation]:
        last: Exception | None = None
        for _ in range(2):
            try:
                content = self._call(system, user, tools)
                return RecommendationList.model_validate(json.loads(_strip_fences(content))).recommendations
            except LLMTimeout as exc:
                last = exc
            except (ValueError, ValidationError) as exc:  # JSONDecodeError is a ValueError
                last = exc
        if isinstance(last, LLMTimeout):
            raise LLMBatchFailed(f"{last} twice")
        raise LLMBatchFailed(f"LLM returned invalid output twice: {last}")

    def list_models(self) -> list[str]:
        try:
            resp = self._http.get(f"{self._base}/models", headers=self._headers(), timeout=self._timeout)
            resp.raise_for_status()
            return [m["id"] for m in resp.json()["data"]]
        except (httpx.HTTPError, httpx.InvalidURL) as exc:  # InvalidURL: malformed base URL
            raise LLMError(f"LLM request failed: {exc}") from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise LLMError(f"unexpected LLM response shape: {exc}") from exc
