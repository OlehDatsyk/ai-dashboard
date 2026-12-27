import copy
import json

import pytest

import app as app_module
from ai_service import ChatMessage, ai_service
from analytics import analytics_engine
from dashboard_service import (
    DEFAULT_NOTIFICATIONS,
    DEFAULT_PROMPT_TEMPLATES,
    DEFAULT_SETTINGS,
    dashboard_service,
)
from tests.conftest import response_body, stream_body


@pytest.fixture()
def client():
    """A test client with the data files reset to the built-in defaults."""
    dashboard_service.prompts_repo.write(copy.deepcopy(DEFAULT_PROMPT_TEMPLATES))
    dashboard_service.notifications_repo.write(copy.deepcopy(DEFAULT_NOTIFICATIONS))
    dashboard_service.settings_repo.write(dict(DEFAULT_SETTINGS))
    analytics_engine.store._write([])
    return app_module.app.test_client()


def sse_payloads(response):
    return [json.loads(line[len("data: "):]) for line in response.get_data(as_text=True).splitlines()
            if line.startswith("data: ")]


# -- pages -------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/", "/settings", "/chat", "/static/js/dashboard.js", "/static/js/charts.js"])
def test_pages_render(client, path):
    assert client.get(path).status_code == 200


# -- dashboard data ----------------------------------------------------------

def test_empty_dashboard(client):
    summary = client.get("/api/dashboard/summary").get_json()
    assert summary["all_time"] == {"requests": 0, "tokens": 0, "cost": 0, "avg_response_ms": 0}
    chart = client.get("/api/dashboard/charts/requests").get_json()
    assert len(chart["labels"]) == 14
    assert client.get("/api/dashboard/activity").get_json() == []


@pytest.mark.parametrize(("days", "buckets"), [("14", 14), ("0", 1), ("-3", 1), ("1000000000", 365), ("abc", 14)])
@pytest.mark.parametrize("chart", ["requests", "tokens", "costs", "response-times"])
def test_chart_range_is_clamped(client, chart, days, buckets):
    response = client.get(f"/api/dashboard/charts/{chart}?days={days}")
    assert response.status_code == 200
    assert len(response.get_json()["labels"]) == buckets


def test_notifications_can_be_marked_read(client):
    first, second = client.get("/api/dashboard/notifications").get_json()
    assert not first["read"] and not second["read"]
    assert client.post(f"/api/dashboard/notifications/{first['id']}/read").get_json() == {"success": True}
    assert client.post("/api/dashboard/notifications/nope/read").get_json() == {"success": False}
    assert sorted(n["read"] for n in client.get("/api/dashboard/notifications").get_json()) == [False, True]
    client.post("/api/dashboard/notifications/read-all")
    assert all(n["read"] for n in client.get("/api/dashboard/notifications").get_json())


# -- prompts -----------------------------------------------------------------

def test_prompt_lifecycle(client):
    created = client.post("/api/prompts", json={"title": " Standup ", "content": "Summarize {{notes}}",
                                                "category": "engineering"})
    assert created.status_code == 201
    prompt = created.get_json()
    assert (prompt["title"], prompt["category"], prompt["favorite"]) == ("Standup", "engineering", False)

    updated = client.patch(f"/api/prompts/{prompt['id']}", json={"title": "Daily standup"}).get_json()
    assert updated["title"] == "Daily standup"
    assert client.post(f"/api/prompts/{prompt['id']}/favorite").get_json()["favorite"] is True
    assert client.delete(f"/api/prompts/{prompt['id']}").get_json() == {"success": True}
    assert prompt["id"] not in [p["id"] for p in client.get("/api/prompts").get_json()]


def test_prompt_id_cannot_be_changed(client):
    a, b = [p["id"] for p in client.get("/api/prompts").get_json()[:2]]
    response = client.patch(f"/api/prompts/{a}", json={"id": b, "title": "Renamed"})
    assert response.get_json()["id"] == a
    ids = [p["id"] for p in client.get("/api/prompts").get_json()]
    assert len(ids) == len(set(ids)) == len(DEFAULT_PROMPT_TEMPLATES)


@pytest.mark.parametrize(
    ("method", "body", "status"),
    [
        ("post", {"title": "Only a title"}, 400),
        ("post", {"title": "T", "content": 5}, 400),
        ("patch", {"title": ""}, 400),
        ("patch", {"favorite": "yes"}, 400),
        ("patch", [1], 400),
    ],
)
def test_prompt_validation(client, method, body, status):
    pid = client.get("/api/prompts").get_json()[0]["id"]
    path = "/api/prompts" if method == "post" else f"/api/prompts/{pid}"
    assert getattr(client, method)(path, json=body).status_code == status


def test_missing_prompt_is_404(client):
    assert client.patch("/api/prompts/nope", json={"title": "x"}).status_code == 404
    assert client.post("/api/prompts/nope/favorite").status_code == 404
    assert client.delete("/api/prompts/nope").status_code == 404


# -- settings ----------------------------------------------------------------

def test_settings_update(client):
    response = client.post("/api/settings", json={"display_name": " Sam ", "default_temperature": 0.4,
                                                  "theme": "light", "unknown": 1})
    settings = response.get_json()
    assert (settings["display_name"], settings["default_temperature"], settings["theme"]) == ("Sam", 0.4, "light")
    assert "unknown" not in settings
    assert client.get("/").status_code == 200


@pytest.mark.parametrize("body", [{"display_name": 5}, {"default_temperature": "hot"},
                                  {"default_temperature": 3}, {"default_temperature": True}, [1]])
def test_bad_settings_are_rejected_and_pages_keep_working(client, body):
    assert client.post("/api/settings", json=body).status_code == 400
    assert client.get("/").status_code == 200


# -- AI ----------------------------------------------------------------------

def test_chat_sends_history_and_records_analytics(client, openai_http):
    requests, replies = openai_http
    replies["/v1/responses"] = (200, response_body("Paris."))

    response = client.post("/api/ai/chat", json={
        "message": "And its capital?", "system_prompt": "Be brief", "temperature": 0.2,
        "history": [{"role": "user", "content": "Tell me about France"}, {"role": "assistant", "content": "A country."},
                    {"role": "tool", "content": "ignored"}, "not an object"],
    })

    assert response.status_code == 200
    data = response.get_json()
    assert (data["text"], data["prompt_tokens"], data["completion_tokens"], data["total_tokens"]) == ("Paris.", 9, 4, 13)
    sent = requests[0]
    assert sent["model"] == "gpt-4o-mini" and sent["temperature"] == 0.2
    assert [(m["role"], m["content"]) for m in sent["input"]] == [
        ("system", "Be brief"), ("user", "Tell me about France"), ("assistant", "A country."),
        ("user", "And its capital?"),
    ]
    activity = client.get("/api/dashboard/activity").get_json()
    assert [(a["prompt_preview"], a["total_tokens"], a["success"]) for a in activity] == [("And its capital?", 13, True)]
    assert client.get("/api/dashboard/summary").get_json()["all_time"]["requests"] == 1


def test_chat_api_error_is_502_and_recorded_as_failed(client, openai_http):
    _, replies = openai_http
    replies["/v1/responses"] = (400, {"error": {"message": "bad model", "type": "invalid_request_error"}})

    response = client.post("/api/ai/chat", json={"message": "Hi"})

    assert response.status_code == 502
    assert "bad model" in response.get_json()["error"]
    assert [a["success"] for a in client.get("/api/dashboard/activity").get_json()] == [False]


def test_chat_input_checks(client, monkeypatch):
    assert client.post("/api/ai/chat", json={}).status_code == 400
    assert client.post("/api/ai/chat", json=[1]).status_code == 400
    assert client.post("/api/ai/playground", json={"prompt": 5}).status_code == 400
    monkeypatch.setattr(type(ai_service), "is_configured", property(lambda self: False))
    response = client.post("/api/ai/chat", json={"message": "Hi"})
    assert response.status_code == 400 and "OPENAI_API_KEY" in response.get_json()["error"]


def test_playground_json_mode(client, openai_http):
    requests, replies = openai_http
    replies["/v1/responses"] = (200, response_body('{"ok": true}'))

    response = client.post("/api/ai/playground", json={"prompt": "Give JSON", "json_mode": True, "model": "gpt-4.1"})

    assert response.get_json()["text"] == '{"ok": true}'
    assert requests[0]["text"] == {"format": {"type": "json_object"}}
    assert requests[0]["model"] == "gpt-4.1"
    assert client.get("/api/dashboard/charts/categories").get_json()["labels"] == ["playground"]


def test_stream_sends_deltas_then_done(client, openai_http):
    requests, replies = openai_http
    replies["/v1/responses"] = (200, stream_body("Hello there friend"))

    response = client.post("/api/ai/chat/stream", json={"message": "Hi"})

    payloads = sse_payloads(response)
    assert "".join(p["delta"] for p in payloads if "delta" in p) == "Hello there friend"
    assert payloads[-1]["done"] is True and payloads[-1]["completion_tokens"] == 3
    assert requests[0]["stream"] is True


def test_stream_reports_api_errors(client, openai_http):
    _, replies = openai_http
    replies["/v1/responses"] = (400, {"error": {"message": "bad model", "type": "invalid_request_error"}})

    payloads = sse_payloads(client.post("/api/ai/chat/stream", json={"message": "Hi"}))

    assert "bad model" in payloads[0]["error"]
    assert payloads[-1]["done"] is True


def test_closing_a_stream_early_is_clean_and_recorded(client, openai_http):
    _, replies = openai_http
    replies["/v1/responses"] = (200, stream_body("Hello there friend"))

    chunks = ai_service.stream([ChatMessage(role="user", content="Hi")])
    assert "delta" in next(chunks)
    chunks.close()  # what the server does when the browser goes away

    assert len(client.get("/api/dashboard/activity").get_json()) == 1
