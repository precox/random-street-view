import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from ci import publish_verified as publish
from deploy import update_release as update


TESTED = "a" * 40
OTHER = "b" * 40


def ref(sha, name=publish.MARKER_REF):
    return {"ref": name, "object": {"sha": sha}}


class MarkerTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_REPOSITORY": publish.REPOSITORY,
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_TOKEN": "fixture",
            "GITHUB_SHA": TESTED,
        }

    def test_pull_request_cannot_publish(self):
        self.env["GITHUB_EVENT_NAME"] = "pull_request"
        request = Mock()
        with self.assertRaises(ValueError):
            publish.publish(self.env, request)
        request.assert_not_called()

    def test_creates_marker_for_first_green_commit(self):
        request = Mock(side_effect=[ref(TESTED), None, ref(TESTED), ref(TESTED)])
        self.assertEqual(publish.publish(self.env, request), "verified")
        self.assertEqual(request.call_args, call("POST", "git/refs", {
            "ref": publish.MARKER_REF, "sha": TESTED,
        }))

    def test_main_change_after_marker_read_skips_write(self):
        request = Mock(side_effect=[ref(TESTED), ref(OTHER), ref(OTHER)])
        self.assertEqual(publish.publish(self.env, request), "stale")
        self.assertEqual(request.call_count, 3)

    def test_existing_marker_is_advanced_without_force(self):
        request = Mock(side_effect=[ref(TESTED), ref(OTHER), ref(TESTED), ref(TESTED)])
        self.assertEqual(publish.publish(self.env, request), "verified")
        self.assertEqual(request.call_args, call("PATCH", "git/refs/heads/ci-verified", {
            "sha": TESTED, "force": False,
        }))


class DeployTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.drop_in = root / "publisher.service.d" / "10-release.conf"
        self.releases = root / "releases"
        self.enterContext(patch.multiple(update, DROP_IN=self.drop_in, RELEASES=self.releases))

    def test_missing_or_mismatched_marker_prevents_deployment(self):
        for marker in ("", f"{OTHER}\t{update.VERIFIED}\n"):
            with self.subTest(marker=marker):
                refs = f"{TESTED}\t{update.MAIN}\n{marker}".encode("ascii")
                with patch.object(update, "git", return_value=refs) as git:
                    update.deploy()
                git.assert_called_once_with("ls-remote", "--refs", update.REMOTE, update.MAIN, update.VERIFIED)
        self.assertFalse(self.drop_in.exists())
        self.assertFalse(self.releases.exists())

    def test_only_a_still_verified_release_is_activated(self):
        with (
            patch.object(update, "verified_sha", side_effect=[TESTED, None]),
            patch.object(update, "stage_release", return_value=True) as stage,
            patch.object(update, "activate") as activate,
        ):
            update.deploy()
        stage.assert_called_once_with(TESTED, self.releases / TESTED)
        activate.assert_not_called()

    def test_failed_reload_restores_previous_drop_in(self):
        self.drop_in.parent.mkdir()
        self.drop_in.write_bytes(b"previous")
        failure = subprocess.CalledProcessError(1, ["systemctl", "daemon-reload"])
        with patch.object(update, "reload_systemd", side_effect=[failure, None]) as reload:
            with self.assertRaises(subprocess.CalledProcessError):
                update.activate(b"new", b"previous")
        self.assertEqual(self.drop_in.read_bytes(), b"previous")
        self.assertEqual(reload.call_count, 2)
