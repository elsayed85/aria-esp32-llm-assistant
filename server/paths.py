"""Repo-root anchor.

Every file-relative path (`.env`, `config/`, `prompts/`, `music/`, `alerts.json`,
the web UI) is resolved from ``ROOT`` so modules can move into subpackages without
their ``Path(__file__).parent`` silently pointing one directory too deep.
"""
from pathlib import Path

# server/paths.py -> server/ -> repo root
ROOT = Path(__file__).resolve().parent.parent

CONFIG_DIR = ROOT / "config"
PROMPTS_DIR = ROOT / "prompts"
MUSIC_DIR = ROOT / "music"
ASSETS_DIR = ROOT / "assets"
WEB_DIR = ROOT / "web"
ALERTS_FILE = ROOT / "alerts.json"
ENV_FILE = ROOT / ".env"

__all__ = ["ROOT", "CONFIG_DIR", "PROMPTS_DIR", "MUSIC_DIR", "ASSETS_DIR",
           "WEB_DIR", "ALERTS_FILE", "ENV_FILE"]
