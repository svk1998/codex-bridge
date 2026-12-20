"""Progress rendering for cbridge. Everything goes to stderr."""

from __future__ import annotations

import ctypes
import os
import sys
from typing import TextIO

STD_ERROR_HANDLE = -12
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004


def enable_vt_mode() -> bool:
    """Turn on ANSI escape handling for the Windows console behind stderr."""
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(STD_ERROR_HANDLE)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING))
    except (AttributeError, OSError):
        return False


class Renderer:
    def __init__(self, stream: TextIO | None = None, verbose: bool = False):
        self.stream = stream or sys.stderr
        self.verbose = verbose
        self.color = (self.stream.isatty() and "NO_COLOR" not in os.environ and enable_vt_mode())

    def _paint(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def line(self, text: str) -> None:
        self.stream.write(text + "\n")
        self.stream.flush()

    def message(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "queued" and (msg.get("position") or 0) > 0:
            self.line(self._paint("2", "waiting for a free slot…"))
        elif kind == "event":
            self.event(msg.get("event") or {})

    def event(self, ev: dict) -> None:
        kind = ev.get("type")
        item = ev.get("item") or {}
        itype = item.get("type")
        if kind == "item.started" and itype == "command_execution":
            self.line(f"▸ $ {item.get('command')}")
        elif kind != "item.completed":
            return
        elif itype == "command_execution":
            code = item.get("exit_code")
            if code == 0:
                self.line(self._paint("32", "  ✓"))
            else:
                self.line(self._paint("31", f"  ✗ exit {code}"))
        elif itype == "file_change":
            for change in item.get("changes") or []:
                self.line(self._paint("33", f"  ✎ {change.get('path')} ({change.get('kind')})"))
        elif itype == "mcp_tool_call":
            self.line(f"  ⚙ {item.get('server')}.{item.get('tool')}")
        elif itype == "web_search":
            self.line(f"  search: {item.get('query')}")
        elif itype == "reasoning" and self.verbose:
            text = (item.get("text") or "").strip()
            if text:
                self.line(self._paint("2", text.splitlines()[0]))
        elif itype == "error":
            self.line(self._paint("31", f"  ! {item.get('message')}"))

    def summary(self, result: dict) -> None:
        usage = result.get("usage") or {}
        parts = [f"session {result.get('session_id') or '-'}"]
        if usage:
            parts.append(f"{usage.get('input_tokens', 0)} in ({usage.get('cached_input_tokens', 0)} "
                         f"cached) / {usage.get('output_tokens', 0)} out tokens")
        parts.append(f"{result.get('duration_s') or 0:.1f}s")
        self.line(self._paint("2", " · ".join(parts)))
