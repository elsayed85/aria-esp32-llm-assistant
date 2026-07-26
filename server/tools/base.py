"""Tool registry — one place that holds every LLM tool as a self-contained unit
(definition + description + handler) and one dispatcher.

Replaces the three scattered dispatchers that existed before (dashboard._run_tool,
agent_tools.run_tool, dashboard._run_device_tool). Tool groups register themselves:
  - server.tools.info  : keyless web tools (weather / time / holidays / trains)
  - server.tools.web   : web_search (Anthropic server tool — no local handler)
  - the device / music / scheduler / speech tools register from the app (dashboard),
    where the board + event-loop state their handlers need actually lives.

Contract for handlers: they run **synchronously on the _claude worker thread** and
return a plain string (the tool_result content). Any event-loop work must be marshalled
via the app's helpers (asyncio.run_coroutine_threadsafe / MAIN_LOOP), as before.
"""
from dataclasses import dataclass
from typing import Callable, Optional


@dataclass
class Tool:
    name: str
    schema: dict                          # Anthropic tool block: definition + description
    handler: Optional[Callable] = None    # (inp: dict) -> str ; None for server tools
    kind: str = "client"                  # "client" (we run it) | "server" (Anthropic runs it)
    available: Optional[Callable] = None  # () -> bool gate for optional deps; None = always
    offline_msg: str = "That isn't available right now."


_REGISTRY = {}


def register(tool):
    """Add (or replace) a tool. Returns it, so it reads well inline."""
    _REGISTRY[tool.name] = tool
    return tool


def all_tools():
    return list(_REGISTRY.values())


def schemas():
    """The tool list handed to Claude — availability-gated so optional tools (e.g.
    add_to_library when yt-dlp is missing) simply aren't offered."""
    return [t.schema for t in _REGISTRY.values() if t.available is None or t.available()]


def dispatch(name, inp):
    """Route a Claude tool call to its handler and return the tool_result string."""
    t = _REGISTRY.get(name)
    if t is None or t.kind == "server" or t.handler is None:
        return "Unknown tool."     # server tools (web_search) return inline via pause_turn
    if t.available is not None and not t.available():
        return t.offline_msg
    return t.handler(inp or {})


__all__ = ["Tool", "register", "all_tools", "schemas", "dispatch"]
