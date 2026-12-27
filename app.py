"""
app.py
======
Flask application entry point.

Route groups:
  - Pages:        /, /settings, /chat
  - Dashboard API: /api/dashboard/*  (stats, charts, activity, notifications)
  - AI API:        /api/ai/*         (chat, playground, streaming)
  - Prompts API:   /api/prompts/*    (CRUD for saved/favorite prompts)
  - Settings API:  /api/settings

Run with:
    python app.py
or:
    flask --app app run --debug
"""

from __future__ import annotations

import logging

from flask import Flask, Response, jsonify, render_template, request, stream_with_context

from ai_service import AIServiceError, ChatMessage, ai_service
from analytics import analytics_engine
from config import config
from dashboard_service import dashboard_service

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.DEBUG if config.debug else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("ai_dashboard")

# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------
app = Flask(__name__)
app.secret_key = config.secret_key

for warning in config.validate():
    logger.warning(warning)


@app.context_processor
def inject_globals() -> dict:
    """Values available to every Jinja template."""
    return {
        "app_name": config.app_name,
        "currency_symbol": config.currency_symbol,
        "ai_configured": ai_service.is_configured,
        "available_models": ai_service.available_models(),
    }


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------
@app.errorhandler(404)
def not_found(_error):
    return render_template("dashboard.html", error_message="Page not found."), 404


@app.errorhandler(500)
def server_error(error):
    logger.exception("Unhandled server error: %s", error)
    return jsonify({"error": "Internal server error. Check the server logs for details."}), 500


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@app.route("/")
def dashboard():
    settings = dashboard_service.get_settings()
    summary = analytics_engine.summary()
    notifications = dashboard_service.list_notifications()[:6]
    activity = analytics_engine.recent_activity(limit=8)
    return render_template(
        "dashboard.html",
        settings=settings,
        summary=summary,
        notifications=notifications,
        unread_count=dashboard_service.unread_count(),
        activity=activity,
        active_page="dashboard",
    )


@app.route("/settings")
def settings_page():
    settings = dashboard_service.get_settings()
    notifications = dashboard_service.list_notifications()[:6]
    return render_template(
        "settings.html",
        settings=settings,
        notifications=notifications,
        unread_count=dashboard_service.unread_count(),
        active_page="settings",
    )


@app.route("/chat")
def chat_page():
    settings = dashboard_service.get_settings()
    prompts = dashboard_service.list_prompts()
    notifications = dashboard_service.list_notifications()[:6]
    return render_template(
        "chat.html",
        settings=settings,
        prompts=prompts,
        notifications=notifications,
        unread_count=dashboard_service.unread_count(),
        active_page="chat",
    )


# ---------------------------------------------------------------------------
# Dashboard API
# ---------------------------------------------------------------------------
MAX_CHART_DAYS = 365
MAX_LIST_LIMIT = 100


def _int_arg(name: str, default: int, maximum: int) -> int:
    """A positive integer query argument, clamped to 1..maximum."""
    value = request.args.get(name, default=default, type=int)
    return min(max(value, 1), maximum)


@app.route("/api/dashboard/summary")
def api_dashboard_summary():
    return jsonify(analytics_engine.summary())


@app.route("/api/dashboard/charts/requests")
def api_chart_requests():
    days = _int_arg("days", 14, MAX_CHART_DAYS)
    return jsonify(analytics_engine.requests_over_time(days=days))


@app.route("/api/dashboard/charts/tokens")
def api_chart_tokens():
    days = _int_arg("days", 14, MAX_CHART_DAYS)
    return jsonify(analytics_engine.token_usage_over_time(days=days))


@app.route("/api/dashboard/charts/costs")
def api_chart_costs():
    days = _int_arg("days", 14, MAX_CHART_DAYS)
    return jsonify(analytics_engine.cost_over_time(days=days))


@app.route("/api/dashboard/charts/response-times")
def api_chart_response_times():
    days = _int_arg("days", 14, MAX_CHART_DAYS)
    return jsonify(analytics_engine.response_times(days=days))


@app.route("/api/dashboard/charts/categories")
def api_chart_categories():
    return jsonify(analytics_engine.prompt_categories())


@app.route("/api/dashboard/activity")
def api_dashboard_activity():
    limit = _int_arg("limit", 10, MAX_LIST_LIMIT)
    return jsonify(analytics_engine.recent_activity(limit=limit))


@app.route("/api/dashboard/most-used-prompts")
def api_most_used_prompts():
    limit = _int_arg("limit", 5, MAX_LIST_LIMIT)
    return jsonify(analytics_engine.most_used_prompts(limit=limit))


@app.route("/api/dashboard/notifications")
def api_list_notifications():
    return jsonify(dashboard_service.list_notifications())


@app.route("/api/dashboard/notifications/<notification_id>/read", methods=["POST"])
def api_read_notification(notification_id: str):
    ok = dashboard_service.mark_notification_read(notification_id)
    return jsonify({"success": ok})


@app.route("/api/dashboard/notifications/read-all", methods=["POST"])
def api_read_all_notifications():
    dashboard_service.mark_all_read()
    return jsonify({"success": True})


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------
NOT_AN_OBJECT = ({"error": "Request body must be a JSON object."}, 400)

# Fields a client may change, and their types. Anything else in the body is
# ignored, so a request can't rename a record's id or store values the pages
# can't render.
PROMPT_FIELDS = {"title": str, "content": str, "category": str, "favorite": bool}
SETTINGS_FIELDS = {
    "theme": str,
    "default_model": str,
    "default_temperature": float,
    "system_prompt": str,
    "display_name": str,
    "email": str,
    "role": str,
}
REQUIRED_TEXT = {"title", "content"}


def _json_object() -> dict | None:
    """The request's JSON body if it is an object, else None."""
    payload = request.get_json(force=True, silent=True)
    return payload if isinstance(payload, dict) else None


def _clean_updates(payload: dict, fields: dict[str, type]) -> tuple[dict, str | None]:
    """Keep the known fields of `payload`, checked and stripped; return (updates, error)."""
    updates = {}
    for name, kind in fields.items():
        value = payload.get(name)
        if value is None:
            continue
        if kind is float:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return {}, f"'{name}' must be a number."
            if name == "default_temperature" and not 0 <= value <= 2:
                return {}, "'default_temperature' must be between 0 and 2."
            value = float(value)
        elif not isinstance(value, kind):
            return {}, f"'{name}' must be a {'boolean' if kind is bool else 'string'}."
        elif kind is str:
            value = value.strip()
            if not value and name in REQUIRED_TEXT:
                return {}, f"'{name}' cannot be empty."
        updates[name] = value
    return updates, None


# ---------------------------------------------------------------------------
# AI API
# ---------------------------------------------------------------------------
def _parse_history(payload: dict) -> list[ChatMessage]:
    messages: list[ChatMessage] = []
    system_prompt = payload.get("system_prompt")
    if system_prompt:
        messages.append(ChatMessage(role="system", content=system_prompt))
    history = payload.get("history")
    for item in history if isinstance(history, list) else []:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content", "")
        if role in {"user", "assistant"} and content:
            messages.append(ChatMessage(role=role, content=content))
    user_message = payload.get("message")
    if user_message:
        messages.append(ChatMessage(role="user", content=user_message))
    return messages


@app.route("/api/ai/chat", methods=["POST"])
def api_ai_chat():
    if not ai_service.is_configured:
        return jsonify({"error": "OPENAI_API_KEY is not configured on the server."}), 400

    payload = _json_object()
    if payload is None:
        return NOT_AN_OBJECT
    messages = _parse_history(payload)
    if not messages:
        return jsonify({"error": "No message provided."}), 400

    try:
        result = ai_service.complete(
            messages=messages,
            model=payload.get("model"),
            temperature=payload.get("temperature"),
            category="chat",
        )
    except AIServiceError as exc:
        return jsonify({"error": str(exc)}), 502

    return jsonify(
        {
            "text": result.text,
            "model": result.model,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "total_tokens": result.prompt_tokens + result.completion_tokens,
            "response_time_ms": result.response_time_ms,
        }
    )


@app.route("/api/ai/chat/stream", methods=["POST"])
def api_ai_chat_stream():
    if not ai_service.is_configured:
        return jsonify({"error": "OPENAI_API_KEY is not configured on the server."}), 400

    payload = _json_object()
    if payload is None:
        return NOT_AN_OBJECT
    messages = _parse_history(payload)
    if not messages:
        return jsonify({"error": "No message provided."}), 400

    generator = ai_service.stream(
        messages=messages,
        model=payload.get("model"),
        temperature=payload.get("temperature"),
        category="chat",
    )
    return Response(
        stream_with_context(generator),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/api/ai/playground", methods=["POST"])
def api_ai_playground():
    if not ai_service.is_configured:
        return jsonify({"error": "OPENAI_API_KEY is not configured on the server."}), 400

    payload = _json_object()
    if payload is None:
        return NOT_AN_OBJECT
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return jsonify({"error": "Prompt is required."}), 400

    messages = []
    system_prompt = payload.get("system_prompt")
    if system_prompt:
        messages.append(ChatMessage(role="system", content=system_prompt))
    messages.append(ChatMessage(role="user", content=prompt))

    try:
        result = ai_service.complete(
            messages=messages,
            model=payload.get("model"),
            temperature=payload.get("temperature"),
            category="playground",
            json_mode=bool(payload.get("json_mode")),
        )
    except AIServiceError as exc:
        return jsonify({"error": str(exc)}), 502

    return jsonify(
        {
            "text": result.text,
            "model": result.model,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "total_tokens": result.prompt_tokens + result.completion_tokens,
            "response_time_ms": result.response_time_ms,
        }
    )


@app.route("/api/ai/models")
def api_ai_models():
    return jsonify({"models": ai_service.available_models(), "configured": ai_service.is_configured})


# ---------------------------------------------------------------------------
# Prompts API
# ---------------------------------------------------------------------------
@app.route("/api/prompts", methods=["GET"])
def api_list_prompts():
    return jsonify(dashboard_service.list_prompts())


@app.route("/api/prompts", methods=["POST"])
def api_create_prompt():
    payload = _json_object()
    if payload is None:
        return NOT_AN_OBJECT
    fields, error = _clean_updates(payload, PROMPT_FIELDS)
    if error:
        return jsonify({"error": error}), 400
    if not fields.get("title") or not fields.get("content"):
        return jsonify({"error": "Both title and content are required."}), 400
    prompt = dashboard_service.create_prompt(
        title=fields["title"],
        content=fields["content"],
        category=fields.get("category") or "general",
        favorite=fields.get("favorite", False),
    )
    return jsonify(prompt), 201


@app.route("/api/prompts/<prompt_id>", methods=["PATCH"])
def api_update_prompt(prompt_id: str):
    payload = _json_object()
    if payload is None:
        return NOT_AN_OBJECT
    updates, error = _clean_updates(payload, PROMPT_FIELDS)
    if error:
        return jsonify({"error": error}), 400
    prompt = dashboard_service.update_prompt(prompt_id, **updates)
    if not prompt:
        return jsonify({"error": "Prompt not found."}), 404
    return jsonify(prompt)


@app.route("/api/prompts/<prompt_id>/favorite", methods=["POST"])
def api_toggle_favorite(prompt_id: str):
    prompt = dashboard_service.toggle_favorite(prompt_id)
    if not prompt:
        return jsonify({"error": "Prompt not found."}), 404
    return jsonify(prompt)


@app.route("/api/prompts/<prompt_id>", methods=["DELETE"])
def api_delete_prompt(prompt_id: str):
    ok = dashboard_service.delete_prompt(prompt_id)
    if not ok:
        return jsonify({"error": "Prompt not found."}), 404
    return jsonify({"success": True})


# ---------------------------------------------------------------------------
# Settings API
# ---------------------------------------------------------------------------
@app.route("/api/settings", methods=["GET"])
def api_get_settings():
    return jsonify(dashboard_service.get_settings())


@app.route("/api/settings", methods=["POST"])
def api_update_settings():
    payload = _json_object()
    if payload is None:
        return NOT_AN_OBJECT
    updates, error = _clean_updates(payload, SETTINGS_FIELDS)
    if error:
        return jsonify({"error": error}), 400
    settings = dashboard_service.update_settings(**updates)
    return jsonify(settings)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    logger.info("Starting %s on http://%s:%s", config.app_name, config.host, config.port)
    app.run(host=config.host, port=config.port, debug=config.debug)
