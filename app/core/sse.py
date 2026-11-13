import json


def encode_event(event: dict) -> str:
    """JSON protects token newlines and whitespace from SSE framing."""
    return f"data: {json.dumps(event)}\n\n"
