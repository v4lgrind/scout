import json
import re
import time
from collections.abc import Callable
from typing import Any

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

    @property
    def model(self) -> str:
        return self._model

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}

    def _call(self, system: str, user: str) -> str:
        body = {
            "model": self._model,
            "temperature": self._temperature,
            "max_tokens": MAX_TOKENS,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "recommendations", "schema": RESPONSE_SCHEMA, "strict": True},
            },
        }
        url = f"{self._base}/chat/completions"
        try:
            if self._stream:
                return self._call_streaming(url, {**body, "stream": True})
            resp = self._http.post(url, json=body, headers=self._headers(), timeout=self._timeout)
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"] or ""
        except (httpx.HTTPError, httpx.InvalidURL) as exc:  # InvalidURL: malformed base URL
            raise LLMError(f"LLM request failed: {exc}") from exc
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected LLM response shape: {exc}") from exc

    def _call_streaming(self, url: str, body: dict) -> str:
        """Read an OpenAI-style SSE stream and return the concatenated answer.

        Only `delta.content` is kept: `reasoning_content` (thinking models) is not the answer.
        """
        parts: list[str] = []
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
                    content = (choice.get("delta") or {}).get("content")
                    if content:
                        parts.append(content)
        return "".join(parts)

    def recommend(self, system: str, user: str) -> list[Recommendation]:
        last: Exception | None = None
        for _ in range(2):
            try:
                content = self._call(system, user)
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
