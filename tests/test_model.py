import json
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agentsvc import api, planner
from agentsvc.tools import TOOLS

QUESTION = "How far is 5 kilometres in miles?"
MODEL = "test-model"


@pytest.fixture
def model_client(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[Callable[[httpx.Request], httpx.Response]], TestClient]]:
    monkeypatch.setenv("MODEL_URL", "http://model.test/")
    monkeypatch.setenv("MODEL_NAME", MODEL)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    with TestClient(api.create_app()) as client, monkeypatch.context() as patch:

        def use_transport(handler: Callable[[httpx.Request], httpx.Response]) -> TestClient:
            def post(url: str, **kwargs: object) -> httpx.Response:
                with httpx.Client(transport=httpx.MockTransport(handler)) as model:
                    return model.post(url, **kwargs)

            patch.setattr(planner, "post", post)
            return client

        yield use_transport


def tool_reply(
    name: str = "unit_convert",
    arguments: str = '{"value":5,"from_unit":"km","to_unit":"mi"}',
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"type": "function", "function": {"name": name, "arguments": arguments}}
                        ]
                    }
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        },
    )


def test_model_conversion_and_spans(monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = InMemorySpanExporter()

    def otlp_exporter(*, endpoint: str) -> InMemorySpanExporter:
        assert endpoint == "http://jaeger.test:4318/v1/traces"
        return exporter

    monkeypatch.setenv("MODEL_URL", "http://model.test/")
    monkeypatch.setenv("MODEL_NAME", MODEL)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger.test:4318/")
    monkeypatch.setattr(api, "OTLPSpanExporter", otlp_exporter)

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == "http://model.test/v1/chat/completions"
        body = json.loads(request.content)
        assert body["model"] == MODEL
        assert body["temperature"] == 0
        assert 0 < body["max_tokens"] <= 256
        assert all(0 < timeout <= 60 for timeout in request.extensions["timeout"].values())
        assert body["messages"][-1] == {"role": "user", "content": QUESTION}
        assert {
            tool["function"]["name"]: tool["function"]["parameters"] for tool in body["tools"]
        } == {name: tool.input_schema for name, tool in TOOLS.items()}
        return tool_reply()

    with httpx.Client(transport=httpx.MockTransport(reply)) as model:
        monkeypatch.setattr(planner, "post", model.post)
        with TestClient(api.create_app()) as client:
            response = client.post("/invoke", json={"question": QUESTION})
            assert response.status_code == 200
            body = response.json()
            assert body["planner"] == "model"
            assert body["model"] == MODEL
            assert body["tool_name"] == "unit_convert"
            assert body["tool_result"]["value"] == pytest.approx(3.10686, abs=1e-5)
            assert body["tool_result"]["unit"] == "mi"
            rejected = client.post("/invoke", json={"question": QUESTION, "planner": "other"})
            assert rejected.status_code == 422

    all_spans = exporter.get_finished_spans()
    spans = {
        span.name: span for span in all_spans if f"{span.context.trace_id:032x}" == body["trace_id"]
    }
    rejected_spans = [span for span in all_spans if span not in spans.values()]
    assert [span.name for span in rejected_spans] == ["invoke"]
    assert rejected_spans[0].parent is None
    assert spans.keys() == {"invoke", "plan", "model.chat", "act", "respond"}
    root = spans["invoke"]
    assert root.parent is None
    assert body["trace_id"] == f"{root.context.trace_id:032x}"
    for node in ("plan", "act", "respond"):
        assert spans[node].parent == root.context
    assert spans["model.chat"].parent == spans["plan"].context
    assert spans["plan"].attributes == {"planner": "model", "tool_name": "unit_convert"}
    assert spans["model.chat"].attributes == {
        "gen_ai.request.model": MODEL,
        "gen_ai.usage.input_tokens": 100,
        "gen_ai.usage.output_tokens": 20,
    }
    assert all(QUESTION not in span.to_json() for span in all_spans)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("missing", "{}"),
        ("unit_convert", "{bad json"),
        ("unit_convert", '[5, "km", "mi"]'),
        ("unit_convert", '{"value":true,"from_unit":"km","to_unit":"mi"}'),
    ],
    ids=["unknown-tool", "bad-json", "bad-shape", "invalid-argument"],
)
def test_invalid_model_call_falls_back(model_client, name: str, arguments: str) -> None:
    client = model_client(lambda _: tool_reply(name, arguments))
    response = client.post("/invoke", json={"question": "Count words: one two"})
    assert response.status_code == 200
    body = response.json()
    assert body["planner"] == "rules"
    assert body["model"] is None
    assert body["tool_result"] == {"words": 2, "chars": 7}
    assert "plan: rules fallback (invalid model response)" in body["steps"]


@pytest.mark.parametrize(
    ("error", "reason"),
    [(httpx.ReadTimeout, "model timeout"), (httpx.ConnectError, "model unavailable")],
    ids=["timeout", "unreachable"],
)
def test_model_transport_failure_falls_back(model_client, error, reason: str) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        raise error("network failure", request=request)

    client = model_client(reply)
    response = client.post("/invoke", json={"question": "Count words: one two", "planner": "model"})
    assert response.status_code == 200
    body = response.json()
    assert body["planner"] == "rules"
    assert body["model"] is None
    assert body["tool_result"] == {"words": 2, "chars": 7}
    assert f"plan: rules fallback ({reason})" in body["steps"]


def test_model_can_choose_no_tool(model_client) -> None:
    client = model_client(
        lambda _: httpx.Response(200, json={"choices": [{"message": {"content": "No tool."}}]})
    )
    response = client.post("/invoke", json={"question": "Count words: one two", "planner": "model"})
    assert response.status_code == 200
    body = response.json()
    assert body["planner"] == "model"
    assert body["tool_name"] is None
    assert body["steps"] == ["plan: model (no tool)", "respond"]


def test_rules_override_model_default(model_client) -> None:
    client = model_client(lambda _: pytest.fail("Rules planner called the model"))
    response = client.post("/invoke", json={"question": "Count words: one two", "planner": "rules"})
    assert response.status_code == 200
    body = response.json()
    assert body["planner"] == "rules"
    assert body["model"] is None
    assert body["tool_result"] == {"words": 2, "chars": 7}


def test_healthz_during_model_request(model_client) -> None:
    model_started = Event()
    release_model = Event()

    def reply(_: httpx.Request) -> httpx.Response:
        model_started.set()
        assert release_model.wait(10)
        return tool_reply()

    client = model_client(reply)
    with ThreadPoolExecutor(max_workers=2) as pool:
        invoke = pool.submit(client.post, "/invoke", json={"question": QUESTION})
        try:
            assert model_started.wait(5)
            health = pool.submit(client.get, "/healthz")
            assert health.result(timeout=5).status_code == 200
        finally:
            release_model.set()
        assert invoke.result(timeout=5).status_code == 200
