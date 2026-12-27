#!/usr/bin/env python3
"""Checks for the poller plumbing, gate, and reaction handling. Run with:

    python3 -m unittest -v test_agent
"""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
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


def issue(author="owner", kind="issue", number=2, body="please fix",
          comments=()):
    return {"number": number, "kind": kind, "title": "a title", "body": body,
            "url": f"https://github.com/o/r/issues/{number}",
            "author": {"login": author}, "comments": list(comments)}


def comment(login, body="looks good", when="2026-01-01T00:00:00Z", cid="1",
            url=None):
    return {"author": {"login": login}, "body": body, "createdAt": when,
            "databaseId": cid,
            "url": url or f"https://github.com/o/r/issues/2#issuecomment-{cid}"}


class TriggerTest(unittest.TestCase):
    allow = {"owner"}
    bot = "owner-agent"

    def test_only_slash_agent_is_a_trigger(self):
        self.assertTrue(agent.is_trigger("/agent"))
        self.assertTrue(agent.is_trigger("/agent please fix"))
        self.assertFalse(agent.is_trigger("/agentfoo"))
        self.assertFalse(agent.is_trigger("please /agent"))

    def test_operator_issue_body_starts_the_first_run(self):
        trig = agent.pick_trigger(issue(), {}, self.allow, self.bot)
        self.assertEqual(trig["id"], "body")

    def test_bot_issue_body_is_not_an_instruction(self):
        self.assertIsNone(
            agent.pick_trigger(issue(author=self.bot), {}, self.allow, self.bot))

    def test_bot_comment_is_ignored_even_if_it_is_allowlisted(self):
        both = {"owner", self.bot}
        c = comment(self.bot)
        self.assertIsNone(agent.pick_trigger(
            issue(author=self.bot, comments=[c]), {}, both, self.bot))

    def test_operator_reply_on_our_pr_triggers_without_slash(self):
        c = comment("owner")
        trig = agent.pick_trigger(
            issue(kind="pr", author=self.bot, comments=[c]), {}, self.allow,
            self.bot)
        self.assertEqual(trig, c)

    def test_stranger_never_instructs_even_with_slash(self):
        for body in ("hi", "/agent please"):
            self.assertIsNone(agent.pick_trigger(
                issue(kind="pr", author=self.bot,
                      comments=[comment("stranger", body=body)]),
                {}, self.allow, self.bot))

    def test_watermark_hides_already_seen_comments(self):
        seen = comment("owner", when="2026-01-01T00:00:00Z", cid="5")
        entry = {"watermark": ("2026-01-02T00:00:00Z", "")}
        self.assertIsNone(agent.pick_trigger(
            issue(kind="pr", author=self.bot, comments=[seen]), entry,
            self.allow, self.bot))


class PromptTest(unittest.TestCase):
    allow = {"owner"}
    bot = "owner-agent"

    def test_issue_and_discussion_use_the_same_trust_rule(self):
        bg = issue(author="stranger", body="background from a stranger")
        trig = comment("owner", body="/agent go")
        prompt = agent.build_prompt("brief", bg, self.allow, ("", ""), trig,
                                    self.bot)
        self.assertIn("[TRUSTED — owner]", prompt)
        self.assertIn("[UNTRUSTED — stranger]", prompt)

    def test_agent_reply_is_not_replayed_as_discussion(self):
        both = {"owner", self.bot}
        bg = issue(comments=[comment(self.bot, body="my last summary")])
        trig = comment("owner", body="/agent next")
        prompt = agent.build_prompt("brief", bg, both, ("", ""), trig, self.bot)
        self.assertNotIn("my last summary", prompt)


class ReactionTest(unittest.TestCase):
    def call(self, target):
        seen = []
        with mock.patch.object(agent, "sh",
                               side_effect=lambda cmd, **kw: seen.append(cmd)):
            agent.react("o/r", target, "eyes", 2)
        return seen[0]

    def test_comment_trigger_reacts_on_the_comment(self):
        cmd = self.call(comment("owner", cid="42"))
        self.assertIn("repos/o/r/issues/comments/42/reactions", cmd)

    def test_issue_body_trigger_reacts_on_the_issue(self):
        cmd = self.call({"id": "body", "url": ""})
        self.assertIn("repos/o/r/issues/2/reactions", cmd)

    def test_dry_run_posts_nothing(self):
        with mock.patch.object(agent, "sh") as sh:
            agent.react("o/r", comment("owner"), "eyes", 2, dry=True)
        sh.assert_not_called()


class BotPrefixTest(unittest.TestCase):
    def test_comments_are_marked_as_the_agents(self):
        with mock.patch.object(agent, "gh") as gh:
            agent.comment("o/r", 2, "issue", "hi", dry=False)
        body = gh.call_args[0][-1]
        self.assertTrue(body.startswith("\N{ROBOT FACE} "))

    def test_dry_run_posts_nothing(self):
        with mock.patch.object(agent, "gh") as gh:
            agent.comment("o/r", 2, "issue", "hi", dry=True)
        gh.assert_not_called()


class AutoMergeTest(unittest.TestCase):
    def test_dry_run_and_missing_pr_post_nothing(self):
        with mock.patch.object(agent, "sh") as sh:
            agent.auto_merge("o/r", 7, dry=True)
            agent.auto_merge("o/r", "", dry=False)
        sh.assert_not_called()

    def test_ready_pr_gets_github_auto_merge(self):
        ok = subprocess.CompletedProcess(["gh"], 0, stdout="", stderr="")
        with mock.patch.object(agent, "sh", return_value=ok) as sh:
            agent.auto_merge("o/r", 7, dry=False)
        cmd = sh.call_args[0][0]
        self.assertEqual(cmd[:5], ["gh", "pr", "merge", "7", "-R"])
        self.assertIn("--auto", cmd)

    def test_disabled_repo_just_logs(self):
        failed = subprocess.CompletedProcess(["gh"], 1, stdout="",
                                             stderr="Auto-merge is not allowed")
        with mock.patch.object(agent, "sh", return_value=failed), \
                mock.patch("builtins.print") as out:
            agent.auto_merge("o/r", 7, dry=False)
        self.assertIn("auto-merge not enabled", out.call_args[0][0])


class StatusTest(unittest.TestCase):
    def test_last_status_wins(self):
        text = "STATUS: blocked\nmore work\nSTATUS: ready"
        self.assertEqual(agent.status_of(text), "ready")

    def test_missing_status_is_blocked(self):
        self.assertEqual(agent.status_of("no verdict"), "blocked")


if __name__ == "__main__":
    unittest.main()


class CleanupTest(unittest.TestCase):
    def test_removes_closed_workdirs_and_state(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            work = data / "work"
            (work / "o__r__1").mkdir(parents=True)
            (work / "o__r__2").mkdir(parents=True)
            (work / "o__other__9").mkdir(parents=True)
            state = {"o/r#1": {}, "o/r#2": {}, "o/other#9": {}}
            with mock.patch.object(agent, "DATA", data), \
                    mock.patch.object(agent, "STATE_PATH", data / "state.json"):
                agent.cleanup("o/r", [{"work_num": 2}], state)
            self.assertFalse((work / "o__r__1").exists())
            self.assertTrue((work / "o__r__2").exists())
            self.assertTrue((work / "o__other__9").exists())
            self.assertNotIn("o/r#1", state)
            self.assertIn("o/r#2", state)
            self.assertIn("o/other#9", state)
            self.assertEqual(json.loads((data / "state.json").read_text()),
                             {"o/r#2": {}, "o/other#9": {}})
