"""Regression tests for public contribution parsing and profile assets."""

import importlib.util
from contextlib import redirect_stderr
from io import BytesIO, StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "generate_profile_activity.py"
if SCRIPT.exists():
    SPEC = importlib.util.spec_from_file_location("profile_activity", SCRIPT)
    activity = importlib.util.module_from_spec(SPEC)
    sys.modules[SPEC.name] = activity
    SPEC.loader.exec_module(activity)
else:
    activity = None


def calendar_cell(day, count=None, level=1, identifier="cell", tooltip=None):
    count_attribute = "" if count is None else f' data-count="{count}"'
    cell = (
        f'<td class="extra ContributionCalendar-day" data-level="{level}"'
        f' id="{identifier}" data-date="{day}"{count_attribute}></td>'
    )
    return cell if tooltip is None else cell + f'<tool-tip for="{identifier}">{tooltip}</tool-tip>'


class ActivityTests(unittest.TestCase):
    def api(self, name):
        self.assertIsNotNone(activity, "The contribution generator must exist")
        self.assertTrue(hasattr(activity, name), f"The generator must provide {name}")
        return getattr(activity, name)

    def test_tooltip_counts_include_singular_zero_and_commas(self):
        parse = self.api("parse_contributions")
        source = "".join([
            calendar_cell("2026-01-04", identifier="a", tooltip="1,234 contributions on January 4th."),
            calendar_cell("2026-01-05", identifier="b", tooltip="1 contribution on January 5th."),
            calendar_cell("2026-01-06", identifier="c", level=0, tooltip="No contributions on January 6th."),
        ])
        days = parse(source)
        self.assertEqual([item.count for item in days], [1234, 1, 0])

    def test_unordered_attributes_cells_and_nested_tooltip_text(self):
        parse = self.api("parse_contributions")
        source = (
            '<tool-tip for="late"> 10 <span>contributions</span> on January 4th. </tool-tip>'
            '<td data-date="2026-01-04" id="late" data-level="2" class="ContributionCalendar-day"></td>'
            '<td data-count="0" data-level="0" class="ContributionCalendar-day other" data-date="2026-01-03"></td>'
        )
        days = parse(source)
        self.assertEqual([(item.day.isoformat(), item.count) for item in days], [("2026-01-03", 0), ("2026-01-04", 10)])

    def test_data_count_is_used_when_tooltip_is_absent(self):
        days = self.api("parse_contributions")(calendar_cell("2026-01-04", count="2,001", level=4))
        self.assertEqual(days[0].count, 2001)

    def test_missing_count_fails_for_nonzero_and_zero_levels(self):
        parse = self.api("parse_contributions")
        for level in [0, 2]:
            with self.subTest(level=level), self.assertRaisesRegex(ValueError, "count"):
                parse(calendar_cell("2026-01-04", level=level))

    def test_invalid_dates_counts_levels_and_tooltip_dates_fail(self):
        parse = self.api("parse_contributions")
        sources = [
            calendar_cell("2026-02-30", count=1),
            calendar_cell("2026-1-04", count=1),
            calendar_cell("2026-01-04", count="-1"),
            calendar_cell("2026-01-04", count="12,34"),
            calendar_cell("2026-01-04", count=1, level=5),
            calendar_cell("2026-01-04", tooltip="3 contributions on January 5th."),
        ]
        for source in sources:
            with self.subTest(source=source), self.assertRaises(ValueError):
                parse(source)

    def test_duplicate_dates_and_conflicting_counts_fail(self):
        parse = self.api("parse_contributions")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            parse(calendar_cell("2026-01-04", count=1) + calendar_cell("2026-01-04", count=2))
        with self.assertRaisesRegex(ValueError, "conflict"):
            parse(calendar_cell("2026-01-04", count=1, tooltip="2 contributions on January 4th."))

    def test_empty_or_unrecognized_source_fails(self):
        parse = self.api("parse_contributions")
        for source in ["", "<html>Sign in</html>"]:
            with self.subTest(source=source), self.assertRaises(ValueError):
                parse(source)

    def test_download_uses_plain_public_endpoint_english_and_timeout(self):
        download = self.api("download_source")
        requests = []

        def open_response(request, timeout):
            requests.append((request.full_url, request.get_header("User-agent"), request.get_header("Accept-language"), timeout))
            return BytesIO(b"public contribution source")

        with patch.object(activity, "urlopen", open_response):
            self.assertEqual(download("tester"), "public contribution source")
        self.assertEqual(requests, [("https://github.com/users/tester/contributions", "github-profile-activity/1.0", "en-US,en;q=0.9", 20)])

    def test_download_recovers_from_transient_errors_with_three_attempts(self):
        download = self.api("download_source")
        attempts = []

        def open_response(request, timeout):
            attempts.append(request.full_url)
            if len(attempts) < 3:
                raise URLError("temporary interruption")
            return BytesIO(b"recovered source")

        with patch.object(activity, "urlopen", open_response), patch.object(activity.time, "sleep", lambda seconds: None):
            self.assertEqual(download("tester"), "recovered source")
        self.assertEqual(len(attempts), 3)

    def test_download_stops_at_retry_limit_and_on_permanent_errors(self):
        download = self.api("download_source")
        for error, expected_attempts in [(URLError("unavailable"), 3), (HTTPError("https://github.com", 404, "Not found", {}, None), 1)]:
            attempts = []

            def open_response(request, timeout):
                attempts.append(request.full_url)
                raise error

            with self.subTest(error=error), patch.object(activity, "urlopen", open_response), patch.object(activity.time, "sleep", lambda seconds: None):
                with self.assertRaisesRegex(RuntimeError, "Unable to download"):
                    download("tester")
                self.assertEqual(len(attempts), expected_attempts)

    def test_download_rejects_oversized_source(self):
        download = self.api("download_source")
        with patch.object(activity, "urlopen", lambda request, timeout: BytesIO(b"x" * 2_000_001)):
            with self.assertRaisesRegex(ValueError, "2 MB"):
                download("tester")

    def test_snapshot_filters_future_cells_using_india_date(self):
        contribution = self.api("Contribution")
        snapshot = self.api("build_snapshot")([
            contribution(date(2026, 12, 11), 2, 1),
            contribution(date(2026, 12, 12), 3, 1),
            contribution(date(2026, 12, 13), 99, 4),
        ], "tester", datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc))
        self.assertEqual(snapshot["as_of_date"], "2026-12-12")
        self.assertEqual(snapshot["period"]["end"], "2026-12-12")
        self.assertEqual(snapshot["stats"], {"total_contributions": 5, "active_days": 2, "best_day_count": 3})
        self.assertEqual(len(snapshot["daily"]), 2)

    def test_snapshot_limits_year_and_chart_to_real_recent_dates(self):
        contribution = self.api("Contribution")
        start = date(2025, 12, 7)
        days = [contribution(start + timedelta(days=index), 1, 1) for index in range(370)]
        snapshot = self.api("build_snapshot")(days, "tester", datetime(2026, 12, 11, tzinfo=timezone.utc))
        self.assertEqual(snapshot["period"], {"start": "2025-12-12", "end": "2026-12-11", "days": 365})
        self.assertEqual(snapshot["stats"]["total_contributions"], 365)
        self.assertEqual(snapshot["chart_period"], {"start": "2026-11-12", "end": "2026-12-11", "days": 30})

    def test_snapshot_rejects_missing_days_and_all_future_data(self):
        contribution = self.api("Contribution")
        build = self.api("build_snapshot")
        now = datetime(2026, 12, 11, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ValueError, "Missing"):
            build([contribution(date(2026, 12, 9), 1, 1), contribution(date(2026, 12, 11), 1, 1)], "tester", now)
        with self.assertRaises(ValueError):
            build([contribution(date(2026, 12, 12), 1, 1)], "tester", now)

    def test_sunday_first_heatmap_coordinates_cross_week_correctly(self):
        position = self.api("heatmap_position")
        origin = date(2026, 1, 4)  # Sunday
        self.assertEqual(position(date(2026, 1, 4), origin), (0, 0))
        self.assertEqual(position(date(2026, 1, 10), origin), (0, 6))
        self.assertEqual(position(date(2026, 1, 11), origin), (1, 0))
        self.assertEqual(position(date(2026, 1, 12), date(2026, 1, 6)), (1, 1))

    def test_svg_is_accessible_xml_with_exact_totals_and_dates(self):
        contribution = self.api("Contribution")
        snapshot = self.api("build_snapshot")([
            contribution(date(2026, 1, 4), 10, 2),
            contribution(date(2026, 1, 5), 0, 0),
            contribution(date(2026, 1, 6), 3, 1),
        ], "test<&\"", datetime(2026, 1, 6, tzinfo=timezone.utc))
        render = self.api("render_svg")
        ns = {"svg": "http://www.w3.org/2000/svg"}
        for theme in ["dark", "light"]:
            svg = render(snapshot, theme)
            tree = ElementTree.fromstring(svg)
            self.assertEqual(tree.attrib["width"], "1000")
            self.assertEqual(tree.attrib["role"], "img")
            self.assertIsNotNone(tree.find("svg:title", ns))
            text = " ".join(tree.itertext())
            self.assertIn("13 contributions", text)
            self.assertIn("Jan 4, 2026", text)
            self.assertIn("Jan 6, 2026", text)
            self.assertEqual(len(tree.findall('.//svg:rect[@data-date]', ns)), 3)
            self.assertNotIn("foreignObject", svg)
            self.assertNotIn("<script", svg)

    def test_offline_cli_writes_matching_svg_and_json_assets(self):
        self.api("parse_contributions")
        india_today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
        for end in [india_today, india_today - timedelta(days=1)]:
            with self.subTest(end=end), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "source.html"
                source.write_text("".join(
                    calendar_cell((end - timedelta(days=364 - index)).isoformat(), count=1 if index % 2 == 0 else 0, level=1 if index % 2 == 0 else 0, identifier=f"day-{index}")
                    for index in range(365)
                ), encoding="utf-8")
                output = Path(directory) / "assets"
                result = subprocess.run([sys.executable, str(SCRIPT), "--username", "tester", "--source", str(source), "--output-dir", str(output)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                snapshot = json.loads((output / "activity.json").read_text(encoding="utf-8"))
                self.assertEqual(snapshot["period"], {"start": (end - timedelta(days=364)).isoformat(), "end": end.isoformat(), "days": 365})
                self.assertEqual(snapshot["stats"]["total_contributions"], 183)
                for theme in ["dark", "light"]:
                    svg = (output / f"activity-{theme}.svg").read_text(encoding="utf-8")
                    ElementTree.fromstring(svg)
                    self.assertIn("183 contributions", svg)

    def assert_download_rejected_preserving_assets(self, source, message):
        main = self.api("main")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "assets"
            output.mkdir()
            original_assets = {
                "activity-dark.svg": b"previous verified dark SVG",
                "activity-light.svg": b"previous verified light SVG",
                "activity.json": b'{"previous": "verified snapshot"}\n',
            }
            for filename, content in original_assets.items():
                (output / filename).write_bytes(content)
            errors = StringIO()
            with patch.object(activity, "download_source", lambda username: source), redirect_stderr(errors):
                result = main(["--username", "tester", "--output-dir", str(output)])
            self.assertEqual(result, 1)
            self.assertIn(message, errors.getvalue())
            self.assertEqual(sorted(path.name for path in output.iterdir()), sorted(original_assets))
            for filename, content in original_assets.items():
                self.assertEqual((output / filename).read_bytes(), content)

    def test_short_download_does_not_replace_existing_assets(self):
        india_today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
        self.assert_download_rejected_preserving_assets(calendar_cell(india_today.isoformat(), count=7, level=2), "365")

    def test_stale_full_year_download_does_not_replace_existing_assets(self):
        india_today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
        end = india_today - timedelta(days=2)
        source = "".join(
            calendar_cell((end - timedelta(days=364 - index)).isoformat(), count=1, level=1, identifier=f"day-{index}")
            for index in range(365)
        )
        self.assert_download_rejected_preserving_assets(source, "stale")

    def test_invalid_cli_source_does_not_replace_existing_assets(self):
        self.api("parse_contributions")
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.html"
            source.write_text("<html>Unavailable</html>", encoding="utf-8")
            output = Path(directory) / "assets"
            output.mkdir()
            saved = output / "activity-dark.svg"
            saved.write_text("previous verified asset", encoding="utf-8")
            result = subprocess.run([sys.executable, str(SCRIPT), "--source", str(source), "--output-dir", str(output)], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(saved.read_text(encoding="utf-8"), "previous verified asset")


if __name__ == "__main__":
    unittest.main()
