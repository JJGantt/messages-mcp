"""texts.py: every message reaches Supabase before the cursor passes it, and a queued text goes out at most once.

    python -m unittest tests.test_texts        (any Mac with chatdb; a throwaway chat.db, nothing is sent)
"""
import asyncio
import contextlib
import json
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path.home() / "repos/chatdb/tests"))
with contextlib.suppress(ImportError):
    import macless  # noqa: E402,F401  chatdb's stand-in for PyObjC, off a Mac
import texts  # noqa: E402

SCHEMA = """
create table message (ROWID integer primary key autoincrement, guid text, text text, attributedBody blob, date integer,
  is_from_me integer default 0, handle_id integer, service text, item_type integer default 0,
  associated_message_type integer default 0, associated_message_guid text);
create table handle (ROWID integer primary key, id text);
create table chat (ROWID integer primary key, chat_identifier text, display_name text, style integer);
create table chat_message_join (chat_id integer, message_id integer);
create table attachment (ROWID integer primary key, mime_type text, transfer_name text);
create table message_attachment_join (message_id integer, attachment_id integer);
insert into handle values (1, '+15550001'), (2, '+15550002');
insert into chat values (1, '+15550001', null, 45), (2, 'chat9', 'Surfers', 43);
"""
ANN = {"+15550001": "Ann"}


class Store(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = pathlib.Path(d.name) / "chat.db"
        self.run_sql(SCHEMA)
        self.reports, self.db = [], mock.Mock()
        for target, name, value in ((texts.chatdb, "CHAT_DB", str(self.path)),
                                    (texts.chatdb, "display", lambda h: ANN.get(h, h)),
                                    (texts, "STATE", pathlib.Path(d.name) / "s" / "cursor.json"),
                                    (texts, "log_error", self.reports.append), (texts, "log", lambda line: None)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_sql(self, sql, *params):
        conn = sqlite3.connect(self.path)
        conn.execute(sql, params) if params else conn.executescript(sql)
        conn.commit()
        conn.close()

    def message(self, rowid, text="hi", chat=1, handle=1, mine=0, **more):
        cols = {"ROWID": rowid, "guid": f"g{rowid}", "text": text, "date": 800000000 * 10**9, "handle_id": handle,
                "is_from_me": mine, "service": "iMessage", **more}
        self.run_sql(f"insert into message ({','.join(cols)}) values ({','.join('?' * len(cols))})", *cols.values())
        if chat:
            self.run_sql("insert into chat_message_join values (?, ?)", chat, rowid)

    def stored(self):
        return [row for call in self.db.add.call_args_list for row in call.args[0]]

    def test_a_text_is_stored_with_who_and_where(self):
        self.message(1, "hello")
        self.assertEqual(texts.store(self.db), 1)
        row = self.stored()[0]
        self.assertEqual((row["guid"], row["thread"], row["thread_name"], row["sender_name"], row["body"], row["is_group"]),
                         ("g1", "+15550001", "Ann", "Ann", "hello", False))
        self.assertEqual(datetime.fromisoformat(row["sent_at"]).timestamp(), 800000000 + 978307200)

    def test_his_own_has_no_sender_and_a_group_keeps_its_name(self):
        self.message(1, chat=2, mine=1)
        texts.store(self.db)
        row = self.stored()[0]
        self.assertEqual((row["handle"], row["sender_name"], row["thread_name"], row["is_group"]), (None, None, "Surfers", True))

    def test_a_stranger_has_no_name(self):
        self.message(1, chat=2, handle=2)
        texts.store(self.db)
        self.assertEqual((self.stored()[0]["handle"], self.stored()[0]["sender_name"]), ("+15550002", None))

    def test_each_text_is_sent_over_once_across_restarts(self):
        self.message(1)
        texts.store(self.db)
        self.message(2)
        texts.store(self.db)
        self.assertEqual([r["guid"] for r in self.stored()], ["g1", "g2"])

    def test_the_cursor_stays_when_supabase_refuses(self):
        self.message(1)
        self.db.add.side_effect = OSError("down")
        with self.assertRaises(OSError):
            texts.store(self.db)
        self.assertEqual(texts.load_cursor(), 0)
        self.db.add.side_effect = None
        texts.store(self.db)
        self.assertEqual(texts.load_cursor(), 1)

    def test_more_than_a_batch_all_arrive(self):
        for i in range(1, 6):
            self.message(i)
        with mock.patch.object(texts, "after", lambda c, limit=2, real=texts.after: real(c, limit)):
            self.assertEqual(texts.store(self.db), 5)
        self.assertEqual(len(self.stored()), 5)

    def test_a_group_event_is_passed_over(self):
        self.message(1, item_type=2)
        self.message(2, chat=None)
        self.assertEqual(texts.store(self.db), 0)
        self.assertEqual(texts.load_cursor(), 2)
        self.db.add.assert_not_called()

    def test_a_text_waits_for_its_conversation(self):
        new = int((time.time() - 978307200) * 1e9)
        self.message(1), self.message(2, "late", chat=None, date=new), self.message(3)
        self.assertEqual(texts.store(self.db), 1)
        self.assertEqual(texts.load_cursor(), 1)
        self.run_sql("insert into chat_message_join values (1, 2)")
        self.assertEqual(texts.store(self.db), 2)
        self.assertEqual([r["guid"] for r in self.stored()], ["g1", "g2", "g3"])

    def test_a_text_postgres_would_refuse_is_cleaned(self):
        self.message(1, "a\0b \U0001f41f")
        texts.store(self.db)
        self.assertEqual(self.stored()[0]["body"], "ab \U0001f41f")
        self.assertEqual(texts.clean("x\ud83d"), "x\ufffd")
        self.assertIsNone(texts.clean(None))

    def test_a_new_chat_db_is_stored_from_its_start(self):
        self.message(1)
        texts.save_cursor(500)
        texts.check_cursor()
        self.assertEqual((texts.store(self.db), len(self.reports)), (1, 1))

    def test_deleted_messages_do_not_look_like_a_new_chat_db(self):
        self.message(1), self.message(2)
        texts.store(self.db)
        self.run_sql("delete from message")
        texts.check_cursor()
        self.assertEqual((texts.load_cursor(), self.reports), (2, []))

    def test_a_reaction_names_its_kind_and_target(self):
        kind = next(iter(texts.chatdb.REACTIONS))
        self.message(1, associated_message_type=kind, associated_message_guid="p:0/G")
        self.message(2, associated_message_type=kind + 1000, associated_message_guid="p:0/G")
        texts.store(self.db)
        given, taken = self.stored()
        self.assertEqual(given["reacts_to"], "G")
        self.assertEqual(taken["reaction"], "-" + given["reaction"])

    def test_an_attachment_is_named_not_kept(self):
        self.message(1, None)
        self.run_sql("insert into attachment values (1, 'image/jpeg', 'a.jpg')")
        self.run_sql("insert into message_attachment_join values (1, 1)")
        texts.store(self.db)
        self.assertEqual(self.stored()[0]["attachments"], [{"type": "image/jpeg", "name": "a.jpg"}])


class Send(unittest.TestCase):
    def setUp(self):
        self.reports, self.sent, self.claimed, self.done = [], [], [], []
        p = mock.patch.multiple(texts, log_error=self.reports.append, log=lambda line: None)
        p.start()
        self.addCleanup(p.stop)
        self.row = {"id": "s1", "to_handle": "+15550001", "body": "on my way", "created_at": texts.now()}
        self.db = mock.Mock()
        self.db.claim.side_effect = lambda i, status="sending": self.claimed.append(status) or self.row
        self.db.finish.side_effect = lambda *a: self.done.append(a[1:])

    def send(self, result=None, error=None):
        def go(**kw):
            self.sent.append(kw)
            if error:
                raise error
            return result or {"status": "delivered", "parts": [{"status": "delivered"}]}
        texts.send(self.db, self.row, send_message=go)

    def test_a_queued_text_goes_out_as_imessage_and_its_end_is_written(self):
        self.send()
        self.assertEqual(self.sent, [{"text": "on my way", "to": "+15550001", "service": "iMessage"}])
        self.assertEqual(self.done, [("delivered", None)])
        self.assertEqual(self.reports, [])

    def test_one_claimed_elsewhere_is_not_sent(self):
        self.db.claim.side_effect = lambda *a, **k: None
        self.send()
        self.assertEqual((self.sent, self.done), ([], []))

    def test_a_stale_one_expires_unsent_and_is_reported(self):
        self.row["created_at"] = datetime.fromtimestamp(time.time() - 600, timezone.utc).isoformat()
        self.send()
        self.assertEqual((self.sent, self.claimed, self.done[0][0], len(self.reports)), ([], ["expired"], "expired", 1))

    def test_a_number_not_on_imessage_is_an_answer_not_a_fault(self):
        self.send({"status": "failed", "parts": [{"status": "failed", "error": 22}]})
        self.assertEqual(self.done[0][0], "failed")
        self.assertIn("MacBook", self.done[0][1])
        self.assertEqual(self.reports, [])

    def test_a_failure_is_written_and_reported_without_the_text_or_number(self):
        self.send(error=RuntimeError("cannot send on my way to +15550001"))
        self.assertEqual(self.done[0][0], "failed")
        self.assertEqual(len(self.reports), 1)
        self.assertNotIn("on my way", self.reports[0])
        self.assertNotIn("+15550001", self.reports[0])

    def test_one_messages_never_answered_for_is_unconfirmed(self):
        self.send(error=texts.chatdb.subprocess.TimeoutExpired("osascript", 30))
        self.assertEqual(self.done[0][0], "unconfirmed")
        self.send({"status": "pending", "parts": [{"status": "pending"}]})
        self.assertEqual(self.done[1][0], "unconfirmed")
        self.assertEqual(len(self.reports), 2)

    def test_its_end_is_written_even_if_the_first_try_fails(self):
        self.db.finish.side_effect = [OSError("down"), OSError("down"), None]
        with mock.patch.object(texts.time, "sleep"):
            self.send()
        self.assertEqual((len(self.sent), self.db.finish.call_count), (1, 3))

    def test_a_send_cut_off_by_a_restart_is_unconfirmed_and_not_repeated(self):
        self.db.left_sending.return_value = ["s9"]
        texts.settle(self.db)
        self.assertEqual((self.done, self.sent, len(self.reports)), ([("unconfirmed", "the sender stopped partway")], [], 1))

    def test_an_end_that_could_not_be_written_is_written_later_and_holds_nothing_up(self):
        rows = [self.row, {**self.row, "id": "s2"}]
        self.db.waiting.return_value = rows
        self.db.claim.side_effect = lambda i, status="sending": next(r for r in rows if r["id"] == i)
        down = {"s1"}

        def write(send_id, *end):
            if send_id in down:
                raise OSError("down")
            self.done.append((send_id, *end))
        self.db.finish.side_effect = lambda send_id, *end: write(send_id, *end)
        sender = texts.Sender(self.db)
        real = texts.send
        ok = lambda **kw: self.sent.append(kw) or {"status": "delivered", "parts": [{"status": "delivered"}]}
        with mock.patch.object(texts.time, "sleep"), \
             mock.patch.object(texts, "send", lambda db, row: real(db, row, send_message=ok)):
            self.db.left_sending.return_value = []
            sender.settle()
            sender.step()
            self.assertEqual(self.done, [("s2", "delivered", None)])
            self.db.left_sending.return_value = ["s1"]
            sender.settle()                     # still down
            self.assertFalse(sender.settled)
            down.clear()
            sender.settle()
        self.assertEqual(self.done[1:], [("s1", "delivered", None)])
        self.assertEqual((len(self.sent), sender.settled, sender.ended), (2, True, {}))

    def test_a_claim_whose_answer_was_lost_is_ended_as_unconfirmed(self):
        self.db.waiting.return_value = [self.row]
        self.db.claim.side_effect = OSError("timed out")
        sender = texts.Sender(self.db)
        sender.settled = True
        sender.step()
        self.db.left_sending.return_value = ["s1"]
        sender.settle()
        self.assertEqual((self.done, self.sent), ([("unconfirmed", "the sender stopped partway")], []))

    def test_a_send_only_the_sweep_found_is_reported(self):
        sender = texts.Sender(self.db)
        self.db.waiting.return_value = [self.row]
        with mock.patch.object(texts, "send"):
            sender.step(from_net=True)
            self.assertEqual(len(self.reports), 1)
            sender.hear(self.row)
            sender.step(from_net=False)
        self.assertEqual(len(self.reports), 1)


class Realtime(unittest.TestCase):
    def test_a_channel_that_closes_is_joined_again(self):
        class Socket:
            def __init__(self, event): self.event = event
            async def __aenter__(self): return self
            async def __aexit__(self, *_): return False
            async def send(self, _): pass
            async def __aiter__(self):
                yield json.dumps({"topic": "realtime:text-sends", "event": self.event, "payload": {"status": "error"}})
                raise AssertionError("still listening on a dead channel")

        class Done(BaseException):
            pass
        for event in ("phx_error", "phx_close", "phx_reply"):
            connect = mock.Mock(side_effect=[Socket(event), Done()])
            async def nap(_): pass
            with mock.patch.dict(sys.modules, {"websockets": mock.Mock(connect=connect)}), \
                 mock.patch.multiple(texts, log=lambda line: None, log_error=lambda line: None), \
                 mock.patch.object(texts.asyncio, "sleep", nap), self.assertRaises(Done):
                asyncio.run(texts.listen(mock.Mock(url="https://x", key="k"), mock.Mock()))
            self.assertEqual(connect.call_count, 2, event)


class SignIn(unittest.TestCase):
    def test_a_token_is_kept_until_shortly_before_it_runs_out(self):
        http, t = mock.Mock(), [0]
        http.post.return_value.json.return_value = {"access_token": "a", "expires_in": 3600}
        env = {"SUPABASE_URL": "https://x", "SUPABASE_PUBLISHABLE_KEY": "k", "SUPABASE_SVC_EMAIL": "e", "SUPABASE_SVC_PASSWORD": "p"}
        db = texts.Supabase(env, http, lambda: t[0])
        db.token(), db.token()
        self.assertEqual(http.post.call_count, 1)
        t[0] = 3600 - texts.EARLY_S + 1
        db.token()
        self.assertEqual(http.post.call_count, 2)


if __name__ == "__main__":
    unittest.main()
