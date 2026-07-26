"""Tool registry package. Importing it self-registers the decoupled tool groups
(info, web); the device/music/scheduler/speech tools register from the app where
their board + event-loop state lives. Re-exports the registry API.
"""
from .base import Tool, all_tools, dispatch, register, schemas
from . import info   # noqa: F401  registers weather / time / holidays / trains
from . import web    # noqa: F401  registers web_search

__all__ = ["Tool", "register", "all_tools", "schemas", "dispatch"]
