"""Tests the app against a fake Discord. Run: python test_discord_send.py"""
import base64
import email
import http.client
import json
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from pathlib import Path
from urllib.parse import quote

d = SourceFileLoader("discord_send", str(Path(__file__).with_name("discord_send.pyw"))).load_module()
d.SEND_OFF = False  # test the real send path
A, B, C, LOCKED, NOPICS, FORUM, THREAD, DM = (str(n) * 18 for n in range(1, 9))
GUILD, USER, ROLE = "9" * 18, "10" * 9, "11" * 9
BASIC = d.VIEW | d.SEND
got, limited, opened = [], [], []


def chan(kind=0, rules=(), **more):
    return {"type": kind, "name": "chan", "guild_id": GUILD, "permission_overwrites": list(rules), **more}


def rule(who, allow=0, deny=0):
    return {"id": who, "allow": str(allow), "deny": str(deny)}


ANSWERS = {
    "/users/@me": {"id": USER, "username": "myuser"},
    f"/guilds/{GUILD}/members/{USER}": {"roles": [ROLE]},
    f"/guilds/{GUILD}/roles": [
        {"id": GUILD, "permissions": str(BASIC)},
        {"id": ROLE, "permissions": str(d.ATTACH)},
        {"id": "0", "permissions": str(d.ADMIN)},  # not a role of the user
    ],
    f"/channels/{A}": chan(),
    f"/channels/{C}": chan(0, [rule(GUILD, deny=d.SEND), rule(ROLE, allow=d.SEND)]),
    f"/channels/{LOCKED}": chan(0, [rule(GUILD, deny=d.SEND)]),
    f"/channels/{NOPICS}": chan(0, [rule(USER, deny=d.ATTACH)]),
    f"/channels/{FORUM}": chan(15),
    f"/channels/{THREAD}": chan(11, parent_id=A),
    f"/channels/{DM}": {"type": 1},
}


class FakeDiscord(BaseHTTPRequestHandler):
    def answer(self, status, data=None, wait="0.1"):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Retry-After", wait)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # User token: no "Bot " prefix.
        if self.headers["Authorization"] != "good":
            return self.answer(401)
        self.answer(200 if self.path in ANSWERS else 404, ANSWERS.get(self.path))

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        channel = self.path.split("/")[2]
        if self.headers["Authorization"] != "good":
            return self.answer(401)
        if channel == B:
            return self.answer(403)
        if channel == LOCKED:
            return self.answer(429, wait="7200")  # slow mode
        if channel == C and not limited:
            limited.append(1)
            return self.answer(429)
        got.append((channel, self.headers["Content-Type"], body))
        self.answer(200)

    def log_message(self, *args):
        pass


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_port


def call(method, path, body=None, **headers):
    conn = http.client.HTTPConnection("127.0.0.1", app)
    conn.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
    reply = conn.getresponse()
    return reply.status, reply.read().decode()


def post(path, channel="", token="good", images=""):
    return json.loads(call("POST", path, b"body", X_Local="1", X_Token=token, X_Channel=channel, X_Images=images,
                           Content_Type="multipart/x")[1])


d.API = f"http://127.0.0.1:{serve(FakeDiscord)}"
d.webbrowser.open = opened.append
d.subprocess.run = lambda command, **options: opened.append((command, options["input"]))
app = serve(d.Handler)
d.PAUSE = 0

assert post("/send", A)["error"] is None
assert post("/send", B)["error"] == d.ERRORS[403]
assert post("/send", C)["error"] is None  # Discord said "wait" once
assert post("/send", A, "bad")["error"] == d.ERRORS[401]
assert post("/send", LOCKED)["error"] == "Slow mode, wait 120 min"
assert post("/send", "../users/1")["error"] == "Wrong channel"
assert got == [(A, "multipart/x", b"body"), (C, "multipart/x", b"body")]

d.PAUSE = 0.3
start = time.monotonic()
both = [threading.Thread(target=post, args=("/send", A)) for _ in range(3)]  # at the same time, like a schedule during a Send
for t in both:
    t.start()
for t in both:
    t.join()
assert 0.9 <= time.monotonic() - start < 2 and len(got) == 5
d.PAUSE = 0

USER_INFO = {"name": "myuser", "avatar": f"https://cdn.discordapp.com/embed/avatars/{(int(USER) >> 22) % 6}.png"}
assert post("/check") == {"error": None, "name": None, "bot": USER_INFO}
assert post("/check", LOCKED)["bot"] == USER_INFO and d.live["token"] == "good"
ANSWERS["/users/@me"]["avatar"] = "a_12"
USER_INFO["avatar"] = f"https://cdn.discordapp.com/avatars/{USER}/a_12.png"
assert post("/check", token="bad")["error"] == d.ERRORS[401]
assert post("/check", A, images="1") == {"error": None, "name": "chan", "bot": USER_INFO}
# check_channel no longer probes guilds/permissions: every channel type that
# can receive a message passes, and the send reports the real error if any.
assert post("/check", C)["error"] is None
assert post("/check", LOCKED)["error"] is None
assert post("/check", NOPICS)["error"] is None
assert post("/check", NOPICS, images="1")["error"] is None
assert post("/check", FORUM)["error"] == "Can't post in this kind of channel"
assert post("/check", THREAD)["error"] is None
assert post("/check", DM)["error"] is None
assert post("/check", B)["error"] == d.ERRORS[404]
# permissions() is kept (unused by the app) for the test.
admin = [{"id": GUILD, "permissions": str(d.ADMIN)}]
assert d.permissions(GUILD, [rule(GUILD, deny=BASIC)], admin, {"roles": []}, USER) & d.SEND

folder = tempfile.mkdtemp()
d.CHANNELS, d.PRESETS, d.SCHEDULES = (Path(folder, n) for n in ("channels.json", "presets", "schedules.json"))
assert call("GET", "/channels") == (200, "[]") and call("GET", "/presets") == (200, "[]")
saved = json.dumps([{"id": A, "name": "é"}])
assert call("POST", "/channels", saved.encode(), X_Local="1") == (200, "{}")
assert call("GET", "/channels")[1] == saved
path = "/presets/" + quote("Pub été 1")
assert call("POST", path, b'{"text":"yo"}', X_Local="1") == (200, "{}")
assert json.loads(call("GET", "/presets")[1]) == ["Pub été 1"]
assert call("GET", path) == (200, '{"text":"yo"}')
assert call("DELETE", path)[0] == 403  # another website
assert call("POST", "/presets/Other", b"{}", X_Local="1") == (200, "{}")
assert "already used" in call("POST", path, X_Local="1", X_Rename="Other")[1]
assert "Wrong name" in call("POST", path, X_Local="1", X_Rename="..%2Fx")[1]
assert call("POST", "/presets/Other", X_Local="1", X_Rename="OTHER%202") == (200, "{}")
assert call("POST", "/presets/OTHER%202", X_Local="1", X_Rename="other%202") == (200, "{}")  # only the case
assert json.loads(call("GET", "/presets")[1]) == ["other 2", "Pub été 1"]
assert call("DELETE", "/presets/other%202", X_Local="1") == (200, "{}")
assert call("GET", path) == (200, '{"text":"yo"}')
assert call("DELETE", path, X_Local="1") == (200, "{}")
assert json.loads(call("GET", "/presets")[1]) == []
for bad in ("..%2Fchannels", "a%2Fb", "a.b", ""):
    assert "error" in call("POST", "/presets/" + bad, b"x", X_Local="1")[1], bad
assert call("POST", "/channels", b"[]")[0] == 403
assert call("GET", "/", Host="evil.com")[0] == 404

# --- schedules
now = datetime(2026, 12, 16, 20, 0).timestamp()
MIN, HOUR, DAY = 60, 3600, 86400
assert d.next_run("every", 60, now) == now + HOUR
assert d.next_run("daily", "21:30", now) == now + 90 * MIN
assert d.next_run("daily", "20:00", now) == now + DAY
assert d.next_run("once", "2026-12-16T20:01", now) == now + MIN
for wrong in (("every", 4), ("every", 99999), ("once", "2026-12-16T20:00"), ("daily", "25:00"), ("no", "")):
    try:
        d.next_run(*wrong, now)
        raise SystemExit(f"accepted {wrong}")
    except ValueError:
        pass


def ask(method, path, data=None, **headers):
    return json.loads(call(method, path, json.dumps(data or {}).encode(), X_Local="1", **headers)[1])


def preset(name, channels, text="yo é", images=()):
    ask("POST", "/presets/" + name, {"text": text, "channels": [{"id": c, "name": "n"} for c in channels], "images": list(images)})


png = b"\x89PNG\r\n--fake"
preset("Promo", [A, B], images=[{"name": 'x".png', "data": "data:image/png;base64," + base64.b64encode(png).decode()}])
preset("Empty", [])
tiny = {"name": "x", "data": "data:image/png;base64,AAAA"}
for name, text, images in (("Long", "a" * 2001, []), ("Many", "a", [tiny] * 11),
                           ("Heavy", "a", [{"name": "x", "data": "A" * 12 * 1024 * 1024}] * 3)):
    preset(name, [A], text, images)
    assert "too" in ask("POST", "/schedules", {"preset": name, "mode": "every", "value": 60})["error"]
assert ask("POST", "/schedules", {"preset": "Empty", "mode": "every", "value": 60})["error"] == "This preset has no channel"
assert ask("POST", "/schedules", {"preset": "Ghost", "mode": "every", "value": 60})["error"] == "Preset not found"
assert "5 minutes" in ask("POST", "/schedules", {"preset": "Promo", "mode": "every", "value": 1})["error"]
assert ask("POST", "/schedules", {"preset": "Promo", "mode": "every", "value": 60}) == {}
s = d.live["schedules"][0]
assert ask("GET", "/schedules")["list"] == [s] and json.loads(d.SCHEDULES.read_text("utf-8")) == [s]

assert "schedule uses" in ask("DELETE", "/presets/Promo")["error"]
assert ask("POST", "/presets/Promo", X_Rename="Promo%202") == {} and s["preset"] == "Promo 2"

ask("POST", "/forget")
got.clear()
s["next"] = now
d.tick(now - 1)
assert "last" not in s  # not due yet
d.tick(now)
assert s["last"] == "Not sent: no valid token" and s["next"] == now + HOUR and not got
post("/check")  # a valid token wakes the schedules up
d.tick(now + HOUR)
assert s["last"] == "Sent 1/2. n: Not allowed here" and not s["ok"] and s["next"] == now + 2 * HOUR
(channel, kind, body), = got
form = email.message_from_bytes(b"Content-Type: " + kind.encode() + b"\r\n\r\n" + body).get_payload()
assert channel == A and json.loads(form[0].get_payload(decode=True)) == {"content": "yo é"}
assert form[1].get_filename() == "image1.png" and form[1].get_payload(decode=True) == png
d.tick(now + HOUR)
assert len(got) == 1  # never twice
d.tick(now + 9.5 * HOUR)
assert s["last"].startswith("Missed") and s["next"] == now + 10 * HOUR and len(got) == 1  # no burst
ask("POST", "/schedules/" + s["id"])
assert not s["on"]
d.tick(now + 10 * HOUR)
assert len(got) == 1

s.update(mode="once", value="2026-12-16T20:00", next=now, on=True)
preset("Promo%202", [A])
d.tick(now + 2)
assert s["last"] == "Sent 1/1" and s["ok"] and not s["on"] and len(got) == 2
assert ask("DELETE", "/schedules/" + s["id"]) == {} and d.live["schedules"] == []
assert ask("DELETE", "/schedules/" + s["id"])["error"] == "Schedule not found"
assert ask("DELETE", "/presets/Promo%202") == {}

for image in ("logo.webp", "banner.webp"):
    conn = http.client.HTTPConnection("127.0.0.1", app)
    conn.request("GET", "/" + image)
    assert conn.getresponse().read() == (d.ASSETS / image).read_bytes()
assert call("POST", "/discord", X_Local="1") == (200, "{}")
assert opened == [("clip", b"https://discord.gg/automsg"), "https://discord.gg/automsg"]
print("OK")