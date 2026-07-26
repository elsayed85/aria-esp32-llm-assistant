"""Anghami + OSN+ SDK client — search the catalog, acquire a music stream, and
play it on the ESP32 board.

This is the CLI PROBE described in docs/ANGHAMI.md. Its job is to de-risk the
whole feature with one real run:
    1. OAuth 2.0 + PKCE login (one time; tokens cached + auto-refreshed).
    2. Search the catalog for a song.
    3. Acquire a stream and PRINT `drmScheme` + `manifestUrl` — the make-or-break.
    4. If (and only if) the stream is DRM-free, transcode with ffmpeg to 16 kHz
       mono PCM and stream it to the board via boardctl.play_wav().

Nothing here works until you have an OAuth client_id from Anghami (the public
developer portal is not live yet — see docs/ANGHAMI.md). Put credentials in
/Users/you/iot/.env:

    ANGHAMI_CLIENT_ID=...            # required (from the Anghami dev portal / partnership)
    ANGHAMI_REDIRECT_URI=http://127.0.0.1:8765/callback   # must match what you registered
    ANGHAMI_API_KEY=ang_live_...     # optional; lets `search` work without OAuth

Usage:
    ./.venv/bin/python anghami.py auth              # log in once (opens a browser)
    ./.venv/bin/python anghami.py search "fairouz"  # find songs, print ids
    ./.venv/bin/python anghami.py acquire <song_id> # acquire + inspect drmScheme (no playback)
    ./.venv/bin/python anghami.py play "fairouz"    # search top hit -> acquire -> play on board
"""
import base64
import hashlib
import json
import os
import secrets as _secrets
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

BASE = "https://sdk.anghami.com/v1"
HERE = Path(__file__).parent
TOKENS_PATH = HERE / "anghami_tokens.json"


# ---------------------------------------------------------------------------
# config (.env is the same file assistant.py / dashboard.py read)
# ---------------------------------------------------------------------------
def _load_env():
    env = HERE / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


_load_env()
CLIENT_ID = os.environ.get("ANGHAMI_CLIENT_ID", "")
REDIRECT_URI = os.environ.get("ANGHAMI_REDIRECT_URI", "http://127.0.0.1:8765/callback")
API_KEY = os.environ.get("ANGHAMI_API_KEY", "")


# ---------------------------------------------------------------------------
# tiny HTTP helper (stdlib, matches agent_tools.py style)
# ---------------------------------------------------------------------------
def _request(method, url, headers=None, body=None):
    data = None
    headers = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw}


# ---------------------------------------------------------------------------
# OAuth 2.0 + PKCE
# ---------------------------------------------------------------------------
def _b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _pkce():
    verifier = _b64url(_secrets.token_bytes(64))            # 43-128 url-safe chars
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


class _CallbackHandler(BaseHTTPRequestHandler):
    result = {}

    def do_GET(self):
        q = urllib.parse.urlparse(self.path).query
        _CallbackHandler.result = dict(urllib.parse.parse_qsl(q))
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<h2>Anghami login complete.</h2>You can close this tab.")

    def log_message(self, *a):
        pass


def login():
    """Run the PKCE authorization-code flow; persist tokens to anghami_tokens.json."""
    if not CLIENT_ID:
        sys.exit("ANGHAMI_CLIENT_ID is not set — add it to .env (see docs/ANGHAMI.md).")
    verifier, challenge = _pkce()
    state = _secrets.token_urlsafe(16)
    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "read stream",            # urlencode -> read+stream
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    auth_url = f"{BASE}/auth/authorize?" + urllib.parse.urlencode(params)

    parsed = urllib.parse.urlparse(REDIRECT_URI)
    host, port = parsed.hostname or "127.0.0.1", parsed.port or 8765
    httpd = HTTPServer((host, port), _CallbackHandler)

    print("Opening browser to authorize... if it doesn't open, visit:\n" + auth_url)
    webbrowser.open(auth_url)
    httpd.handle_request()          # blocks until the redirect hits us
    res = _CallbackHandler.result
    if res.get("state") != state:
        sys.exit("state mismatch — possible CSRF, aborting.")
    if "code" not in res:
        sys.exit("no authorization code returned: %s" % res)

    status, tok = _request("POST", f"{BASE}/auth/token", body={
        "grant_type": "authorization_code",
        "code": res["code"],
        "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID,
        "code_verifier": verifier,
    })
    if status != 200:
        sys.exit(f"token exchange failed ({status}): {tok}")
    TOKENS_PATH.write_text(json.dumps(tok, indent=2))
    print(f"Logged in. scopes={tok.get('scope')} — tokens cached in {TOKENS_PATH.name}")
    return tok


def _refresh(refresh_token):
    status, tok = _request("POST", f"{BASE}/auth/token/refresh", body={
        "refresh_token": refresh_token,
        "client_id": CLIENT_ID,
    })
    if status != 200:
        return None
    # refresh tokens may rotate — keep whatever came back, fall back to the old one
    tok.setdefault("refresh_token", refresh_token)
    TOKENS_PATH.write_text(json.dumps(tok, indent=2))
    return tok


def access_token():
    """Return a usable access token, refreshing or prompting login as needed."""
    if not TOKENS_PATH.exists():
        return login().get("access_token")
    tok = json.loads(TOKENS_PATH.read_text())
    # We can't cheaply verify expiry offline; try the token, refresh on 401 at call sites.
    return tok.get("access_token")


def _auth_headers(need_stream=False):
    """Bearer for user-scoped calls; x-api-key is only acceptable for read-only catalog."""
    tok = access_token()
    if tok:
        return {"Authorization": f"Bearer {tok}"}
    if API_KEY and not need_stream:
        return {"x-api-key": API_KEY}
    sys.exit("no credentials — run `python anghami.py auth` (streaming always needs OAuth).")


def _authed(method, url, need_stream=False, body=None):
    """Call an authed endpoint; on 401 refresh once and retry."""
    headers = _auth_headers(need_stream)
    status, data = _request(method, url, headers=headers, body=body)
    if status == 401 and TOKENS_PATH.exists():
        tok = json.loads(TOKENS_PATH.read_text())
        if tok.get("refresh_token") and _refresh(tok["refresh_token"]):
            status, data = _request(method, url, headers=_auth_headers(need_stream), body=body)
    return status, data


# ---------------------------------------------------------------------------
# catalog + streaming
# ---------------------------------------------------------------------------
def search(query, kind="song", page_size=10):
    """Full-text search. Returns the raw results list (song shape varies by gateway)."""
    qs = urllib.parse.urlencode({"q": query, "types": kind, "page_size": page_size})
    status, data = _authed("GET", f"{BASE}/discovery/search?{qs}")
    if status != 200:
        sys.exit(f"search failed ({status}): {data}")
    return data.get("results", [])


def _song_id(result):
    """Pull the song id out of a search result, tolerating camel/snake/nested shapes."""
    for path in (("songId", "value"), ("song_id", "value"), ("content", "songId", "value")):
        node = result
        for k in path:
            node = node.get(k) if isinstance(node, dict) else None
            if node is None:
                break
        if isinstance(node, str):
            return node
    return None


def _title(result):
    return result.get("title") or result.get("content", {}).get("title") or "(untitled)"


def acquire(song_id, quality="AUDIO_QUALITY_HIGH"):
    """Acquire a stream. THIS IS THE BILLABLE EVENT. Returns the `stream` object."""
    status, data = _authed(
        "POST", f"{BASE}/streaming/music", need_stream=True,
        body={"songId": {"value": song_id}, "maxQuality": quality},
    )
    if status != 200:
        sys.exit(f"acquire failed ({status}): {data}")
    return data.get("stream", data)


def _get(stream, *keys):
    """First present key (camel or snake), else None."""
    for k in keys:
        if k in stream:
            return stream[k]
    return None


def describe_stream(stream):
    scheme = _get(stream, "drmScheme", "drm_scheme") or "DRM_SCHEME_UNSPECIFIED"
    url = _get(stream, "manifestUrl", "manifest_url")
    expires = _get(stream, "expiresInSeconds", "expires_in_seconds")
    quals = _get(stream, "availableQualities", "available_qualities") or []
    clear = scheme in ("DRM_SCHEME_UNSPECIFIED", "", None)
    print("  drmScheme :", scheme, "  <-- CLEAR, playable" if clear else "  <-- DRM-PROTECTED, cannot play here")
    print("  manifest  :", url)
    print("  expires_s :", expires)
    if quals:
        print("  qualities :", ", ".join(
            f"{q.get('label','?')}({q.get('bitrateKbps') or q.get('bitrate_kbps','?')}k {q.get('codec','?')})"
            for q in quals))
    return clear, url


# ---------------------------------------------------------------------------
# playback on the board (reuses the tested boardctl streaming path)
# ---------------------------------------------------------------------------
def stream_to_board(manifest_url):
    """ffmpeg: HLS/DASH manifest -> 16 kHz mono 16-bit WAV -> boardctl.play_wav."""
    if not _have_ffmpeg():
        sys.exit("ffmpeg not found — install with `brew install ffmpeg`.")
    import boardctl
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        out = tf.name
    print("  transcoding with ffmpeg ...")
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", manifest_url,
         "-ac", "1", "-ar", str(boardctl.FS), "-c:a", "pcm_s16le", out],
        check=True,
    )
    print(f"  streaming to board {boardctl.HOST}:{boardctl.PORT} ...")
    boardctl.play_wav(out)
    os.unlink(out)
    print("  done.")


def _have_ffmpeg():
    try:
        subprocess.run(["ffmpeg", "-version"], capture_output=True, check=True)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _cmd_search(query):
    for r in search(query):
        print(f"  {_song_id(r)}\t{_title(r)}\t{r.get('subtitle','')}")


def _cmd_acquire(song_id):
    print(f"acquiring {song_id} (billable) ...")
    describe_stream(acquire(song_id))


def _cmd_play(query):
    results = search(query)
    if not results:
        sys.exit("no results.")
    top = results[0]
    sid = _song_id(top)
    print(f"top hit: {_title(top)}  [{sid}]")
    print("acquiring (billable) ...")
    clear, url = describe_stream(acquire(sid))
    if not clear:
        sys.exit("stream is DRM-protected — a raw-PCM pipeline can't decrypt it. Stopping.")
    if not url:
        sys.exit("no manifest URL in response.")
    stream_to_board(url)


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    cmd, rest = sys.argv[1], sys.argv[2:]
    if cmd == "auth":
        login()
    elif cmd == "search" and rest:
        _cmd_search(" ".join(rest))
    elif cmd == "acquire" and rest:
        _cmd_acquire(rest[0])
    elif cmd == "play" and rest:
        _cmd_play(" ".join(rest))
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
