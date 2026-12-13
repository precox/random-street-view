"""Advance the production marker to the exact commit tested on main."""

import json
import os
import re
import sys
from http.client import HTTPSConnection


REPOSITORY = "precox/random-street-view"
MAIN = "git/ref/heads/main"
MARKER = "git/ref/heads/ci-verified"
MARKER_REF = "refs/heads/ci-verified"


def github_request(token, method, path, body=None, *, missing_ok=False):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10",
        "Content-Type": "application/json",
        "User-Agent": REPOSITORY,
    }
    connection = HTTPSConnection("api.github.com", timeout=15)
    try:
        connection.request(method, f"/repos/{REPOSITORY}/{path}",
                           None if body is None else json.dumps(body), headers)
        response = connection.getresponse()
        if missing_ok and response.status == 404:
            return None
        if response.status not in {200, 201}:
            raise RuntimeError(f"GitHub API status {response.status}")
        return json.load(response)
    finally:
        connection.close()


def publish(env, request):
    sha = env.get("GITHUB_SHA", "")
    if not (
        env.get("GITHUB_ACTIONS") == "true"
        and env.get("GITHUB_REPOSITORY") == REPOSITORY
        and env.get("GITHUB_REF") == "refs/heads/main"
        and env.get("GITHUB_EVENT_NAME") in {"push", "workflow_dispatch"}
        and env.get("GITHUB_TOKEN")
        and re.fullmatch(r"[a-f0-9]{40}", sha)
    ):
        raise ValueError("Trusted main workflow required")

    if request("GET", MAIN)["object"]["sha"] != sha:
        return "stale"
    marker = request("GET", MARKER, missing_ok=True)
    if marker is not None and marker["object"]["sha"] == sha:
        return "already verified"
    if request("GET", MAIN)["object"]["sha"] != sha:
        return "stale"

    if marker is None:
        result = request("POST", "git/refs", {"ref": MARKER_REF, "sha": sha})
    else:
        result = request("PATCH", "git/refs/heads/ci-verified", {"sha": sha, "force": False})
    if result["ref"] != MARKER_REF or result["object"]["sha"] != sha:
        raise ValueError("GitHub returned an unexpected ref")
    return "verified"


if __name__ == "__main__":
    from functools import partial

    try:
        request = partial(github_request, os.environ.get("GITHUB_TOKEN", ""))
        print(f"Main CI marker: {publish(os.environ, request)}")
    except Exception as error:
        print(f"Could not publish the tested SHA ({type(error).__name__})", file=sys.stderr)
        sys.exit(1)
