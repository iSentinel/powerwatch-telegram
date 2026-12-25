"""Ensure v5 media-renderer sources are covered by both quality gates."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RENDERERS = (
    "telegram_card_png.py",
    "telegram_card_v5.py",
    "telegram_smooth_type.py",
    "telegram_smooth_bitmap.py",
    "telegram_uk_bitmap.py",
)


class RendererQualityCoverageTests(unittest.TestCase):
    """Prevent newly shipped graphical sources from escaping CI checks."""

    def test_project_checker_includes_every_renderer(self):
        """Check that the custom PEP8/docstring gate scans all renderers."""

        path = ROOT / "scripts/check-quality.py"
        spec = importlib.util.spec_from_file_location("quality_coverage", path)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        included = {item.name for item in module.python_files(ROOT)}
        self.assertTrue(set(RENDERERS).issubset(included))

    def test_project_checker_includes_every_module(self):
        """Check that no root, script or test module escapes the gate."""

        path = ROOT / "scripts/check-quality.py"
        spec = importlib.util.spec_from_file_location("quality_all", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        included = set(module.python_files(ROOT))
        expected = set(ROOT.glob("*.py"))
        expected |= set((ROOT / "scripts").glob("*.py"))
        expected |= set((ROOT / "tests").glob("*.py"))
        self.assertEqual(expected - included, set())

    def test_ruff_format_and_lint_check_the_whole_tree(self):
        """Check that both Ruff passes inspect the whole project."""

        source = (ROOT / "scripts/quality.sh").read_text(encoding="utf-8")
        checked = [
            line
            for line in source.splitlines()
            if line.startswith(("ruff format ", "ruff check "))
        ]
        self.assertEqual(checked, ["ruff format --check .", "ruff check ."])


if __name__ == "__main__":
    unittest.main()
