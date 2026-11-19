"""The fake api.anthropic.com: just enough of the Messages API for the Claude Code CLI.

Checked with a spike against the bundled CLI (2.1.325): with ANTHROPIC_BASE_URL set it sends
only ``POST /v1/messages?beta=true`` with ``stream: true`` and the key from the environment.
Non-streaming requests and ``/v1/messages/count_tokens`` are supported too, just in case.

Streaming replies follow the Messages API event sequence:

    message_start
    content_block_start / content_block_delta / content_block_stop   (per block)
        text blocks     -> delta {"type": "text_delta", "text": ...}
        tool_use blocks -> delta {"type": "input_json_delta", "partial_json": ...}
    message_delta  (stop_reason: "tool_use" if any tool call, else "end_turn")
    message_stop

Usage is reported as zero tokens, so the CLI computes a cost of $0.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Iterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from scc.mockllm.brain import reply, role_of

ZERO_USAGE = {"input_tokens": 0, "output_tokens": 0}


def _message(model: str, content: list[dict], stop_reason: str | None) -> dict:
    return {
        "id": "msg_mock",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": ZERO_USAGE,
    }


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def stream_events(model: str, blocks: list[dict], stop_reason: str) -> Iterator[str]:
    yield _sse("message_start", {"type": "message_start", "message": _message(model, [], None)})
    for i, block in enumerate(blocks):
        if block["type"] == "tool_use":
            start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
            delta = {"type": "input_json_delta",
                     "partial_json": json.dumps(block["input"], ensure_ascii=False)}  # fmt: skip
        else:
            start, delta = (
                {"type": "text", "text": ""},
                {"type": "text_delta", "text": block["text"]},
            )
        yield _sse("content_block_start", {"type": "content_block_start", "index": i,
                                           "content_block": start})  # fmt: skip
        yield _sse("content_block_delta", {"type": "content_block_delta", "index": i,
                                           "delta": delta})  # fmt: skip
        yield _sse("content_block_stop", {"type": "content_block_stop", "index": i})
    yield _sse("message_delta", {"type": "message_delta",
                                 "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                                 "usage": {"output_tokens": 0}})  # fmt: skip
    yield _sse("message_stop", {"type": "message_stop"})


def create_mock_app(history_size: int = 200) -> FastAPI:
    app = FastAPI(title="Mock Anthropic Messages API", docs_url=None, redoc_url=None)
    seen: deque[dict] = deque(maxlen=history_size)  # recent requests, for debugging and tests
    answered: set[str] = set()  # tool results already reacted to (see brain.new_tool_results)

    @app.post("/v1/messages")
    async def messages(request: Request):
        body = await request.json()
        blocks = reply(body, answered)
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        seen.append({
            "role": role_of(body),
            "stream": bool(body.get("stream")),
            "api_key": request.headers.get("x-api-key", ""),
            "reply": [b.get("name") or "text" for b in blocks],
        })  # fmt: skip
        model = body.get("model", "mock")
        if body.get("stream"):
            return StreamingResponse(stream_events(model, blocks, stop),
                                     media_type="text/event-stream")  # fmt: skip
        return JSONResponse(_message(model, blocks, stop))

    @app.post("/v1/messages/count_tokens")
    async def count_tokens(request: Request):
        body = await request.json()
        return {"input_tokens": max(1, len(json.dumps(body)) // 4)}

    @app.get("/__mock/requests")
    def requests_seen() -> list[dict]:
        return list(seen)

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    def not_found(path: str):
        error = {"type": "not_found_error", "message": f"/{path} is not mocked"}
        return JSONResponse({"type": "error", "error": error}, status_code=404)

    return app
