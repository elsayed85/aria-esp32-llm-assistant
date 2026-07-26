"""Keyless information tools: weather, time, holidays, trains.

Thin registration around ``agent_tools`` (which owns the implementations + the home
identity from config). Each tool becomes a discrete registry unit {schema, handler}.
"""
from server import agent_tools

from .base import Tool, register

for _schema in agent_tools.TOOLS:
    _name = _schema["name"]
    register(Tool(name=_name, schema=_schema,
                  handler=(lambda inp, n=_name: agent_tools.run_tool(n, inp))))
