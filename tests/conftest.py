"""Shared fixtures: the real OpenAI SDK with only its HTTP transport faked."""
import importlib
import json
import os
import tempfile

import pytest

# config.py reads the environment when it is imported, so set it first and
# keep the data files of the test run out of the project's data/ folder.
os.environ["OPENAI_API_KEY"] = "sk-test"
os.environ["OPENAI_DEFAULT_MODEL"] = "gpt-4o-mini"
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="ai-dashboard-tests-")


def stream_body(text, usage=(12, 3)):
    """A Responses API event stream that sends `text` in three deltas."""
    response = {
        "id": "resp_1", "object": "response", "created_at": 0, "status": "in_progress",
        "model": "gpt-4o-mini", "output": [], "parallel_tool_calls": True,
        "tool_choice": "auto", "tools": [],
    }
    item = {"type": "message", "id": "msg_1", "status": "completed", "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}
    done = dict(response, status="completed", output=[item], usage={
        "input_tokens": usage[0], "output_tokens": usage[1], "total_tokens": sum(usage),
        "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0},
    })
    part = {"item_id": "msg_1", "output_index": 0, "content_index": 0}
    third = max(1, len(text) // 3)
    events = [
        {"type": "response.created", "response": response},
        {"type": "response.output_item.added", "output_index": 0,
         "item": dict(item, status="in_progress", content=[])},
        dict(part, type="response.content_part.added", part={"type": "output_text", "text": "", "annotations": []}),
        *[dict(part, type="response.output_text.delta", delta=piece, logprobs=[])
          for piece in (text[:third], text[third:2 * third], text[2 * third:]) if piece],
        dict(part, type="response.output_text.done", text=text, logprobs=[]),
        dict(part, type="response.content_part.done", part=item["content"][0]),
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": done},
    ]
    return "".join(
        f"event: {e['type']}\ndata: {json.dumps(dict(e, sequence_number=i))}\n\n"
        for i, e in enumerate(events)
    ).encode()


@pytest.fixture()
def openai_http(monkeypatch):
    """Answer the SDK from `replies` and record the JSON bodies it sends.

    `replies` maps a path to (status, body), or to a list of them, one per
    request in order; a bytes body is sent as a server-sent event stream.
    Only the transport of httpx (and httpx2, which newer SDK releases use)
    is replaced, so the SDK builds and parses everything as in production.
    """
    requests, replies = [], {}

    for name in ("httpx", "httpx2"):
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue

        def handle_request(self, request, _response=module.Response):
            requests.append(json.loads(request.content or b"{}"))
            reply = replies[request.url.path]
            status, body = reply.pop(0) if isinstance(reply, list) else reply
            if isinstance(body, bytes):
                return _response(status, content=body, headers={"content-type": "text/event-stream"})
            return _response(status, json=body)

        monkeypatch.setattr(module.HTTPTransport, "handle_request", handle_request)
    return requests, replies


def response_body(text, usage=(9, 4)):
    """A minimal non-streaming Responses API reply."""
    return {
        "id": "resp_1", "object": "response", "created_at": 0, "status": "completed",
        "model": "gpt-4o-mini", "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
        "output": [{"type": "message", "id": "msg_1", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": text, "annotations": []}]}],
        "usage": {"input_tokens": usage[0], "output_tokens": usage[1], "total_tokens": sum(usage),
                  "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}},
    }
