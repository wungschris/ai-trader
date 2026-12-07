"""Commit and push the local model archive (samples and latest fit) to GitHub.

    python tools/archive_model.py            # export, commit if changed, push
    python tools/archive_model.py --no-push  # export and commit only

Pushes authenticate with ``github_key`` from ``.env`` as the wungschris account and stop
if the token belongs to another account or lacks push access.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import dotenv_values

from services.local_model import LocalModel

REPO = "wungschris/ai-trader"
ACCOUNT = "wungschris"
ARCHIVE = "data/local_model"


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def github_login(token: str) -> tuple[str | None, bool]:
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "ai-trader-archive"}
    try:
        request = urllib.request.Request("https://api.github.com/user", headers=headers)
        with urllib.request.urlopen(request, timeout=15) as response:
            login = json.load(response).get("login")
        request = urllib.request.Request(
            f"https://api.github.com/repos/{REPO}", headers=headers
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            push = bool(json.load(response).get("permissions", {}).get("push"))
    except OSError as exc:
        print(f"GitHub check failed: {exc}")
        return None, False
    return login, push


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--no-push", action="store_true", help="export and commit without pushing"
    )
    args = parser.parse_args()
    model = LocalModel()
    report = model.export_archive()
    print(f"Archive: {report}")
    git("add", "--", ARCHIVE)
    if not git("status", "--porcelain", "--", ARCHIVE):
        print("Archive unchanged; nothing to commit")
        return 0
    info = model.info()
    state = "trained" if info.get("trained") else "untrained"
    message = (
        f"Archive local model: {report['samples']} samples, {state}\n\n"
        "Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
    )
    git("commit", "-q", "-m", message, "--", ARCHIVE)
    print(git("log", "-1", "--format=%h %s"))
    if args.no_push:
        return 0
    token = next(
        (
            v
            for k, v in dotenv_values(".env").items()
            if k.lower() == "github_key" and v
        ),
        None,
    )
    if not token:
        print("github_key missing from .env; commit kept locally, not pushed")
        return 1
    login, push = github_login(token)
    if login != ACCOUNT or not push:
        print(
            f"Token belongs to {login!r} with push={push}; expected {ACCOUNT}. Not pushed."
        )
        return 1
    helper = "!f() { echo username=" + ACCOUNT + "; echo password=$GITHUB_KEY; }; f"
    env = dict(os.environ, GITHUB_KEY=token)
    subprocess.run(
        [
            "git",
            "-c",
            "credential.helper=",
            "-c",
            f"credential.helper={helper}",
            "push",
            f"https://github.com/{REPO}.git",
            "HEAD:main",
        ],
        check=True,
        env=env,
    )
    print("Pushed to GitHub as wungschris")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
