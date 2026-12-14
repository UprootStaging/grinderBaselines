#!/usr/bin/env python3
"""Generate an SVG chart of gngr pass rate over git commit time with Firefox reference."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import subprocess
import sys
from xml.sax.saxutils import escape


@dataclass(frozen=True)
class DataPoint:
    """Pass-rate measurement extracted from a single git commit."""

    commit: str
    timestamp: int
    date_iso: str
    year: str
    passed: int
    total: int
    pass_rate: float


@dataclass(frozen=True)
class TimeSegment:
    """A contiguous active time segment mapped linearly onto an x-pixel interval."""

    points: list[DataPoint]
    t_start: int
    t_end: int
    x_start: float
    x_end: float
    x_data_start: float
    x_data_end: float


@dataclass(frozen=True)
class TimeGap:
    """A compacted time gap between two active TimeSegments."""

    t_start: int
    t_end: int
    date_start: str
    date_end: str
    x_start: float
    x_end: float
    duration_sec: int


def get_repo_root() -> Path:
    """Return the root directory of the git repository containing this script."""
    script_dir = Path(__file__).resolve().parent
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=script_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    return Path(result.stdout.strip())


def get_file_commits(
    repo_root: Path,
    rel_path: str,
    limit: int | None = None,
) -> list[tuple[str, int, str, str]]:
    """Return (commit_hash, unix_timestamp, commit_date_iso, rel_path) oldest-first."""
    cmd = [
        "git",
        "-c",
        "core.quotepath=false",
        "log",
        "--format=%H %ct %ci",
    ]
    if limit is not None:
        cmd.append(f"--max-count={limit}")
    cmd.extend(["--", rel_path])

    result = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )

    commits: list[tuple[str, int, str, str]] = []
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 3)
        commit_hash = parts[0]
        timestamp = int(parts[1])
        date_iso = parts[2]
        commits.append((commit_hash, timestamp, date_iso, rel_path))

    commits.reverse()
    return commits


def read_git_file(repo_root: Path, commit: str, path: str) -> str:
    """Read the contents of a file at a specific git commit."""
    result = subprocess.run(
        ["git", "show", f"{commit}:{path}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _is_pass(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    val = entry.get("pass")
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() == "true"
    return False


def compute_pass_rate(data: dict) -> tuple[int, int, float]:
    """Compute (passed, total, pass_rate_percent) across all test suites in a results JSON."""
    if not isinstance(data, dict):
        raise ValueError("Expected top-level JSON object")

    total = 0
    passed = 0
    for suite in data.values():
        if not isinstance(suite, dict):
            continue
        results = suite.get("results")
        if not isinstance(results, list):
            continue
        total += len(results)
        passed += sum(1 for item in results if _is_pass(item))

    if total == 0:
        raise ValueError("No test results found in JSON")

    return passed, total, passed * 100.0 / total


def load_history(repo_root: Path, rel_path: str) -> list[DataPoint]:
    """Load chronological DataPoints for every commit touching rel_path."""
    commits = get_file_commits(repo_root, rel_path)
    if not commits:
        raise RuntimeError(f"No git commits found for {rel_path}")

    points: list[tuple[int, int, DataPoint]] = []
    for idx, (commit_hash, timestamp, date_iso, path_in_commit) in enumerate(commits):
        try:
            raw = read_git_file(repo_root, commit_hash, path_in_commit)
            data = json.loads(raw)
            passed, total, rate = compute_pass_rate(data)
        except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError) as exc:
            print(
                f"Warning: skipping commit {commit_hash[:8]} ({path_in_commit}): {exc}",
                file=sys.stderr,
            )
            continue

        points.append(
            (
                timestamp,
                idx,
                DataPoint(
                    commit=commit_hash,
                    timestamp=timestamp,
                    date_iso=date_iso,
                    year=date_iso[:4],
                    passed=passed,
                    total=total,
                    pass_rate=rate,
                ),
            )
        )

    if not points:
        raise RuntimeError(f"No valid result commits found for {rel_path}")

    points.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in points]


def load_latest(repo_root: Path, rel_path: str) -> DataPoint:
    """Load the most recent DataPoint from the latest commit touching rel_path."""
    commits = get_file_commits(repo_root, rel_path, limit=1)
    if not commits:
        raise RuntimeError(f"No git commits found for {rel_path}")

    commit_hash, timestamp, date_iso, path_in_commit = commits[-1]
    raw = read_git_file(repo_root, commit_hash, path_in_commit)
    data = json.loads(raw)
    passed, total, rate = compute_pass_rate(data)
    return DataPoint(
        commit=commit_hash,
        timestamp=timestamp,
        date_iso=date_iso,
        year=date_iso[:4],
        passed=passed,
        total=total,
        pass_rate=rate,
    )


def _format_gap_duration(seconds: int) -> str:
    """Format a compacted time gap duration concisely (e.g., 7.8y, 6mo, 45d)."""
    days = seconds / 86400.0
    if days >= 365.25:
        years_str = f"{days / 365.25:.1f}"
        if years_str.endswith(".0"):
            years_str = years_str[:-2]
        return f"{years_str}y"
    if days >= 45.0:
        return f"{max(1, round(days / 30.4375))}mo"
    return f"{max(1, round(days))}d"


def build_time_layout(
    points: list[DataPoint],
    margin_left: float,
    plot_w: float,
    max_gap_days: float,
) -> tuple[list[TimeSegment], list[TimeGap]]:
    """Split points into active TimeSegments separated by compacted TimeGaps."""
    if not points:
        raise ValueError("At least one data point is required")

    groups: list[list[DataPoint]] = [[points[0]]]
    gap_threshold_sec = max_gap_days * 86400.0
    if max_gap_days > 0:
        for pt in points[1:]:
            if pt.timestamp - groups[-1][-1].timestamp > gap_threshold_sec:
                groups.append([pt])
            else:
                groups[-1].append(pt)

    if len(groups) <= 1:
        raw_t_min = points[0].timestamp
        raw_t_max = points[-1].timestamp
        if raw_t_min == raw_t_max:
            t_min = raw_t_min - 86400
            t_max = raw_t_max + 86400
        else:
            pad = max(1, int((raw_t_max - raw_t_min) * 0.03))
            t_min = raw_t_min - pad
            t_max = raw_t_max + pad
        seg = TimeSegment(
            points=list(points),
            t_start=t_min,
            t_end=t_max,
            x_start=margin_left,
            x_end=margin_left + plot_w,
            x_data_start=margin_left,
            x_data_end=margin_left + plot_w,
        )
        return [seg], []

    n_seg = len(groups)
    n_gaps = n_seg - 1
    gap_px = min(36.0, (plot_w * 0.35) / n_gaps)
    base_px = min(24.0, (plot_w * 0.25) / n_seg)
    avail_for_time = max(0.0, plot_w - n_gaps * gap_px - n_seg * base_px)

    durations = [max(0, g[-1].timestamp - g[0].timestamp) for g in groups]
    total_active = sum(durations)

    segments: list[TimeSegment] = []
    gaps: list[TimeGap] = []
    cur_x = margin_left

    for idx, grp in enumerate(groups):
        if total_active > 0:
            data_w = avail_for_time * (durations[idx] / total_active)
        else:
            data_w = avail_for_time / n_seg

        seg_w = base_px + data_w
        x_start = cur_x
        x_end = x_start + seg_w
        x_data_start = x_start + base_px / 2.0
        x_data_end = x_end - base_px / 2.0

        segments.append(
            TimeSegment(
                points=grp,
                t_start=grp[0].timestamp,
                t_end=grp[-1].timestamp,
                x_start=x_start,
                x_end=x_end,
                x_data_start=x_data_start,
                x_data_end=x_data_end,
            )
        )
        cur_x = x_end

        if idx < n_gaps:
            next_pt = groups[idx + 1][0]
            prev_pt = grp[-1]
            gap_x_start = cur_x
            gap_x_end = gap_x_start + gap_px
            gaps.append(
                TimeGap(
                    t_start=prev_pt.timestamp,
                    t_end=next_pt.timestamp,
                    date_start=prev_pt.date_iso,
                    date_end=next_pt.date_iso,
                    x_start=gap_x_start,
                    x_end=gap_x_end,
                    duration_sec=next_pt.timestamp - prev_pt.timestamp,
                )
            )
            cur_x = gap_x_end

    return segments, gaps


def x_in_segment(seg: TimeSegment, ts: int) -> float:
    """Map a timestamp linearly onto a TimeSegment's pixel range."""
    if seg.t_end <= seg.t_start:
        return (seg.x_data_start + seg.x_data_end) / 2.0
    ratio = (ts - seg.t_start) / (seg.t_end - seg.t_start)
    return seg.x_data_start + ratio * (seg.x_data_end - seg.x_data_start)


def _add_months(dt: datetime, months: int) -> datetime:
    total_months = (dt.year * 12 + (dt.month - 1)) + months
    year, month_zero = divmod(total_months, 12)
    return datetime(year, month_zero + 1, 1, tzinfo=timezone.utc)


def compute_time_ticks(
    t_min: int,
    t_max: int,
    max_ticks: int = 8,
) -> list[tuple[int, str]]:
    """Generate clean calendar-aligned UTC ticks (timestamp, label) for [t_min, t_max]."""
    max_ticks = max(2, max_ticks)
    if t_max <= t_min:
        dt = datetime.fromtimestamp(t_min, tz=timezone.utc)
        return [(t_min, dt.strftime("%Y-%m-%d"))]

    span = t_max - t_min
    dt_min = datetime.fromtimestamp(t_min, tz=timezone.utc)
    dt_max = datetime.fromtimestamp(t_max, tz=timezone.utc)
    ticks: list[tuple[int, str]] = []

    day_sec = 86400
    if span > 2 * 365 * day_sec:
        year_span = max(1.0, span / (365.25 * day_sec))
        step_years = 1
        for candidate in (1, 2, 5, 10, 20, 50):
            if year_span / candidate <= max_ticks:
                step_years = candidate
                break
        else:
            step_years = max(10, int(math.ceil(year_span / max_ticks)))

        start_year = (
            dt_min.year
            if (dt_min.month == 1 and dt_min.day == 1 and dt_min.hour == 0)
            else dt_min.year + 1
        )
        year = start_year
        while True:
            tick_dt = datetime(year, 1, 1, tzinfo=timezone.utc)
            ts = int(tick_dt.timestamp())
            if ts > t_max:
                break
            if ts >= t_min:
                ticks.append((ts, f"{year:04d}"))
            year += step_years
    elif span > 90 * day_sec:
        approx_months = span / (30.4375 * day_sec)
        step_months = 1
        for candidate in (1, 2, 3, 6):
            if approx_months / candidate <= max_ticks:
                step_months = candidate
                break
        else:
            step_months = 6

        cur = datetime(dt_min.year, dt_min.month, 1, tzinfo=timezone.utc)
        if int(cur.timestamp()) < t_min:
            cur = _add_months(cur, 1)
        while int(cur.timestamp()) <= t_max:
            ticks.append((int(cur.timestamp()), cur.strftime("%Y-%m")))
            cur = _add_months(cur, step_months)
    elif span > 2 * day_sec:
        approx_days = span / day_sec
        step_days = 1
        for candidate in (1, 2, 5, 7, 14, 30):
            if approx_days / candidate <= max_ticks:
                step_days = candidate
                break
        else:
            step_days = max(30, int(math.ceil(approx_days / max_ticks)))

        cur = datetime(dt_min.year, dt_min.month, dt_min.day, tzinfo=timezone.utc)
        if int(cur.timestamp()) < t_min:
            cur += timedelta(days=1)
        while int(cur.timestamp()) <= t_max:
            ticks.append((int(cur.timestamp()), cur.strftime("%Y-%m-%d")))
            cur += timedelta(days=step_days)
    else:
        approx_hours = max(1.0, span / 3600.0)
        step_minutes = 60
        for candidate in (15, 30, 60, 120, 240, 360, 720):
            if (span / 60.0) / candidate <= max_ticks:
                step_minutes = candidate
                break
        else:
            step_minutes = max(60, int(math.ceil(approx_hours / max_ticks)) * 60)

        step_sec = step_minutes * 60
        first_ts = int(math.ceil(t_min / step_sec) * step_sec)
        ts = first_ts
        while ts <= t_max:
            tick_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            ticks.append((ts, tick_dt.strftime("%m-%d %H:%M")))
            ts += step_sec

    if len(ticks) < 2:
        fmt = "%Y-%m-%d" if span >= day_sec else "%m-%d %H:%M"
        ticks = [
            (t_min, dt_min.strftime(fmt)),
            (t_max, dt_max.strftime(fmt)),
        ]

    return ticks


def compute_x_ticks(
    segments: list[TimeSegment],
    margin_left: float,
    plot_w: float,
    width: int,
) -> list[tuple[float, str]]:
    """Generate non-overlapping (x_pixel, label) ticks across all time segments."""
    if len(segments) == 1:
        seg = segments[0]
        raw_ticks = compute_time_ticks(seg.t_start, seg.t_end, max_ticks=8)
        candidates = [(x_in_segment(seg, ts), label) for ts, label in raw_ticks]
    else:
        total_active_days = sum(max(0, s.t_end - s.t_start) for s in segments) / 86400.0
        short_fmt = "%Y-%m-%d" if total_active_days < 45.0 else "%Y-%m"
        candidates = []

        for seg in segments:
            seg_w = seg.x_end - seg.x_start
            seg_span = max(0, seg.t_end - seg.t_start)
            max_ticks = max(1, int(seg_w // 75))

            if seg_span < 15 * 86400 or max_ticks == 1 or seg_w < 90.0:
                mid_ts = (seg.t_start + seg.t_end) // 2
                mid_dt = datetime.fromtimestamp(mid_ts, tz=timezone.utc)
                candidates.append((x_in_segment(seg, mid_ts), mid_dt.strftime(short_fmt)))
            else:
                raw_ticks = compute_time_ticks(seg.t_start, seg.t_end, max_ticks=max_ticks)
                seg_ticks = [
                    (x_in_segment(seg, ts), label)
                    for ts, label in raw_ticks
                    if seg.x_start + 4 <= x_in_segment(seg, ts) <= seg.x_end - 4
                ]
                if not seg_ticks:
                    mid_ts = (seg.t_start + seg.t_end) // 2
                    mid_dt = datetime.fromtimestamp(mid_ts, tz=timezone.utc)
                    seg_ticks = [(x_in_segment(seg, mid_ts), mid_dt.strftime(short_fmt))]
                candidates.extend(seg_ticks)

    # Filter horizontally to prevent label overlap or clipping outside viewport
    filtered: list[tuple[float, str]] = []
    min_bound = margin_left - 8.0
    max_bound = width - 6.0
    last_right = -1e9
    for xp, label in candidates:
        half_w = (len(label) * 6.4) / 2.0
        left_edge = xp - half_w
        right_edge = xp + half_w
        if left_edge < min_bound or right_edge > max_bound:
            continue
        if left_edge < last_right + 6.0:
            continue
        filtered.append((xp, label))
        last_right = right_edge

    if not filtered and candidates:
        xp, label = candidates[0]
        half_w = (len(label) * 6.4) / 2.0
        clamped_x = max(min_bound + half_w, min(max_bound - half_w, xp))
        filtered.append((clamped_x, label))

    return filtered


def _compute_y_ticks(y_min: float, y_max: float) -> list[float]:
    """Compute clean percentage ticks within [y_min, y_max]."""
    span = y_max - y_min
    raw_step = span / 6.0
    magnitude = 10.0 ** math.floor(math.log10(raw_step))
    step = magnitude
    for factor in (1.0, 2.0, 2.5, 5.0, 10.0):
        candidate = magnitude * factor
        if span / candidate <= 8:
            step = candidate
            break

    start_idx = math.ceil((y_min - 1e-9) / step)
    end_idx = math.floor((y_max + 1e-9) / step)
    ticks: list[float] = []
    for idx in range(start_idx, end_idx + 1):
        val = idx * step
        if y_min - 1e-9 <= val <= y_max + 1e-9:
            ticks.append(round(val, 6))

    if len(ticks) < 2:
        ticks = [y_min, y_max]
    return ticks


def _format_y_label(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val))}%"
    return f"{val:.1f}%"


def _format_threshold_days(days: float) -> str:
    if abs(days - round(days)) < 1e-6:
        return str(int(round(days)))
    return f"{days:g}"


def render_svg(
    points: list[DataPoint],
    firefox: DataPoint,
    *,
    width: int = 960,
    height: int = 540,
    y_min: float = 0.0,
    y_max: float = 100.0,
    title: str = "gngr Pass Rate Over Time",
    max_gap_days: float = 90.0,
    show_gap_labels: bool = False,
) -> str:
    """Render an SVG line chart for gngr pass rates with a Firefox reference line."""
    if not points:
        raise ValueError("At least one gngr data point is required")
    if y_min >= y_max:
        raise ValueError("y_min must be less than y_max")
    if max_gap_days < 0:
        raise ValueError("max_gap_days must be >= 0")

    margin_left = 76
    margin_right = 32
    margin_top = 74
    margin_bottom = 66
    plot_w = width - margin_left - margin_right
    plot_h = height - margin_top - margin_bottom

    segments, gaps = build_time_layout(points, margin_left, plot_w, max_gap_days)

    point_coords: dict[int, tuple[float, float]] = {}

    def y_of(rate: float) -> float:
        clamped = max(y_min, min(y_max, rate))
        return margin_top + (1.0 - (clamped - y_min) / (y_max - y_min)) * plot_h

    for seg in segments:
        for pt in seg.points:
            point_coords[id(pt)] = (x_in_segment(seg, pt.timestamp), y_of(pt.pass_rate))

    font_family = "system-ui, -apple-system, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
    gngr_color = "#2563eb"
    bridge_color = "#93c5fd"
    ff_color = "#ea580c"
    grid_color = "#e5e7eb"
    axis_color = "#9ca3af"
    text_color = "#111827"
    muted_text = "#4b5563"

    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" '
            f'width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
            f'role="img" aria-label="{escape(title)}">'
        ),
        f'  <rect width="{width}" height="{height}" fill="#ffffff"/>',
        f'  <defs><clipPath id="plot-clip"><rect x="{margin_left}" y="{margin_top}" width="{plot_w}" height="{plot_h}"/></clipPath></defs>',
        (
            f'  <text x="{width / 2:.1f}" y="28" text-anchor="middle" '
            f'font-family="{font_family}" font-size="18" font-weight="600" fill="{text_color}">'
            f'{escape(title)}</text>'
        ),
    ]

    # Centered legend strip between title and plot area
    ff_label = f"firefox {firefox.year}"
    legend_y = 50
    center_x = width / 2.0
    gngr_legend_x = center_x - 95
    ff_legend_x = center_x + 15
    lines.extend(
        [
            '  <g class="legend">',
            (
                f'    <line x1="{gngr_legend_x:.1f}" y1="{legend_y}" '
                f'x2="{gngr_legend_x + 24:.1f}" y2="{legend_y}" '
                f'stroke="{gngr_color}" stroke-width="2.5" stroke-linecap="round"/>'
            ),
            (
                f'    <circle cx="{gngr_legend_x + 12:.1f}" cy="{legend_y}" r="3.5" '
                f'fill="{gngr_color}" stroke="#ffffff" stroke-width="1"/>'
            ),
            (
                f'    <text x="{gngr_legend_x + 32:.1f}" y="{legend_y + 4}" '
                f'font-family="{font_family}" font-size="13" fill="{text_color}">gngr</text>'
            ),
            (
                f'    <line x1="{ff_legend_x:.1f}" y1="{legend_y}" '
                f'x2="{ff_legend_x + 24:.1f}" y2="{legend_y}" '
                f'stroke="{ff_color}" stroke-width="2" stroke-dasharray="6,4"/>'
            ),
            (
                f'    <text x="{ff_legend_x + 32:.1f}" y="{legend_y + 4}" '
                f'font-family="{font_family}" font-size="13" fill="{text_color}">'
                f'{escape(ff_label)}</text>'
            ),
            '  </g>',
        ]
    )

    ff_y = y_of(firefox.pass_rate)

    # Compacted gap bands (drawn behind gridlines and data)
    if gaps:
        lines.append('  <g class="gap-breaks">')
        gap_label_y = margin_top + plot_h - 8 if abs(ff_y - (margin_top + 14)) < 24 else margin_top + 14
        for gap in gaps:
            gap_w = gap.x_end - gap.x_start
            gap_mid_x = (gap.x_start + gap.x_end) / 2.0
            dur_label = _format_gap_duration(gap.duration_sec)
            gap_tip = f"Compacted gap: {gap.date_start} to {gap.date_end} ({dur_label})"
            lines.append(
                f'    <rect x="{gap.x_start:.2f}" y="{margin_top}" width="{gap_w:.2f}" height="{plot_h}" '
                f'fill="#f3f4f6"><title>{escape(gap_tip)}</title></rect>'
            )
            lines.append(
                f'    <line x1="{gap.x_start:.2f}" y1="{margin_top}" x2="{gap.x_start:.2f}" '
                f'y2="{margin_top + plot_h}" stroke="#d1d5db" stroke-width="1" stroke-dasharray="3,3"/>'
            )
            lines.append(
                f'    <line x1="{gap.x_end:.2f}" y1="{margin_top}" x2="{gap.x_end:.2f}" '
                f'y2="{margin_top + plot_h}" stroke="#d1d5db" stroke-width="1" stroke-dasharray="3,3"/>'
            )
            if show_gap_labels:
                lines.append(
                    f'    <text x="{gap_mid_x:.2f}" y="{gap_label_y:.2f}" text-anchor="middle" '
                    f'font-family="{font_family}" font-size="10" fill="#6b7280">'
                    f'{escape(dur_label)}</text>'
                )
        lines.append("  </g>")

    # Gridlines & Y-axis ticks
    y_ticks = _compute_y_ticks(y_min, y_max)
    lines.append('  <g class="y-axis">')
    for y_val in y_ticks:
        yp = y_of(y_val)
        lines.append(
            f'    <line x1="{margin_left}" y1="{yp:.2f}" x2="{margin_left + plot_w}" y2="{yp:.2f}" '
            f'stroke="{grid_color}" stroke-width="1"/>'
        )
        lines.append(
            f'    <line x1="{margin_left - 5}" y1="{yp:.2f}" x2="{margin_left}" y2="{yp:.2f}" '
            f'stroke="{axis_color}" stroke-width="1"/>'
        )
        lines.append(
            f'    <text x="{margin_left - 10}" y="{yp + 4:.2f}" text-anchor="end" '
            f'font-family="{font_family}" font-size="12" fill="{muted_text}">'
            f'{escape(_format_y_label(y_val))}</text>'
        )
    lines.append("  </g>")

    # X-axis ticks & subtle vertical gridlines
    x_ticks = compute_x_ticks(segments, margin_left, plot_w, width)
    lines.append('  <g class="x-axis">')
    for xp, label in x_ticks:
        if margin_left - 1 <= xp <= margin_left + plot_w + 1:
            lines.append(
                f'    <line x1="{xp:.2f}" y1="{margin_top}" x2="{xp:.2f}" y2="{margin_top + plot_h}" '
                f'stroke="#f3f4f6" stroke-width="1"/>'
            )
            lines.append(
                f'    <line x1="{xp:.2f}" y1="{margin_top + plot_h}" x2="{xp:.2f}" y2="{margin_top + plot_h + 5}" '
                f'stroke="{axis_color}" stroke-width="1"/>'
            )
            lines.append(
                f'    <text x="{xp:.2f}" y="{margin_top + plot_h + 20}" text-anchor="middle" '
                f'font-family="{font_family}" font-size="12" fill="{muted_text}">'
                f'{escape(label)}</text>'
            )
    lines.append("  </g>")

    # Plot frame / axes
    x_axis_title = (
        f"Commit Date (gaps > {_format_threshold_days(max_gap_days)}d compacted)"
        if gaps
        else "Commit Date"
    )
    lines.extend(
        [
            (
                f'  <rect x="{margin_left}" y="{margin_top}" width="{plot_w}" height="{plot_h}" '
                f'fill="none" stroke="{axis_color}" stroke-width="1"/>'
            ),
            (
                f'  <text x="{margin_left + plot_w / 2:.1f}" y="{height - 16}" text-anchor="middle" '
                f'font-family="{font_family}" font-size="13" font-weight="500" fill="{text_color}">'
                f'{escape(x_axis_title)}</text>'
            ),
            (
                f'  <text x="20" y="{margin_top + plot_h / 2:.1f}" text-anchor="middle" '
                f'transform="rotate(-90 20 {margin_top + plot_h / 2:.1f})" '
                f'font-family="{font_family}" font-size="13" font-weight="500" fill="{text_color}">'
                f'Pass Rate (%)</text>'
            ),
        ]
    )

    # Double-slash break markers on bottom axis spine (drawn after frame to mask spine cleanly)
    if gaps:
        spine_y = margin_top + plot_h
        lines.append('  <g class="axis-spine-breaks">')
        for gap in gaps:
            gap_mid_x = (gap.x_start + gap.x_end) / 2.0
            lines.append(
                f'    <rect x="{gap_mid_x - 6:.2f}" y="{spine_y - 4:.2f}" width="12" height="8" fill="#ffffff"/>'
            )
            lines.append(
                f'    <line x1="{gap_mid_x - 4.5:.2f}" y1="{spine_y + 5:.2f}" '
                f'x2="{gap_mid_x - 0.5:.2f}" y2="{spine_y - 5:.2f}" '
                f'stroke="{axis_color}" stroke-width="1.3"/>'
            )
            lines.append(
                f'    <line x1="{gap_mid_x + 0.5:.2f}" y1="{spine_y + 5:.2f}" '
                f'x2="{gap_mid_x + 4.5:.2f}" y2="{spine_y - 5:.2f}" '
                f'stroke="{axis_color}" stroke-width="1.3"/>'
            )
        lines.append("  </g>")

    # Firefox reference line
    ff_label_y = max(margin_top + 14, ff_y - 6)
    ff_tooltip = f"{ff_label}: {firefox.pass_rate:.2f}% ({firefox.passed}/{firefox.total})"
    lines.extend(
        [
            '  <g class="firefox-reference">',
            (
                f'    <line x1="{margin_left}" y1="{ff_y:.2f}" '
                f'x2="{margin_left + plot_w}" y2="{ff_y:.2f}" '
                f'stroke="{ff_color}" stroke-width="2" stroke-dasharray="6,4" '
                f'clip-path="url(#plot-clip)">'
                f'<title>{escape(ff_tooltip)}</title></line>'
            ),
            (
                f'    <text x="{margin_left + plot_w - 6}" y="{ff_label_y:.2f}" '
                f'text-anchor="end" font-family="{font_family}" font-size="11" '
                f'font-weight="600" fill="{ff_color}">'
                f'{escape(ff_label)}: {firefox.pass_rate:.2f}%</text>'
            ),
            "  </g>",
        ]
    )

    # gngr series polylines, gap bridges, and data points
    lines.append('  <g class="gngr-series">')
    for idx, seg in enumerate(segments):
        if len(seg.points) >= 2:
            poly_coords = " ".join(
                f"{point_coords[id(pt)][0]:.2f},{point_coords[id(pt)][1]:.2f}"
                for pt in seg.points
            )
            lines.append(
                f'    <polyline fill="none" stroke="{gngr_color}" stroke-width="2.5" '
                f'stroke-linejoin="round" stroke-linecap="round" '
                f'clip-path="url(#plot-clip)" points="{poly_coords}"/>'
            )
        if idx < len(segments) - 1:
            x1, y1 = point_coords[id(seg.points[-1])]
            x2, y2 = point_coords[id(segments[idx + 1].points[0])]
            lines.append(
                f'    <line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" '
                f'stroke="{bridge_color}" stroke-width="2" stroke-dasharray="4,4" '
                f'clip-path="url(#plot-clip)"/>'
            )

    for pt in points:
        px, py = point_coords[id(pt)]
        tip = f"gngr {pt.date_iso} ({pt.commit[:7]}): {pt.pass_rate:.2f}% ({pt.passed}/{pt.total})"
        lines.append(
            f'    <circle cx="{px:.2f}" cy="{py:.2f}" r="3.2" '
            f'fill="{gngr_color}" stroke="#ffffff" stroke-width="1.2">'
            f'<title>{escape(tip)}</title></circle>'
        )

    latest = points[-1]
    latest_x, latest_y = point_coords[id(latest)]
    label_y = latest_y - 10 if latest_y - 14 >= margin_top else latest_y + 16
    anchor = "end" if latest_x > margin_left + plot_w - 60 else "middle"
    lines.append(
        f'    <text x="{latest_x:.2f}" y="{label_y:.2f}" text-anchor="{anchor}" '
        f'font-family="{font_family}" font-size="11" font-weight="600" fill="{gngr_color}">'
        f'{latest.pass_rate:.2f}%</text>'
    )
    lines.append("  </g>")
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Plot gngr pass rate (%) over git commit history as an SVG chart, "
            "with the latest firefox pass rate drawn as a reference line."
        )
    )
    parser.add_argument(
        "-o",
        "--output",
        default="chart.svg",
        help="Output SVG file path (default: chart.svg)",
    )
    parser.add_argument(
        "--gngr-file",
        default="gngr/results.json",
        help="Repository-relative path to gngr results JSON (default: gngr/results.json)",
    )
    parser.add_argument(
        "--firefox-file",
        default="firefox/results.json",
        help="Repository-relative path to firefox results JSON (default: firefox/results.json)",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=960,
        help="SVG width in pixels (default: 960)",
    )
    parser.add_argument(
        "--height",
        type=int,
        default=540,
        help="SVG height in pixels (default: 540)",
    )
    parser.add_argument(
        "--y-min",
        type=float,
        default=0.0,
        help="Minimum Y-axis percentage (default: 0)",
    )
    parser.add_argument(
        "--y-max",
        type=float,
        default=100.0,
        help="Maximum Y-axis percentage (default: 100)",
    )
    parser.add_argument(
        "--max-gap-days",
        type=float,
        default=90.0,
        help=(
            "Compact time gaps longer than this many days on the x-axis; "
            "set to 0 for a strictly linear x-axis (default: 90)"
        ),
    )
    parser.add_argument(
        "--linear",
        action="store_true",
        help="Use a strictly linear time x-axis without compacting long gaps",
    )
    parser.add_argument(
        "--show-gap-labels",
        action="store_true",
        help="Display duration labels inside compacted time gaps",
    )
    parser.add_argument(
        "--title",
        default="gngr Pass Rate Over Time",
        help='Chart title (default: "gngr Pass Rate Over Time")',
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)
    if args.width <= 200:
        print("Error: --width must be greater than 200", file=sys.stderr)
        return 2
    if args.height <= 150:
        print("Error: --height must be greater than 150", file=sys.stderr)
        return 2
    if args.y_min >= args.y_max:
        print("Error: --y-min must be less than --y-max", file=sys.stderr)
        return 2
    if args.max_gap_days < 0:
        print("Error: --max-gap-days must be >= 0", file=sys.stderr)
        return 2

    effective_gap_days = 0.0 if args.linear else args.max_gap_days

    repo_root = get_repo_root()
    points = load_history(repo_root, args.gngr_file)
    firefox = load_latest(repo_root, args.firefox_file)

    _, gaps = build_time_layout(points, 76, args.width - 108, effective_gap_days)
    svg = render_svg(
        points,
        firefox,
        width=args.width,
        height=args.height,
        y_min=args.y_min,
        y_max=args.y_max,
        title=args.title,
        max_gap_days=effective_gap_days,
        show_gap_labels=args.show_gap_labels,
    )

    out_path = Path(args.output)
    if not out_path.is_absolute():
        out_path = Path.cwd() / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(svg, encoding="utf-8")

    latest = points[-1]
    gap_note = f", {len(gaps)} gaps compacted" if gaps else ""
    print(
        f"Wrote {out_path} ({len(points)} gngr commits{gap_note}; "
        f"latest gngr: {latest.pass_rate:.2f}%, "
        f"firefox {firefox.year}: {firefox.pass_rate:.2f}%)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
