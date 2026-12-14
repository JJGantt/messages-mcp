"""The send_message tool refuses chatdb's REFUSED_CHATS and reports the refusal at ERROR.

The rule itself, for every way of addressing a send, is tested in chatdb (tests/test_refused_chats.py).
This checks the tool: the refusal reaches the caller as an error and the ops responder as one, and
nothing reaches AppleScript. Reads no chat.db and sends nothing:
    .venv/bin/python -m unittest discover -s tests
"""

import asyncio
import unittest
from unittest import mock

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


if __name__ == "__main__":
    unittest.main()
