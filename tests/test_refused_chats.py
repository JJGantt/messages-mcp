"""The send_message tool refuses chatdb's REFUSED_CHATS and reports the refusal at ERROR.

The rule itself, for every way of addressing a send, is tested in chatdb (tests/test_refused_chats.py).
This checks the tool: the refusal reaches the caller as an error and the ops responder as one, and
nothing reaches AppleScript. Reads no chat.db and sends nothing:
    .venv/bin/python -m unittest discover -s tests
"""

import asyncio
import contextlib
import pathlib
import sys
import unittest
from unittest import mock

sys.path[:0] = [str(pathlib.Path(__file__).parent.parent), str(pathlib.Path.home() / "repos/chatdb/tests")]
with contextlib.suppress(ImportError):
    import macless  # noqa: F401  chatdb's stand-in for PyObjC, off a Mac
import chatdb
import messages_mcp

REFUSED = next(iter(chatdb.REFUSED_CHATS))


class SendToolRefuses(unittest.TestCase):
    def test_refusal_is_an_error_and_sends_nothing(self):
        sent = []
        with mock.patch.object(chatdb, "_osascript", lambda *a: sent.append(a)), \
             mock.patch.object(chatdb, "_query", side_effect=AssertionError("refused before any read")), \
             self.assertLogs("messages-mcp", "ERROR") as logs, \
             self.assertRaises(Exception) as caught:
            asyncio.run(messages_mcp.mcp.call_tool("send_message", {"text": "hi", "to": REFUSED}))
        self.assertIn("refused", str(caught.exception))
        self.assertIn("tool send_message failed", logs.output[0])
        self.assertEqual(sent, [])

class Errors(unittest.TestCase):
    def call(self, error):
        with mock.patch.object(chatdb, "get_thread", side_effect=error), \
             self.assertLogs("messages-mcp", "ERROR"), self.assertRaises(Exception) as caught:
            asyncio.run(messages_mcp.mcp.call_tool("get_thread", {"contact": "Ann"}))
        return str(caught.exception)

    def test_the_caller_reads_why_it_was_refused(self):
        self.assertIn("find the person", self.call(ValueError("'Ann' is not a phone number; find the person")))

    def test_a_crash_keeps_its_text_to_itself(self):
        self.assertNotIn("secret", self.call(KeyError("secret")))


if __name__ == "__main__":
    unittest.main()
