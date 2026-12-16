"""Send a message and images to several Discord channels with your user token."""
import base64
import ctypes
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

API = "https://discord.com/api/v10"
INVITE = "https://discord.gg/automsg"
# In the .exe, __file__ is a temp folder: saves go next to the .exe itself.
FOLDER = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
CHANNELS = FOLDER / "channels.json"
PRESETS = FOLDER / "presets"
SCHEDULES = FOLDER / "schedules.json"
ASSETS = Path(__file__).resolve().parent / "assets"
# Discord's limits for one message; assets/page.html has the same ones.
MAX_TEXT, MAX_IMAGES, MAX_IMAGE, MAX_TOTAL = 2000, 10, 20 * 1024 * 1024, 24 * 1024 * 1024  # 25 MB with the text
MAX_BODY = 40 * 1024 * 1024  # a full message, in base64 for presets
# Random pause between two messages, so the rhythm isn't robotic.
PAUSE_MIN, PAUSE_MAX = 0.8, 2.5
ERRORS = {
    401: "Token refused",
    403: "Not allowed here",
    404: "Channel not found",
    413: "Image too big",
}
ADMIN, VIEW, SEND, ATTACH, THREAD_SEND = 1 << 3, 1 << 10, 1 << 11, 1 << 15, 1 << 38

# --- Safety switch -----------------------------------------------------------
# Sending is disabled to protect the account. The whole app still works: token
# check, channels, preview, presets, schedules. Only the final API call that
# posts a message is replaced by a fake error. Set SEND_OFF to False (at your
# own risk) to re-enable real Discord messages.
SEND_OFF = True
SEND_OFF_ERROR = "Error: couldn't send message successfully"
# -----------------------------------------------------------------------------

# Paste here the X-Super-Properties header from a real Discord desktop client:
#   DevTools > Network > send a message > POST /messages > request headers > X-Super-Properties.
# It is a long base64 JSON. Without it, Discord flags the token as a bot faster.
# Leave empty to skip the header (still works, less stealthy).
SUPER_PROPERTIES = ""


def discord(token, path, body=None, content_type=None):
    """GET, or POST when there is a body. Returns (error, data); data only for a GET."""
    headers = {
        "Authorization": token,  # user token: no "Bot " prefix
        # Same UA family as the official desktop client.
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) discord/1.0.9175 Chrome/130.0.6723.191 Electron/33.2.1 Safari/537.36",
        "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
        "X-Discord-Locale": "fr",
        "X-Discord-Timezone": "Europe/Paris",
    }
    if SUPER_PROPERTIES:
        headers["X-Super-Properties"] = SUPER_PROPERTIES
    if content_type:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(API + path, data=body, headers=headers)
    for _ in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as reply:
                return None, json.load(reply) if body is None else None
        except urllib.error.HTTPError as error:
            if error.code != 429:
                return ERRORS.get(error.code, f"Discord error {error.code}"), None
            wait = float(error.headers.get("Retry-After", 5))
            if wait > 60:  # slow mode can ask for hours
                return f"Slow mode, wait {round(wait / 60)} min", None
            time.sleep(wait)
        except OSError:
            return "No reply from Discord" if body is None else "No reply, look at the channel", None
    return "Discord is busy, try later", None


pace = threading.Lock()
last_message = -PAUSE_MAX


def send_message(token, channel, body, content_type):
    """Every message goes through here, so Send and the schedules share the same pause."""
    if SEND_OFF:
        return SEND_OFF_ERROR
    global last_message
    with pace:
        delay = random.uniform(PAUSE_MIN, PAUSE_MAX)
        time.sleep(max(0, last_message + delay - time.monotonic()))
        try:
            return discord(token, f"/channels/{channel}/messages", body, content_type)[0]
        finally:
            last_message = time.monotonic()


def permissions(guild, overwrites, roles, member, bot):
    """Unused now that check_channel doesn't probe guilds. Kept for the test."""
    mine = {guild, *member["roles"]}
    total = 0
    for role in roles:
        if role["id"] in mine:
            total |= int(role["permissions"])
    if total & ADMIN:
        return -1  # every bit set
    for group in ({guild}, set(member["roles"]), {bot}):
        allow = deny = 0
        for rule in overwrites:
            if rule["id"] in group:
                allow |= int(rule["allow"])
                deny |= int(rule["deny"])
        total = total & ~deny | allow
    return total


def check(token, channel, with_images):
    """Returns (error, channel name, owner). Without a channel, checks only the token."""
    error, me = discord(token, "/users/@me")
    if error:
        return error, None, None
    picture = f"avatars/{me['id']}/{me['avatar']}" if me.get("avatar") else f"embed/avatars/{(int(me['id']) >> 22) % 6}"
    owner = {"name": me["username"], "avatar": f"https://cdn.discordapp.com/{picture}.png"}
    if not channel:
        return None, None, owner
    return *check_channel(token, channel, me), owner


def check_channel(token, channel, me):
    """Only checks the channel kind. No /guilds/.../members or /roles probing:
    a real user never calls those endpoints, and Discord flags them as a bot."""
    error, info = discord(token, f"/channels/{channel}")
    if error:
        return error, None
    name = info.get("name")
    if info["type"] in (4, 14, 15, 16):  # category, directory, forum, media
        return "Can't post in this kind of channel", name
    return None, name


def preset_file(name):
    """The file of a preset, or None. The name can't hold a dot or a slash."""
    if re.fullmatch(r"\w[\w -]{0,39}", name):
        return PRESETS / f"preset-{name}.json"


def read_preset(name):
    """A preset that can be sent, or ValueError with the reason."""
    file = preset_file(name)
    if not file or not file.exists():
        raise ValueError("Preset not found")
    preset = json.loads(file.read_text("utf-8"))
    if not preset["channels"]:
        raise ValueError("This preset has no channel")
    if not preset["text"].strip() and not preset["images"]:
        raise ValueError("This preset has no message")
    if len(preset["text"].strip()) > MAX_TEXT:
        raise ValueError("The message of this preset is too long")
    sizes = [len(image["data"]) * 3 // 4 for image in preset["images"]]  # base64 is 4/3 of the file
    if len(sizes) > MAX_IMAGES or max(sizes, default=0) > MAX_IMAGE + 100 or sum(sizes) > MAX_TOTAL + 1000:
        raise ValueError("This preset has too many images or too big ones")
    return preset


def multipart(text, images):
    """The body the page builds with FormData, for a preset. Returns (body, content type)."""
    edge = uuid.uuid4().hex
    parts = [("payload_json", "application/json", json.dumps({"content": text}).encode())]
    for i, image in enumerate(images):
        kind, data = re.fullmatch(r"data:image/(png|jpeg|gif|webp);base64,(.*)", image["data"], re.DOTALL).groups()
        parts.append((f'files[{i}]"; filename="image{i + 1}.{kind}', f"image/{kind}", base64.b64decode(data)))
    body = b"".join(
        f'--{edge}\r\nContent-Disposition: form-data; name="{name}"\r\nContent-Type: {kind}\r\n\r\n'.encode() + data + b"\r\n"
        for name, kind, data in parts)
    return body + f"--{edge}--\r\n".encode(), f"multipart/form-data; boundary={edge}"


def send_preset(token, name):
    """Returns (all sent, what happened)."""
    try:
        preset = read_preset(name)
        body, kind = multipart(preset["text"].strip(), preset["images"])
    except (OSError, ValueError, KeyError, AttributeError) as error:
        return False, str(error)
    problems = []
    for channel in preset["channels"]:
        error = "Wrong channel"
        if re.fullmatch(r"\d{17,20}", channel["id"], re.ASCII):
            error = send_message(token, channel["id"], body, kind)
        if error == ERRORS[401]:
            return False, error
        if error:
            problems.append(f"{channel.get('name') or channel['id']}: {error}")
    total = len(preset["channels"])
    return not problems, f"Sent {total - len(problems)}/{total}" + (f". {problems[0]}" if problems else "")


# Schedules live here and not in the page: a browser slows down the timers of a minimized window.
LATE = 300  # seconds; older than that (app closed, PC asleep) is skipped, not sent in a burst
lock = threading.RLock()
live = {"token": "", "schedules": []}


def next_run(mode, value, now):
    """When to send next. ValueError if the choice is wrong."""
    if mode == "every":
        if not 5 <= int(value) <= 7 * 24 * 60:
            raise ValueError("Pick between 5 minutes and 7 days")
        return now + int(value) * 60
    if mode == "daily":
        run = datetime.combine(datetime.fromtimestamp(now), datetime.strptime(value, "%H:%M").time())
        if run.timestamp() <= now:
            run += timedelta(days=1)
        return run.timestamp()
    if mode == "once":
        run = datetime.strptime(value, "%Y-%m-%dT%H:%M").timestamp()
        if run <= now:
            raise ValueError("This time is already past")
        return run
    raise ValueError("Unknown choice")


def save_schedules():
    new = SCHEDULES.with_suffix(".tmp")
    new.write_text(json.dumps(live["schedules"], ensure_ascii=False, indent=1), "utf-8")
    new.replace(SCHEDULES)


def edit_schedule(key, change, now):
    with lock:
        for s in live["schedules"]:
            if s["id"] == key:
                if change == "delete":
                    live["schedules"].remove(s)
                elif s["on"]:
                    s["on"] = False
                else:
                    s["next"] = next_run(s["mode"], s["value"], now)
                    s["on"] = True
                return save_schedules()
    raise ValueError("Schedule not found")


def tick(now):
    """Sends every schedule that is due."""
    with lock:
        due = [(s, now - s["next"] > LATE) for s in live["schedules"] if s["on"] and s["next"] <= now]
        for s, _ in due:  # moved before sending: a crash can skip a message but never send it twice
            if s["mode"] == "once":
                s["on"] = False
            while s["on"] and s["next"] <= now:
                s["next"] = next_run(s["mode"], s["value"], s["next"])
        if due:
            save_schedules()
        token = live["token"]
    for s, late in due:
        if late:
            ok, text = False, "Missed: the app was closed or the PC asleep"
        elif not token:
            ok, text = False, "Not sent: no valid token"
        else:
            ok, text = send_preset(token, s["preset"])
        with lock:
            s.update(ok=ok, last=text, at=now)
            save_schedules()


def run_schedules():
    while True:
        try:
            tick(time.time())
        except OSError:
            pass  # the disk refused a save; try again at the next second
        time.sleep(1)


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body, kind="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def local(self):
        # Blocks other websites that would try to talk to this app.
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def preset(self):
        """The file for /presets/<name>, or None."""
        if self.path.startswith("/presets/"):
            return preset_file(unquote(self.path.removeprefix("/presets/")))

    def do_GET(self):
        if not self.local():
            return self.reply(404, "{}")
        try:
            if self.path == "/":
                page = (ASSETS / "page.html").read_text("utf-8")
                self.reply(200, page.replace("{{INVITE}}", INVITE), "text/html")
            elif self.path in ("/logo.webp", "/banner.webp"):
                self.reply(200, (ASSETS / self.path[1:]).read_bytes(), "image/webp")
            elif self.path == "/channels":
                self.reply(200, CHANNELS.read_bytes() if CHANNELS.exists() else "[]")
            elif self.path == "/presets":
                names = [p.stem.removeprefix("preset-") for p in PRESETS.glob("preset-*.json")]
                self.reply(200, json.dumps(sorted(names, key=str.lower)))
            elif self.path == "/schedules":
                with lock:
                    self.reply(200, json.dumps({"token": bool(live["token"]), "list": live["schedules"]}))
            elif self.preset():
                self.reply(200, self.preset().read_bytes())
            else:
                self.reply(404, json.dumps({"error": "Not found"}))
        except OSError as error:
            self.reply(500, json.dumps({"error": str(error)}))

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        # Another website can't set X-Local without permission, so it is blocked.
        if not self.local() or "X-Local" not in self.headers or size > MAX_BODY:
            self.close_connection = True
            return self.reply(403, json.dumps({"error": "Refused"}))
        body = self.rfile.read(size)
        token, channel = self.headers.get("X-Token", ""), self.headers.get("X-Channel", "")
        result = {}
        schedule = re.fullmatch(r"/schedules/(\w+)", self.path)
        try:
            if channel and not re.fullmatch(r"\d{17,20}", channel, re.ASCII):
                result["error"] = "Wrong channel"
            elif self.path == "/send" and channel:
                result["error"] = send_message(token, channel, body, self.headers["Content-Type"])
            elif self.path == "/check":
                result["error"], result["name"], result["bot"] = check(token, channel, self.headers.get("X-Images"))
                if result["bot"]:
                    live["token"] = token  # in memory only, for the schedules
            elif self.path == "/forget":
                live["token"] = ""
            elif self.path == "/schedules":
                s = json.loads(body)
                read_preset(s["preset"])
                new = {"id": uuid.uuid4().hex, "preset": s["preset"], "mode": s["mode"], "value": s["value"],
                       "on": True, "next": next_run(s["mode"], s["value"], time.time())}
                with lock:
                    live["schedules"].append(new)
                    save_schedules()
            elif schedule:
                edit_schedule(schedule[1], "delete" if self.command == "DELETE" else "toggle", time.time())
            elif self.path == "/channels":
                CHANNELS.write_bytes(body)
            elif self.path == "/discord":
                subprocess.run("clip", input=INVITE.encode(), creationflags=subprocess.CREATE_NO_WINDOW)
                webbrowser.open(INVITE)
            elif self.preset() and self.command == "DELETE":
                name = self.preset().stem.removeprefix("preset-").lower()
                with lock:
                    if any(s["preset"].lower() == name for s in live["schedules"]):
                        raise ValueError("A schedule uses this preset. Delete the schedule first.")
                    self.preset().unlink()
            elif self.preset() and "X-Rename" in self.headers:
                new = preset_file(unquote(self.headers["X-Rename"]))
                if not new:
                    raise ValueError("Wrong name")
                old, name = (f.stem.removeprefix("preset-") for f in (self.preset(), new))
                with lock:
                    self.preset().rename(new)  # on Windows this never replaces another file
                    for s in live["schedules"]:
                        if s["preset"].lower() == old.lower():
                            s["preset"] = name
                    save_schedules()
            elif self.preset():
                PRESETS.mkdir(exist_ok=True)
                self.preset().write_bytes(body)
            else:
                result["error"] = "Not found"
        except FileExistsError:
            result["error"] = "This name is already used."
        except (OSError, ValueError, KeyError) as error:
            result["error"] = str(error)
        self.reply(200, json.dumps(result))

    do_DELETE = do_POST

    def log_message(self, *args):
        pass


def main():
    # Two open copies would send every schedule twice.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW(None, False, "AutoMsg-one-copy")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        return ctypes.windll.user32.MessageBoxW(0, "AutoMsg is already open.", "AutoMsg", 0)
    if SCHEDULES.exists():
        live["schedules"] = json.loads(SCHEDULES.read_text("utf-8"))
    threading.Thread(target=run_schedules, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    for name in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
        for root in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            browser = Path(os.environ.get(root, ""), name)
            if not browser.exists():
                continue
            start = time.monotonic()
            # Empty throwaway profile: a real window, and the browser keeps nothing.
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
                subprocess.run([browser, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1180,920",
                                "--no-first-run", "--no-default-browser-check", "--disable-background-mode",
                                "--disable-search-engine-choice-screen"])
            # shortcut: closed in under 3 s = broken browser, try the next one
            if time.monotonic() - start > 3:
                return
    webbrowser.open(url)
    ctypes.windll.user32.MessageBoxW(0, "Opened in your browser.\nClick OK to close the app.", "AutoMsg", 0)


if __name__ == "__main__":
    main()