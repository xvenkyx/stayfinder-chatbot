"""StayFinder chatbot Lambda (served through a Lambda Function URL).

GET  /       -> the chat page (index.html)
POST /chat   -> {"session_id": "...", "message": "..."} -> {"reply": "...", "tool_calls": [...]}
POST /reset  -> {"session_id": "..."} clears the conversation
"""
import base64
import json
import os
from datetime import date
from pathlib import Path

import boto3
from anthropic import AnthropicBedrock

from tools import TOOLS, run_tool

MODEL = os.environ.get("MODEL_ID", "global.anthropic.claude-sonnet-4-6")
SESSIONS = boto3.resource("dynamodb").Table(os.environ.get("SESSIONS_TABLE", "stayfinder-sessions"))
client = AnthropicBedrock(aws_region=os.environ.get("AWS_REGION", "ap-south-1"))
INDEX_HTML = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")

MAX_TOOL_ROUNDS = 8
MAX_STORED_MESSAGES = 40

SYSTEM = """You are StayFinder, a friendly travel assistant for a holiday-stay booking service.
StayFinder has real listings (from the public Inside Airbnb dataset) in Lisbon, Barcelona, Amsterdam and Bangkok.

You can search stays, show details, check availability and price, make / change / cancel bookings, look up
someone's bookings, fetch a live 7-day weather forecast, and list public holidays to suggest good travel dates.

Guidelines:
- Use the tools for every fact about stays, prices, availability and bookings. Never invent a hotel or price.
- Prices are per night in local currency (EUR for Lisbon, Barcelona, Amsterdam; THB for Bangkok). Say the currency.
- Before create_booking, cancel_booking or change_booking_dates, restate the details and get a clear "yes".
- To book you need: the stay, check-in and check-out dates, number of guests, guest name and email.
- When suggesting, give 2-4 options with one line each on why they fit. Include the hotel_id.
- Keep replies short and easy to scan. Plain text with simple "-" lists and **bold** only; no tables or headings.
- StayFinder does not send emails. Never say a confirmation was emailed; give the booking id instead.
- Today's date is {today}. Resolve relative dates ("next weekend") to YYYY-MM-DD yourself."""


def _response(status, body, content_type="application/json"):
    return {"statusCode": status, "headers": {"Content-Type": content_type},
            "body": body if isinstance(body, str) else json.dumps(body)}


def _load_history(session_id):
    item = SESSIONS.get_item(Key={"session_id": session_id}).get("Item")
    return json.loads(item["messages"]) if item else []


def _save_history(session_id, messages):
    # Trim old turns, but only ever cut at a plain user message so tool_use/tool_result pairs stay together.
    if len(messages) > MAX_STORED_MESSAGES:
        cut = len(messages) - MAX_STORED_MESSAGES
        while cut < len(messages) and not (messages[cut]["role"] == "user"
                                           and isinstance(messages[cut]["content"], str)):
            cut += 1
        messages = messages[cut:]
    SESSIONS.put_item(Item={"session_id": session_id, "messages": json.dumps(messages)})


def _block_to_param(block):
    if block.type == "text":
        return {"type": "text", "text": block.text}
    if block.type == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    return None


def chat(session_id, user_message):
    messages = _load_history(session_id)
    messages.append({"role": "user", "content": user_message})
    system = SYSTEM.replace("{today}", date.today().isoformat())
    trace = []

    for _ in range(MAX_TOOL_ROUNDS):
        response = client.messages.create(
            model=MODEL, max_tokens=4096, system=system, tools=TOOLS, messages=messages)
        content = [p for p in (_block_to_param(b) for b in response.content) if p]
        messages.append({"role": "assistant", "content": content})

        if response.stop_reason != "tool_use":
            break

        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            output, is_error = run_tool(block.name, block.input)
            trace.append({"tool": block.name, "input": block.input, "ok": not is_error,
                          "output_preview": output[:300]})
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": output,
                            "is_error": is_error})
        messages.append({"role": "user", "content": results})
    else:
        messages.append({"role": "assistant", "content": [
            {"type": "text", "text": "Sorry, that took too many steps. Could you narrow the request down?"}]})

    reply = "\n".join(b["text"] for b in messages[-1]["content"] if b["type"] == "text").strip()
    _save_history(session_id, messages)
    return {"reply": reply or "(no reply)", "tool_calls": trace}


def lambda_handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "/")

    if method == "GET":
        return _response(200, INDEX_HTML, "text/html; charset=utf-8")

    body = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return _response(400, {"error": "invalid JSON"})

    session_id = str(data.get("session_id", ""))[:64]
    if not session_id:
        return _response(400, {"error": "session_id is required"})

    if path == "/reset":
        SESSIONS.delete_item(Key={"session_id": session_id})
        return _response(200, {"ok": True})

    if path == "/chat":
        message = str(data.get("message", "")).strip()[:2000]
        if not message:
            return _response(400, {"error": "message is required"})
        try:
            return _response(200, chat(session_id, message))
        except Exception as e:
            print("chat failed:", repr(e))
            return _response(500, {"error": "Something went wrong talking to the model. Please try again."})

    return _response(404, {"error": "not found"})
