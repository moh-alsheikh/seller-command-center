"""Run the mock API on its own:  uv run python -m scc.mockllm --port 8765

Useful to inspect what the CLI sends (GET /__mock/requests) or to point another tool at it.
"""

import argparse

import uvicorn

from scc.mockllm.server import create_mock_app

parser = argparse.ArgumentParser(description="Mock Anthropic Messages API")
parser.add_argument("--port", type=int, default=8765)
args = parser.parse_args()
uvicorn.run(create_mock_app(), host="127.0.0.1", port=args.port)
