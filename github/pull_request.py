# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Make one automatic change and open the pull request for it.

Only one run of each kind is ever in flight: while a pull request or a failure issue carrying the run's
label is open, this does nothing.

 - If the command fails without generating a commit, open an issue and pass on the failing exit code.
 - If the command fails after committing, open a draft PR with a note, and pass on the failing exit code.
 - Otherwise, open a regular PR and exit zero.

It pushes to origin with the deploy key of github/configure.py (so that CI starts), and opens the
pull request with the token in GH_TOKEN (usually the default GITHUB_TOKEN).

Everything a workflow decides is an option, so that `--help` is the whole contract. The rest comes from
what Actions sets around the run: GITHUB_REPOSITORY as the repository to work on, GITHUB_SERVER_URL and
GITHUB_RUN_ID to link back to it, and GITHUB_REF_NAME as the branch the pull request goes against. The
workflow sets GH_TOKEN, which gh reads.

`tine github pull-request` runs it with the gh that tine pins. git comes from the host. `tine github update`
makes one change for each update group of tine.toml, each with its own label, branch and pull request.
"""

import argparse
import os
import subprocess
import time
from pathlib import Path

from util import fail

# Actions points this at the checkout. Everything below runs there rather than wherever the caller
# happened to leave the working directory.
ROOT = Path(os.environ.get("GITHUB_WORKSPACE", ".")).resolve()

# The identity of the commits that this script makes.
AUTHOR = ("github-actions[bot]", "noreply@amutable.com")


def _output(command: list[str]) -> str:
    """Stripped stdout of a command, with its stderr left going to the log.

    UTF-8 rather than the locale's encoding: a commit message this reads into a pull request is
    git's bytes, and what a runner names in LANG is no business of the title it ends up with.
    """
    run = subprocess.run(command, cwd=ROOT, check=True, stdout=subprocess.PIPE, encoding="utf-8")
    return run.stdout.strip()


def git(*args: str) -> str:
    return _output(["git", *args])


# run() sets this to the gh program that its caller passes.
GH = "gh"


def gh(*args: str) -> str:
    return _output([GH, *args])


def run_url(repository: str) -> str:
    """This workflow run, for a human following a link out of what we open."""
    server = os.environ["GITHUB_SERVER_URL"]
    return f"{server}/{repository}/actions/runs/{os.environ['GITHUB_RUN_ID']}"


def ensure_label(label: str, description: str) -> None:
    """Create the label every run of this kind is found by; gh does not create one implicitly."""
    # `gh label list --search` also lists labels whose description contains a word of the label.
    names = gh("label", "list", "--search", label, "--limit", "1000", "--json", "name", "--jq", ".[].name")
    if label not in names.splitlines():
        gh("label", "create", label, "--color", "ededed", "--description", description)


def blocked(label: str) -> bool:
    """Whether something carrying the label is still open, and this run therefore has nothing to do."""
    # The REST API covers pull requests as well, unlike `gh issue list`.
    query = f"repos/{{owner}}/{{repo}}/issues?state=open&labels={label}"
    open_items = gh("api", query, "--jq", r'.[] | "::notice::#\(.number) \(.title) is still open"')
    if open_items:
        print(open_items)
    return bool(open_items)


def commit_change(command: str) -> tuple[str | None, int]:
    """Run the command that commits the change.

    Returns the commit it started from, None if it made none, and the command's exit status.
    """
    git("config", "user.name", AUTHOR[0])
    git("config", "user.email", AUTHOR[1])
    before = git("rev-parse", "HEAD")
    status = subprocess.run(command, shell=True, cwd=ROOT).returncode
    return (before if git("rev-parse", "HEAD") != before else None), status


def start_ci(name: str) -> None:
    """Re-push the branch of a pull request with ssh, so that its CI runs.

    A pull request opened with the default GITHUB_TOKEN does not start CI workflows.
    """
    # If we push before GitHub creates the approval-waiting run of the "opened" event, the PR only shows
    # the latter. To avoid the race, wait for the `pull_request` event run to appear.
    pushed = git("rev-parse", "HEAD")
    runs = f"repos/{{owner}}/{{repo}}/actions/runs?head_sha={pushed}&event=pull_request"
    deadline = time.monotonic() + 300
    while not int(gh("api", runs, "--jq", ".total_count")):
        if time.monotonic() > deadline:
            raise SystemExit(f"pull_request: no pull_request run for {pushed} after 5 minutes")
        time.sleep(5)

    # needs to change something to get a different SHA, so bump commit time
    later = int(git("log", "-1", "--format=%ct")) + 1
    amend = ["git", "commit", "--amend", "--no-edit"]
    subprocess.run(amend, cwd=ROOT, check=True, env=os.environ | {"GIT_COMMITTER_DATE": f"{later} +0000"})
    git("push", "--force", "origin", f"HEAD:refs/heads/{name}")


def open_pull_request(name: str, label: str, before: str, repository: str, draft_note: str) -> str:
    """Push what the command committed to the branch this run owns, and open its pull request.

    A non-empty draft_note opens it as a draft, with the note as the body's footer.
    """
    # The gate leaves at most one run of each kind in flight, so the branch is this run's own to
    # overwrite: the previous one's may still be there, merged and never deleted.
    git("push", "--force", "origin", f"HEAD:refs/heads/{name}")
    # --reverse: git log is newest-first, and these read in the order they were made.
    span = f"{before}..HEAD"
    log = git("log", "--reverse", "--format=%s%n%n%b", span)
    title = "; ".join(git("log", "--reverse", "--format=%s", span).splitlines())
    note = f"{draft_note}\n\n" if draft_note else ""
    # The blank line matters: a commit body ending in a list would swallow the line after it.
    body = f"{log}\n\n{note}Opened by {run_url(repository)}.\n"
    base = os.environ["GITHUB_REF_NAME"]
    options = ["--head", name, "--base", base, "--label", label, "--title", title, "--body", body]
    url = gh("pr", "create", *options, *(["--draft"] if draft_note else []))
    # A branch already known to be broken is not worth a CI run
    if not draft_note:
        start_ci(name)
    return url.rsplit("/", 1)[-1]


def report_failure(name: str, label: str, repository: str) -> str:
    """Open the issue that keeps runs of this kind paused until somebody closes it; its URL."""
    # Only ever one at a time, which the gate takes care of by looking for this same label.
    paused = f"Nothing was committed; {name} stays paused until this issue is closed."
    body = f"{paused}\n\n{run_url(repository)}\n"
    return gh("issue", "create", "--label", label, "--title", f"{name} is failing", "--body", body)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.description = __doc__.splitlines()[0]
    parser.add_argument("--name", required=True, help="what this run is, e.g. lock-boxes")
    parser.add_argument("--label-description", required=True, help="what the label bot-<name> means")
    parser.add_argument("--command", required=True, metavar="COMMAND", help="how to make the change")
    parser.add_argument(
        "--command-fail-note",
        default="",
        metavar="TEXT",
        help="draft PR description if --command fails after committing (default: name its exit status)",
    )


def _setup(program: str) -> str:
    """Point this module at the gh `program`, and return the repository that the workflow runs in."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        fail("pull-request runs in a GitHub Actions workflow, which sets the variables that it reads")
    global GH
    GH = program
    repository = os.environ["GITHUB_REPOSITORY"]
    # gh reads the repository from the environment, so put it there once for every child below.
    os.environ["GH_REPO"] = repository
    return repository


def change(
    name: str, label_description: str, command: str, fail_note: str, repository: str
) -> tuple[int, str | None, bool]:
    """Make one change, and open its pull request or its failure issue.

    Return the exit status of the command, the number of the pull request, and whether it is a draft.
    """
    label = f"bot-{name}"
    ensure_label(label, label_description)
    if blocked(label):
        return 0, None, False

    before, status = commit_change(command)
    if before is None:
        # Nothing committed is nothing to open, which is what the issue is for. Anything else
        # failing - a missing variable, a gh that cannot talk to the API - is this driver or its
        # workflow being wrong, and belongs in a traceback rather than in an issue.
        if status:
            print(f"::notice::opened {report_failure(name, label, repository)}")
        else:
            print(f"::notice::{name} found nothing to change")
        return status, None, False

    note = (fail_note or f"The command failed with exit status {status}.") if status else ""
    pull_request = open_pull_request(name, label, before, repository, note)
    # A draft is a run that went wrong, so it is worth an annotation rather than a line in a log.
    kind = "::warning::opened draft" if note else "::notice::opened"
    print(f"{kind} #{pull_request}")
    return status, pull_request, bool(note)


def run(args: argparse.Namespace, program: str) -> None:
    """Make the change that `args` describe, and open its pull request with the gh `program`."""
    repository = _setup(program)
    status, pull_request, draft = change(
        args.name, args.label_description, args.command, args.command_fail_note, repository
    )
    # What a caller with something left to do about the pull request reads.
    step_output = os.environ.get("GITHUB_OUTPUT")
    if pull_request is not None and step_output:
        with Path(step_output).open("a") as handle:
            handle.write(f"pull-request={pull_request}\ndraft={str(draft).lower()}\n")
    # Whatever failed fails the run as well, after the draft is open: a job that goes green is one
    # nobody looks at. Zero when nothing did.
    raise SystemExit(status)


def run_each(changes: list[tuple[str, str]], label_description: str, program: str) -> None:
    """Make each change of `changes`, a list of names and commands, with its own pull request."""
    repository = _setup(program)
    statuses = []
    start = git("rev-parse", "HEAD")
    for name, command in changes:
        try:
            status, _, _ = change(name, label_description, command, "", repository)
        except (subprocess.CalledProcessError, SystemExit) as error:
            # A gh or git command that fails for one change, such as a push that GitHub refuses, must not
            # stop the changes after it.
            print(f"::error::{name}: {error}")
            status = 1
        statuses.append(status)
        # Each change starts from the commit that the workflow checked out. The reset keeps untracked files,
        # because a project that ignores buck-out only in .git/info/exclude has an untracked buck-out on a
        # runner.
        git("reset", "--hard", start)
    # The run fails with the status of the first change that failed, after every change ran.
    raise SystemExit(next((status for status in statuses if status), 0))
