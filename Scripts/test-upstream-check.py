#!/usr/bin/env python3
"""Verify comparison direction, notification behavior, and write boundaries offline."""
import unittest
from unittest.mock import patch
from check_upstream import END, FORK, START, UPSTREAM, GitHub, Snapshot, inspect, publish

A, B, C = "a" * 40, "b" * 40, "c" * 40


def snapshot(pending=2, upstream=B, fork=A):
    commits = [{"sha": upstream, "commit": {"message": "Improve touch mapping"}}] if pending else []
    return Snapshot(fork, upstream, C, pending, commits)


def issue(value, state="open", author="github-actions[bot]"):
    return {"number": 7, "body": value.body(), "state": state,
            "user": {"login": author}, "html_url": f"https://github.com/{FORK}/issues/7"}


class FakeAPI:
    def __init__(self, issues=None):
        self.issues = issues or []
        self.writes = []

    def request(self, method, path, body=None):
        if method == "GET":
            return self.issues
        self.writes.append((method, path, body))
        return {"html_url": f"https://github.com/{FORK}/issues/7"}


class UpstreamCheckTests(unittest.TestCase):
    def test_comparison_counts_upstream_commits_not_our_additions(self):
        with patch.object(GitHub, "request", side_effect=[
            {"default_branch": "main"}, {"sha": A}, {"default_branch": "main"}, {"sha": B},
            {"status": "diverged", "ahead_by": 4, "behind_by": 22,
             "merge_base_commit": {"sha": C}, "commits": []}
        ]) as request:
            result = inspect(GitHub())
        self.assertEqual(result.pending, 4)
        self.assertIn(f"/{A}...{B}?", request.call_args.args[1])

    def test_current_fork_creates_no_issue(self):
        api = FakeAPI()
        publish(api, snapshot(0))
        self.assertEqual(api.writes, [])

    def test_first_update_creates_one_report(self):
        api = FakeAPI()
        publish(api, snapshot())
        self.assertEqual(len(api.writes), 1)
        self.assertEqual(api.writes[0][:2], ("POST", f"/repos/{FORK}/issues"))

    def test_unchanged_upstream_and_our_own_commits_stay_quiet(self):
        api = FakeAPI([issue(snapshot())])
        publish(api, snapshot(fork="d" * 40))
        self.assertEqual(api.writes, [])

    def test_manually_closed_report_stays_closed_for_same_update(self):
        api = FakeAPI([issue(snapshot(), state="closed")])
        publish(api, snapshot())
        self.assertEqual(api.writes, [])

    def test_new_upstream_reopens_existing_report_and_preserves_notes(self):
        saved = issue(snapshot(), state="closed")
        saved["body"] = "Maintainer notes above.\n" + saved["body"] + "\nNotes below."
        api = FakeAPI([saved])
        publish(api, snapshot(upstream="d" * 40))
        method, path, body = api.writes[0]
        self.assertEqual((method, path, body["state"]), ("PATCH", f"/repos/{FORK}/issues/7", "open"))
        self.assertTrue(body["body"].startswith("Maintainer notes above."))
        self.assertTrue(body["body"].endswith("Notes below."))

    def test_integrated_updates_close_the_report(self):
        api = FakeAPI([issue(snapshot())])
        publish(api, snapshot(0))
        self.assertEqual(api.writes[0][2]["state"], "closed")

    def test_user_authored_marker_cannot_redirect_bot_writes(self):
        api = FakeAPI([issue(snapshot(), author="someone-else")])
        publish(api, snapshot())
        self.assertEqual(api.writes[0][0], "POST")

    def test_duplicate_reports_and_damaged_sections_fail_without_writing(self):
        damaged = issue(snapshot())
        damaged["body"] = damaged["body"].replace(END, "")
        for reports in ([issue(snapshot()), issue(snapshot())], [damaged]):
            with self.subTest(reports=reports):
                api = FakeAPI(reports)
                with self.assertRaises(RuntimeError):
                    publish(api, snapshot())
                self.assertEqual(api.writes, [])

    def test_failed_comparison_does_not_turn_into_current_state(self):
        with patch.object(GitHub, "request", side_effect=RuntimeError("GitHub unavailable")):
            with self.assertRaises(RuntimeError):
                inspect(GitHub())

    def test_api_rejects_merges_references_and_upstream_issue_writes(self):
        for method, path in [("PUT", f"/repos/{FORK}/pulls/1/merge"),
                             ("PATCH", f"/repos/{FORK}/git/refs/heads/main"),
                             ("POST", f"/repos/{UPSTREAM}/issues")]:
            with self.subTest(path=path), patch("check_upstream.urlopen") as open_url:
                with self.assertRaises(ValueError):
                    GitHub().request(method, path, {})
                open_url.assert_not_called()

    def test_commit_subjects_cannot_inject_mentions_or_report_markers(self):
        value = snapshot()
        value.commits[0]["commit"]["message"] = "@someone " + END + " [link](bad)\nprivate body"
        body = value.body()
        self.assertEqual(body.count(START), 1)
        self.assertEqual(body.count(END), 1)
        self.assertNotIn("@someone", body)
        self.assertNotIn("private body", body)
        self.assertNotIn("[link](bad)", body)


if __name__ == "__main__":
    unittest.main()
