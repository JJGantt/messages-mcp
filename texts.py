#!/usr/bin/env python3
"""Keeps his texts in Supabase as this Mac receives them, and sends the ones queued there (README § Texts through
Supabase). Runs on the rented Mac, which is always on, so both work while the MacBook sleeps.

Storing: a write to chat.db's write-ahead log wakes it, and every message past the cursor is added to `texts`. The
cursor, in STATE, moves only once Supabase has answered for the message: another job here deletes messages, and only
those the cursor has passed.

Sending: a row added to `text_sends` is heard over realtime, claimed in one write, and sent through chatdb's
send_message, which holds the refused conversations and reads back what Messages recorded.

It signs in as `texts-mac` (data-layer 00402), which can add a text but read none, and can neither queue a send nor
change one. No text, name or number is ever logged or reported.
"""
import asyncio
import json
import os
import pathlib
import select
import sys
import threading
import time
from datetime import datetime, timezone

import chatdb
import ops_report as ops
import requests

NAME = os.environ.get("TEXTS_NAME", "mac-rented")
ENV_FILE = pathlib.Path(os.environ.get("TEXTS_ENV", pathlib.Path.home() / ".config/texts/supabase.env"))
STATE = pathlib.Path(os.environ.get("TEXTS_STATE", pathlib.Path.home() / ".local/state/texts/cursor.json"))
BACKSTOP_S = 60             # the net under a deaf file watch or realtime channel, and the heartbeat
BATCH = 200
SEND_FRESH_S = 120          # a send older than this when it is found is not sent: its caller has given up
EARLY_S = 300               # a sign-in token is replaced this long before it runs out
NOT_ON_IMESSAGE = 22        # Messages' error for an iMessage to an address that has none
CHAT_WAIT_S = 120           # how long a message may stand without its conversation, which is a row of its own
FINISH_WAITS_S = (1, 5, 15)


def log(line):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), line, flush=True)


def log_error(line):
    log(f"ERROR {line}")
    ops.report(line)


def read_env(path=None):
    pairs = (line.split("=", 1) for line in pathlib.Path(path or ENV_FILE).read_text().splitlines()
             if "=" in line and not line.startswith("#"))
    return {k.strip(): v.strip().strip("\"'") for k, v in pairs}


class Supabase:
    def __init__(self, env, http=requests, clock=time.time):
        self.url, self.key = env["SUPABASE_URL"].rstrip("/"), env["SUPABASE_PUBLISHABLE_KEY"]
        self.email, self.password = env["SUPABASE_SVC_EMAIL"], env["SUPABASE_SVC_PASSWORD"]
        self.http, self.clock, self.lock = http, clock, threading.Lock()
        self._token, self.until = None, 0

    def token(self):
        with self.lock:
            if self.clock() > self.until - EARLY_S:
                r = self.http.post(f"{self.url}/auth/v1/token?grant_type=password", timeout=20,
                                   headers={"apikey": self.key}, json={"email": self.email, "password": self.password})
                r.raise_for_status()
                got = r.json()
                self._token, self.until = got["access_token"], self.clock() + got["expires_in"]
            return self._token

    def headers(self, prefer):
        return {"apikey": self.key, "Authorization": f"Bearer {self.token()}", "Prefer": prefer}

    def add(self, rows):
        """Adds texts; one already there is left as it is. Answers only when Supabase has every one."""
        r = self.http.post(f"{self.url}/rest/v1/texts", json=rows, timeout=30,
                           headers=self.headers("resolution=ignore-duplicates,return=minimal"))
        r.raise_for_status()

    def waiting(self):
        r = self.http.get(f"{self.url}/rest/v1/text_sends", timeout=20, headers=self.headers(""),
                          params={"select": "*", "claimed_by": "is.null", "status": "eq.pending", "order": "created_at"})
        r.raise_for_status()
        return r.json()

    def claim(self, send_id, status="sending"):
        """The row, when this call is the one that claimed it, else None."""
        r = self.http.patch(f"{self.url}/rest/v1/text_sends", timeout=20, headers=self.headers("return=representation"),
                            params={"id": f"eq.{send_id}", "claimed_by": "is.null", "select": "*"},
                            json={"claimed_by": NAME, "claimed_at": now(), "status": status})
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None

    def left_sending(self):
        """This Mac's claims with no end written: whatever held them has stopped."""
        r = self.http.get(f"{self.url}/rest/v1/text_sends", timeout=20, headers=self.headers(""),
                          params={"select": "id", "claimed_by": f"eq.{NAME}", "status": "eq.sending"})
        r.raise_for_status()
        return [row["id"] for row in r.json()]

    def finish(self, send_id, status, detail=None):
        r = self.http.patch(f"{self.url}/rest/v1/text_sends", timeout=20, headers=self.headers("return=minimal"),
                            params={"id": f"eq.{send_id}"},
                            json={"status": status, "detail": detail, "finished_at": now()})
        r.raise_for_status()


def now():
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------- storing

def load_cursor():
    try:
        return int(json.loads(STATE.read_text())["rowid"])
    except FileNotFoundError:
        return 0


def save_cursor(rowid):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"rowid": rowid}))
    tmp.replace(STATE)


def named(handle):
    """The contact's name, or None when there is none (chatdb then answers the handle itself)."""
    name = chatdb.display(handle) if handle else None
    return name if name and name != handle else None


def clean(text):
    """What Postgres takes: no NUL, and no half of a surrogate pair. One such text would be refused for good, and hold
    the cursor in front of every later one."""
    return text and text.replace("\0", "").encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def check_cursor():
    """Starts again from 0 when chat.db is a new one, whose row ids are all behind the cursor of the old: everything
    in it would be passed over in silence. Row ids are never used twice, so deleted messages do not look like this."""
    cursor = load_cursor()
    last = chatdb.query("select seq from sqlite_sequence where name = 'message'")
    if cursor and last and last[0][0] < cursor:
        log_error(f"chat.db was replaced: its newest row id is {last[0][0]} and the cursor was {cursor}; storing it all")
        save_cursor(0)


def after(cursor, limit=BATCH, clock=time.time):
    """[(row id, text row or None)] of the messages past the cursor, oldest first. None is a message that is no text of
    anyone's: a group renamed, or one in no conversation. Stops before a new one whose conversation is not there yet."""
    rows = chatdb.query(
        """select m.ROWID, m.guid, m.text, m.attributedBody, m.date, m.is_from_me, h.id, m.service, m.item_type,
                  m.associated_message_type, m.associated_message_guid,
                  (select chat_id from chat_message_join where message_id = m.ROWID limit 1)
             from message m left join handle h on h.ROWID = m.handle_id
            where m.ROWID > ? order by m.ROWID limit ?""", (cursor, limit))
    if not rows:
        return []
    chats = {r[0]: r[1:] for r in chatdb.query("select ROWID, chat_identifier, display_name, style from chat")}
    files = {}
    for message, mime, name in chatdb.query(
            """select j.message_id, a.mime_type, a.transfer_name from message_attachment_join j
                 join attachment a on a.ROWID = j.attachment_id where j.message_id > ? order by a.ROWID""", (cursor,)):
        files.setdefault(message, []).append({"type": mime or "", "name": clean(name or "")})
    out = []
    for rowid, guid, text, blob, date, mine, handle, service, item, kind, target, chat in rows:
        if not item and chat not in chats and clock() - (date / 1e9 + chatdb.APPLE_EPOCH_OFFSET) < CHAT_WAIT_S:
            break
        if item or chat not in chats:
            out.append((rowid, None))
            continue
        identifier, group_name, style = chats[chat]
        group = style == 43
        reaction, removed = chatdb._reaction(kind or 0)
        out.append((rowid, {
            "guid": guid, "thread": identifier, "is_group": group,
            "thread_name": clean(group_name or None) if group else clean(named(identifier)),
            "handle": None if mine else handle, "sender_name": None if mine else clean(named(handle)),
            "is_from_me": bool(mine), "body": clean(chatdb.body(text, blob)), "attachments": files.get(rowid, []),
            "reaction": (f"-{reaction}" if removed else reaction) if reaction else None,
            "reacts_to": chatdb._assoc_guid(target) if reaction else None,
            "service": service, "sent_at": chatdb._apple_time(date) or now(), "stored_by": NAME}))
    return out


def store(db):
    """Adds every message past the cursor. Returns how many; raises when Supabase did not take them, and the cursor
    then stays where it was."""
    cursor, stored = load_cursor(), 0
    while batch := after(cursor):
        texts = [row for _, row in batch if row]
        if texts:
            db.add(texts)
        cursor = batch[-1][0]
        save_cursor(cursor)
        stored += len(texts)
    return stored


# ---------------------------------------------------------------- sending

def outcome(result):
    """(status, detail) for a send_message result."""
    part = result["parts"][0]
    status = result["status"]
    if status == "failed" and part.get("error") == NOT_ON_IMESSAGE:
        return "failed", "not on iMessage: only the MacBook can send this as SMS"
    if status == "pending":
        return "unconfirmed", "Messages had not sent it when this stopped waiting"
    return status, f"Messages error {part['error']}" if part.get("error") else None


def send(db, row, send_message=chatdb.send_message, clock=time.time):
    """Claims one queued text and sends it, once. A claim is never handed back: a text sent twice is worse than one
    reported as unconfirmed."""
    age = clock() - datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).timestamp()
    if age > SEND_FRESH_S:
        if db.claim(row["id"], "expired"):
            db.finish(row["id"], "expired", f"found {int(age)} s after it was queued")
            log_error(f"send {row['id']} was not sent: found {int(age)} s after it was queued")
        return
    row = db.claim(row["id"])
    if row is None:
        return
    try:
        # Only iMessage goes out from here: SMS is relayed by the iPhone, and this Mac is left out of that.
        status, detail = outcome(send_message(text=row["body"], to=row["to_handle"], service="iMessage"))
    except Exception as exc:
        status, detail = "failed", f"{type(exc).__name__}: {exc}"
        if type(exc).__name__ == "TimeoutExpired":      # Messages may have taken it before the script was ended
            status, detail = "unconfirmed", "Messages did not answer in time"
    try:
        finish(db, row["id"], status, detail)
    finally:
        log(f"send {row['id']}: {status}")
        if status in ("failed", "unconfirmed") and not (detail or "").startswith("not on iMessage"):
            log_error(f"send {row['id']} {status}: {scrub(detail, row)}")


class Unwritten(Exception):
    """A send ended, and its end could not be written."""

    def __init__(self, send_id, status, detail, cause):
        super().__init__(f"its end ({status}) could not be written: {type(cause).__name__}: {cause}")
        self.send_id, self.end = send_id, (status, detail)


def finish(db, send_id, status, detail):
    """Writes a send's end, trying again: its caller is waiting on this row, and the text has already gone."""
    for wait in (*FINISH_WAITS_S, None):
        try:
            return db.finish(send_id, status, detail)
        except Exception as exc:
            if wait is None:
                raise Unwritten(send_id, status, detail, exc) from exc
            log(f"send {send_id}: writing {status} failed ({type(exc).__name__}); again in {wait}s")
            time.sleep(wait)


def settle(db, ended=None):
    """Writes the end of every send this Mac claimed that has none. Run only between sends, so none is in progress.
    `ended` holds the ends this run knows and could not write; any other was cut off, and may or may not have gone.
    Every one is tried; the first that could not be written is raised at the end."""
    ended, failure = {} if ended is None else ended, None
    for send_id in db.left_sending():
        known = ended.get(send_id)
        try:
            finish(db, send_id, *(known or ("unconfirmed", "the sender stopped partway")))
        except Unwritten as exc:
            failure = failure or exc
            continue
        ended.pop(send_id, None)
        if not known:
            log_error(f"send {send_id} unconfirmed: the sender stopped partway")
    if failure:
        raise failure


def scrub(detail, row):
    for private in (row["body"], row["to_handle"]):
        detail = (detail or "").replace(private, "…")
    return detail


class Sender:
    def __init__(self, db):
        self.db, self.wake, self.heard = db, threading.Event(), set()
        self.ended, self.settled = {}, False    # ends not written yet; whether every claim here has its end

    def hear(self, row):
        self.heard.add(row.get("id"))
        self.wake.set()

    def step(self, from_net=False):
        for row in self.db.waiting():
            if from_net and row["id"] not in self.heard:
                log_error(f"send {row['id']} was found by the sweep, not delivered by realtime")
            try:
                send(self.db, row)
            except Exception as exc:        # the rows behind it still go
                self.settled = False        # it may stand claimed with no end
                if isinstance(exc, Unwritten):
                    self.ended[exc.send_id] = exc.end
                log_error(f"send {row['id']}: {type(exc).__name__}: {scrub(str(exc), row)}")
                continue
            self.heard.discard(row["id"])

    def settle(self):
        if self.settled:
            return
        try:
            settle(self.db, self.ended)
            self.settled = True
        except Exception as exc:            # tried again on the next pass; a waiting text is not held up by it
            log_error(f"ending the sends left unfinished: {type(exc).__name__}: {exc}")

    def run(self):
        while True:
            self.settle()
            woken = self.wake.wait(BACKSTOP_S)
            self.wake.clear()
            try:
                self.step(from_net=not woken)
            except Exception as exc:
                log_error(f"reading the queued sends: {type(exc).__name__}: {exc}")


async def listen(db, sender):
    import websockets
    topic, backoff = "realtime:text-sends", 1
    while True:
        try:
            token = await asyncio.to_thread(db.token)
            async with websockets.connect(f"{db.url.replace('https://', 'wss://')}/realtime/v1/websocket"
                                          f"?apikey={db.key}&vsn=1.0.0") as ws:
                await ws.send(json.dumps({"topic": topic, "event": "phx_join", "ref": "1", "payload": {
                    "config": {"postgres_changes": [{"event": "INSERT", "schema": "public", "table": "text_sends"}]},
                    "access_token": token}}))
                beat = asyncio.create_task(keep_open(ws, db, token, topic))
                try:
                    async for raw in ws:
                        msg = json.loads(raw)
                        p = msg.get("payload") or {}
                        if msg.get("topic") != topic:
                            continue
                        if msg["event"] == "phx_reply" and p.get("status") != "ok":
                            log_error("sends: realtime join refused")
                            break
                        elif msg["event"] in ("phx_error", "phx_close"):
                            # The channel is gone while the socket stays open: without a new one, only the sweep hears.
                            log(f"sends: realtime {msg['event']}; reconnecting in {backoff}s")
                            break
                        elif msg["event"] == "system" and p.get("status") == "ok":
                            backoff = 1
                            log("sends: realtime subscribed")
                            sender.wake.set()
                        elif msg["event"] == "postgres_changes":
                            sender.hear((p.get("data") or {}).get("record") or {})
                finally:
                    beat.cancel()
        except Exception as exc:
            log(f"sends: realtime {type(exc).__name__}; reconnecting in {backoff}s")
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 60)


async def keep_open(ws, db, sent, topic):
    while True:
        await asyncio.sleep(25)
        await ws.send(json.dumps({"topic": "phoenix", "event": "heartbeat", "payload": {}, "ref": "2"}))
        token = await asyncio.to_thread(db.token)
        if token != sent:
            await ws.send(json.dumps({"topic": topic, "event": "access_token", "payload": {"access_token": token},
                                      "ref": None}))
            sent = token


# ---------------------------------------------------------------- running

def open_watch(kq):
    try:
        fd = os.open(chatdb.CHAT_DB + "-wal", os.O_RDONLY)
    except FileNotFoundError:
        return None
    kq.control([select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                              fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_DELETE
                              | select.KQ_NOTE_RENAME)], 0)
    return fd


def main():
    ops.install(machine=NAME, service="texts")
    db = Supabase(read_env())
    sender = Sender(db)
    threading.Thread(target=sender.run, daemon=True, name="sender").start()
    threading.Thread(target=lambda: asyncio.run(listen(db, sender)), daemon=True, name="realtime").start()
    kq = select.kqueue()
    fd, woken = open_watch(kq), True        # what came while this was not running is no miss of the watch
    log(f"started as {NAME}; cursor {load_cursor()}")
    while True:
        try:
            check_cursor()
            stored = store(db)
            if stored:
                log(f"stored {stored}")
                if not woken:
                    log_error(f"{stored} texts were found by the sweep, not by the file watch")
            ops.beat(BACKSTOP_S)
        except Exception as exc:
            log_error(f"storing texts: {type(exc).__name__}: {exc}")
        if fd is None:
            fd = open_watch(kq)
        if fd is None:
            time.sleep(BACKSTOP_S)
            woken = True
            continue
        events = kq.control(None, 16, BACKSTOP_S)
        woken = bool(events)
        if any(e.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME) for e in events):
            os.close(fd)
            fd = open_watch(kq)


if __name__ == "__main__":
    sys.exit(main())
