#!/usr/bin/env python3
"""Print an indented tree of failing test genera and counts from a results.json file."""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys

DELIMITERS = frozenset("-_/")
_MULTI_EXT_RE = re.compile(r"(\.[^./]+)+$")
_TRAILING_INDEX_RE = re.compile(r"[-_][0-9]+[a-z0-9]*$")


@dataclass
class TrieNode:
    """Character-trie node tracking failing test counts and token boundaries."""

    children: dict[str, TrieNode] = field(default_factory=dict)
    count: int = 0
    is_boundary: bool = False


@dataclass(frozen=True)
class GenusNode:
    """Compressed genus node with its failing test count and sub-genera."""

    name: str
    count: int
    children: tuple[GenusNode, ...] = ()


def is_pass(entry: object) -> bool:
    """Return True if a result entry represents a passing test."""
    if not isinstance(entry, dict):
        return False
    val = entry.get("pass")
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() == "true"
    return False


def _collect_suite_failures(results: list[object], failing_ids: list[str]) -> None:
    for item in results:
        if isinstance(item, dict) and not is_pass(item):
            test_id = item.get("id")
            if isinstance(test_id, str) and test_id:
                failing_ids.append(test_id)


def load_failing_ids(path: Path) -> list[str]:
    """Load failing test IDs from a results.json file."""
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)

    failing_ids: list[str] = []
    found_results = False

    if isinstance(data, list):
        found_results = True
        _collect_suite_failures(data, failing_ids)
    elif isinstance(data, dict):
        top_results = data.get("results")
        if isinstance(top_results, list):
            found_results = True
            _collect_suite_failures(top_results, failing_ids)
        else:
            for suite in data.values():
                if isinstance(suite, dict) and isinstance(suite.get("results"), list):
                    found_results = True
                    _collect_suite_failures(suite["results"], failing_ids)
    else:
        raise ValueError("Expected top-level JSON object or list")

    if not found_results:
        raise ValueError("No valid 'results' list found in JSON")

    return failing_ids


def clean_stem(test_id: str) -> str:
    """Strip trailing file extension(s) and numeric test-case index from a test ID."""
    trimmed = test_id.strip()
    stem = _MULTI_EXT_RE.sub("", trimmed)
    if not stem:
        stem = trimmed
    stripped = _TRAILING_INDEX_RE.sub("", stem)
    return stripped if stripped else stem


def build_genus_tree(test_ids: Iterable[str]) -> list[GenusNode]:
    """Build a compressed genus tree using token-boundary prefixes and subsumption."""
    root = TrieNode()

    for test_id in test_ids:
        stem = clean_stem(test_id)
        if not stem:
            continue
        node = root
        node.count += 1
        stem_len = len(stem)
        for i, ch in enumerate(stem):
            child = node.children.get(ch)
            if child is None:
                child = TrieNode()
                node.children[ch] = child
            node = child
            node.count += 1
            if ch not in DELIMITERS and (i + 1 == stem_len or stem[i + 1] in DELIMITERS):
                node.is_boundary = True

    def collect(node: TrieNode, prefix: str) -> list[GenusNode]:
        kept: list[GenusNode] = []
        for ch, child in node.children.items():
            kept.extend(collect(child, prefix + ch))
        if node.is_boundary and prefix:
            if any(child.count == node.count for child in kept):
                return kept
            return [GenusNode(name=prefix, count=node.count, children=tuple(kept))]
        return kept

    return collect(root, "")


def flatten_visible(
    nodes: Sequence[GenusNode],
    min_count: int,
    sort_by: str,
    depth: int = 0,
) -> list[tuple[int, str, int]]:
    """Flatten visible genus nodes meeting min_count into (depth, name, count) rows."""
    if sort_by == "name":
        ordered = sorted(nodes, key=lambda n: n.name)
    else:
        ordered = sorted(nodes, key=lambda n: (-n.count, n.name))

    rows: list[tuple[int, str, int]] = []
    for node in ordered:
        if node.count < min_count:
            continue
        rows.append((depth, node.name, node.count))
        rows.extend(flatten_visible(node.children, min_count, sort_by, depth + 1))
    return rows


def format_tree(
    nodes: Sequence[GenusNode],
    min_count: int,
    sort_by: str = "count",
    indent_size: int = 2,
) -> str:
    """Format visible genus nodes as an aligned indented tree."""
    rows = flatten_visible(nodes, min_count=min_count, sort_by=sort_by)
    if not rows:
        return ""

    entries = [(f"{' ' * (indent_size * depth)}{name}", count) for depth, name, count in rows]
    max_label = max(len(label) for label, _ in entries)
    max_count = max(len(str(count)) for _, count in entries)
    return "\n".join(f"{label:<{max_label}}  {count:>{max_count}}" for label, count in entries)


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer value: {raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Print an indented tree of failing test genera and counts from results.json.",
    )
    parser.add_argument(
        "results_file",
        type=Path,
        help="Path to a results.json file (e.g., gngr/results.json).",
    )
    parser.add_argument(
        "-m",
        "--min-count",
        type=_positive_int,
        default=10,
        help="Minimum failing test count required to display a genus (default: 10).",
    )
    parser.add_argument(
        "--sort",
        choices=("count", "name"),
        default="count",
        help="Sort sibling genera by descending count or alphabetically by name (default: count).",
    )
    parser.add_argument(
        "--indent",
        type=_positive_int,
        default=2,
        help="Spaces per indentation level (default: 2).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)
    try:
        failing_ids = load_failing_ids(args.results_file)
        tree = build_genus_tree(failing_ids)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    output = format_tree(
        tree,
        min_count=args.min_count,
        sort_by=args.sort,
        indent_size=args.indent,
    )
    if output:
        print(output)
    else:
        print(
            f"No failing genera found with at least {args.min_count} failures.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
