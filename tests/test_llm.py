import json

import httpx
import pytest
import respx

from scout.llm import LLMBatchFailed, LLMClient, LLMError

BASE = "http://llm.test/v1"
GOOD = {
    "recommendations": [
        {
            "seed": "Radiohead",
            "artist": "Grandaddy",
            "country": "US",
            "active_decade": "2000s",
            "titles": [{"title": "The Crystal Lake", "album": "The Sophtware Slump"}],
            "reason": "close",
            "confidence": "high",
        }
    ]
}


def completion(content: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def client(**kw) -> LLMClient:
    return LLMClient(httpx.Client(), BASE, "m", **kw)


@respx.mock
def test_recommend_parses_valid_response():
    route = respx.post(f"{BASE}/chat/completions").mock(return_value=completion(json.dumps(GOOD)))
    recs = client().recommend("sys", "usr")
    assert [r.artist for r in recs] == ["Grandaddy"]
    req = route.calls[0].request
    body = json.loads(req.content)
    assert body["response_format"]["type"] == "json_schema"
    assert body["temperature"] == 0.5
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert "authorization" not in req.headers


@respx.mock
def test_api_key_sent_as_bearer():
    route = respx.post(f"{BASE}/chat/completions").mock(return_value=completion(json.dumps(GOOD)))
    client(api_key="k").recommend("s", "u")
    assert route.calls[0].request.headers["authorization"] == "Bearer k"


@respx.mock
def test_strips_code_fences():
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=completion("```json\n" + json.dumps(GOOD) + "\n```")
    )
    assert len(client().recommend("s", "u")) == 1


@respx.mock
def test_invalid_then_valid_retries_once():
    route = respx.post(f"{BASE}/chat/completions").mock(
        side_effect=[completion("sure! here"), completion(json.dumps(GOOD))]
    )
    assert len(client().recommend("s", "u")) == 1
    assert route.call_count == 2


@respx.mock
def test_twice_invalid_raises():
    route = respx.post(f"{BASE}/chat/completions").mock(return_value=completion("nope"))
    with pytest.raises(LLMBatchFailed):
        client().recommend("s", "u")
    assert route.call_count == 2


@respx.mock
def test_schema_violation_raises():
    bad = json.dumps({"recommendations": [{"seed": "x"}]})
    respx.post(f"{BASE}/chat/completions").mock(return_value=completion(bad))
    with pytest.raises(LLMError):
        client().recommend("s", "u")


@respx.mock
def test_connection_error_raises_llmerror():
    respx.post(f"{BASE}/chat/completions").mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(LLMError):
        client().recommend("s", "u")


@respx.mock
def test_http_error_raises_llmerror():
    respx.post(f"{BASE}/chat/completions").mock(return_value=httpx.Response(500))
    with pytest.raises(LLMError) as err:
        client().recommend("s", "u")
    assert not isinstance(err.value, LLMBatchFailed)  # a server error is not a bad batch


@respx.mock
def test_list_models():
    respx.get(f"{BASE}/models").mock(return_value=httpx.Response(200, json={"data": [{"id": "a"}, {"id": "b"}]}))
    assert client().list_models() == ["a", "b"]


@pytest.mark.parametrize("url", ["http://host:abc/v1", "ftp://host/v1"])
def test_malformed_base_url_raises_llmerror(url):
    client = LLMClient(httpx.Client(), url, "m")
    with pytest.raises(LLMError):
        client.list_models()
    with pytest.raises(LLMError):
        client.recommend("s", "u")


def sse(*chunks: dict, done: bool = True) -> httpx.Response:
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks]
    if done:
        lines.append("data: [DONE]\n\n")
    return httpx.Response(200, text="".join(lines), headers={"content-type": "text/event-stream"})


def delta(**kw) -> dict:
    return {"choices": [{"delta": kw}]}


@respx.mock
def test_streaming_reassembles_content_and_ignores_reasoning():
    payload = json.dumps(GOOD)
    half = len(payload) // 2
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=sse(
            delta(role="assistant"),
            delta(reasoning_content="thinking about Radiohead..."),
            delta(content=payload[:half]),
            delta(content=payload[half:]),
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        )
    )
    recs = client(stream=True).recommend("sys", "user")
    assert [r.artist for r in recs] == [r["artist"] for r in GOOD["recommendations"]]
    body = json.loads(route.calls[0].request.content)
    assert body["stream"] is True


@respx.mock
def test_streaming_without_done_marker_still_parses():
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=sse(delta(content=json.dumps(GOOD)), done=False)
    )
    assert len(client(stream=True).recommend("sys", "user")) == len(GOOD["recommendations"])
    assert route.call_count == 1


@respx.mock
def test_streaming_http_error_raises_llmerror():
    respx.post(f"{BASE}/chat/completions").respond(524)
    with pytest.raises(LLMError):
        client(stream=True).recommend("sys", "user")


@respx.mock
def test_non_streaming_request_has_no_stream_flag():
    route = respx.post(f"{BASE}/chat/completions").mock(return_value=completion(json.dumps(GOOD)))
    client().recommend("sys", "user")
    assert "stream" not in json.loads(route.calls[0].request.content)


class StepClock:
    """Advances `step` seconds each time it is read."""

    def __init__(self, step: float):
        self.now, self.step = 0.0, step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def endless_reasoning() -> httpx.Response:
    return sse(*[delta(reasoning_content="hmm ") for _ in range(50)], done=False)


@respx.mock
def test_streaming_call_over_deadline_is_retried_then_fails():
    route = respx.post(f"{BASE}/chat/completions").mock(side_effect=[endless_reasoning(), endless_reasoning()])
    with pytest.raises(LLMError, match="exceeded 100 s"):
        client(stream=True, deadline=100, clock=StepClock(10)).recommend("sys", "user")
    assert route.call_count == 2


@respx.mock
def test_streaming_call_over_deadline_retries_once():
    route = respx.post(f"{BASE}/chat/completions").mock(
        side_effect=[endless_reasoning(), sse(delta(content=json.dumps(GOOD)))]
    )
    recs = client(stream=True, deadline=100, clock=StepClock(10)).recommend("sys", "user")
    assert len(recs) == len(GOOD["recommendations"])
    assert route.call_count == 2


@respx.mock
def test_requests_cap_the_answer_length():
    route = respx.post(f"{BASE}/chat/completions").mock(return_value=completion(json.dumps(GOOD)))
    client().recommend("s", "u")
    assert json.loads(route.calls[0].request.content)["max_tokens"] == 8192


class RecordingTools:
    def __init__(self):
        self.schemas = [{"type": "function", "function": {"name": "check_artists", "parameters": {}}}]
        self.runs = []

    def run(self, name, arguments):
        self.runs.append((name, json.loads(arguments)))
        return json.dumps([{"name": "Grandaddy", "exists": True, "known_to_listener": False}])


def tool_call(call_id="c1", names=("Grandaddy",)) -> httpx.Response:
    call = {"id": call_id, "type": "function",
            "function": {"name": "check_artists", "arguments": json.dumps({"names": list(names)})}}
    return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [call]}}]})


@respx.mock
def test_tools_are_run_then_the_answer_is_asked_under_the_schema():
    route = respx.post(f"{BASE}/chat/completions").mock(
        side_effect=[tool_call(), completion("All checked."), completion(json.dumps(GOOD))]
    )
    tools = RecordingTools()

    recs = client().recommend("sys", "usr", tools=tools)

    assert [r.artist for r in recs] == ["Grandaddy"]
    assert tools.runs == [("check_artists", {"names": ["Grandaddy"]})]
    first, second, final = (json.loads(c.request.content) for c in route.calls)
    assert "response_format" not in first and first["tools"] == tools.schemas
    assert second["messages"][-1] == {
        "role": "tool", "tool_call_id": "c1",
        "content": json.dumps([{"name": "Grandaddy", "exists": True, "known_to_listener": False}]),
    }
    assert second["messages"][-2]["tool_calls"][0]["function"]["name"] == "check_artists"
    assert final["response_format"]["type"] == "json_schema" and final["tool_choice"] == "none"
    assert final["messages"][-2:] == [
        {"role": "assistant", "content": "All checked."},
        {"role": "user", "content": "Now give your final answer, using what the checks returned."},
    ]


@respx.mock
def test_a_valid_answer_without_tool_calls_is_used_directly():
    route = respx.post(f"{BASE}/chat/completions").mock(return_value=completion(json.dumps(GOOD)))
    assert len(client().recommend("s", "u", tools=RecordingTools())) == 1
    assert route.call_count == 1


@respx.mock
def test_tool_calls_are_capped_then_the_model_must_answer():
    from scout.llm import MAX_TOOL_CALLS

    answers = [tool_call(f"c{i}") for i in range(MAX_TOOL_CALLS + 5)]
    route = respx.post(f"{BASE}/chat/completions").mock(
        side_effect=answers[:MAX_TOOL_CALLS] + [completion(json.dumps(GOOD))]
    )
    tools = RecordingTools()

    assert len(client().recommend("s", "u", tools=tools)) == 1
    assert len(tools.runs) == MAX_TOOL_CALLS
    assert "response_format" in json.loads(route.calls[-1].request.content)


@respx.mock
def test_streamed_tool_calls_are_reassembled():
    first = sse(
        delta(reasoning_content="let me check"),
        delta(tool_calls=[{"index": 0, "id": "c9", "function": {"name": "check_artists", "arguments": '{"na'}}]),
        delta(tool_calls=[{"index": 0, "function": {"arguments": 'mes": ["Grandaddy"]}'}}]),
    )
    respx.post(f"{BASE}/chat/completions").mock(
        side_effect=[first, sse(delta(content=json.dumps(GOOD)))]
    )
    tools = RecordingTools()

    recs = client(stream=True).recommend("s", "u", tools=tools)

    assert tools.runs == [("check_artists", {"names": ["Grandaddy"]})]
    assert len(recs) == 1


@respx.mock
def test_extra_body_is_added_but_never_replaces_scouts_own_fields():
    route = respx.post(f"{BASE}/chat/completions").mock(return_value=completion(json.dumps(GOOD)))
    extra = {"chat_template_kwargs": {"enable_thinking": False}, "model": "other", "response_format": None}
    client(extra_body=extra).recommend("s", "u")
    body = json.loads(route.calls[0].request.content)
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["model"] == "m" and body["response_format"]["type"] == "json_schema"
