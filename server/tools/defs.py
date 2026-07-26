"""Tool definitions (Anthropic tool schemas) for the device + music tools, plus the
mood-light colour palette. Kept in the tools package so all tool metadata lives in one
place; the handlers (which need the app's board + runtime state) register these from
server/app.py via the tool registry."""

SEARCH_MUSIC_TOOL = {
    "name": "search_music_library",
    "description": ("Search the speaker's local music library and list what's available. Give a "
                    "`query` — a song title, artist, or any keyword; partial and misspelled is fine "
                    "— to find matching songs, or omit it to list the whole library. Returns the "
                    "exact song names, which you then pass to play_music. Use this whenever the user "
                    "asks what music or songs are available, or before playing when you're not sure "
                    "the requested song is on the device."),
    "input_schema": {"type": "object",
                     "properties": {"query": {"type": "string",
                        "description": "Title, artist, or keyword to search. Optional — omit to list all songs."}},
                     "required": []},
}
PLAY_MUSIC_TOOL = {
    "name": "play_music",
    "description": ("Play one specific song from the speaker's local music library. Pass the song "
                    "name in `track` (matched loosely against titles/filenames); omit `track` to just "
                    "play something. If you're not sure the song is on the device, call "
                    "search_music_library first to get exact names. The device plays one thing at a "
                    "time; if it's busy or offline you'll be told. On a miss you get the list of "
                    "available tracks, so you can offer those instead."),
    "input_schema": {"type": "object",
                     "properties": {"track": {"type": "string",
                                              "description": "Song name to play (optional)."}},
                     "required": []},
}
PLAY_PLAYLIST_TOOL = {
    "name": "play_playlist",
    "description": ("Queue several songs from the local library and play them back to back. Use for "
                    "'play all my music', 'shuffle everything', or 'play everything by <artist>'. "
                    "`filter` is an artist or keyword to pick songs (omit for the whole library); set "
                    "`shuffle` true for random order. Adds to the current queue if music is playing."),
    "input_schema": {"type": "object",
                     "properties": {
                         "filter": {"type": "string",
                                    "description": "Artist or keyword to select songs. Optional — omit for all."},
                         "shuffle": {"type": "boolean", "description": "Play in random order."}},
                     "required": []},
}
MUSIC_CONTROL_TOOL = {
    "name": "music_control",
    "description": ("Control music already playing on the speaker: skip to the next track, go to the "
                    "previous one, pause, resume, stop it entirely, toggle shuffle, or toggle 'repeat' "
                    "(continuous play — keep music going vs. stop after the queue). Use for 'next', "
                    "'skip', 'pause the music', 'resume', 'stop', 'shuffle', or 'keep playing'/'stop after this'."),
    "input_schema": {"type": "object",
                     "properties": {"action": {"type": "string",
                        "enum": ["next", "previous", "pause", "resume", "stop", "shuffle", "repeat"]}},
                     "required": ["action"]},
}
ADD_MUSIC_TOOL = {
    "name": "add_to_library",
    "description": ("Download a song from the internet into the device's local music library so it "
                    "can be played. Give the title and artist in `query`. Use this when the user asks "
                    "to add or download a song that search_music_library couldn't find. It takes a few "
                    "seconds; once done, play it with play_music."),
    "input_schema": {"type": "object",
                     "properties": {"query": {"type": "string",
                        "description": "Song and artist to fetch, e.g. 'Amr Diab Tamally Maak'."}},
                     "required": ["query"]},
}


# Named colours for the mood-light tool. Needs firmware v3 (MOOD/MOODOFF/BRIGHT) on
# the board — the current firmware's idle animation overwrites a plain LED within 40ms.
COLORS = {
    "off": (0, 0, 0), "white": (255, 255, 255), "warm": (255, 140, 40),
    "candle": (255, 110, 20), "red": (255, 0, 0), "orange": (255, 90, 0),
    "amber": (255, 160, 0), "yellow": (255, 210, 0), "lime": (160, 220, 0),
    "green": (0, 220, 60), "mint": (120, 240, 170), "cyan": (0, 200, 200),
    "teal": (0, 160, 150), "blue": (0, 90, 255), "sky": (60, 170, 255),
    "purple": (150, 40, 255), "violet": (140, 90, 250), "magenta": (240, 0, 200),
    "pink": (255, 90, 170),
}


DEVICE_TOOLS = [
    {"name": "set_light",
     "description": "Set the physical device's mood light to a colour (e.g. warm, blue, red, "
                    "pink, green), 'off', or 'rainbow' for the default rotating animation. "
                    "Optionally also set brightness 0-100.",
     "input_schema": {"type": "object", "properties": {
         "color": {"type": "string", "description": "Colour name, 'off', or 'rainbow'."},
         "brightness": {"type": "integer", "description": "Optional ring brightness 0-100."}},
         "required": ["color"]}},
    {"name": "set_brightness",
     "description": "Set the device's LED ring brightness, 0 (off) to 100 (full).",
     "input_schema": {"type": "object",
                      "properties": {"level": {"type": "integer"}}, "required": ["level"]}},
    {"name": "set_volume",
     "description": "Set the device's speaker volume, 0 to 100.",
     "input_schema": {"type": "object",
                      "properties": {"level": {"type": "integer"}}, "required": ["level"]}},
    {"name": "chime",
     "description": "Play a short chime/beep on the device.",
     "input_schema": {"type": "object", "properties": {
         "style": {"type": "string", "enum": ["ding", "success", "alert", "alarm"]}},
         "required": []}},
    {"name": "speak_text",
     "description": "Speak a phrase out loud on the device in ANY language using a natural Gemini "
                    "voice — Arabic, German, French, Japanese, and more. Provide 'text' already "
                    "written in the target language (you do the translating; the voice just reads "
                    "it). Use this whenever the user asks you to say, speak, or pronounce something "
                    "in another language, or wants it in a different voice. It plays right after "
                    "your spoken reply.",
     "input_schema": {"type": "object", "properties": {
         "text": {"type": "string", "description": "Exact words to speak, in the target language."},
         "voice": {"type": "string", "description": "Optional Gemini voice: Kore, Puck, Charon, "
                   "Zephyr, Aoede, Fenrir, Leda, Orus, Callirrhoe."},
         "style": {"type": "string", "description": "Optional delivery note, e.g. 'cheerful', "
                   "'slow and clear'."}},
         "required": ["text"]}},
    {"name": "set_timer",
     "description": "Start a countdown timer; the device beeps and announces it when done.",
     "input_schema": {"type": "object", "properties": {
         "minutes": {"type": "integer"}, "seconds": {"type": "integer"},
         "label": {"type": "string", "description": "Optional name, e.g. 'pasta'."}},
         "required": []}},
    {"name": "set_alarm",
     "description": "Set an alarm for a clock time today or tomorrow; the device alerts then.",
     "input_schema": {"type": "object", "properties": {
         "at": {"type": "string", "description": "Time like '07:30' or '6:45 pm'."},
         "label": {"type": "string"}}, "required": ["at"]}},
    {"name": "set_reminder",
     "description": "Set a spoken reminder, either in N minutes or at a clock time.",
     "input_schema": {"type": "object", "properties": {
         "text": {"type": "string", "description": "What to remind about."},
         "in_minutes": {"type": "integer"},
         "at": {"type": "string", "description": "Time like '18:00'."}},
         "required": ["text"]}},
    {"name": "list_alerts",
     "description": "List the pending timers, alarms, and reminders.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "cancel_alert",
     "description": "Cancel a timer/alarm/reminder by its number or label, or 'all'.",
     "input_schema": {"type": "object",
                      "properties": {"which": {"type": "string"}}, "required": ["which"]}},
    {"name": "end_call",
     "description": "End the current hands-free call and hang up. Use this when the user asks "
                    "to hang up, end the call, stop, or says goodbye — AND proactively, on your "
                    "own, when the conversation has clearly wrapped up and there is nothing more "
                    "to discuss (e.g. after a closing 'thanks, that's all' or once the task is "
                    "done). Keep your spoken reply a short, natural sign-off; the device plays it "
                    "and then hangs up. Only works during an active call; harmless otherwise.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
]
