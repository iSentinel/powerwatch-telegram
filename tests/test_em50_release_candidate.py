"""Require a promoted EM-50 release to match its exact signed tag."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import image_release_policy as policy

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "scripts/image_release_policy.py"


def version(name: str) -> str:
    """Read one immutable release checkpoint marker."""

    return (ROOT / name).read_text(encoding="utf-8").strip()


class Em50ReleaseCandidateTests(unittest.TestCase):
    """Allow only the newly approved exact stable release tag."""

    def test_promotion_markers_are_equal(self):
        """The approved release must have matching stable version files."""

        self.assertRegex(version("VERSION"), r"^[0-9]+\.[0-9]+\.[0-9]+-hw$")
        self.assertEqual(version("RELEASE_VERSION"), version("VERSION"))
        self.assertEqual(version("LIVE_VERSION"), "0.5.6-hw")
        self.assertNotEqual(version("VERSION"), version("LIVE_VERSION"))

    def test_signed_release_accepts_only_its_exact_tag(self):
        """Never republish the old version under the new release source."""

        with (
            mock.patch.object(policy, "tag_commit", return_value="a" * 40),
            mock.patch.object(policy, "current_commit", return_value="a" * 40),
        ):
            current_tag = f"refs/tags/v{version('RELEASE_VERSION')}"
            policy.validate("push", current_tag, "", "", ROOT)
            with self.assertRaisesRegex(ValueError, "tag differs"):
                policy.validate("push", "refs/tags/v0.5.24-hw", "", "", ROOT)

    def test_a_tag_must_point_to_the_exact_approved_commit(self):
        """Even equal test markers must reject a mismatched Git SHA."""

        with tempfile.TemporaryDirectory() as directory:
            sample = Path(directory)
            for name in ("VERSION", "RELEASE_VERSION"):
                (sample / name).write_text("0.5.23-hw\n")
            with (
                mock.patch.object(policy, "tag_commit", return_value="a" * 40),
                mock.patch.object(
                    policy, "current_commit", return_value="b" * 40
                ),
                self.assertRaisesRegex(ValueError, "commit differs"),
            ):
                policy.validate("push", "refs/tags/v0.5.23-hw", "", "", sample)

    def test_published_marker_is_the_exact_release_target(self):
        """Release notes are versioned with the exact publication target."""

        target = version("RELEASE_VERSION")
        notes = ROOT / "docs" / f"release-notes-{target}.md"
        self.assertEqual(
            notes.read_text(encoding="utf-8").splitlines()[0], f"# {target}"
        )

    def test_manual_qa_build_ref_is_allowed(self):
        """Only a manual namespace may name an unsigned candidate."""

        run = subprocess.run(
            [
                sys.executable,
                str(POLICY),
                "--event",
                "workflow_dispatch",
                "--ref",
                "refs/heads/qa-em50",
                "--build-ref",
                "HEAD",
                "--image-tag",
                "manual-em50-rc1",
                "--root",
                str(ROOT),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_yasno_text_card_stays_disabled_by_default(self):
        """Runtime must require an explicit enabled feature flag."""

        settings = (ROOT / "app_config.py").read_text(encoding="utf-8")
        self.assertIn(
            'env_switch(\n            "TELEGRAM_YASNO_STATUS_ENABLED"',
            settings,
        )
        self.assertIn('os.getenv("YASNO_TRUSTED_CACHE_FILE", "")', settings)
        source = (ROOT / "message_text.py").read_text(encoding="utf-8")
        self.assertIn("if not cfg.telegram_yasno_status_enabled:", source)


if __name__ == "__main__":
    unittest.main()
