"""Keep scripts/README.md in step with the scripts folder."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


class ScriptsReadmeTests(unittest.TestCase):
    """Every script must be listed once in the scripts index."""

    def test_every_script_is_listed(self):
        """A new script needs a one-line entry in scripts/README.md."""

        readme = (SCRIPTS / "README.md").read_text(encoding="utf-8")
        for path in sorted(SCRIPTS.iterdir()):
            if path.suffix in {".py", ".sh"}:
                with self.subTest(script=path.name):
                    self.assertEqual(readme.count(f"| `{path.name}` |"), 1)

    def test_listed_scripts_exist(self):
        """Remove the entry when a script is deleted or renamed."""

        readme = (SCRIPTS / "README.md").read_text(encoding="utf-8")
        for line in readme.splitlines():
            if line.startswith("| `"):
                name = line.split("`")[1]
                with self.subTest(script=name):
                    self.assertTrue((SCRIPTS / name).is_file())


if __name__ == "__main__":
    unittest.main()
