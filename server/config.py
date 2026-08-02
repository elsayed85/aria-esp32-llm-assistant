"""Configuration — the single source of truth for every tunable.

Leaf module: imports only stdlib + pydantic + yaml (nothing from this project),
so it can be imported from anywhere without an import cycle. On import it:

  1. loads ``.env`` into the environment (secrets + a few overrides; never YAML),
  2. reads ``config/server.yaml`` (how the brain behaves) and
     ``config/device.yaml`` (the board + the shared device<->server contract),
  3. builds the SYSTEM prompt from ``prompts/system.txt`` + the one home identity,
  4. validates everything into typed models,

then exposes the result as the module-level ``cfg``. Edit the YAML/prompt files to
change behaviour — no code changes needed. Secrets (API keys, WiFi password) stay
in ``.env`` / ``wifi_config.py`` and are never modelled here.
"""
import os

import yaml
from pydantic import BaseModel

from .paths import CONFIG_DIR, ENV_FILE, PROMPTS_DIR


def _load_env():
    """Mirror the classic KEY=VALUE .env loader; setdefault so real env wins."""
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()   # keys must be present before the OpenAI/Anthropic clients are built


# ---------------- typed models ----------------
class Home(BaseModel):
    label: str            # "Springfield, Germany" — spoken / holiday label
    city: str             # "Springfield" — short name for the live-clock line
    country: str          # "DE" — web-search locality
    lat: float
    lon: float
    tz: str               # IANA zone, e.g. "Europe/Berlin"
    region: str           # ISO subdivision code, e.g. "DE-BY" (regional holidays)
    region_name: str      # human name, e.g. "Bavaria" (web-search locality)
    station: str          # default train station


class Models(BaseModel):
    llm: str
    llm_max_tokens: int
    tool_rounds: int
    history_turns: int = 20      # conversation turns kept; bounds cost/latency growth
    stt: str
    stt_language: str
    tts: str
    tts_voice: str
    gemini_live: str
    gemini_tts: str
    gemini_tts_voice: str


class Timing(BaseModel):
    status_poll: float
    rtc_every: int
    call_max_empties: int
    btn_swallow: float
    alert_pings: int
    alert_gap: int
    web_search_max_uses: int


class VoiceLines(BaseModel):
    default_delivery: str
    connect_line: str
    disconnect_line: str


class Network(BaseModel):
    host: str
    port: int


class Server(BaseModel):
    network: Network
    owner: str = "friend"   # what Aria calls you; templated into the system prompt
    home: Home
    models: Models
    timing: Timing
    voice: VoiceLines
    debug: bool = False


class Wifi(BaseModel):
    connect_timeout_s: int
    reconnect_backoff_start_s: float
    reconnect_backoff_max_s: float
    watchdog_timeout_s: int


class Device(BaseModel):
    board_ip: str
    board_port: int
    nudge_port: int = 8889   # where WE listen for the board's "a button was pressed" nudges
    fs: int               # sample rate; 16-bit mono PCM everywhere
    hold_ms: int          # K2 tap-vs-hold threshold on the device
    wifi: Wifi


class Config(BaseModel):
    server: Server
    device: Device
    system_prompt: str


# ---------------- load ----------------
def _yaml(name):
    path = CONFIG_DIR / name
    if not path.exists():
        # server.yaml holds the home identity, so it's gitignored and absent on a
        # fresh clone. Say what to copy rather than dying on a bare FileNotFoundError.
        example = path.with_suffix(".example.yaml")
        hint = ("\n  cp config/%s config/%s" % (example.name, name)
                if example.exists() else "")
        raise SystemExit("missing config/%s — copy the template first:%s" % (name, hint))
    return yaml.safe_load(path.read_text()) or {}


def _truthy(v):
    return str(v).lower() in ("1", "true", "yes", "on")


def load():
    s = _yaml("server.yaml")
    d = _yaml("device.yaml")

    # Env overrides (env wins over YAML for these documented knobs).
    m = s.setdefault("models", {})
    if os.environ.get("BOARD_VOICE"):       m["tts_voice"] = os.environ["BOARD_VOICE"]
    if os.environ.get("GEMINI_LIVE_MODEL"): m["gemini_live"] = os.environ["GEMINI_LIVE_MODEL"]
    if os.environ.get("GEMINI_TTS_MODEL"):  m["gemini_tts"] = os.environ["GEMINI_TTS_MODEL"]
    if os.environ.get("GEMINI_TTS_VOICE"):  m["gemini_tts_voice"] = os.environ["GEMINI_TTS_VOICE"]
    if "ARIA_DEBUG" in os.environ:          s["debug"] = _truthy(os.environ["ARIA_DEBUG"])

    server = Server(**s)

    tmpl = (PROMPTS_DIR / "system.txt").read_text().strip()
    system_prompt = tmpl.format(owner=server.owner,
                                home_label=server.home.label,
                                home_station=server.home.station)

    config = Config(server=server, device=Device(**d), system_prompt=system_prompt)

    # Bridge the resolved model ids back to the env vars the (still env-driven)
    # Gemini modules read, so config/server.yaml is the single source for them too.
    os.environ.setdefault("GEMINI_LIVE_MODEL", config.server.models.gemini_live)
    os.environ.setdefault("GEMINI_TTS_MODEL", config.server.models.gemini_tts)
    os.environ.setdefault("GEMINI_TTS_VOICE", config.server.models.gemini_tts_voice)
    return config


cfg = load()

__all__ = ["cfg", "Config", "load"]
