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
import pydantic
from mcp.server.mcpserver.exceptions import ToolError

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


class UnknownArguments(unittest.TestCase):
    """An argument a tool does not have is refused before the tool runs, never dropped."""

    def test_it_is_refused_naming_the_real_ones(self):
        tool = messages_mcp.mcp._tool_manager.get_tool("get_thread")
        with mock.patch.object(tool, "fn", side_effect=AssertionError("the tool ran")), \
             self.assertLogs("messages-mcp", "WARNING") as logs, self.assertRaises(ToolError) as caught:
            asyncio.run(messages_mcp.mcp.call_tool("get_thread", {"chat_identifier": "private", "limit": 6}))
        for name in ("chat_identifier", "chat_id", "contact", "limit"):
            self.assertIn(name, str(caught.exception))
        self.assertEqual([r.levelname for r in logs.records], ["WARNING"])
        self.assertIn("chat_identifier", logs.output[0])
        self.assertNotIn("private", logs.output[0])

    def test_every_real_argument_is_known(self):
        for tool in messages_mcp.mcp._tool_manager.list_tools():
            messages_mcp.mcp._refuse_unknown_arguments(tool.name, dict.fromkeys(tool.fn_metadata.arg_model.model_fields))


class WrongArguments(unittest.TestCase):
    """A call missing an argument, or with one of the wrong type, never runs and is a warning saying which it was."""

    def refused(self, arguments):
        tool = messages_mcp.mcp._tool_manager.get_tool("search_messages")
        with mock.patch.object(tool, "fn", side_effect=AssertionError("the tool ran")), \
             self.assertLogs("messages-mcp", "WARNING") as logs, self.assertRaises(Exception):
            asyncio.run(messages_mcp.mcp.call_tool("search_messages", arguments))
        self.assertEqual([r.levelname for r in logs.records], ["WARNING"])
        return logs.output[0]

    def test_a_missing_one(self):
        self.assertIn("query missing", self.refused({}))

    def test_a_mistyped_one_without_its_value(self):
        line = self.refused({"query": ["private"]})
        self.assertIn("query string_type", line)
        self.assertNotIn("private", line)

    def test_a_validation_failure_inside_the_tool_is_an_error(self):
        class Row(pydantic.BaseModel):
            n: int

        tool = messages_mcp.mcp._tool_manager.get_tool("search_messages")
        with mock.patch.object(tool, "fn", side_effect=lambda **_: Row(n="private")), \
             self.assertLogs("messages-mcp", "ERROR") as logs, self.assertRaises(Exception):
            asyncio.run(messages_mcp.mcp.call_tool("search_messages", {"query": "x"}))
        self.assertIn("failed validating its own data", logs.output[0])
        self.assertNotIn("private", logs.output[0])


if __name__ == "__main__":
    unittest.main()
