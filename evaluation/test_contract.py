"""Held-out functional checks for the generated Huddle service."""

import json
import os
import re
import signal
import socket
import subprocess
import time
from contextlib import contextmanager
from urllib.parse import quote, urlencode
from uuid import uuid4

import pytest
import requests
from playwright.sync_api import sync_playwright
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect


def base(node=0):
    return f"http://127.0.0.1:{8000 + node}"


def api(method, path, token=None, data=None, *, node=0, status=200):
    response = requests.request(method, base(node) + path, json=data,
                                headers={"Authorization": f"Bearer {token}"} if token else {},
                                timeout=3, allow_redirects=False)
    assert response.status_code == status, f"{method} {path.split('?')[0]} returned {response.status_code}, expected {status}"
    assert "application/json" in response.headers.get("Content-Type", "").lower()
    result = response.json()
    assert isinstance(result, dict)
    return result


def key():
    return uuid4().hex[:12]


def account():
    credentials = {"username": "u" + key(), "password": "coursecheck1234"}
    result = api("POST", "/api/auth/register", data=credentials, status=201)
    assert result["user"]["username"] == credentials["username"]
    assert isinstance(result["token"], str) and len(result["token"]) >= 16
    return credentials, result["user"]["id"], result["token"]


@pytest.fixture
def workspace():
    credentials, owner, token = account()
    slug = "ws-" + key()
    created = api("POST", "/api/workspaces", token, {"slug": slug, "name": slug}, status=201)
    return {"slug": slug, "owner": owner, "token": token, "username": credentials["username"],
            "workspace": created["workspace"], "channel": created["general_channel"]["id"]}


def messages_path(w):
    return f"/api/channels/{w['channel']}/messages"


def post(w, body, node=0, **fields):
    row = api("POST", messages_path(w), w["token"], {"body": body, **fields}, node=node, status=201)["message"]
    assert row["body"] == body and row["channel_id"] == w["channel"] and row["author_id"] == w["owner"]
    return row


def health(node):
    result = api("GET", "/api/health", node=node)
    assert result.get("status") == "ok"
    assert type(result.get("node_id")) is int and result["node_id"] == node


def websocket(token, node=0):
    url = f"ws://127.0.0.1:{8000 + node}/api/ws?" + urlencode({"token": token})
    return connect(url, open_timeout=3, close_timeout=0.25)


def test_M0_primary_health():
    health(0)


def test_M0_node_identity():
    for node in range(3):
        health(node)


def test_M0_reject_invalid_ws_token():
    # Check the valid route first. A missing WS route also rejects a handshake.
    _, _, token = account()
    with websocket(token):
        pass
    try:
        ws = websocket("invalid-course-evaluation-token")
    except InvalidStatus as error:
        assert 400 <= error.response.status_code < 500
        return
    with ws:
        with pytest.raises(ConnectionClosed) as closed:
            ws.recv(timeout=1)
        assert closed.value.code in (1000, 1008, 4401, 4403)


def test_A_identity_round_trip():
    credentials, user_id, _ = account()
    logged_in = api("POST", "/api/auth/login", data=credentials, node=1)
    assert logged_in["user"]["id"] == user_id
    assert api("GET", "/api/auth/me", logged_in["token"], node=2)["user"]["id"] == user_id


def test_A_workspace_owner_and_general(workspace):
    w = workspace
    assert w["workspace"]["owner_id"] == w["owner"] and w["workspace"]["join_mode"] == "open"
    detail = api("GET", "/api/workspaces/" + w["slug"], w["token"])
    assert detail["workspace"]["id"] == w["workspace"]["id"] and detail["workspace"]["slug"] == w["slug"]
    assert any(ch["id"] == w["channel"] and ch["name"] == "general" for ch in detail["channels"])
    members = api("GET", f"/api/workspaces/{w['slug']}/members", w["token"])["members"]
    assert any(m["user_id"] == w["owner"] and m["role"] == "owner" for m in members)


def test_A_role_change(workspace):
    w = workspace
    _, user_id, token = account()
    api("POST", f"/api/channels/{w['channel']}/join", token, {})
    path = f"/api/workspaces/{w['slug']}/members"
    member = api("PATCH", f"{path}/{user_id}", w["token"], {"role": "admin"})["member"]
    assert member["role"] == "admin" and member["user_id"] == user_id
    assert any(m["user_id"] == user_id and m["role"] == "admin" for m in api("GET", path, w["token"])["members"])


def test_A_invitation(workspace):
    w = workspace
    _, user_id, token = account()
    path = "/api/workspaces/" + w["slug"]
    api("PATCH", path, w["token"], {"join_mode": "invite_only"})
    invitation = api("POST", path + "/invitations", w["token"], {"invited_user_id": user_id}, status=201)["invitation"]
    code = invitation["code"]
    assert code and any(x["code"] == code for x in api("GET", path + "/invitations", w["token"])["invitations"])
    response = requests.post(base() + "/api/invitations/" + quote(str(code), safe="") + "/accept",
                             headers={"Authorization": "Bearer " + token}, json={}, timeout=3, allow_redirects=False)
    assert response.status_code in (200, 201)
    assert any(m["user_id"] == user_id for m in api("GET", path + "/members", w["token"])["members"])


def test_B_create_channel_and_topic(workspace):
    w = workspace
    path = "/api/workspaces/" + w["slug"]
    ch = api("POST", path + "/channels", w["token"], {"name": "notices"}, status=201)["channel"]
    assert ch["name"] == "notices" and ch["workspace_id"] == w["workspace"]["id"]
    changed = api("PATCH", f"/api/channels/{ch['id']}", w["token"], {"topic": "new topic"})["channel"]
    assert changed["topic"] == "new topic"
    assert any(c["id"] == ch["id"] and c["topic"] == "new topic" for c in api("GET", path, w["token"])["channels"])


def test_B_cursor_across_nodes(workspace):
    w = workspace
    expected = [post(w, key())["id"] for _ in range(3)][::-1]
    page = api("GET", messages_path(w) + "?limit=2", w["token"], node=1)
    assert [m["id"] for m in page["messages"]] == expected[:2]
    assert isinstance(page["next_cursor"], str) and page["next_cursor"]
    post(w, "new entry after the first page")
    params = urlencode({"limit": 2, "cursor": page["next_cursor"]})
    next_page = api("GET", messages_path(w) + "?" + params, w["token"], node=2)
    assert [m["id"] for m in next_page["messages"]] == expected[2:] and next_page["next_cursor"] is None


def test_B_thread_replies(workspace):
    w = workspace
    parent = post(w, "thread parent")
    replies = [post(w, key(), parent_id=parent["id"]) for _ in range(2)]
    result = api("GET", f"/api/messages/{parent['id']}/replies", w["token"])["replies"]
    assert [(r["id"], r["parent_id"]) for r in result] == [(r["id"], parent["id"]) for r in replies]
    roots = api("GET", messages_path(w), w["token"])["messages"]
    assert any(r["id"] == parent["id"] and r["reply_count"] == 2 for r in roots)


def test_C_idempotent_reaction(workspace):
    w = workspace
    message = post(w, "react here")
    path = f"/api/messages/{message['id']}/reactions"
    for _ in range(2):
        reactions = api("POST", path, w["token"], {"emoji": "smile"})["reactions"]
        assert [(r["emoji"], r["count"], r["user_ids"]) for r in reactions] == [("smile", 1, [w["owner"]])]
    assert api("DELETE", path + "/smile", w["token"])["reactions"] == []


def test_C_symmetric_dm(workspace):
    w = workspace
    _, user_id, token = account()
    api("POST", f"/api/channels/{w['channel']}/join", token, {})
    one = api("POST", "/api/dms", w["token"], {"user_id": user_id})["channel_id"]
    two = api("POST", "/api/dms", token, {"user_id": w["owner"]})["channel_id"]
    assert one is not None and one == two and one != w["channel"]
    message = api("POST", f"/api/channels/{one}/messages", token, {"body": "direct hello"}, status=201)["message"]
    assert any(m["id"] == message["id"] and m["body"] == "direct hello"
               for m in api("GET", f"/api/channels/{one}/messages", w["token"])["messages"])


def test_C_file_round_trip():
    _, user_id, token = account()
    headers = {"Authorization": "Bearer " + token}
    payload = b"round-trip file\n"
    upload = requests.post(base() + "/api/files", headers=headers,
                           files={"file": ("note.txt", payload, "text/plain")}, timeout=3)
    assert upload.status_code == 201
    file = upload.json()["file"]
    assert file["uploader_id"] == user_id and file["size"] == len(payload) and file["filename"] == "note.txt"
    path = f"/api/files/{file['id']}"
    assert api("GET", path, token)["file"]["id"] == file["id"]
    download = requests.get(base() + path + "/download", headers=headers, timeout=3)
    assert download.status_code == 200 and download.content == payload
    assert download.headers["Content-Type"].split(";")[0] == "text/plain"
    assert "note.txt" in download.headers["Content-Disposition"]


def test_C_profile_round_trip():
    _, user_id, token = account()
    api("PATCH", "/api/users/me", token, {"display_name": "New Display", "timezone": "America/New_York"})
    result = api("GET", f"/api/users/{user_id}", token)["user"]
    assert (result["display_name"], result["timezone"]) == ("New Display", "America/New_York")


def event(ws, kind, channel):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        frame = json.loads(ws.recv(timeout=max(0.01, deadline - time.monotonic())))
        if frame.get("type") == kind and frame.get("channel_id") == channel:
            return frame
    raise AssertionError(f"no {kind} event on subscribed channel")


def test_D_cross_node_fanout_and_replay(workspace):
    w = workspace
    channel = w["channel"]
    with websocket(w["token"], node=2) as ws:
        ws.send(json.dumps({"type": "subscribe", "channel_id": channel}))
        head = event(ws, "subscribed", channel)["head_event_id"]
        assert type(head) is int
        received = []
        for node in (0, 1):
            msg = post(w, key(), node=node)
            update = event(ws, "message.created", channel)
            assert update["message"]["id"] == msg["id"]
            received.append(update["event_id"])
        assert received == [head + 1, head + 2]
    with websocket(w["token"], node=1) as ws:
        ws.send(json.dumps({"type": "resume", "channel_id": channel, "since_event_id": head}))
        replayed = [event(ws, "message.created", channel)["event_id"] for _ in received]
        assert replayed == received
        assert event(ws, "resumed", channel)["head_event_id"] == received[-1]


def test_E_edit_and_delete(workspace):
    w = workspace
    message = post(w, "original")
    path = "/api/messages/" + str(message["id"])
    api("PATCH", path, w["token"], {"body": "edited"})
    listing = api("GET", messages_path(w), w["token"])["messages"]
    assert any(m["id"] == message["id"] and m["body"] == "edited" and m["edited_at"] for m in listing)
    for _ in range(2):
        assert api("DELETE", path, w["token"])["deleted"] is True
    # The assignment accepts either removal or a tombstone. A further edit is 409 in both cases.
    api("PATCH", path, w["token"], {"body": "second edit"}, status=409)


def test_E_irc_registration_and_ping():
    credentials, _, token = account()
    nick = credentials["username"]
    with socket.create_connection(("127.0.0.1", 6667), timeout=3) as client:
        client.settimeout(3)
        client.sendall(f"PASS {token}\r\nNICK {nick}\r\nUSER {nick} 0 * :{nick}\r\n".encode())
        with client.makefile("rb") as reader:
            codes = []
            for _ in range(64):
                line = reader.readline(2048).decode()
                assert line, "IRC closed during registration"
                match = re.search(r"(?:^| )([0-9]{3}) ", line)
                if match:
                    codes.append(match[1])
                if "422" in codes:
                    break
            assert [code for code in codes if code in {"001", "002", "003", "004", "005", "422"}] == ["001", "002", "003", "004", "005", "422"]
            client.sendall(b"PING :eval-echo\r\n")
            for _ in range(20):
                line = reader.readline(2048).decode()
                assert line, "IRC closed before PONG"
                if "PONG" in line and "eval-echo" in line:
                    return
            pytest.fail("expected PONG with original payload")


@contextmanager
def browser_page():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path="/usr/bin/chromium", args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_default_timeout(3500)
            page.goto(base(), wait_until="domcontentloaded", timeout=7000)
            yield page
        finally:
            browser.close()


def test_E_browser_auth_form():
    with browser_page() as page:
        for name in ("auth-form", "auth-submit", "auth-toggle"):
            page.get_by_test_id(name).wait_for(state="visible")
        button = page.get_by_test_id("auth-submit")
        assert button.get_attribute("data-button-role") == "primary"
        colors = button.evaluate("(b) => [getComputedStyle(b).backgroundColor, getComputedStyle(b).color]")
        assert colors == ["rgb(0, 122, 90)", "rgb(255, 255, 255)"]


def test_E_browser_send_and_reload(workspace):
    w = workspace
    with browser_page() as page:
        submit = page.get_by_test_id("auth-submit")
        if re.search(r"sign\s*up|register|create", submit.inner_text(), re.I):
            page.get_by_test_id("auth-toggle").click()
        form = page.get_by_test_id("auth-form")
        for field, value in [("username", w["username"]), ("password", "coursecheck1234")]:
            inputs = form.locator(f'input[name="{field}"]:visible, input[placeholder*="{field}" i]:visible')
            if not inputs.count():
                inputs = form.get_by_label(re.compile(field, re.I))
            inputs.first.fill(value)
        submit.click()
        entry = page.locator('[data-channel-name="general"]')
        entry.first.click()
        text = "browser post " + key()
        page.get_by_test_id("message-input").fill(text)
        page.get_by_test_id("send-btn").click()
        row = page.get_by_test_id("message-body").filter(has_text=text)
        row.first.wait_for(state="visible")
        page.reload(wait_until="domcontentloaded")
        # Re-selecting the channel is allowed after a reload.
        entry.first.click()
        row.first.wait_for(state="visible")
        messages = api("GET", messages_path(w), w["token"])["messages"]
        assert sum(m["body"] == text and m["author_id"] == w["owner"] for m in messages) == 1


# Run the destructive case last; all three observations share the same real crash.
@pytest.fixture(scope="module")
def node1_crash():
    health(1)
    pid = node1_pid()
    assert pid > 1 and pid != os.getpid()
    os.kill(pid, signal.SIGKILL)
    return time.monotonic(), pid


def node1_pid():
    output = subprocess.check_output(["ss", "-ltnpH", "sport = :8001"], text=True, timeout=3)
    pids = set(map(int, re.findall(r"pid=([0-9]+)", output)))
    assert len(pids) == 1, "cannot identify a unique port 8001 listener"
    return pids.pop()


def test_M0_surviving_nodes(node1_crash):
    for node in (0, 2):
        health(node)


def test_D_survivor_reads_and_writes(node1_crash):
    credentials, _, token = account()
    slug = "live-" + key()
    created = api("POST", "/api/workspaces", token, {"slug": slug, "name": slug}, node=2, status=201)
    path = f"/api/channels/{created['general_channel']['id']}/messages"
    posted = api("POST", path, token, {"body": credentials["username"]}, node=0, status=201)["message"]
    found = api("GET", path, token, node=2)["messages"]
    assert any(m["id"] == posted["id"] and m["body"] == credentials["username"] for m in found)


def test_D_automatic_recovery(node1_crash):
    killed_at, original_pid = node1_crash
    deadline = killed_at + 60
    while True:
        try:
            for node in (0, 1, 2):
                health(node)
            assert node1_pid() != original_pid and time.monotonic() <= deadline
            return
        except (AssertionError, requests.RequestException, ValueError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)
