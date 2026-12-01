"""Product factory gates: syntax errors block, placeholders do not, latest version is deterministic."""
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from company import product_factory as pf


class FakeProvider:
    def __init__(self, files):
        self.payload = json.dumps({"summary": "demo", "files": files, "sample_data": {}, "test_plan": ["t"]})

    def generate(self, *_args, **_kwargs):
        return self.payload


class SecretScanTests(unittest.TestCase):
    def test_obvious_placeholders_are_accepted(self):
        for line in ('API_KEY = "YOUR_API_KEY_HERE"', 'password: "<set-in-environment>"',
                     'token = "change-me-please"', 'secret = "${SERVICE_SECRET}"',
                     'api_key = "xxxxxxxxxxxx"', "password = 'example-password-1'"):
            with self.subTest(line=line):
                self.assertFalse(pf.contains_hardcoded_secret(line + "\n"))

    def test_real_looking_literals_and_private_keys_are_rejected(self):
        for line in ('api_key = "sk_live_9f8e7d6c5b4a3210"', 'password = "Tr0ub4dor&3horse"',
                     "-----BEGIN RSA PRIVATE KEY-----"):
            with self.subTest(line=line):
                self.assertTrue(pf.contains_hardcoded_secret(line + "\n"))

    def test_clean_files_rejects_real_secret_but_keeps_placeholder_config(self):
        files, _ = pf._clean_files({"config.json": '{"api_key": "YOUR_API_KEY_HERE"}\n'})
        self.assertIn("config.json", files)
        with self.assertRaises(ValueError):
            pf._clean_files({"src/a.py": 'api_key = "sk_live_9f8e7d6c5b4a3210"\n'})


class SyntaxGateTests(unittest.TestCase):
    def test_syntax_error_rejects_the_package(self):
        with self.assertRaises(ValueError) as ctx:
            pf._clean_files({"src/main.py": "def broken(:\n    pass\n"})
        self.assertIn("syntax error", str(ctx.exception))
        self.assertIn("no release package", str(ctx.exception))

    def test_null_bytes_in_python_are_rejected_not_crashing(self):
        with self.assertRaises(ValueError):
            pf._clean_files({"src/main.py": "x = 1\x00\n"})

    def test_build_product_writes_nothing_when_syntax_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider({"src/main.py": "def broken(:\n"})
            with patch.object(pf, "OUTPUT_ROOT", Path(tmp)):
                with self.assertRaises(ValueError):
                    pf.build_product("Demo Tool", "desc", provider=provider)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_risky_patterns_still_only_warn_for_human_review(self):
        files, warnings = pf._clean_files({"src/main.py": "import subprocess\nsubprocess.run(['ls'])\n"})
        self.assertIn("src/main.py", files)
        self.assertTrue(any("manual security review" in w for w in warnings))

    def test_valid_package_builds(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider({"src/main.py": "def main():\n    return 0\n"})
            with patch.object(pf, "OUTPUT_ROOT", Path(tmp)):
                release = pf.build_product("Demo Tool", "desc", provider=provider)
            self.assertEqual(release["qa"]["syntax_parse"], "pass")
            self.assertTrue(Path(release["download_path"]).is_file())


class LatestVersionTests(unittest.TestCase):
    def _make_version(self, root: Path, product_id: str, version: str):
        directory = root / product_id / version
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text(json.dumps({"product_id": product_id, "version": version}))
        archive = root / product_id / f"{product_id}-v{version}.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("README.md", version)

    def test_highest_semantic_version_wins_regardless_of_creation_order(self):
        product_id = "prd-abcdef123456"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for version in ("0.10.0", "0.2.0", "1.0.0", "0.9.9"):
                self._make_version(root, product_id, version)
            with patch.object(pf, "OUTPUT_ROOT", root):
                self.assertEqual(pf.product_metadata(product_id)["version"], "1.0.0")
                self.assertEqual(pf.product_zip_path(product_id).name, f"{product_id}-v1.0.0.zip")

    def test_ten_sorts_after_nine_numerically(self):
        self.assertGreater(pf._version_key("0.10.0"), pf._version_key("0.9.9"))
        self.assertEqual(pf._version_key("no-version"), (-1, -1, -1))

    def test_zip_falls_back_to_highest_archive_when_expected_name_is_missing(self):
        product_id = "prd-abcdef123456"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_version(root, product_id, "1.2.0")
            (root / product_id / f"{product_id}-v1.2.0.zip").rename(root / product_id / "legacy-v1.1.0.zip")
            with patch.object(pf, "OUTPUT_ROOT", root):
                self.assertEqual(pf.product_zip_path(product_id).name, "legacy-v1.1.0.zip")

    def test_unknown_or_malformed_product_id(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(pf, "OUTPUT_ROOT", Path(tmp)):
            for bad in ("../x", "prd-ZZZ", "prd-abcdef123456"):
                with self.assertRaises(FileNotFoundError):
                    pf.product_metadata(bad)


if __name__ == "__main__":
    unittest.main()
