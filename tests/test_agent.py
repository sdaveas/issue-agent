"""Small checks for the reaction bookkeeping in agent.py."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent  # noqa: E402


def done(cmd: list[str], stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(cmd, 0, stdout, "")


COMMENT = {"url": "https://api.github.com/repos/o/r/issues/comments/42"}


class ReactTest(unittest.TestCase):
    def test_eyes_are_replaced_by_the_verdict(self) -> None:
        calls: list[list[str]] = []

        def fake_sh(cmd, **kwargs):
            calls.append(cmd)
            return done(cmd, json.dumps({"id": 99}))

        with mock.patch.object(agent, "sh", fake_sh):
            eyes = agent.react("o/r", COMMENT, "eyes")
            agent.react("o/r", COMMENT, "+1", remove=eyes)

        self.assertEqual(eyes, "99")
        self.assertIn(
            ["gh", "api", "-X", "DELETE",
             "repos/o/r/issues/comments/42/reactions/99"], calls)
        self.assertIn(
            ["gh", "api", "-X", "POST",
             "repos/o/r/issues/comments/42/reactions",
             "-f", "content=+1"], calls)


class QuestionApprovalTest(unittest.TestCase):
    def test_thumbs_up_on_a_question_is_a_yes(self) -> None:
        comment = {**COMMENT, "body": "Ship it? ... what do you think?"}
        reactions = [{"id": 7, "content": "+1", "created_at": "2026-01-01T00:00:01Z",
                      "user": {"login": "sdaveas"}}]

        with mock.patch.object(
                agent, "sh", lambda cmd, **kw: done(cmd, json.dumps(reactions))):
            got = agent.question_approvals("o/r", [comment], {"sdaveas"})

        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["body"], "yes")
        self.assertEqual(got[0]["author"]["login"], "sdaveas")
        self.assertTrue(got[0]["reaction"])

    def test_ignores_other_reactions_and_non_questions(self) -> None:
        comments = [
            {**COMMENT, "body": "Ship it? ... what do you think?"},
            {**COMMENT, "body": "Just a status update.",
             "url": COMMENT["url"][:-2] + "43"},
        ]
        reactions = [{"id": 7, "content": "heart", "created_at": "2026-01-01T00:00:01Z",
                      "user": {"login": "sdaveas"}}]

        with mock.patch.object(
                agent, "sh", lambda cmd, **kw: done(cmd, json.dumps(reactions))):
            got = agent.question_approvals("o/r", comments, {"sdaveas"})

        self.assertEqual(got, [])


class FetchTargetsTest(unittest.TestCase):
    def test_approval_is_added_to_the_targets_comments(self) -> None:
        issue = {
            "number": 1, "title": "t", "body": "b",
            "author": {"login": "sdaveas"}, "url": "u",
            "comments": [{**COMMENT, "author": {"login": "sdaveas"},
                          "createdAt": "2026-01-01T00:00:00Z",
                          "body": "Do it? ... what do you think?"}],
        }
        reactions = [{"id": 7, "content": "+1",
                      "created_at": "2026-01-01T00:00:01Z",
                      "user": {"login": "sdaveas"}}]

        def fake_gh(*args, check=True):
            if args[0] == "issue":
                return json.dumps([issue])
            if args[0] == "pr":
                return "[]"
            return json.dumps(reactions)

        with mock.patch.object(agent, "gh", fake_gh):
            targets = agent.fetch_targets("o/r", {"sdaveas"})

        self.assertEqual(targets[0]["comments"][-1]["body"], "yes")
        self.assertTrue(targets[0]["comments"][-1]["reaction"])


class TriggerTest(unittest.TestCase):
    def _reaction(self) -> dict:
        return {
            "id": "reaction-7",
            "databaseId": "reaction-7",
            "createdAt": "2026-01-01T00:00:01Z",
            "body": "yes",
            "author": {"login": "sdaveas"},
            "reaction": True,
        }

    def test_reaction_triggers_even_on_someone_elses_issue(self) -> None:
        trig = self._reaction()
        issue = {"kind": "issue", "author": {"login": "stranger"},
                 "number": 1, "title": "t", "body": "b", "comments": [trig]}
        entry = {"watermark": ("2026-01-01T00:00:00Z", "")}

        self.assertIs(agent.pick_trigger(issue, entry, {"sdaveas"}), trig)

    def test_reaction_older_than_the_watermark_is_ignored(self) -> None:
        issue = {"kind": "issue", "author": {"login": "stranger"},
                 "number": 1, "title": "t", "body": "b",
                 "comments": [self._reaction()]}
        entry = {"watermark": ("2026-01-01T00:00:02Z", "")}

        self.assertIsNone(agent.pick_trigger(issue, entry, {"sdaveas"}))

    def test_reaction_is_not_replayed_as_a_comment_in_the_prompt(self) -> None:
        trig = self._reaction()
        issue = {"kind": "issue", "author": {"login": "stranger"},
                 "number": 1, "title": "t", "body": "b", "comments": [trig]}
        prompt = agent.build_prompt("brief", issue, {"sdaveas"},
                                    ("2026-01-01T00:00:00Z", ""), trig)

        self.assertNotIn("## Comments since the last run", prompt)
        self.assertIn("👍🏼 on your question means yes", prompt)


if __name__ == "__main__":
    unittest.main()
