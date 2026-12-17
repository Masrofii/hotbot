"""Source loader tests — folders, archives, JSON cookies, dedupe.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from syntex.core.sources import (  # noqa: E402
    build_combo,
    classify,
    describe,
    parse_blob,
    scan_archive,
    scan_path,
    scan_uploads,
)

COOKIE_BLOCK = "\n".join([
    "# Netscape HTTP Cookie File",
    ".live.com\tTRUE\t/\tTRUE\t2147483647\tMSPPre\tabc|user@outlook.com",
    ".live.com\tTRUE\t/\tTRUE\t2147483647\tMSCC\ten-us",
])
COOKIE_JSON = json.dumps([
    {"name": "MSPPre", "value": "xyz|json@outlook.com"},
    {"name": "MSCC", "value": "de-de"},
])


class BuildComboTests(unittest.TestCase):
    def test_combo_line(self):
        combo = build_combo("user@outlook.com:Pa55:word")
        self.assertIsNotNone(combo)
        self.assertEqual(combo.email, "user@outlook.com")
        self.assertEqual(combo.password, "Pa55:word")
        self.assertEqual(combo.cookies, {})

    def test_cookie_block(self):
        combo = build_combo(COOKIE_BLOCK)
        self.assertIsNotNone(combo)
        self.assertEqual(len(combo.cookies), 2)
        self.assertEqual(combo.email, "user@outlook.com")

    def test_bare_code(self):
        combo = build_combo("ABCDE-FGHIJ-KLMNO")
        self.assertIsNotNone(combo)
        self.assertEqual(combo.password, "")
        self.assertEqual(combo.raw, "ABCDE-FGHIJ-KLMNO")

    def test_comments_skipped(self):
        self.assertIsNone(build_combo("# a comment"))
        self.assertIsNone(build_combo("   "))

    def test_classify(self):
        self.assertEqual(classify("a@b.com:pw"), "combo")
        self.assertEqual(classify(".live.com\tTRUE\t/\tTRUE\t1\tMSCC\ten-us"), "cookie")
        self.assertEqual(classify("SOMECODE123"), "code")


class BlobTests(unittest.TestCase):
    def test_parse_text_dedupes(self):
        blob = "a@x.com:1\nb@x.com:2\na@x.com:1\n"
        result = parse_blob("combos.txt", blob)
        self.assertEqual(len(result.combos), 2)
        self.assertEqual(result.duplicates, 1)

    def test_parse_json_cookie_array(self):
        result = parse_blob("cookies.json", COOKIE_JSON)
        self.assertEqual(len(result.combos), 1)
        self.assertEqual(len(result.combos[0].cookies), 2)

    def test_parse_json_accounts(self):
        payload = json.dumps({"accounts": [{"email": "j@x.com", "password": "pw"}]})
        result = parse_blob("accounts.json", payload)
        self.assertEqual(result.combos[0].email, "j@x.com")
        self.assertEqual(result.combos[0].password, "pw")

    def test_describe(self):
        result = parse_blob("mix.txt", "a@x.com:pw\nCODE123\n" + COOKIE_BLOCK)
        self.assertEqual(describe(result.combos), {"total": 3, "cookies": 1, "codes": 1, "combos": 1})


class FolderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "nested" / "deep").mkdir(parents=True)
        (self.root / "combos.txt").write_text("a@x.com:1\nb@x.com:2\n", encoding="utf-8")
        (self.root / "nested" / "more.txt").write_text("c@x.com:3\n", encoding="utf-8")
        (self.root / "nested" / "deep" / "jar.json").write_text(COOKIE_JSON, encoding="utf-8")
        (self.root / "nested" / "ignore.bin").write_bytes(b"\x00\x01\x02")
        # a duplicate that only differs by case
        (self.root / "nested" / "dupe.txt").write_text("A@X.COM:1\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_folder_is_recursive(self):
        result = scan_path(self.root)
        self.assertEqual(len(result.combos), 4)          # 3 combos + 1 cookie jar
        self.assertGreaterEqual(result.duplicates, 1)
        names = {item.name for item in result.items}
        self.assertIn(self.root.name, names)

    def test_single_file(self):
        result = scan_path(self.root / "combos.txt")
        self.assertEqual(len(result.combos), 2)

    def test_missing_path_reports_error(self):
        result = scan_path(self.root / "nope")
        self.assertTrue(result.items[0].error)

    def test_zip_members(self):
        archive = self.root / "bundle.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("one.txt", "z1@x.com:1\n")
            handle.writestr("dir/two.txt", "z2@x.com:2\n")
            handle.writestr("skip.bin", b"\x00\x01")
        result = scan_path(archive)
        self.assertEqual(len(result.combos), 2)
        self.assertEqual(result.items[0].kind, "archive")

    def test_nested_zip(self):
        inner = Path(self.tmp.name) / "inner.zip"
        with zipfile.ZipFile(inner, "w") as handle:
            handle.writestr("in.txt", "n1@x.com:1\n")
        outer = Path(self.tmp.name) / "outer.zip"
        with zipfile.ZipFile(outer, "w") as handle:
            handle.write(inner, "inner.zip")
        result = scan_path(outer)
        self.assertEqual([c.email for c in result.combos], ["n1@x.com"])

    def test_scan_archive_bytes(self):
        import io

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as handle:
            handle.writestr("a.txt", "q@x.com:pw\n")
        result = scan_archive(buffer.getvalue(), name="mem.zip")
        self.assertEqual(len(result.combos), 1)

    def test_upload_base64(self):
        data = base64.b64encode(b"u@x.com:pw\n").decode()
        result = scan_uploads([{"name": "up.txt", "b64": data}])
        self.assertEqual(result.combos[0].email, "u@x.com")
        self.assertEqual(result.items[0].kind, "upload")

    def test_upload_zip(self):
        import io

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as handle:
            handle.writestr("z.txt", "zz@x.com:1\n")
        data = base64.b64encode(buffer.getvalue()).decode()
        result = scan_uploads([{"name": "up.zip", "b64": data}])
        self.assertEqual(result.combos[0].email, "zz@x.com")


if __name__ == "__main__":
    unittest.main()
