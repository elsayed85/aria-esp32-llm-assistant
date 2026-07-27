"""Every tool Claude can call, one class each, and the registry that holds a set of them.

Layout:
  base.py     the Tool contract + ToolRegistry (start here)
  info.py     keyless information tools — weather / time / holidays / trains
  web.py      web_search, which Anthropic runs on its own side
  sources/    the data sources behind info.py: no schemas, no dispatch

Importing this package has no side effects: it defines tools, it doesn't register any. The
app builds the registry it wants (``server/app.py``), which is also how a test gets one
holding nothing but fakes. Tools that need the board or the event loop are constructed with
those collaborators passed in.
"""
from .base import (UNKNOWN_TOOL, FunctionTool, ServerTool, Tool, ToolRegistry,
                   clamp_int, tool_schema)
from .info import HolidaysTool, TimeTool, TrainsTool, WeatherTool, info_tools
from .web import WebSearchTool

__all__ = ["Tool", "ServerTool", "FunctionTool", "ToolRegistry",
           "tool_schema", "clamp_int", "UNKNOWN_TOOL",
           "WeatherTool", "TimeTool", "HolidaysTool", "TrainsTool", "info_tools",
           "WebSearchTool"]
