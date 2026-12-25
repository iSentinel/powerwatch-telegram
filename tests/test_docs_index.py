"""Keep QA reports in docs/qa/ and its index complete."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QA = ROOT / "docs" / "qa"
QA_NAME = re.compile(r"^(EM50_|ISSUE[0-9]+|QA_)|_QA\.md$|_QA_")


class DocsIndexTests(unittest.TestCase):
    """QA evidence lives in one folder with a full index."""

    def test_qa_reports_are_not_in_docs_root(self):
        """A QA report belongs in docs/qa/, not next to user guides."""

        for path in sorted((ROOT / "docs").glob("*.md")):
            with self.subTest(doc=path.name):
                self.assertIsNone(QA_NAME.search(path.name))

    def test_every_qa_report_is_listed(self):
        """Each file in docs/qa/ has exactly one line in its README."""

        index = (QA / "README.md").read_text(encoding="utf-8")
        for path in sorted(QA.glob("*.md")):
            if path.name != "README.md":
                with self.subTest(doc=path.name):
                    self.assertEqual(index.count(f"]({path.name})"), 1)


if __name__ == "__main__":
    unittest.main()
