#!/usr/bin/env python3
"""Generate self-contained profile activity SVGs from public GitHub data.

Only the Python standard library is required. An unavailable or incomplete
source fails before assets are written, preserving the last verified snapshot.
"""

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DEFAULT_USERNAME = "parmeetsingh1313n"
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
COUNT_PATTERN = r"(?:[0-9]+|[1-9][0-9]{0,2}(?:,[0-9]{3})+)"
TOOLTIP_PATTERN = re.compile(
    rf"^(No|{COUNT_PATTERN}) contributions? on "
    r"([A-Za-z]+) ([0-9]{1,2})(?:st|nd|rd|th)?(?:,? ([0-9]{4}))?\.$"
)


@dataclass(frozen=True)
class Contribution:
    day: date
    count: int
    level: int


class ContributionParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cells = []
        self.tooltips = {}
        self.tooltip_target = None
        self.tooltip_text = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "td" and "ContributionCalendar-day" in (attributes.get("class") or "").split():
            self.cells.append(attributes)
        if tag == "tool-tip":
            self.tooltip_target = attributes.get("for")
            self.tooltip_text = []

    def handle_data(self, data):
        if self.tooltip_target is not None:
            self.tooltip_text.append(data)

    def handle_endtag(self, tag):
        if tag == "tool-tip" and self.tooltip_target is not None:
            text = " ".join("".join(self.tooltip_text).split())
            if self.tooltip_target in self.tooltips and self.tooltips[self.tooltip_target] != text:
                raise ValueError(f"Conflicting tooltips for {self.tooltip_target}")
            self.tooltips[self.tooltip_target] = text
            self.tooltip_target = None
            self.tooltip_text = []


def parse_count(value):
    if not isinstance(value, str) or not re.fullmatch(COUNT_PATTERN, value):
        raise ValueError(f"Invalid contribution count: {value!r}")
    return int(value.replace(",", ""))


def parse_contributions(source):
    """Read exact counts from linked tooltips, with data-count as a fallback."""
    parser = ContributionParser()
    parser.feed(source)
    parser.close()
    if not parser.cells:
        raise ValueError("No GitHub contribution calendar cells found")
    contributions = []
    seen_dates = set()
    for cell in parser.cells:
        raw_date = cell.get("data-date", "")
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw_date):
            raise ValueError(f"Invalid contribution date: {raw_date!r}")
        day = date.fromisoformat(raw_date)
        if day in seen_dates:
            raise ValueError(f"Duplicate contribution date: {day}")
        seen_dates.add(day)
        raw_level = cell.get("data-level", "")
        if raw_level not in {"0", "1", "2", "3", "4"}:
            raise ValueError(f"Invalid contribution level for {day}: {raw_level!r}")
        attribute_count = parse_count(cell["data-count"]) if "data-count" in cell else None
        tooltip = parser.tooltips.get(cell.get("id"))
        tooltip_count = None
        if tooltip is not None:
            match = TOOLTIP_PATTERN.fullmatch(tooltip)
            if not match:
                raise ValueError(f"Unrecognized contribution count tooltip for {day}: {tooltip!r}")
            raw_count, month, raw_day, raw_year = match.groups()
            if month not in MONTHS or MONTHS.index(month) + 1 != day.month or int(raw_day) != day.day or (raw_year and int(raw_year) != day.year):
                raise ValueError(f"Tooltip date does not match contribution date: {day}")
            tooltip_count = 0 if raw_count == "No" else parse_count(raw_count)
        if attribute_count is not None and tooltip_count is not None and attribute_count != tooltip_count:
            raise ValueError(f"Contribution count conflict for {day}")
        count = tooltip_count if tooltip_count is not None else attribute_count
        if count is None:
            raise ValueError(f"Missing exact contribution count for {day}; data-level cannot supply a count")
        contributions.append(Contribution(day, count, int(raw_level)))
    return sorted(contributions, key=lambda item: item.day)


def india_timezone():
    try:
        return ZoneInfo("Asia/Kolkata")
    except ZoneInfoNotFoundError:
        # Windows may lack an IANA database; India has no daylight saving time.
        return timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")


def build_snapshot(contributions, username, generated_at):
    """Select up to 365 real, consecutive days, excluding India-future cells."""
    if generated_at.tzinfo is None:
        raise ValueError("The generation time must include a timezone")
    local_time = generated_at.astimezone(india_timezone())
    days = sorted((item for item in contributions if item.day <= local_time.date()), key=lambda item: item.day)[-365:]
    if not days:
        raise ValueError("No eligible contributions on or before the current India date")
    for previous, current in zip(days, days[1:]):
        if current.day - previous.day != timedelta(days=1):
            raise ValueError(f"Missing or duplicate contribution dates between {previous.day} and {current.day}")
    recent = days[-30:]
    period = lambda items: {"start": items[0].day.isoformat(), "end": items[-1].day.isoformat(), "days": len(items)}
    return {
        "schema_version": 1,
        "username": username,
        "source": f"https://github.com/users/{quote(username, safe='')}/contributions",
        "generated_at": local_time.isoformat(timespec="seconds"),
        "timezone": "Asia/Kolkata",
        "as_of_date": local_time.date().isoformat(),
        "period": period(days),
        "chart_period": period(recent),
        "stats": {
            "total_contributions": sum(item.count for item in days),
            "active_days": sum(item.count > 0 for item in days),
            "best_day_count": max(item.count for item in days),
        },
        "daily": [{"date": item.day.isoformat(), "count": item.count, "level": item.level} for item in days],
    }


def heatmap_position(day, first_day):
    """Return the Sunday-first week column and weekday row."""
    origin = first_day - timedelta(days=(first_day.weekday() + 1) % 7)
    return ((day - origin).days // 7, (day.weekday() + 1) % 7)


def date_label(day, year=False):
    day = date.fromisoformat(day) if isinstance(day, str) else day
    return f"{MONTHS[day.month - 1][:3]} {day.day}" + (f", {day.year}" if year else "")


def render_svg(snapshot, theme):
    """Render an accessible SVG with inline vectors and no remote resources."""
    palettes = {
        "dark": {"bg": "#080D19", "panel": "#0E1627", "border": "#20304A", "text": "#F2F6FF", "muted": "#97A9C4", "empty": "#1B2940", "grid": "#25334B", "cyan": "#00D9FF", "pink": "#FF2D95", "levels": ["#1B2940", "#087A94", "#00B8DC", "#7B2FF7", "#FF2D95"]},
        "light": {"bg": "#FAFCFF", "panel": "#F0F4FA", "border": "#D3DCEC", "text": "#162139", "muted": "#53627D", "empty": "#DCE4F0", "grid": "#D6DFEB", "cyan": "#00839E", "pink": "#B91765", "levels": ["#DCE4F0", "#98E5F4", "#00B8DC", "#7B2FF7", "#FF2D95"]},
    }
    if theme not in palettes:
        raise ValueError(f"Unsupported theme: {theme}")
    p = palettes[theme]
    stats, period = snapshot["stats"], snapshot["period"]
    daily = snapshot["daily"]
    recent = daily[-30:]
    title = f"{snapshot['username']} contribution activity"
    range_text = f"{date_label(period['start'], True)} – {date_label(period['end'], True)}"
    description = f"{stats['total_contributions']:,} contributions across {period['days']} reported days, {range_text}. {stats['active_days']} active days; best day {stats['best_day_count']} contributions. Recent activity chart and a Sunday-first contribution calendar."
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="440" viewBox="0 0 1000 440" role="img" aria-labelledby="activity-title activity-desc">',
        f'<title id="activity-title">{escape(title)}</title>',
        f'<desc id="activity-desc">{escape(description)}</desc>',
        '<defs><linearGradient id="accent" x1="0" x2="1"><stop stop-color="#00D9FF"/><stop offset=".52" stop-color="#7B2FF7"/><stop offset="1" stop-color="#FF2D95"/></linearGradient>',
        f'<linearGradient id="area" x1="0" y1="0" x2="0" y2="1"><stop stop-color="{p["cyan"]}" stop-opacity=".25"/><stop offset="1" stop-color="{p["cyan"]}" stop-opacity="0"/></linearGradient></defs>',
        f'<rect x="1" y="1" width="998" height="438" rx="22" fill="{p["bg"]}" stroke="{p["border"]}"/>',
        '<rect x="28" y="1" width="944" height="3" rx="1.5" fill="url(#accent)"/>',
        '<g font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Arial,sans-serif">',
    ]

    def text(x, y, value, size=12, color=None, weight=None, anchor=None, extra=""):
        attrs = f' x="{x}" y="{y}" font-size="{size}" fill="{color or p["muted"]}"'
        if weight:
            attrs += f' font-weight="{weight}"'
        if anchor:
            attrs += f' text-anchor="{anchor}"'
        svg.append(f'<text{attrs}{extra}>{escape(str(value))}</text>')

    text(36, 30, f"GITHUB  /  @{snapshot['username']}", 10, p["cyan"], 600, extra=' letter-spacing="1.2"')
    text(36, 67, "Contribution activity", 30, p["text"], 700)
    text(36, 92, f"{range_text} · {period['days']} reported days", 12)
    for x, label, number, color in [
        (624, "CONTRIBUTIONS", stats["total_contributions"], p["cyan"]),
        (762, "ACTIVE DAYS", stats["active_days"], p["text"]),
        (890, "BEST DAY", stats["best_day_count"], p["pink"]),
    ]:
        text(x, 43, f"{number:,}", 27, color, 700)
        text(x, 65, label, 9, weight=600, extra=' letter-spacing=".7"')
    svg.append(f'<path d="M28 112H972" stroke="{p["border"]}"/>')
    svg.append(f'<rect x="28" y="126" width="944" height="137" rx="12" fill="{p["panel"]}"/>')
    text(44, 148, f"RECENT ACTIVITY · {len(recent)} DAYS", 10, p["text"], 600, extra=' letter-spacing=".8"')
    text(955, 148, f"{sum(item['count'] for item in recent):,} contributions", 11, anchor="end")
    max_count = max(1, max(item["count"] for item in recent))
    x_start, x_end, y_top, y_base = 69, 951, 171, 232
    for value in sorted({0, max_count // 2, max_count}):
        y = y_base - value / max_count * (y_base - y_top)
        svg.append(f'<path d="M{x_start} {y:.2f}H{x_end}" stroke="{p["grid"]}" stroke-dasharray="3 5"/>')
        text(56, round(y + 3, 2), value, 9, anchor="end")
    coordinates = [(x_start + index * (x_end - x_start) / max(1, len(recent) - 1), y_base - item["count"] / max_count * (y_base - y_top)) for index, item in enumerate(recent)]
    points = " ".join(f"{x:.2f},{y:.2f}" for x, y in coordinates)
    path = "M" + " L".join(f"{x:.2f},{y:.2f}" for x, y in coordinates)
    svg.append(f'<path d="{path} L{coordinates[-1][0]:.2f},{y_base} L{x_start},{y_base}Z" fill="url(#area)"/>')
    svg.append(f'<polyline points="{points}" fill="none" stroke="{p["cyan"]}" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>')
    for (x, y), item in zip(coordinates, recent):
        svg.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="2.6" fill="{p["cyan"]}"><title>{escape(date_label(item["date"], True))}: {item["count"]} contributions</title></circle>')
    label_indices = sorted({0, len(recent) - 1, *(round((len(recent) - 1) * fraction / 4) for fraction in (1, 2, 3))})
    for index in label_indices:
        text(round(coordinates[index][0], 2), 250, date_label(recent[index]["date"]), 9, anchor="middle")

    svg.append(f'<rect x="28" y="274" width="944" height="134" rx="12" fill="{p["panel"]}"/>')
    text(44, 293, "YEAR OVERVIEW", 10, p["text"], 600, extra=' letter-spacing=".8"')
    text(808, 293, "Less", 9)
    for index, color in enumerate(p["levels"]):
        svg.append(f'<rect x="{838 + index * 15}" y="284" width="10" height="10" rx="2" fill="{color}"/>')
    text(919, 293, "More", 9)
    first_day = date.fromisoformat(daily[0]["date"])
    last_month = None
    last_label_column = -5
    for item in daily:
        day = date.fromisoformat(item["date"])
        column, row = heatmap_position(day, first_day)
        x, y = 94 + column * 16, 315 + row * 12
        month_key = (day.year, day.month)
        if month_key != last_month:
            # A partial first month has no room if the next starts immediately.
            if column - last_label_column >= 3:
                text(x, 309, MONTHS[day.month - 1][:3], 9)
                last_label_column = column
            last_month = month_key
        color = p["levels"][item["level"]]
        svg.append(f'<rect x="{x}" y="{y}" width="12" height="10" rx="2" fill="{color}" data-date="{item["date"]}" data-count="{item["count"]}"><title>{escape(date_label(day, True))}: {item["count"]} contributions</title></rect>')
    for row, label in [(1, "Mon"), (3, "Wed"), (5, "Fri")]:
        text(44, 323 + row * 12, label, 9)
    updated = datetime.fromisoformat(snapshot["generated_at"])
    text(36, 427, "Source: public GitHub contributions", 10)
    text(964, 427, f"Updated {date_label(updated.date())}, {updated.year} · {updated:%H:%M} IST", 10, anchor="end")
    svg.extend(["</g>", "</svg>"])
    return "\n".join(svg) + "\n"


def download_source(username):
    url = f"https://github.com/users/{quote(username, safe='')}/contributions"
    request = Request(url, headers={"User-Agent": "github-profile-activity/1.0", "Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"})
    last_error = None
    for attempt in range(3):
        try:
            with urlopen(request, timeout=20) as response:
                # Bound source size as well as time; the calendar is ~250 KB.
                data = response.read(2_000_001)
                if len(data) > 2_000_000:
                    raise ValueError("Contribution source exceeds the 2 MB limit")
                return data.decode("utf-8")
        except (HTTPError, URLError, TimeoutError, OSError) as error:
            last_error = error
            if isinstance(error, HTTPError) and error.code not in {408, 429, 500, 502, 503, 504}:
                break
            if attempt < 2:
                time.sleep(attempt + 1)
    raise RuntimeError(f"Unable to download public GitHub contributions: {last_error}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", default=DEFAULT_USERNAME)
    parser.add_argument("--output-dir", type=Path, default=Path("assets"))
    parser.add_argument("--source", type=Path, help="Read saved contribution HTML for offline generation")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", args.username):
        parser.error("username must be a valid GitHub username")
    try:
        source = args.source.read_text(encoding="utf-8") if args.source else download_source(args.username)
        snapshot = build_snapshot(parse_contributions(source), args.username, datetime.now(timezone.utc))
        # Production assets must retain a full, fresh year even if GitHub sends
        # a partial or cached calendar. Small snapshots remain useful to callers
        # of build_snapshot for parser and rendering tests.
        if snapshot["period"]["days"] != 365:
            raise ValueError(f"Public contribution source must report 365 consecutive days; received {snapshot['period']['days']}")
        latest_day = date.fromisoformat(snapshot["period"]["end"])
        current_day = date.fromisoformat(snapshot["as_of_date"])
        if (current_day - latest_day).days not in {0, 1}:
            raise ValueError(f"Public contribution source is stale: latest day {latest_day}; expected {current_day} or yesterday")
        assets = {
            "activity-dark.svg": render_svg(snapshot, "dark"),
            "activity-light.svg": render_svg(snapshot, "light"),
            "activity.json": json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n",
        }
        args.output_dir.mkdir(parents=True, exist_ok=True)
        for filename, content in assets.items():
            destination = args.output_dir / filename
            temporary = destination.with_suffix(destination.suffix + ".tmp")
            temporary.write_text(content, encoding="utf-8")
            temporary.replace(destination)
        print(f"Generated 3 assets: {snapshot['stats']['total_contributions']:,} contributions over {snapshot['period']['days']} days ({snapshot['period']['start']} to {snapshot['period']['end']})")
        return 0
    except (ValueError, OSError, RuntimeError) as error:
        print(f"Profile activity generation failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
