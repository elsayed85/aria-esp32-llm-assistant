"""web_search — Anthropic's native server-side tool.

It runs on Anthropic's side and the results come back inline (the Brain loop resends on
``pause_turn``), so there is no local handler: this class exists to carry the schema, and
the registry refuses to dispatch it.
"""
from .base import ServerTool

VERSION = "web_search_20260209"


class WebSearchTool(ServerTool):
    """Search locality comes from the home config, so "what's on nearby" means here.

    ``allowed_callers: ["direct"]`` lets fast models (Haiku) use it.
    """

    name = "web_search"
    family = "web"

    def __init__(self, city, region, country, tz, max_uses):
        self.schema = {"type": VERSION,
                       "name": self.name,
                       "max_uses": max_uses,
                       "allowed_callers": ["direct"],
                       "user_location": {"type": "approximate", "city": city,
                                         "region": region, "country": country,
                                         "timezone": tz}}


__all__ = ["WebSearchTool", "VERSION"]
