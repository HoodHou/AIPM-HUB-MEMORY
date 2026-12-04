"""A server that does not answer is tried once, then left alone for a while."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from client import hook

BATCH = {"batch_id": "0" * 32, "session_id": "s", "events": [{"kind": "tool_call"}]}


class HookOfflineTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def send(self, outcome):
        with patch.object(hook, "_try_post", return_value=outcome) as post:
            sent = hook.send_with_spool("http://127.0.0.1:9", "mem_test_token", "codex", dict(BATCH), self.home)
        return sent, post.call_count

    def spooled(self):
        spool = self.home / "spool.jsonl"
        return len(spool.read_bytes().splitlines()) if spool.exists() else 0

    def test_after_a_failed_send_the_next_calls_spool_without_trying(self):
        self.assertEqual(self.send(hook.RETRY), (False, 1))
        self.assertEqual(self.send(hook.SENT), (False, 0))
        self.assertEqual(self.spooled(), 2)

    def test_it_tries_again_once_the_pause_is_over_and_then_resends_the_spool(self):
        self.send(hook.RETRY)
        old = time.time() - hook.OFFLINE_PAUSE - 1
        os.utime(self.home / "offline", (old, old))
        sent, posts = self.send(hook.SENT)
        self.assertTrue(sent)
        self.assertEqual(posts, 2)  # this batch, then the spooled one
        self.assertEqual(self.spooled(), 0)


if __name__ == "__main__":
    unittest.main()
