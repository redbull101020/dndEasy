"""Keep published token metrics synchronized with deterministic test snapshots."""

from __future__ import annotations

import unittest
from pathlib import Path

from test_state_render import RENDER_DOCUMENTED_SNAPSHOTS, RENDER_RATIO_LIMITS
from test_turn_context import CONTEXT_METRIC_SNAPSHOTS


ROOT = Path(__file__).resolve().parent.parent


def table_rows(text: str, heading: str) -> list[list[str]]:
    start = text.index(heading)
    lines = text[start:].splitlines()[2:]
    rows: list[list[str]] = []
    for line in lines:
        if not line.startswith("|"):
            if rows:
                break
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if cells[0].startswith("---"):
            continue
        rows.append(cells)
    return rows


class TokenMetricsDocumentationTests(unittest.TestCase):
    def test_context_table_matches_exact_snapshots(self) -> None:
        text = (ROOT / "TOKEN_METRICS.md").read_text(encoding="utf-8")
        actual: dict[tuple[int, str], tuple[int, int, float, int, int]] = {}
        for cells in table_rows(text, "| Heroes | Profile |"):
            party, profile = int(cells[0]), cells[1]
            actual[(party, profile)] = (
                int(cells[2]), int(cells[3]), float(cells[4]), int(cells[5]), int(cells[6])
            )
        expected = {
            (party, profile): snapshot
            for party, profiles in CONTEXT_METRIC_SNAPSHOTS.items()
            for profile, snapshot in profiles.items()
        }
        self.assertEqual(actual, expected)

    def test_renderer_table_matches_exact_snapshots_and_gates(self) -> None:
        text = (ROOT / "TOKEN_METRICS.md").read_text(encoding="utf-8")
        actual: dict[str, tuple[int, int, float, float]] = {}
        for cells in table_rows(text, "| Operation | intent bytes |"):
            actual[cells[0]] = (int(cells[1]), int(cells[2]), float(cells[3]), float(cells[4]))
        operation_keys = {
            "ordinary mutations": "ordinary",
            **{key: key for key in RENDER_DOCUMENTED_SNAPSHOTS if key != "ordinary mutations"},
        }
        expected = {
            label: (*snapshot, RENDER_RATIO_LIMITS[operation_keys[label]])
            for label, snapshot in RENDER_DOCUMENTED_SNAPSHOTS.items()
        }
        self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
