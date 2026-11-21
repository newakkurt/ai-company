"""Guards against release-metadata drift and a broken Dependabot config."""
import re
import unittest
from pathlib import Path

import app

ROOT = Path(__file__).resolve().parent.parent


class ProjectMetadataTests(unittest.TestCase):
    def test_pyproject_version_matches_api_version(self):
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        declared = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text).group(1)
        self.assertEqual(declared, app.app.version)

    def test_pinned_runtime_requirements_match_between_pyproject_and_requirements(self):
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                self.assertIn(f'"{line}"', pyproject, f"{line} missing from pyproject dependencies")

    def test_dependabot_covers_pip_and_github_actions(self):
        text = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
        self.assertIn('package-ecosystem: "pip"', text)
        self.assertIn('package-ecosystem: "github-actions"', text)
        self.assertNotIn("\t", text)

    def test_test_workflow_has_timeout_and_never_cancels_main(self):
        text = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        self.assertIn("timeout-minutes:", text)
        self.assertIn("cancel-in-progress: ${{ github.ref != 'refs/heads/main' }}", text)


if __name__ == "__main__":
    unittest.main()
