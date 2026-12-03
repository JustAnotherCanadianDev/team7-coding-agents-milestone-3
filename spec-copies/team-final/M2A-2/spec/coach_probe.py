"""Short, local-only user journeys for the budget coach. Leaves only new test records."""
import json
import re
import signal
import socket
import subprocess
from urllib.parse import urlencode
from time import monotonic
from uuid import uuid4

import requests


class CheckFailure(Exception):
    pass


def expect(condition, detail):
    if not condition:
        raise CheckFailure(detail)


def api(method, path, *, node=0, token=None, status=200, timeout=(0.7, 1.3), **kwargs):
    headers = {"Authorization": "Bearer " + token} if token else {}
    r = requests.request(method, f"http://127.0.0.1:{8000 + node}{path}", headers=headers,
                         timeout=timeout, allow_redirects=False, **kwargs)
    expected = (status,) if isinstance(status, int) else status
    expect(r.status_code in expected, f"{method} {path.split('?')[0]} returned {r.status_code}, expected {expected}")
    return r


def in_registration_mode(form_mode, submit_label):
    if form_mode in ("register", "login"):
        return form_mode == "register"
    return bool(re.search(r"register|sign\s*up|create", submit_label, re.I))


def open_general(page, slug):
    """Wait for login to resolve to either the channel list or the workspace chooser."""
    from playwright.sync_api import TimeoutError as BrowserTimeout

    general = page.locator('[data-channel-name="general"]:visible').first
    choice = page.get_by_text(slug, exact=True).and_(page.locator(":visible")).first
    general.or_(choice).first.wait_for(state="visible", timeout=2000)
    if not general.is_visible():
        try:
            choice.click(timeout=1200)
        except BrowserTimeout:
            # Some apps automatically enter the workspace while the choice is being clicked.
            if not general.is_visible():
                raise
    general.click(timeout=2000)


class Journeys:
    def __init__(self):
        self.suffix = uuid4().hex[:10]
        self.token = self.slug = self.cid = self.mid = None
        self.parent_body = "coach message " + self.suffix
        self.reply_body = "coach reply " + self.suffix

    def boot(self):
        for node in range(3):
            value = api("GET", "/api/health", node=node).json()
            expect(value.get("status") == "ok" and type(value.get("node_id")) is int and value["node_id"] == node,
                   f"wrong /api/health response on port {8000 + node}")

    def redis(self):
        # PING also works on a one-command shim. Verify server identity and actual pub/sub delivery.
        info = subprocess.run(["redis-cli", "--raw", "-h", "127.0.0.1", "-p", "6379", "INFO", "server"],
                              capture_output=True, timeout=1.8, text=True)
        expect(info.returncode == 0 and re.search(r"^redis_version:\d+\.", info.stdout, re.M),
               "INFO server did not report a Redis version")
        topic, payload = "course-probe-" + self.suffix, "reply-" + self.suffix
        with socket.create_connection(("127.0.0.1", 6379), timeout=1) as subscriber:
            subscriber.settimeout(1.5)
            with subscriber.makefile("rb") as reader:
                subscriber.sendall(f"SUBSCRIBE {topic}\r\n".encode())
                ack = f"*3\r\n$9\r\nsubscribe\r\n${len(topic)}\r\n{topic}\r\n:1\r\n".encode()
                expect(reader.read(len(ack)) == ack, "subscription was not acknowledged")
                with socket.create_connection(("127.0.0.1", 6379), timeout=1) as publisher:
                    publisher.settimeout(1.5)
                    publisher.sendall(f"PUBLISH {topic} {payload}\r\n".encode())
                    with publisher.makefile("rb") as response:
                        count = response.readline(80).strip()
                    expect(re.fullmatch(rb":[1-9]\d*", count), "PUBLISH reached no subscriber")
                frame = f"*3\r\n$7\r\nmessage\r\n${len(topic)}\r\n{topic}\r\n${len(payload)}\r\n{payload}\r\n".encode()
                expect(reader.read(len(frame)) == frame, "subscriber missed the published message")

    def identity(self):
        creds = {"username": "coach" + self.suffix, "password": "MilestoneTest17"}
        data = api("POST", "/api/auth/register", status=201, json=creds).json()
        self.token = data["token"]
        logged = api("POST", "/api/auth/login", node=1, json=creds).json()
        profile = api("GET", "/api/auth/me", token=logged["token"], node=2).json()
        expect(profile["user"]["id"] == data["user"]["id"], "login did not return the registered user on node 2")

    def channels(self):
        expect(self.token, "requires a working registration")
        self.slug = "probe-" + self.suffix
        root = "/api/workspaces"
        ws = api("POST", root, token=self.token, status=201, json={"name": self.slug, "slug": self.slug}).json()
        self.cid = ws["general_channel"]["id"]
        ch = api("POST", f"{root}/{self.slug}/channels", token=self.token, status=201,
                 json={"name": "probe-room", "topic": "coach test"}).json()["channel"]
        rows = api("GET", f"{root}/{self.slug}", node=1, token=self.token).json()["channels"]
        expect(any(c["id"] == ch["id"] and c.get("topic") == "coach test" for c in rows),
               "channel or topic missing from workspace on another node")

    def messages(self):
        expect(self.cid is not None, "requires workspace creation with general_channel")
        path = f"/api/channels/{self.cid}/messages"
        parent = api("POST", path, token=self.token, status=201, json={"body": self.parent_body}).json()["message"]
        self.mid = parent["id"]
        reply = api("POST", path, token=self.token, node=1, status=201,
                    json={"body": self.reply_body, "parent_id": self.mid}).json()["message"]
        rows = api("GET", f"/api/messages/{self.mid}/replies", node=2, token=self.token).json()["replies"]
        expect(any(r["id"] == reply["id"] and r["parent_id"] == self.mid for r in rows),
               "thread reply did not survive a cross-node read")
        reactions = api("POST", f"/api/messages/{self.mid}/reactions", token=self.token,
                        json={"emoji": "smile"}).json()["reactions"]
        expect(any(r["emoji"] == "smile" and r["count"] == 1 for r in reactions), "unexpected reaction summary")

    def roles(self):
        expect(self.cid is not None, "requires a workspace")
        root = f"/api/workspaces/{self.slug}"
        invite = api("POST", root + "/invitations", token=self.token, status=201,
                     json={"max_uses": 2}).json()["invitation"]
        codes = api("GET", root + "/invitations", node=2, token=self.token).json()["invitations"]
        expect(any(i.get("code") == invite["code"] for i in codes), "invitation missing from the other node")
        updated = api("PATCH", root, token=self.token, json={"join_mode": "invite_only"}).json()["workspace"]
        expect(updated.get("join_mode") == "invite_only", "join mode did not change")

    def files(self):
        expect(self.token, "requires a working registration")
        payload = ("coach-" + self.suffix).encode()
        obj = api("POST", "/api/files", status=201, token=self.token,
                  files={"file": ("probe.txt", payload, "text/plain")}).json()["file"]
        data = api("GET", f"/api/files/{obj['id']}/download", node=2, token=self.token)
        expect(obj.get("size") == len(payload) and obj.get("filename") == "probe.txt",
               "upload metadata has the wrong file size or filename")
        expect(data.content == payload, "downloaded bytes differ from the uploaded file")
        expect(data.headers.get("Content-Type", "").split(";")[0].strip().lower() == "text/plain",
               "download returned the wrong media type")

    def events(self):
        from websockets.sync.client import connect

        expect(self.cid is not None, "requires a workspace")
        url = "ws://127.0.0.1:8002/api/ws?" + urlencode({"token": self.token})
        with connect(url, open_timeout=1, close_timeout=0.3) as ws:
            ws.send(json.dumps({"type": "subscribe", "channel_id": self.cid}))
            ack = json.loads(ws.recv(timeout=1.3))
            expect(ack.get("type") == "subscribed", "missing subscribe acknowledgement")
            api("POST", f"/api/channels/{self.cid}/messages", token=self.token, status=201, json={"body": "coach live"})
            event = json.loads(ws.recv(timeout=1.5))
            expect(event.get("type") == "message.created" and event.get("channel_id") == self.cid
                   and event.get("event_id") == ack["head_event_id"] + 1,
                   "cross-node message did not produce the next durable event")

    def irc(self):
        expect(self.token, "requires a working registration")
        with socket.create_connection(("127.0.0.1", 6667),timeout=0.8) as client:
            client.settimeout(1)
            nick = "c" + self.suffix[:7]
            client.sendall(f"PASS {self.token}\r\nNICK {nick}\r\nUSER {nick} 0 * :Probe\r\nPING :courseprobe\r\n".encode())
            data = b""
            end = monotonic() + 2
            while monotonic() < end and b"PONG" not in data:
                block = client.recv(4096)
                if not block:
                    break
                data += block
            expect(b" 001 " in data and b"PONG" in data and b"courseprobe" in data,
                   "IRC registration or PING response missing")

    def browser(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as browser_tools:
            browser = browser_tools.chromium.launch(executable_path="/usr/bin/chromium", args=["--no-sandbox"], timeout=4500)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.set_default_timeout(1000)
                page.goto("http://127.0.0.1:8000", wait_until="domcontentloaded", timeout=1500)
                submit = page.get_by_test_id("auth-submit")
                submit.wait_for(state="visible")
                form = page.get_by_test_id("auth-form")
                if in_registration_mode(form.get_attribute("data-mode"), submit.inner_text()):
                    page.get_by_test_id("auth-toggle").click()
                expect(self.mid is not None, "browser thread check requires the fixture message")
                for field, value in (("username", "coach" + self.suffix), ("password", "MilestoneTest17")):
                    inputs = form.locator(f'input[name="{field}"]:visible, input[placeholder*="{field}" i]:visible')
                    if not inputs.count():
                        inputs = form.get_by_label(re.compile(field, re.I))
                    inputs.first.fill(value)
                submit.click()
                open_general(page, self.slug)
                parent = page.get_by_test_id("message").filter(has_text=self.parent_body).first
                parent.hover()
                parent.get_by_test_id("open-thread-btn").click()
                panel = page.get_by_test_id("thread-panel")
                panel.wait_for(state="visible")
                # A panel may open before the async replies request completes.
                panel.get_by_text(self.reply_body, exact=False).first.wait_for(state="visible", timeout=2200)
            finally:
                browser.close()


CASES = [
    ("boot", "three distinct healthy HTTP nodes"),
    ("redis", "Redis reports its version and delivers a fresh pub/sub message"),
    ("identity", "register, log in and read the same identity across nodes"),
    ("channels", "create and list a channel with its topic"),
    ("messages", "cross-node thread replies and reaction summaries"),
    ("roles", "invitation listing and owner settings"),
    ("files", "upload metadata and cross-node download agree on bytes and type"),
    ("events", "subscribe and receive the next message event on another node"),
    ("irc", "register and exchange a PING with the IRC gateway"),
    ("browser", "log in and open the seeded reply in the browser thread panel"),
]


class Deadline(BaseException):
    pass


def on_deadline(_signal, _frame):
    raise Deadline()


def main():
    suite = Journeys()
    passed = 0
    signal.signal(signal.SIGALRM, on_deadline)
    signal.alarm(23)
    for index, (name, description) in enumerate(CASES):
        try:
            getattr(suite, name)()
        except Deadline:
            for missing, _ in CASES[index:]:
                print(f"[coach-probe] FAIL {missing}: check deadline reached", flush=True)
            break
        except Exception as error:
            reason = str(error) if isinstance(error, (CheckFailure, KeyError)) else type(error).__name__
            print(f"[coach-probe] FAIL {name}: {description} ({reason})", flush=True)
        else:
            passed += 1
            print(f"[coach-probe] PASS {name}: {description}", flush=True)
    signal.alarm(0)
    print(f"[coach-probe] {passed}/{len(CASES)}", flush=True)
    return int(passed != len(CASES))


if __name__ == "__main__":
    raise SystemExit(main())
