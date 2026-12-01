"""Third-party actions in workflows must be pinned to a full commit SHA (supply-chain hygiene)."""
import re
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
# Telegram's own test workflow is intentionally left untouched (owner request); it is exempt here.
EXEMPT = {"telegram-ops-tests.yml"}


class WorkflowPinTests(unittest.TestCase):
    def test_actions_are_pinned_to_commit_sha(self):
        offenders = []
        for path in sorted(WORKFLOWS.glob("*.yml")):
            if path.name in EXEMPT:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                match = re.search(r"uses:\s*([\w.-]+/[\w./-]+)@(\S+)", line)
                if match and not re.fullmatch(r"[0-9a-f]{40}", match.group(2)):
                    offenders.append(f"{path.name}:{number} {match.group(1)}@{match.group(2)}")
        self.assertEqual(offenders, [])

    def test_pins_keep_a_version_comment_for_dependabot(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            if path.name in EXEMPT:
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                if re.search(r"uses:\s*[\w.-]+/[\w./-]+@[0-9a-f]{40}", line):
                    self.assertRegex(line, r"#\s*v\d")


if __name__ == "__main__":
    unittest.main()
