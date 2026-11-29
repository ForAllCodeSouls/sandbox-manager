"""In-memory ring buffer of recent log lines, exposed to the web console.

Why: when a request blows up in production the only useful artifact is the
traceback, and it lives in `docker logs`. Piping the last N lines straight into
the page (with a copy button) saves the operator from SSH-ing in to grab it.
"""

from __future__ import annotations

import logging
from collections import deque
from typing import Deque, List

MAX_LINES = 2000

_buffer: Deque[str] = deque(maxlen=MAX_LINES)
_installed = False


class RingBufferHandler(logging.Handler):
    """Append every record (formatted, one line each) to the shared deque."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception:  # never let logging break the app
            line = f"{record.levelname} {record.getMessage()}"
        _buffer.append(line)


def install(level: int = logging.INFO) -> None:
    """Attach the handler to the root logger and to uvicorn's own loggers."""
    global _installed
    if _installed:
        return
    handler = RingBufferHandler()
    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    logging.getLogger().addHandler(handler)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).addHandler(handler)
    _installed = True


def tail(lines: int = 300) -> List[str]:
    lines = max(1, min(int(lines), MAX_LINES))
    return list(_buffer)[-lines:]
