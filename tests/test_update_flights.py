"""Offline checks: python3 -m unittest discover -s tests -v"""
import io
import json
import runpy
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError

from scripts import update_flights as flights

NOW = datetime(2026, 12, 25, 20, 56, 28, 500000, tzinfo=timezone.utc)
ADS_B = b'{"ac":[{"lat":58.8767,"lon":5.6378,"seen_pos":1,"flight":" SK123 "}]}'
AVINOR = b"""<airport name="SVG"><flights lastUpdate="2026-12-25T20:56:00Z">
<flight><arr_dep>A</arr_dep><schedule_time>2026-12-25T21:00:00Z</schedule_time>
<flight_id>SK123</flight_id><airport>OSL</airport></flight></flights></airport>"""


def error(retry_after=None, code=429):
    headers = Message()
    if retry_after is not None:
        headers["retry-after"] = retry_after
    return HTTPError("https://example.invalid", code, "error", headers, io.BytesIO())


class FlightUpdateTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "data.json"
        self.previous = b'{"updated_at":"2026-12-25T19:00:00Z","aircraft":[],"flights":[]}\n'
        self.path.write_bytes(self.previous)
        self.urlopen = self.enterContext(patch("urllib.request.urlopen"))
        self.sleep = self.enterContext(patch("time.sleep"))
        self.enterContext(patch("random.random", return_value=0.25))
        self.enterContext(patch.object(flights, "datetime", wraps=datetime)).now.return_value = NOW
        self.log = self.enterContext(patch("sys.stderr", new_callable=io.StringIO))

    def assert_preserved(self):
        self.assertEqual(self.path.read_bytes(), self.previous)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_retry_only_avinor_and_replace_complete_snapshot(self):
        limited = error(" 7 ")
        self.urlopen.side_effect = [io.BytesIO(ADS_B), limited, io.BytesIO(AVINOR)]
        flights.update(self.path)
        self.sleep.assert_called_once_with(7)
        self.assertTrue(limited.closed)
        hosts = [c.args[0].host for c in self.urlopen.call_args_list]
        self.assertEqual(hosts, ["api.adsb.lol", "asrv.avinor.no", "asrv.avinor.no"])
        self.assertIn("Avinor: HTTP 429, attempt 1/3", self.log.getvalue())
        self.assertIn("Avinor: recovered on attempt 2/3", self.log.getvalue())
        snapshot = json.loads(self.path.read_bytes())
        self.assertEqual(snapshot["aircraft"][0]["flight"], "SK123")
        self.assertEqual(snapshot["flights"][0]["id"], "SK123")
        self.assertEqual(snapshot["avinor_last_update"], "2026-12-25T20:56:00Z")
        self.assertEqual(snapshot["updated_at"], "2026-12-25T20:56:28.500000Z")

    def test_http_date_rounds_up_and_expired_date_does_not_spin(self):
        self.urlopen.side_effect = [
            error("Fri, 25 Dec 2026 20:56:36 GMT"), error("Fri, 25 Dec 2026 20:55:00 GMT"),
            io.BytesIO(ADS_B), io.BytesIO(AVINOR),
        ]
        flights.update(self.path)
        self.assertEqual(self.sleep.call_args_list, [call(8), call(1)])

    def test_missing_and_invalid_header_use_bounded_backoff(self):
        self.urlopen.side_effect = [error(), error("bad"), error("20")]
        with self.assertRaisesRegex(RuntimeError, "ADS-B: HTTP 429, attempt 3/3"):
            flights.update(self.path)
        self.assertEqual(self.urlopen.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [call(2.25), call(4.25)])
        self.assert_preserved()

    def test_long_retry_after_is_never_shortened(self):
        self.urlopen.side_effect = [io.BytesIO(ADS_B), error("120")]
        with self.assertRaisesRegex(RuntimeError, "Avinor: HTTP 429.*120s exceeds budget"):
            flights.update(self.path)
        self.sleep.assert_not_called()
        self.assertEqual(self.urlopen.call_count, 2)
        self.assert_preserved()

    def test_elapsed_time_reduces_timeout_and_prevents_second_wait(self):
        self.urlopen.side_effect = [error("60"), error("12")]
        with patch("time.monotonic", side_effect=[0, 0, 0, 61, 61]):
            with self.assertRaisesRegex(RuntimeError, "ADS-B: HTTP 429.*exceeds budget"):
                flights.update(self.path)
        self.assertEqual(self.urlopen.call_args.kwargs["timeout"], 9)
        self.sleep.assert_called_once_with(60)
        self.assert_preserved()

    def test_other_http_errors_fail_without_retry(self):
        self.urlopen.side_effect = [io.BytesIO(ADS_B), error("5", code=403)]
        with self.assertRaisesRegex(RuntimeError, "Avinor: HTTP 403"):
            flights.update(self.path)
        self.sleep.assert_not_called()
        self.assert_preserved()

    def test_invalid_feed_never_replaces_previous_snapshot(self):
        for source, bodies in [
            ("ADS-B", [b"{"]), ("ADS-B", [b'{"ac":null}']),
            ("Avinor", [ADS_B, b"<"]), ("Avinor", [ADS_B, b'<airport name="SVG"/>']),
            ("Avinor", [ADS_B, b'<airport name="OSL"><flights/></airport>']),
        ]:
            with self.subTest(source=source, bodies=bodies):
                self.urlopen.side_effect = [io.BytesIO(body) for body in bodies]
                with self.assertRaisesRegex(RuntimeError, source):
                    flights.update(self.path)
                self.assert_preserved()
        self.sleep.assert_not_called()

    def test_valid_empty_feeds_can_replace_old_data(self):
        self.urlopen.side_effect = [
            io.BytesIO(b'{"ac":[]}'), io.BytesIO(b'<airport name="SVG"><flights/></airport>'),
        ]
        flights.update(self.path)
        snapshot = json.loads(self.path.read_bytes())
        self.assertEqual(snapshot["airport"], "SVG")
        self.assertEqual(snapshot["aircraft"], [])
        self.assertEqual(snapshot["flights"], [])

    def test_partial_write_failure_cleans_up_staging_file(self):
        def fail(snapshot, out, **kwargs):
            out.write("{")
            raise OSError("disk full")

        self.urlopen.side_effect = [io.BytesIO(ADS_B), io.BytesIO(AVINOR)]
        with patch.object(flights.json, "dump", side_effect=fail):
            with self.assertRaisesRegex(OSError, "disk full"):
                flights.update(self.path)
        self.assert_preserved()

    def test_replace_failure_preserves_previous_snapshot(self):
        self.urlopen.side_effect = [io.BytesIO(ADS_B), io.BytesIO(AVINOR)]
        with patch.object(Path, "replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                flights.update(self.path)
        self.assert_preserved()

    def test_cli_blocks_publish_after_repeated_429_with_no_local_file(self):
        self.path.unlink()
        self.urlopen.side_effect = [io.BytesIO(ADS_B), error(), error(), error()]
        with patch.object(sys, "argv", [flights.__file__, str(self.path)]):
            with self.assertRaises(SystemExit) as exit_status:
                runpy.run_path(flights.__file__, run_name="__main__")
        self.assertEqual(exit_status.exception.code, 1)
        self.assertIn("Avinor: HTTP 429, attempt 3/3", self.log.getvalue())
        self.assertFalse(self.path.exists())
