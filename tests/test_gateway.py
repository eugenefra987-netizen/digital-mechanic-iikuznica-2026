"""The agent must exchange Responses function calls through the gateway."""

from copy import deepcopy

from app import main


def test_agent_runs_gateway_function_call_roundtrip(monkeypatch):
    monkeypatch.setattr(main, "GATEWAY_URL", "https://gateway.example")
    monkeypatch.setattr(main, "GATEWAY_TOKEN", "test-gateway-token")
    monkeypatch.setattr(main, "MODEL", "gpt-6.2-sol")
    monkeypatch.setattr(main, "REASONING_EFFORT", "low")
    replies = iter([
        {"status": "completed", "usage": {"input_tokens": 10, "output_tokens": 4},
         "output": [{"type": "function_call", "call_id": "call_1", "name": "diagnose_engine",
                     "arguments": "{}"}]},
        {"status": "completed", "usage": {"input_tokens": 12, "output_tokens": 8},
         "output": [{"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "Проверка выполнена."}]}]},
    ])
    requests = []

    class FakeResponse:
        def __init__(self, body):
            self.body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self.body

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, **kwargs):
            requests.append((url, deepcopy(kwargs)))
            return FakeResponse(next(replies))

    monkeypatch.setattr(main.httpx, "Client", FakeClient)
    monkeypatch.setattr(main, "_call_tool", lambda name, args, state, confirmed: {"result": "normal"})
    response = main._agent_turn(main.AgentRequest(
        browser_id="gateway-test-20261126", vehicle_id="O819CY198", session_id="S-0100",
        message="Проверь двигатель"))

    assert response["answer"] == "Проверка выполнена."
    assert response["usage"] == {"input_tokens": 22, "output_tokens": 12}
    assert len(requests) == 2
    assert all(kwargs["json"]["model"] == "gpt-6.2-sol" and kwargs["json"]["reasoning"] == {"effort":"low"} for _,kwargs in requests)
    assert all(url == "https://gateway.example/v1/responses" for url, _ in requests)
    assert all(kwargs["headers"] == {"Authorization": "Bearer test-gateway-token"} for _, kwargs in requests)
    assert requests[0][1]["json"]["tools"][0]["name"] == "diagnose_engine"
    assert requests[1][1]["json"]["input"][-1] == {
        "type": "function_call_output", "call_id": "call_1", "output": '{"result": "normal"}'}
