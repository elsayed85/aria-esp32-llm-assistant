"""Every tool Claude can call, one class each, and the registry that holds a set of them.

Layout:
  base.py     the Tool contract + ToolRegistry (start here)
  info.py     keyless information tools — weather / time / holidays / trains
  web.py      web_search, which Anthropic runs on its own side
  music.py    the local music library and the player
  device.py   the board itself: mood light, per-pixel ring, brightness, volume, chime
  speech.py   speak_text — a Gemini voice clip in any language
  alerts.py   timers, alarms and reminders
  memory.py   remember / recall / forget — facts that outlive the conversation
  call.py     end_call
  sources/    the data sources behind info.py: no schemas, no dispatch

Importing this package has no side effects: it defines tools, it doesn't register any. The
app builds the registry it wants (``server/app.py``), which is also how a test gets one
holding nothing but fakes. Each group has a small factory (``music_tools(library, player,
presence)`` and friends) taking exactly the collaborators that group needs — a tool never
reaches for module state, so every one of them can be run against a stub instead of the
hardware.
"""
from .alerts import (CancelAlertTool, ListAlertsTool, SetAlarmTool, SetReminderTool,
                     SetTimerTool, alert_tools)
from .base import (UNKNOWN_TOOL, FunctionTool, ServerTool, Tool, ToolRegistry,
                   clamp_int, tool_schema)
from .call import EndCallTool
from .device import (ChimeTool, SetBrightnessTool, SetLightTool, SetPixelsTool,
                     SetVolumeTool, device_tools)
from .info import HolidaysTool, TimeTool, TrainsTool, WeatherTool, info_tools
from .memory import ForgetTool, RecallTool, RememberTool, memory_tools
from .music import (AddToLibraryTool, MusicControlTool, PlayMusicTool, PlayPlaylistTool,
                    SearchMusicLibraryTool, music_tools)
from .speech import SpeakTextTool
from .web import WebSearchTool

__all__ = ["Tool", "ServerTool", "FunctionTool", "ToolRegistry",
           "tool_schema", "clamp_int", "UNKNOWN_TOOL",
           "WeatherTool", "TimeTool", "HolidaysTool", "TrainsTool", "info_tools",
           "WebSearchTool",
           "SearchMusicLibraryTool", "PlayMusicTool", "PlayPlaylistTool",
           "MusicControlTool", "AddToLibraryTool", "music_tools",
           "SetLightTool", "SetPixelsTool", "SetBrightnessTool", "SetVolumeTool", "ChimeTool",
           "device_tools",
           "RememberTool", "RecallTool", "ForgetTool", "memory_tools",
           "SpeakTextTool",
           "SetTimerTool", "SetAlarmTool", "SetReminderTool", "ListAlertsTool",
           "CancelAlertTool", "alert_tools",
           "EndCallTool"]
