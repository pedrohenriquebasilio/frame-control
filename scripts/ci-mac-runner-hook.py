#!/usr/bin/env python3
"""Job-started hook for our own Mac runner: refuse code from any other repository.

The repository is public and a fork's pull request can edit runs-on, so this check
lives on the Mac, outside the workflow's control. See "Mac jobs in CI" in docs/testing.md."""
import json
import os
import sys

REPO = "saphid/frame-control"


def refusal(event_name, repository, event):
    """Why this job must not run here, or None."""
    if repository != REPO:
        return f"repository {repository!r} is not {REPO}"
    if event_name in ("push", "workflow_dispatch"):
        return None
    if event_name != "pull_request":
        return f"event {event_name!r} is not allowed"
    head = ((event.get("pull_request") or {}).get("head") or {}).get("repo") or {}
    if head.get("full_name") != REPO:
        return "the pull request comes from another repository"
    return None


def main():
    try:
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
            why = refusal(os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REPOSITORY"], json.load(f))
    except (KeyError, OSError, ValueError, AttributeError) as error:
        why = f"the job's event could not be read ({type(error).__name__})"
    if why:
        sys.exit(f"Refused by this Mac: {why}")


if __name__ == "__main__":
    main()
