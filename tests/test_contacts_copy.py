"""The contacts reach the other Mac when they change, and a copy that did not arrive is reported.

    .venv/bin/python -m unittest discover -s tests
"""

import asyncio
import contextlib
import hashlib
import json
import pathlib
import subprocess
import sys
import threading
import unittest
from unittest import mock

sys.path[:0] = [str(pathlib.Path(__file__).parent.parent), str(pathlib.Path.home() / "repos/chatdb/tests")]
with contextlib.suppress(ImportError):
    import macless  # noqa: E402,F401  chatdb's stand-in for PyObjC, off a Mac
import contacts_copy  # noqa: E402
import messages_mcp  # noqa: E402

ANN = {"name": "Ann", "handle": "+15550000001"}
BO = {"name": "Bo", "handle": "b@example.com"}


class Copy(unittest.TestCase):
    def setUp(self):
        self.contacts = [ANN]
        self.files, self.reports = [], []
        self.answer = None
        for target, name, value in ((contacts_copy.chatdb, "export_contacts", lambda: self.contacts),
                                    (contacts_copy.subprocess, "run", self.ssh)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.copy = contacts_copy.ContactsCopy("other-mac", self.reports.append)

    def ssh(self, args, input, **_):
        self.assertIn("other-mac", args)
        if self.answer:
            return self.answer
        self.files.append(json.loads(input))
        return subprocess.CompletedProcess(
            args, 0, hashlib.sha256(input).hexdigest().encode() + b"  contacts.json\n", b"")

    def test_sent_once_and_again_only_when_changed(self):
        self.copy.sync()
        self.copy.sync()
        self.contacts = [ANN, BO]
        self.copy.sync()
        self.assertEqual(self.files, [[ANN], [ANN, BO]])
        self.assertEqual(self.reports, [])

    def test_a_failed_or_damaged_copy_is_reported_and_sent_again(self):
        for answer in (subprocess.CompletedProcess([], 255, b"", b"timed out"),
                       subprocess.CompletedProcess([], 0, b"0000  contacts.json\n", b""),
                       subprocess.CompletedProcess([], 0, b"", b"")):
            self.answer = answer
            self.copy.sync()
        self.assertEqual(len(self.reports), 3)
        self.answer = None
        self.copy.sync()
        self.assertEqual(self.files, [[ANN]])

    def test_part_of_the_contacts_is_reported_and_not_sent(self):
        with mock.patch.object(contacts_copy.chatdb, "export_contacts", side_effect=RuntimeError("no local contacts")):
            self.copy.sync()
        self.assertEqual((self.files, len(self.reports)), ([], 1))

    def test_check_never_waits_for_the_copy_and_is_never_lost(self):
        ran, hold = threading.Semaphore(0), threading.Event()
        with mock.patch.object(self.copy, "sync", lambda: (ran.release(), hold.wait(5))):
            self.copy.start()
            self.assertTrue(ran.acquire(timeout=5))   # once at start, unasked
            self.copy.check()                         # returns while that one is still running
            hold.set()
            self.assertTrue(ran.acquire(timeout=5))

    def test_every_tool_call_asks_for_a_check(self):
        asked = []
        with mock.patch.object(messages_mcp.mcp, "after_call", lambda: asked.append(1)), \
             mock.patch.object(messages_mcp.chatdb, "list_chats", lambda **_: []):
            asyncio.run(messages_mcp.mcp.call_tool("list_chats", {}))
        self.assertEqual(asked, [1])


if __name__ == "__main__":
    unittest.main()
