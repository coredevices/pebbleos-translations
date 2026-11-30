# SPDX-FileCopyrightText: 2026 Core Devices LLC
# SPDX-License-Identifier: Apache-2.0

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import weblate_lock_alert as lock_alert


def _json_response(payload):
    response = MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps(payload).encode(
        "utf-8"
    )
    return response


class WeblateLockAlertTest(unittest.TestCase):
    def test_lock_status_and_changes_requests_use_token_user_agent_and_no_redirects(
        self,
    ):
        opener = MagicMock()
        opener.open.side_effect = [
            _json_response({"locked": True}),
            _json_response({"results": []}),
        ]
        with patch.object(lock_alert, "build_opener", return_value=opener):
            self.assertTrue(
                lock_alert.fetch_lock_status("pebbleos/watch", "secret-token")
            )
            self.assertIsNone(
                lock_alert.fetch_latest_lock_event("pebbleos/watch", "secret-token")
            )

        self.assertEqual(opener.open.call_count, 2)
        lock_req = opener.open.call_args_list[0].args[0]
        changes_req = opener.open.call_args_list[1].args[0]
        self.assertEqual(
            lock_req.full_url,
            "https://translate.repebble.com/api/components/pebbleos/watch/lock/",
        )
        self.assertEqual(
            changes_req.full_url,
            "https://translate.repebble.com/api/components/pebbleos/watch/changes/"
            "?action=14&action=15",
        )
        for req in (lock_req, changes_req):
            self.assertEqual(req.get_header("Authorization"), "Token secret-token")
            self.assertEqual(
                req.get_header("User-agent"), "pebble-language-pack-publisher/0.1"
            )
            self.assertEqual(req.get_header("Accept"), "application/json")

        with self.assertRaises(ValueError):
            lock_alert.NoRedirects().redirect_request(
                None, None, 302, "", {}, "https://untrusted.invalid"
            )

    def test_fetch_latest_lock_event_picks_newest_and_handles_unlock_or_403(self):
        opener = MagicMock()
        opener.open.return_value = _json_response(
            {
                "results": [
                    {
                        "id": 10,
                        "action": lock_alert.ACTION_LOCK,
                        "timestamp": "2026-11-30T10:00:00Z",
                        "user": "https://translate.repebble.com/api/users/alice/",
                        "details": {},
                    },
                    {
                        "id": 12,
                        "action": lock_alert.ACTION_LOCK,
                        "timestamp": "2026-11-30T12:00:00Z",
                        "user": "https://translate.repebble.com/api/users/bob/",
                        "details": {"auto": True},
                    },
                    {
                        "id": 11,
                        "action": lock_alert.ACTION_UNLOCK,
                        "timestamp": "2026-11-30T11:00:00Z",
                        "user": "alice",
                        "details": {},
                    },
                ]
            }
        )
        with patch.object(lock_alert, "build_opener", return_value=opener):
            event = lock_alert.fetch_latest_lock_event("pebbleos/watch", "tok")
        self.assertIsNotNone(event)
        self.assertEqual(event["id"], 12)
        self.assertEqual(event["user"], "bob")
        self.assertEqual(event["details"], {"auto": True})
        self.assertEqual(
            event["timestamp"], datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        )

        opener.open.return_value = _json_response(
            {
                "results": [
                    {
                        "id": 12,
                        "action": lock_alert.ACTION_LOCK,
                        "timestamp": "2026-11-30T12:00:00Z",
                    },
                    {
                        "id": 13,
                        "action": lock_alert.ACTION_UNLOCK,
                        "timestamp": "2026-11-30T12:05:00Z",
                    },
                ]
            }
        )
        with patch.object(lock_alert, "build_opener", return_value=opener):
            self.assertIsNone(
                lock_alert.fetch_latest_lock_event("pebbleos/watch", "tok")
            )

        err_403 = HTTPError(
            "https://translate.repebble.com/api/components/pebbleos/watch/changes/",
            403,
            "Forbidden",
            {},
            BytesIO(b""),
        )
        opener.open.side_effect = err_403
        try:
            with (
                patch.object(lock_alert, "build_opener", return_value=opener),
                patch("sys.stderr", new=MagicMock()),
            ):
                self.assertIsNone(
                    lock_alert.fetch_latest_lock_event("pebbleos/watch", "tok")
                )
        finally:
            err_403.close()

        err_401 = HTTPError(
            "https://translate.repebble.com/api/components/pebbleos/watch/changes/",
            401,
            "Unauthorized",
            {},
            BytesIO(b""),
        )
        opener.open.side_effect = err_401
        try:
            with (
                patch.object(lock_alert, "build_opener", return_value=opener),
                self.assertRaises(HTTPError),
            ):
                lock_alert.fetch_latest_lock_event("pebbleos/watch", "tok")
        finally:
            err_401.close()

    def test_below_threshold_lock_does_not_alert_and_tracks_state(self):
        lock_time = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        now = lock_time + timedelta(minutes=10)
        result = lock_alert.evaluate_lock_state(
            locked=True,
            lock_event={"id": 42, "timestamp": lock_time, "user": "ci", "details": {}},
            state=dict(lock_alert.EMPTY_STATE),
            now=now,
            threshold_seconds=30 * 60,
        )
        self.assertEqual(result["action"], "none")
        self.assertTrue(result["state_changed"])
        self.assertEqual(result["duration_seconds"], 600)
        self.assertTrue(result["state"]["locked"])
        self.assertEqual(result["state"]["first_seen_locked_at"], lock_time.isoformat())
        self.assertIsNone(result["state"]["alerted_lock_key"])

    def test_above_threshold_lock_alerts_once_and_deduplicates(self):
        lock_time = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        event = {"id": 42, "timestamp": lock_time, "user": "ci", "details": {}}
        first = lock_alert.evaluate_lock_state(
            locked=True,
            lock_event=event,
            state=dict(lock_alert.EMPTY_STATE),
            now=lock_time + timedelta(minutes=35),
            threshold_seconds=30 * 60,
        )
        self.assertEqual(first["action"], "notify_locked")
        self.assertTrue(first["state_changed"])
        self.assertEqual(first["state"]["alerted_lock_key"], "change:42")

        second = lock_alert.evaluate_lock_state(
            locked=True,
            lock_event=event,
            state=first["state"],
            now=lock_time + timedelta(minutes=50),
            threshold_seconds=30 * 60,
        )
        self.assertEqual(second["action"], "none")
        self.assertFalse(second["state_changed"])

        unlocked = lock_alert.evaluate_lock_state(
            locked=False,
            lock_event=None,
            state=second["state"],
            now=lock_time + timedelta(minutes=60),
            threshold_seconds=30 * 60,
        )
        self.assertEqual(unlocked["action"], "notify_unlocked")

        new_lock_time = lock_time + timedelta(minutes=90)
        third = lock_alert.evaluate_lock_state(
            locked=True,
            lock_event={
                "id": 99,
                "timestamp": new_lock_time,
                "user": "jp",
                "details": {},
            },
            state=unlocked["state"],
            now=new_lock_time + timedelta(minutes=31),
            threshold_seconds=30 * 60,
        )
        self.assertEqual(third["action"], "notify_locked")
        self.assertEqual(third["state"]["alerted_lock_key"], "change:99")

    def test_unlock_after_alert_sends_single_recovery_and_clears_state(self):
        lock_time = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        alerted = lock_alert.evaluate_lock_state(
            locked=True,
            lock_event={"id": 42, "timestamp": lock_time, "user": "ci", "details": {}},
            state=dict(lock_alert.EMPTY_STATE),
            now=lock_time + timedelta(minutes=40),
            threshold_seconds=30 * 60,
        )
        recovered = lock_alert.evaluate_lock_state(
            locked=False,
            lock_event=None,
            state=alerted["state"],
            now=lock_time + timedelta(minutes=55),
            threshold_seconds=30 * 60,
        )
        self.assertEqual(recovered["action"], "notify_unlocked")
        self.assertTrue(recovered["state_changed"])
        self.assertEqual(recovered["duration_seconds"], 55 * 60)
        self.assertEqual(recovered["state"], lock_alert.EMPTY_STATE)

        idle = lock_alert.evaluate_lock_state(
            locked=False,
            lock_event=None,
            state=recovered["state"],
            now=lock_time + timedelta(minutes=70),
            threshold_seconds=30 * 60,
        )
        self.assertEqual(idle["action"], "none")
        self.assertFalse(idle["state_changed"])

        brief_lock = lock_alert.evaluate_lock_state(
            locked=True,
            lock_event={"id": 43, "timestamp": lock_time, "user": "ci", "details": {}},
            state=dict(lock_alert.EMPTY_STATE),
            now=lock_time + timedelta(minutes=5),
            threshold_seconds=30 * 60,
        )
        brief_unlock = lock_alert.evaluate_lock_state(
            locked=False,
            lock_event=None,
            state=brief_lock["state"],
            now=lock_time + timedelta(minutes=10),
            threshold_seconds=30 * 60,
        )
        self.assertEqual(brief_unlock["action"], "none")
        self.assertTrue(brief_unlock["state_changed"])
        self.assertEqual(brief_unlock["state"], lock_alert.EMPTY_STATE)

    def test_fallback_without_changes_event_tracks_first_seen_and_avoids_double_alert(
        self,
    ):
        t0 = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        first = lock_alert.evaluate_lock_state(
            locked=True,
            lock_event=None,
            state=dict(lock_alert.EMPTY_STATE),
            now=t0,
            threshold_seconds=30 * 60,
        )
        self.assertEqual(first["action"], "none")
        self.assertTrue(first["state_changed"])
        self.assertEqual(first["state"]["first_seen_locked_at"], t0.isoformat())

        second = lock_alert.evaluate_lock_state(
            locked=True,
            lock_event=None,
            state=first["state"],
            now=t0 + timedelta(minutes=31),
            threshold_seconds=30 * 60,
        )
        self.assertEqual(second["action"], "notify_locked")
        self.assertEqual(second["state"]["alerted_lock_key"], f"seen:{t0.isoformat()}")

        third = lock_alert.evaluate_lock_state(
            locked=True,
            lock_event={
                "id": 77,
                "timestamp": t0 - timedelta(minutes=2),
                "user": "ci",
                "details": {},
            },
            state=second["state"],
            now=t0 + timedelta(minutes=46),
            threshold_seconds=30 * 60,
        )
        self.assertEqual(third["action"], "none")
        self.assertFalse(third["state_changed"])

    def test_message_formatting_manual_auto_and_recovery(self):
        self.assertEqual(lock_alert.format_duration(45), "<1m")
        self.assertEqual(lock_alert.format_duration(45 * 60), "45m")
        self.assertEqual(lock_alert.format_duration(75 * 60), "1h 15m")
        self.assertEqual(lock_alert.format_duration(51 * 3600), "2d 3h")
        self.assertEqual(
            lock_alert.extract_username("https://translate.repebble.com/api/users/jp/"),
            "jp",
        )

        since = datetime(2026, 11, 30, 14, 5, tzinfo=timezone.utc)
        manual_msg = lock_alert.format_locked_message(
            "pebbleos/watch",
            45 * 60,
            since,
            {"id": 1, "timestamp": since, "user": "pebbleos-source-ci", "details": {}},
        )
        self.assertIn("*45m*", manual_msg)
        self.assertIn("since 2026-11-30 14:05 UTC", manual_msg)
        self.assertIn("locked by `pebbleos-source-ci`", manual_msg)
        self.assertIn(
            "<https://translate.repebble.com/projects/pebbleos/watch/|view component>",
            manual_msg,
        )

        auto_msg = lock_alert.format_locked_message(
            "pebbleos/watch",
            75 * 60,
            since,
            {"id": 2, "timestamp": since, "user": None, "details": {"auto": True}},
        )
        self.assertIn("*1h 15m*", auto_msg)
        self.assertIn("automatically locked by Weblate", auto_msg)

        recovery_msg = lock_alert.format_unlocked_message("pebbleos/watch", 75 * 60)
        self.assertIn("`pebbleos/watch` is unlocked again", recovery_msg)
        self.assertIn("(was locked for ~1h 15m)", recovery_msg)

    def test_post_slack_message_checks_ok_flag_and_headers(self):
        opener = MagicMock()
        opener.open.return_value = _json_response({"ok": True, "ts": "123.456"})
        with patch.object(lock_alert, "build_opener", return_value=opener):
            payload = lock_alert.post_slack_message(
                "xoxb-secret-token", "C01234567", "hello"
            )
        self.assertTrue(payload["ok"])
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://slack.com/api/chat.postMessage")
        self.assertEqual(
            request.get_header("Authorization"), "Bearer xoxb-secret-token"
        )
        self.assertEqual(
            json.loads(request.data.decode("utf-8")),
            {"channel": "C01234567", "text": "hello"},
        )

        opener.open.return_value = _json_response(
            {"ok": False, "error": "channel_not_found"}
        )
        with (
            patch.object(lock_alert, "build_opener", return_value=opener),
            self.assertRaises(RuntimeError) as ctx,
        ):
            lock_alert.post_slack_message("xoxb-secret-token", "C01234567", "hello")
        self.assertIn("channel_not_found", str(ctx.exception))
        self.assertNotIn("xoxb-secret-token", str(ctx.exception))

    def test_main_dry_run_does_not_require_slack_token_or_mutate_state_and_writes_github_output(
        self,
    ):
        old_ts = (datetime.now(timezone.utc) - timedelta(minutes=45)).isoformat()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            state_path = tmp / "state.json"
            state_path.write_text(json.dumps(lock_alert.EMPTY_STATE), encoding="utf-8")
            gh_out = tmp / "github_output.txt"

            opener = MagicMock()
            opener.open.side_effect = [
                _json_response({"locked": True}),
                _json_response(
                    {
                        "results": [
                            {
                                "id": 55,
                                "action": lock_alert.ACTION_LOCK,
                                "timestamp": old_ts,
                                "user": "ci",
                                "details": {},
                            }
                        ]
                    }
                ),
            ]
            with (
                patch.dict(os.environ, {"WEBLATE_API_TOKEN": "wl-tok"}, clear=True),
                patch.object(lock_alert, "build_opener", return_value=opener),
                patch("sys.stdout", new=MagicMock()),
            ):
                lock_alert.main(
                    [
                        "--state-file",
                        str(state_path),
                        "--github-output",
                        str(gh_out),
                        "--dry-run",
                    ]
                )

            self.assertEqual(opener.open.call_count, 2)
            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8")),
                lock_alert.EMPTY_STATE,
            )
            self.assertEqual(
                gh_out.read_text(encoding="utf-8"),
                "action=notify_locked\nstate_changed=false\n",
            )

            with (
                patch.dict(os.environ, {"WEBLATE_API_TOKEN": "wl-tok"}, clear=True),
                self.assertRaisesRegex(ValueError, "SLACK_BOT_TOKEN"),
            ):
                lock_alert.main(["--state-file", str(state_path)])

            with (
                patch.dict(
                    os.environ,
                    {"WEBLATE_API_TOKEN": "wl-tok", "SLACK_BOT_TOKEN": "xoxb-tok"},
                    clear=True,
                ),
                self.assertRaisesRegex(ValueError, "SLACK_CHANNEL"),
            ):
                lock_alert.main(["--state-file", str(state_path)])

            gh_live = tmp / "github_output_live.txt"
            live_stdout = StringIO()
            opener.open.side_effect = [
                _json_response({"locked": True}),
                _json_response(
                    {
                        "results": [
                            {
                                "id": 55,
                                "action": lock_alert.ACTION_LOCK,
                                "timestamp": old_ts,
                                "user": "ci",
                                "details": {},
                            }
                        ]
                    }
                ),
                _json_response({"ok": True}),
            ]
            with (
                patch.dict(
                    os.environ,
                    {
                        "WEBLATE_API_TOKEN": "wl-tok",
                        "SLACK_BOT_TOKEN": "xoxb-tok",
                        "SLACK_CHANNEL": "C01234567",
                    },
                    clear=True,
                ),
                patch.object(lock_alert, "build_opener", return_value=opener),
                patch("sys.stdout", new=live_stdout),
            ):
                lock_alert.main(
                    ["--state-file", str(state_path), "--github-output", str(gh_live)]
                )

            self.assertNotIn("C01234567", live_stdout.getvalue())
            self.assertIn("notifying Slack", live_stdout.getvalue())

            self.assertEqual(opener.open.call_count, 5)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["locked"])
            self.assertEqual(saved["alerted_lock_key"], "change:55")
            self.assertEqual(
                gh_live.read_text(encoding="utf-8"),
                "action=notify_locked\nstate_changed=true\n",
            )

    def test_corrupt_state_file_recovers_cleanly(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            state_path.write_text("{not valid json", encoding="utf-8")
            with patch("sys.stderr", new=MagicMock()):
                self.assertEqual(
                    lock_alert.load_state(state_path), lock_alert.EMPTY_STATE
                )
            state_path.write_text("[]", encoding="utf-8")
            with patch("sys.stderr", new=MagicMock()):
                self.assertEqual(
                    lock_alert.load_state(state_path), lock_alert.EMPTY_STATE
                )
