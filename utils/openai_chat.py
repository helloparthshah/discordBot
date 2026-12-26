"""One-off questions to OpenAI, for the voice assistant."""
import logging
import os

import requests

_log = logging.getLogger(__name__)

URL = "https://api.openai.com/v1/responses"
DEFAULT_MODEL = "gpt-6-luna"  # their lowest latency model; OPENAI_MODEL overrides it
# Kept open between questions, which saves setting up a connection each time
_session = requests.Session()
TIMEOUT = (4, 15)  # seconds to connect, then to answer


class OpenAIError(Exception):
    """No answer. The message is fit to be read out."""


def ask(instructions: str, question: str) -> str:
    """Blocking: call it from a worker thread. Needs OPENAI_API_KEY in .env."""
    key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if not key:
        raise OpenAIError("I can't answer questions until an OpenAI key is set up.")
    try:
        response = _session.post(
            URL, headers={"Authorization": f"Bearer {key}"}, timeout=TIMEOUT,
            json={
                "model": os.getenv("OPENAI_MODEL") or DEFAULT_MODEL,
                "instructions": instructions,
                "input": question,
                "reasoning": {"effort": "none"},  # someone is waiting to hear it
                "max_output_tokens": 300,
                "store": False,
            })
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        # The type only: never the request, which says what was asked
        _log.error("OpenAI request failed: %s", type(exc).__name__)
        raise OpenAIError("Sorry, I can't reach OpenAI right now.") from None
    if response.status_code != 200:
        error = data.get("error") if isinstance(data, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        _log.error("OpenAI refused a request: %s %s", response.status_code, code)
        raise OpenAIError("Sorry, OpenAI wouldn't answer that request.")
    return "".join(part.get("text", "")
                   for item in data.get("output", []) if item.get("type") == "message"
                   for part in item.get("content", []) if part.get("type") == "output_text")
