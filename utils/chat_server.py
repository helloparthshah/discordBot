"""The LLM server behind /chat and the voice assistant."""
import os

import requests

DEFAULT_URL = "http://10.0.0.40:5678/webhook/aa1cd686-c3a6-41b7-b274-b9fce73b40fa"
CONNECT_TIMEOUT = 4


class ChatError(Exception):
    """The server couldn't be reached, or said something went wrong."""


def ask(prompt: str, server: int, user: str, timeout: float = 120) -> str:
    """Blocking: call it from a worker thread.

    CHAT_SERVER_URL in .env overrides the address.
    """
    url = os.getenv("CHAT_SERVER_URL") or DEFAULT_URL
    try:
        response = requests.post(
            url, json={"prompt": prompt, "server": server, "user": user},
            timeout=(CONNECT_TIMEOUT, timeout))
        data = response.json() if response.status_code == 200 else None
    except (requests.RequestException, ValueError) as exc:
        raise ChatError("Unable to connect to the LLM server") from exc
    if not isinstance(data, dict):
        raise ChatError("Unable to connect to the LLM server")
    if data.get("error"):
        raise ChatError(str(data["error"]))
    return data.get("response") or ""
