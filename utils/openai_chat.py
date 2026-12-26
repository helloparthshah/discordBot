"""One-off questions to OpenAI, for the voice assistant."""
import json
import logging
import os
from typing import NamedTuple

import requests

_log = logging.getLogger(__name__)

URL = "https://api.openai.com/v1/responses"
DEFAULT_MODEL = "gpt-6-luna"  # their lowest latency model; OPENAI_MODEL overrides it
# Kept open between questions, which saves setting up a connection each time
_session = requests.Session()
TIMEOUT = (4, 15)  # seconds to connect, then to answer


# OpenAI does the searching. About a cent each, and it adds a few seconds.
WEB_SEARCH = {"type": "web_search", "search_context_size": "low"}
MAX_SEARCHES = 2  # for one question


class Answer(NamedTuple):
    text: str  # without its citations
    calls: list[tuple[str, dict]]  # calls to our tools as (name, arguments)
    sources: list[tuple[str, str]]  # web pages it cites as (title, url)


class OpenAIError(Exception):
    """No answer. The message is fit to be read out."""


def record(description: str, **fields: dict) -> dict:
    """The JSON schema of an object. Every field is always sent, so an optional
    one needs "null" among its types."""
    return {"type": "object", "description": description, "properties": fields,
            "required": list(fields), "additionalProperties": False}


def tool(name: str, description: str, **parameters: dict) -> dict:
    """A function the model may call."""
    return {"type": "function", "name": name, "description": description,
            "strict": True, "parameters": record(description, **parameters)}


def _read(output: list[dict]) -> Answer:
    text, calls, sources = "", [], {}
    for item in output:
        if item.get("type") == "function_call":
            calls.append((item["name"], json.loads(item["arguments"])))
        elif item.get("type") == "message":
            for part in item.get("content", []):
                if part.get("type") != "output_text":
                    continue
                piece = part["text"]
                cited = [note for note in part.get("annotations", [])
                         if note.get("type") == "url_citation"]
                for note in cited:
                    sources.setdefault(note["url"], note.get("title") or note["url"])
                # From the end, so the positions before it stay right
                for note in sorted(cited, key=lambda note: -note["start_index"]):
                    piece = piece[:note["start_index"]] + piece[note["end_index"]:]
                text += piece
    return Answer(text, calls, [(title, url) for url, title in sources.items()])


def ask(instructions: str, question: str, tools: list[dict] = ()) -> Answer:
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
                "tools": list(tools),
                "max_tool_calls": MAX_SEARCHES,  # only counts OpenAI's own tools
                # Someone is waiting to hear it, but with none at all it picks the
                # wrong tool now and then. This adds about 0.1s.
                "reasoning": {"effort": "low"},
                "max_output_tokens": 800,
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
    try:
        return _read(data.get("output", []))
    except (ValueError, KeyError):  # a tool call cut off part way
        _log.error("OpenAI sent a reply that couldn't be read")
        raise OpenAIError("Sorry, I didn't get that.") from None
