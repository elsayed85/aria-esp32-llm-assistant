"""web_search — Anthropic's native server-side tool.

It runs on Anthropic's side; results come back inline (the _claude loop handles the
``pause_turn``), so there's no local handler. Search locality comes from the home config.
``allowed_callers: ["direct"]`` lets fast models (Haiku) use it.
"""
from server.config import cfg

from .base import Tool, register

_home = cfg.server.home
WEB_SEARCH_TOOL = {
    "type": "web_search_20260209",
    "name": "web_search",
    "max_uses": cfg.server.timing.web_search_max_uses,
    "allowed_callers": ["direct"],
    "user_location": {"type": "approximate", "city": _home.city,
                      "region": _home.region_name, "country": _home.country,
                      "timezone": _home.tz},
}

register(Tool(name="web_search", schema=WEB_SEARCH_TOOL, kind="server"))
