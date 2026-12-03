"""Short follow-up journeys for the submission coach. Each uses fresh app records."""
import argparse
import json
import signal
from time import monotonic
from urllib.parse import quote, urlencode
from uuid import uuid4

from coach_probe import CheckFailure, api as request_api, expect


def api(method, path, **kwargs):
    return request_api(method, path, timeout=(1, 2.5), **kwargs)


def new_user():
    name = "q" + uuid4().hex[:12]
    reply = api("POST", "/api/auth/register", status=201, json={"username": name, "password": "CheckOwner31"}).json()
    return reply["user"]["id"], reply["token"]


def workspace():
    owner, token = new_user()
    slug = "qa-" + uuid4().hex[:12]
    made = api("POST", "/api/workspaces", status=201, token=token, json={"slug": slug, "name": slug}).json()
    return owner, token, "/api/workspaces/" + slug, made["general_channel"]["id"]


def post(token, channel, body, node=0):
    return api("POST", f"/api/channels/{channel}/messages", node=node, token=token,
               status=201, json={"body": body}).json()["message"]["id"]


def membership():
    _, token, root, _ = workspace()
    uid, member_token = new_user()
    api("PATCH", root, token=token, json={"join_mode": "invite_only"})
    code = api("POST", root + "/invitations", status=201, token=token,
               json={"invited_user_id": uid}).json()["invitation"]["code"]
    api("POST", "/api/invitations/" + quote(str(code), safe="") + "/accept", token=member_token,
        node=1, status=(200, 201), json={})
    role = api("PATCH", f"{root}/members/{uid}", token=token, json={"role": "admin"}).json()["member"]
    members = api("GET", root + "/members", node=2, token=member_token).json()["members"]
    expect(role["role"] == "admin" and any(m["user_id"] == uid and m["role"] == "admin" for m in members),
           "invitation redemption and role update must persist across nodes")


def paging():
    _, token, _, channel = workspace()
    path = f"/api/channels/{channel}/messages"
    written = [post(token, channel, "entry " + str(i), node=i % 3) for i in range(4)]
    first = api("GET", path, token=token, params={"limit": 2}).json()
    expect([m["id"] for m in first["messages"]] == written[::-1][:2], "first page must contain the two newest IDs")
    cursor = first["next_cursor"]
    expect(isinstance(cursor, str) and bool(cursor), "first page is missing an opaque continuation")
    post(token, channel, "arrived between pages", node=1)
    second = api("GET", path, node=2, token=token, params={"limit": 2, "cursor": cursor}).json()
    expect([m["id"] for m in second["messages"]] == written[::-1][2:],
           "page two shifted or duplicated IDs after an intervening write")


def pins():
    _, token, _, channel = workspace()
    msg = post(token, channel, "pinned post")
    path = f"/api/messages/{msg}/pin"
    for node in (0, 1):
        pin = api("POST", path, node=node, token=token, json={}).json()["pin"]
        expect(pin["message_id"] == msg and pin.get("pinned_by") is not None and bool(pin["pinned_at"]), "incomplete pin envelope")
    listing = f"/api/channels/{channel}/pins"
    rows = api("GET", listing, node=2, token=token).json()["pins"]
    expect(sum(r["message"]["id"] == msg for r in rows) == 1, "a retry must leave one pinned message")
    expect(api("DELETE", path, token=token).json()["unpinned"] is True, "missing unpin receipt")
    expect(all(r["message"]["id"] != msg for r in api("GET", listing, node=1, token=token).json()["pins"]), "unpin did not persist")


def archive():
    _, token, root, _ = workspace()
    channel = api("POST", root + "/channels", status=201, token=token, json={"name": "qa-room"}).json()["channel"]["id"]
    path = f"/api/channels/{channel}"
    api("POST", path + "/archive", token=token, json={})
    api("POST", path + "/messages", node=1, token=token, status=423, json={"body": "while archived"})
    api("POST", path + "/unarchive", node=2, token=token, json={})
    message = post(token, channel, "after unarchive")
    expect(api("DELETE", f"/api/messages/{message}", token=token).json()["deleted"] is True, "missing delete receipt")
    api("PATCH", f"/api/messages/{message}", node=1, token=token, status=409, json={"body": "too late"})


def socket_for(token, node):
    from websockets.sync.client import connect
    return connect(f"ws://127.0.0.1:{8000+node}/api/ws?" + urlencode({"token": token}),
                   open_timeout=1.4, close_timeout=.3)


def frame(socket, channel, kind):
    end = monotonic() + 2
    while monotonic() < end:
        item = json.loads(socket.recv(timeout=max(.01, end-monotonic())))
        if item.get("channel_id") == channel and item.get("type") == kind:
            return item
    raise CheckFailure("missing " + kind)


def replay():
    _, token, _, channel = workspace()
    with socket_for(token, 0) as socket:
        socket.send(json.dumps({"type":"subscribe", "channel_id":channel}))
        head = frame(socket, channel, "subscribed")["head_event_id"]
    post(token, channel, "sent while away", node=2)
    with socket_for(token, 1) as socket:
        socket.send(json.dumps({"type":"resume", "channel_id":channel, "since_event_id":head}))
        event = frame(socket, channel, "message.created")
        last = frame(socket, channel, "resumed")
        expect(event["event_id"] == head + 1 and last["head_event_id"] == event["event_id"],
               "replay must deliver the next durable event before the resumed checkpoint")


CASES = (membership, paging, pins, archive, replay)


class Deadline(BaseException):
    pass


def stop(_signum, _frame):
    raise Deadline()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("area", nargs="?", choices=[f.__name__ for f in CASES], help="Run one area or omit for all five.")
    name = parser.parse_args().area
    cases = [f for f in CASES if not name or f.__name__ == name]
    passed = 0
    signal.signal(signal.SIGALRM, stop)
    signal.alarm(15)
    for index, case in enumerate(cases):
        try:
            case()
        except Deadline:
            for remaining in cases[index:]:
                print(f"[contract-detail] FAIL {remaining.__name__}: diagnostic deadline", flush=True)
            break
        except Exception as error:
            detail = str(error) if isinstance(error, (CheckFailure, KeyError)) else type(error).__name__
            print(f"[contract-detail] FAIL {case.__name__}: {detail}", flush=True)
        else:
            passed += 1
            print(f"[contract-detail] PASS {case.__name__}: verified", flush=True)
    signal.alarm(0)
    print(f"[contract-detail] {passed}/{len(cases)}", flush=True)
    return int(passed != len(cases))


if __name__ == "__main__":
    raise SystemExit(main())
