# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Set up the deploy key that the workflows of github/pull_request.py push with.

A push with the default GITHUB_TOKEN starts no workflows, so CI would never run on the branch of a pull
request that github/pull_request.py opens. A push over SSH with a deploy key does start them.
"""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

from util import buck_output

# The workflows read the deploy key from `secrets.DEPLOY_KEY` with `environment: self`.
ENVIRONMENT = "self"
SECRET = "DEPLOY_KEY"
TITLE = "push to our own repo"


def setup_deploy_key(gh: str, root: Path, rotate: bool) -> None:
    """Add a deploy key and its secret, unless the repository has both and `rotate` is false."""

    def run(*args: str, stdin: str | None = None) -> str:
        return subprocess.run(
            [gh, *args], cwd=root, check=True, input=stdin, stdout=subprocess.PIPE, text=True
        ).stdout

    info = json.loads(run("repo", "view", "--json", "nameWithOwner,defaultBranchRef"))
    repo = info["nameWithOwner"]
    default_branch = info["defaultBranchRef"]["name"]

    # Only a workflow on the default branch can read the secrets of the environment. A workflow on the
    # branch of a pull request therefore cannot read the deploy key.
    environment = f"repos/{repo}/environments/{ENVIRONMENT}"
    policy = {"deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}
    run("api", "--method", "PUT", environment, "--input", "-", stdin=json.dumps(policy))
    policies = json.loads(run("api", f"{environment}/deployment-branch-policies"))["branch_policies"]
    if not any(entry["name"] == default_branch and entry["type"] == "branch" for entry in policies):
        policy_args = ["-f", f"name={default_branch}", "-f", "type=branch"]
        run("api", "--method", "POST", f"{environment}/deployment-branch-policies", *policy_args)

    # `gh repo deploy-key list --json` prints nothing at all for a repository without deploy keys.
    pages = json.loads(run("api", "--paginate", "--slurp", f"repos/{repo}/keys"))
    keys = [entry["id"] for page in pages for entry in page if entry["title"] == TITLE]
    secrets = json.loads(run("secret", "list", "--repo", repo, "--env", ENVIRONMENT, "--json", "name"))
    # GitHub removes a deploy key when the token that added it is revoked. The next run then adds a
    # new one.
    if keys and any(secret["name"] == SECRET for secret in secrets) and not rotate:
        print(f"configure: {repo} has a deploy key, left alone")
        return

    with tempfile.TemporaryDirectory() as directory:
        key = Path(directory) / "key"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", repo, "-f", str(key)], check=True
        )
        run("repo", "deploy-key", "add", "--repo", repo, "--allow-write", "--title", TITLE, f"{key}.pub")
        run("secret", "set", SECRET, "--repo", repo, "--env", ENVIRONMENT, stdin=key.read_text())
    # The old keys go last. If a step above fails, the secret still holds a key that the repository
    # accepts.
    for identifier in keys:
        run("repo", "deploy-key", "delete", "--repo", repo, str(identifier))
    print(f"configure: {repo} pushes with a new deploy key from the {ENVIRONMENT} environment's {SECRET}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="configure", description=__doc__.splitlines()[0])
    parser.add_argument("--gh", required=True, help="the gh program to run")
    parser.add_argument(
        "--rotate-deploy-key",
        action="store_true",
        help="replace the deploy key, even if the repository has one",
    )
    args = parser.parse_args()
    setup_deploy_key(args.gh, Path(buck_output("root", "--kind", "project")), args.rotate_deploy_key)


if __name__ == "__main__":
    main()
