"""Start the mock API once per process, in a background thread, and return its URL.

``build_options`` calls ``ensure_running()`` in mock mode and gives the URL to the Claude
Code CLI as ANTHROPIC_BASE_URL. A thread (not the app's event loop) keeps the mock
independent of whatever is using it: the web app, the CLI, tests or evals.
"""

from __future__ import annotations

import socket
import threading
import time

import uvicorn

from scc.mockllm.server import create_mock_app

_lock = threading.Lock()
_base_url: str | None = None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ensure_running(timeout_s: float = 10.0) -> str:
    """Start the mock server if needed; return its base URL (e.g. http://127.0.0.1:53817)."""
    global _base_url
    with _lock:
        if _base_url:
            return _base_url
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(create_mock_app(), host="127.0.0.1", port=port,
                                               log_level="warning"))  # fmt: skip
        threading.Thread(target=server.run, name="mock-llm", daemon=True).start()
        deadline = time.monotonic() + timeout_s
        while not server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("The mock LLM server did not start.")
            time.sleep(0.02)
        _base_url = f"http://127.0.0.1:{port}"
        return _base_url
