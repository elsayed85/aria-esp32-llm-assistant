"""The tools that drive the physical device: mood light, brightness, volume, chime.

All four are one board command and a sentence about what happened, so they share a base
class for the two answers that aren't "done": the board didn't reply (unreachable), or it
replied ``ERR`` — which means it's running firmware older than the one that added the
command, not that anything is broken. Saying those apart is the difference between "deploy
the firmware update" and "check the WiFi".

The mood-light result is also mirrored on the dashboard orb, so the browser shows the colour
the room is actually lit in.
"""
from .base import Tool, clamp_int, tool_schema

OFFLINE = "The device isn't reachable right now."
# What to say when presence already knows the board isn't there, so nothing is attempted.
# Lives here with the rest of the device vocabulary; the music and speech tools use it too.
NO_DEVICE = "The device isn't connected right now, so I can't play it."
NEEDS_FIRMWARE = "That control needs the board firmware update deployed first."
NEEDS_FIRMWARE_LIGHT = "Mood lighting needs the board firmware update deployed first."

# Named colours for the mood-light tool. Needs firmware v3 (MOOD/MOODOFF/BRIGHT) on the
# board — before that, the idle animation overwrote a plain LED within 40ms.
COLORS = {
    "off": (0, 0, 0), "white": (255, 255, 255), "warm": (255, 140, 40),
    "candle": (255, 110, 20), "red": (255, 0, 0), "orange": (255, 90, 0),
    "amber": (255, 160, 0), "yellow": (255, 210, 0), "lime": (160, 220, 0),
    "green": (0, 220, 60), "mint": (120, 240, 170), "cyan": (0, 200, 200),
    "teal": (0, 160, 150), "blue": (0, 90, 255), "sky": (60, 170, 255),
    "purple": (150, 40, 255), "violet": (140, 90, 250), "magenta": (240, 0, 200),
    "pink": (255, 90, 170),
}
#: what to offer when the model invents a colour — the ones people actually ask for
SUGGESTED = ("warm", "white", "red", "orange", "yellow", "green", "cyan", "blue",
             "purple", "pink")
#: every way of saying "stop holding a colour and go back to the idle animation"
RAINBOW = ("rainbow", "auto", "default", "", "animate")

DEFAULT_BRIGHTNESS = 60
DEFAULT_VOLUME = 70


class BoardTool(Tool):
    """Base for the tools that send one command to the board and report the outcome."""

    def __init__(self, presence):
        self.presence = presence

    def command(self, line):
        """Send it; None means the board didn't answer (and presence remembers that)."""
        return self.presence.command(line)

    def report(self, resp, done, needs_firmware=NEEDS_FIRMWARE):
        if resp is None:
            return OFFLINE
        if resp.startswith("ERR"):
            return needs_firmware
        return "Done — %s." % done


class SetLightTool(BoardTool):
    name = "set_light"
    schema = tool_schema(
        "set_light",
        "Set the physical device's mood light to a colour (e.g. warm, blue, red, pink, "
        "green), 'off', or 'rainbow' for the default rotating animation. Optionally also "
        "set brightness 0-100.",
        {"color": {"type": "string", "description": "Colour name, 'off', or 'rainbow'."},
         "brightness": {"type": "integer",
                        "description": "Optional ring brightness 0-100."}},
        required=["color"])

    def __init__(self, presence, bus):
        super().__init__(presence)
        self.bus = bus          # published from the worker thread, hence emit_threadsafe

    def run(self, inp):
        color = (inp.get("color") or "").strip().lower()
        if inp.get("brightness") is not None:
            self.command("BRIGHT %d" % clamp_int(inp.get("brightness"), 0, 100,
                                                 DEFAULT_BRIGHTNESS))
        if color in RAINBOW:
            return self._mood("MOODOFF", None,
                              "the ring is back to the rotating rainbow")
        if color not in COLORS:
            return ("I don't know the colour '%s'. Try %s — or 'rainbow'."
                    % (color, ", ".join(SUGGESTED)))
        rgb = COLORS[color]
        return self._mood("MOOD %d %d %d" % rgb, list(rgb),
                          "the ring is now %s" % color)

    def _mood(self, line, rgb, done):
        """Send a mood command and mirror the result on the dashboard orb/ring."""
        resp = self.command(line)
        if resp is not None and not resp.startswith("ERR"):
            self.bus.emit_threadsafe("mood", rgb=rgb)      # rgb=None -> back to rainbow
        return self.report(resp, done, NEEDS_FIRMWARE_LIGHT)


class SetBrightnessTool(BoardTool):
    name = "set_brightness"
    schema = tool_schema(
        "set_brightness",
        "Set the device's LED ring brightness, 0 (off) to 100 (full).",
        {"level": {"type": "integer"}}, required=["level"])

    def run(self, inp):
        lvl = clamp_int(inp.get("level"), 0, 100, DEFAULT_BRIGHTNESS)
        return self.report(self.command("BRIGHT %d" % lvl),
                           "ring brightness set to %d%%" % lvl)


class SetVolumeTool(BoardTool):
    name = "set_volume"
    schema = tool_schema(
        "set_volume", "Set the device's speaker volume, 0 to 100.",
        {"level": {"type": "integer"}}, required=["level"])

    def run(self, inp):
        lvl = clamp_int(inp.get("level"), 0, 100, DEFAULT_VOLUME)
        # VOL predates the firmware that answers ERR, so there's nothing to report but
        # reachability.
        return ("Speaker volume set to %d%%." % lvl
                if self.command("VOL %d" % lvl) is not None else OFFLINE)


class ChimeTool(BoardTool):
    name = "chime"
    schema = tool_schema(
        "chime", "Play a short chime/beep on the device.",
        {"style": {"type": "string", "enum": ["ding", "success", "alert", "alarm"]}})

    #: (frequency Hz, duration ms) per note
    SEQUENCES = {"ding": [(880, 160)],
                 "success": [(660, 120), (990, 200)],
                 "alert": [(1200, 120), (1200, 140)],
                 "alarm": [(988, 200), (1319, 200), (988, 260)]}
    DEFAULT = "ding"

    def run(self, inp):
        style = (inp.get("style") or self.DEFAULT).lower()
        for hz, ms in self.SEQUENCES.get(style, self.SEQUENCES[self.DEFAULT]):
            if self.command("TONE %d %d" % (hz, ms)) is None:
                return OFFLINE          # stop on the first miss; the board is gone
        return "Played the %s chime." % style


def device_tools(presence, bus):
    """Every board-control tool, ready to register."""
    return [SetLightTool(presence, bus), SetBrightnessTool(presence),
            SetVolumeTool(presence), ChimeTool(presence)]


__all__ = ["BoardTool", "SetLightTool", "SetBrightnessTool", "SetVolumeTool", "ChimeTool",
           "device_tools", "COLORS", "OFFLINE", "NO_DEVICE", "NEEDS_FIRMWARE",
           "NEEDS_FIRMWARE_LIGHT"]
