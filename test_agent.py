#!/usr/bin/env python3
"""Checks for the poller plumbing that hides transient gh failures."""

import subprocess
import unittest
from unittest import mock

import agent


class GhRetryTest(unittest.TestCase):
    def test_retries_once_then_succeeds(self):
        blip = subprocess.CalledProcessError(1, ["gh"], stderr="DNS lookup failed")
        ok = subprocess.CompletedProcess(["gh"], 0, stdout="[]", stderr="")
        with mock.patch.object(agent, "sh", side_effect=[blip, ok]) as sh, \
                mock.patch.object(agent.time, "sleep"):
            self.assertEqual(agent.gh("issue", "list"), "[]")
            self.assertEqual(sh.call_count, 2)

    def test_raises_after_second_failure(self):
        blip = subprocess.CalledProcessError(1, ["gh"], stderr="TLS handshake")
        with mock.patch.object(agent, "sh", side_effect=[blip, blip]) as sh, \
                mock.patch.object(agent.time, "sleep"):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                agent.gh("issue", "list")
            self.assertEqual(sh.call_count, 2)
            self.assertEqual(caught.exception.stderr, "TLS handshake")

    def test_check_false_is_not_retried(self):
        failed = subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="nope")
        with mock.patch.object(agent, "sh", return_value=failed) as sh:
            self.assertEqual(agent.gh("pr", "comment", check=False), "")
            self.assertEqual(sh.call_count, 1)


class TickFailedTest(unittest.TestCase):
    def test_includes_stderr(self):
        e = subprocess.CalledProcessError(1, ["gh"], stderr="  DNS lookup failed\n")
        self.assertEqual(
            agent.tick_failed(e),
            "tick failed: Command '['gh']' returned non-zero exit status 1."
            ": DNS lookup failed")

    def test_keeps_only_the_tail(self):
        e = subprocess.CalledProcessError(1, ["gh"], stderr="x" * 1200)
        self.assertTrue(agent.tick_failed(e).endswith(": " + "x" * 1000))

    def test_without_stderr(self):
        self.assertEqual(agent.tick_failed(RuntimeError("boom")),
                         "tick failed: boom")


if __name__ == "__main__":
    unittest.main()
