# Local music library

Drop audio files here and Aria can play them on the ESP32 speaker by name —
just say/type **"play &lt;song name&gt;"**.

- The **filename (without extension) is the song name.** `Fairuz - Li Beirut.mp3`
  is matched by "fairuz", "li beirut", "beirut", etc. (loose, case-insensitive).
- Supported formats (decoded on the Mac with `afconvert`): **mp3, m4a, aac, wav,
  aiff, caf, mp4**. For flac/ogg, convert to one of these first (or install
  `ffmpeg` and we can add it as a fallback).
- Files in this folder take priority over `../assets/`. `assets/hip_hop.mp3`
  still shows up in the library as "hip hop".
- No restart needed to add songs — the library is re-scanned on every request.
  (Editing `dashboard.py` itself still needs a dashboard restart.)

Playback path: file → `afconvert` to 16 kHz mono PCM → WiFi stream to the board
(same tested path as before), with the orb beat-reacting to the music.
