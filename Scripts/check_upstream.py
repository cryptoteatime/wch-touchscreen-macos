#!/usr/bin/env python3
"""Report upstream commits for human review; never check out or execute upstream code."""
import argparse
from dataclasses import dataclass
import html
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

FORK = "cryptoteatime/wch-touchscreen-macos"
UPSTREAM = "mrnocreativity/xeneon-wch-touchscreen-driver-macos"
TITLE = "Upstream updates awaiting review"
START = "<!-- wch-upstream-review:start -->"
END = "<!-- wch-upstream-review:end -->"


class GitHub:
    def __init__(self, token=""):
        self.token = token

    def request(self, method, path, body=None):
        # Even a caller error cannot use this client to push, merge, or write
        # to the upstream project. The workflow token also lacks those rights.
        if method != "GET":
            allowed = (method == "POST" and path == f"/repos/{FORK}/issues") or (
                method == "PATCH" and re.fullmatch(rf"/repos/{re.escape(FORK)}/issues/[0-9]+", path))
            if not allowed:
                raise ValueError("Only the local repository's review issue can be changed")
        if not path.startswith("/repos/"):
            raise ValueError("Expected a repository API path")
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "WCH-Upstream-Check",
                   "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = None if body is None else json.dumps(body).encode()
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request("https://api.github.com" + path, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)
        except HTTPError as error:
            # Never print request headers or tokens, and never treat an API
            # failure as evidence that the fork is current.
            raise RuntimeError(f"GitHub returned HTTP {error.code} for {path}") from None
        except URLError:
            raise RuntimeError("Could not reach GitHub; the review report was not refreshed") from None


def sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("GitHub did not return a complete commit ID")
    return value


def text(value):
    # Commit subjects are display data, including any Markdown or @mentions.
    value = html.escape(value.splitlines()[0][:160] if value else "Untitled commit")
    return re.sub(r"([\\`*_{}\[\]()#+.!|])", r"\\\1", value).replace("@", "@\u200b")


@dataclass
class Snapshot:
    fork_sha: str
    upstream_sha: str
    merge_base: str
    pending: int
    commits: list

    @property
    def marker(self):
        # Changes to our own branch alone do not produce repeated notifications.
        return f"<!-- upstream={self.upstream_sha} base={self.merge_base} pending={self.pending} -->"

    def body(self):
        lines = [START, self.marker, ""]
        if self.pending:
            noun = "commit" if self.pending == 1 else "commits"
            lines += [f"Upstream has **{self.pending} {noun} awaiting review**.", "",
                      "Review the changes on an integration branch and run the Mac checks before merging. "
                      "Installing a driver build is a separate decision."]
        else:
            lines += ["All commits at the checked upstream revision are included in this fork.", "",
                      "This checks source history only; it does not check or update an installed driver."]
        compare = f"https://github.com/{FORK}/compare/{self.fork_sha}...{self.upstream_sha}"
        lines += ["", f"[Compare changes]({compare}) · "
                  f"[Upstream revision](https://github.com/{UPSTREAM}/commit/{self.upstream_sha}) · "
                  f"[Integration guide](https://github.com/{FORK}/blob/main/docs/upstream-integration.md)"]
        if self.pending:
            lines += ["", "Commits to review:", ""]
            for commit in self.commits[:20]:
                commit_sha = sha(commit["sha"])
                lines.append(f"- [{commit_sha[:7]}](https://github.com/{UPSTREAM}/commit/{commit_sha}) "
                             + text(commit["commit"]["message"]))
            if self.pending > len(self.commits[:20]):
                lines += ["", "The comparison link contains the remaining commits."]
        lines += ["", "This report checks GitHub metadata. It does not merge changes, run upstream code, "
                  "create releases, or install software.", END]
        return "\n".join(lines)


def inspect(api):
    heads = []
    for repo in (FORK, UPSTREAM):
        branch = api.request("GET", f"/repos/{repo}")["default_branch"]
        heads.append(sha(api.request("GET", f"/repos/{repo}/commits/{quote(branch, safe='')}")["sha"]))
    comparison = api.request("GET", f"/repos/{FORK}/compare/{heads[0]}...{heads[1]}?per_page=100")
    pending = comparison["ahead_by"]  # head is upstream, base is our fork
    if type(pending) is not int or pending < 0 or comparison["status"] not in (
            "ahead", "behind", "identical", "diverged"):
        raise ValueError("Unexpected comparison response")
    return Snapshot(heads[0], heads[1], sha(comparison["merge_base_commit"]["sha"]),
                    pending, comparison["commits"])


def find_report(api):
    matches = []
    for page in range(1, 101):
        issues = api.request("GET", f"/repos/{FORK}/issues?state=all&per_page=100&page={page}")
        for issue in issues:
            if (not issue.get("pull_request") and START in (issue.get("body") or "") and
                    issue.get("user", {}).get("login") == "github-actions[bot]"):
                matches.append(issue)
        if len(issues) < 100:
            if len(matches) > 1:
                raise RuntimeError("Multiple automated review reports found; refusing to update an arbitrary issue")
            return matches[0] if matches else None
    raise RuntimeError("Issue listing did not finish; refusing to create a duplicate report")


def publish(api, snapshot):
    report = find_report(api)
    body = snapshot.body()
    if report is None:
        if snapshot.pending == 0:
            return "Upstream is current; no review issue needed."
        result = api.request("POST", f"/repos/{FORK}/issues", {"title": TITLE, "body": body})
        return "Opened review report: " + result["html_url"]
    previous = report["body"]
    if previous.count(START) != 1 or previous.count(END) != 1 or previous.index(END) < previous.index(START):
        raise RuntimeError("The report's managed section was edited; refusing to overwrite it")
    if snapshot.marker in previous and (snapshot.pending > 0 or report["state"] == "closed"):
        # Respect a manually closed report until upstream changes again.
        return "No new upstream changes: " + report["html_url"]
    start, end = previous.index(START), previous.index(END) + len(END)
    updated = previous[:start] + body + previous[end:]
    result = api.request("PATCH", f"/repos/{FORK}/issues/{report['number']}",
                         {"body": updated, "state": "open" if snapshot.pending else "closed"})
    return "Updated review report: " + result["html_url"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true", help="Update the bot's review issue from the main-branch workflow")
    args = parser.parse_args()
    if args.publish and (os.environ.get("GITHUB_REPOSITORY") != FORK or
                         os.environ.get("GITHUB_REF") != "refs/heads/main" or
                         not os.environ.get("GH_TOKEN")):
        parser.error("Publishing requires the repository's authenticated main-branch workflow")
    api = GitHub(os.environ.get("GH_TOKEN", ""))
    snapshot = inspect(api)
    outcome = publish(api, snapshot) if args.publish else "Preview only; no GitHub changes made."
    summary = f"{outcome}\n\n{snapshot.body()}\n"
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as stream:
            stream.write(summary)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"Upstream check failed: {error}", file=sys.stderr)
        sys.exit(1)
