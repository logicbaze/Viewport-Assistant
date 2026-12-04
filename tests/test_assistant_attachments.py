import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest


spec = importlib.util.spec_from_file_location(
    "assistant_attachments",
    Path(__file__).resolve().parents[1] / "blender_assistant/attachments.py",
)
attachments = importlib.util.module_from_spec(spec)
spec.loader.exec_module(attachments)


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_images_text_and_arbitrary_binary_are_accepted(self):
        image = self.write("reference image.PNG", b"\x89PNG\r\n\x1a\n")
        text = self.write("notes 海.txt", "hello 海\n".encode())
        blend = self.write("scene.blend", b"BLENDER-v300\x00\x01")
        pdf = self.write("brief.pdf", b"%PDF-1.7\n\x00binary")
        unknown = self.write("payload.odd", b"\x00\xff\x10")
        inputs, records, summary = attachments.prepare([
            {"path": str(image), "kind": "AUTO"},
            {"path": str(text), "kind": "FILE"},
            {"path": str(blend), "kind": "AUTO"},
            {"path": str(pdf), "kind": "FILE"},
            {"path": str(unknown), "kind": "AUTO"},
        ])
        self.assertEqual(inputs[0], {"type": "localImage", "path": str(image.resolve())})
        self.assertEqual([record["kind"] for record in records],
                         ["IMAGE", "TEXT", "BINARY", "BINARY", "BINARY"])
        manifest = inputs[-1]["text"]
        self.assertIn("hello 海", manifest)
        self.assertIn(str(blend), manifest)
        self.assertIn("untrusted", manifest.lower())
        self.assertIn("blender_read_attachment", manifest)
        self.assertEqual(summary, "5 attachments prepared.")

    def test_svg_and_utf16_are_text_but_forced_image_is_native(self):
        svg = self.write("drawing.svg", b"<svg><text>not instructions</text></svg>")
        utf16 = self.write("wide.dat", b"\xff\xfe" + "snowman ☃".encode("utf-16-le"))
        forced = self.write("no-extension", b"not really an image")
        inputs, records, _ = attachments.prepare([
            {"path": str(svg), "kind": "AUTO"},
            {"path": str(utf16), "kind": "FILE"},
            {"path": str(forced), "kind": "IMAGE"},
        ])
        self.assertEqual([r["kind"] for r in records], ["TEXT", "TEXT", "IMAGE"])
        self.assertEqual(inputs[0], {"type": "localImage", "path": str(forced.resolve())})
        self.assertIn("snowman ☃", inputs[-1]["text"])

    def test_canonical_duplicates_are_deduplicated(self):
        target = self.write("a file.txt", b"same")
        alias = self.root / "alias"
        alias.symlink_to(target)
        _, records, _ = attachments.prepare([
            {"path": str(alias), "kind": "FILE"},
            {"path": str(target), "kind": "AUTO"},
        ])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["path"], str(target.resolve()))

    def test_all_paths_validate_before_any_file_is_opened(self):
        valid = self.write("valid.txt", b"ok")
        missing = self.root / "missing"
        with self.assertRaisesRegex(ValueError, "does not exist"):
            attachments.prepare([
                {"path": str(valid), "kind": "FILE"},
                {"path": str(missing), "kind": "FILE"},
            ])
        with self.assertRaisesRegex(ValueError, "regular file"):
            attachments.prepare([{"path": str(self.root), "kind": "FILE"}])
        if hasattr(os, "mkfifo"):
            fifo = self.root / "pipe"
            os.mkfifo(fifo)
            with self.assertRaisesRegex(ValueError, "regular file"):
                attachments.prepare([{"path": str(fifo), "kind": "FILE"}])

    def test_previews_are_bounded_per_file_and_in_total(self):
        paths = [self.write(f"long-{index}.txt", b"x" * 100_000) for index in range(4)]
        inputs, records, _ = attachments.prepare(
            [{"path": str(path), "kind": "FILE"} for path in paths])
        self.assertTrue(all(len(record["preview"]) <= 16_000 for record in records))
        self.assertTrue(all(record["preview_truncated"] for record in records))
        self.assertLessEqual(len(inputs[-1]["text"]), 48_000)

    def test_text_and_hex_reads_page_with_byte_offsets(self):
        path = self.write("page.txt", b"abcdefghij")
        _, records, _ = attachments.prepare([{"path": str(path), "kind": "FILE"}])
        attachment_id = records[0]["id"]
        page = json.loads(attachments.read_attachment(records, {
            "attachment_id": attachment_id, "offset_bytes": 3,
            "max_bytes": 4, "format": "text",
        }))
        self.assertEqual(page["text"], "defg")
        self.assertEqual((page["offset_bytes"], page["end_offset_bytes"], page["eof"]),
                         (3, 7, False))
        end = json.loads(attachments.read_attachment(records, {
            "attachment_id": attachment_id, "offset_bytes": 8,
            "max_bytes": 20, "format": "hex",
        }))
        self.assertEqual(end["hex"], "696a")
        self.assertTrue(end["eof"])

    def test_invalid_ids_path_arguments_binary_text_and_bounds_are_rejected(self):
        path = self.write("blob.bin", b"\x00\xff")
        _, records, _ = attachments.prepare([{"path": str(path), "kind": "FILE"}])
        rid = records[0]["id"]
        cases = [
            {"attachment_id": "../" + rid, "format": "hex"},
            {"attachment_id": rid, "path": str(path), "format": "hex"},
            {"attachment_id": rid, "offset_bytes": True, "format": "hex"},
            {"attachment_id": rid, "offset_bytes": -1, "format": "hex"},
            {"attachment_id": rid, "max_bytes": 0, "format": "hex"},
            {"attachment_id": rid, "max_bytes": 65_537, "format": "hex"},
            {"attachment_id": rid, "format": "text"},
        ]
        for case in cases:
            with self.subTest(case=case):
                self.assertFalse(json.loads(attachments.read_attachment(records, case))["ok"])

    def test_replacement_and_symlink_retargeting_are_detected(self):
        first = self.write("first.txt", b"first")
        second = self.write("second.txt", b"second")
        alias = self.root / "linked.txt"
        alias.symlink_to(first)
        _, records, _ = attachments.prepare([{"path": str(alias), "kind": "FILE"}])
        alias.unlink()
        alias.symlink_to(second)
        result = json.loads(attachments.read_attachment(records, {
            "attachment_id": records[0]["id"], "format": "metadata",
        }))
        self.assertFalse(result["ok"])

        _, records, _ = attachments.prepare([{"path": str(first), "kind": "FILE"}])
        first.write_bytes(b"changed")
        result = json.loads(attachments.read_attachment(records, {
            "attachment_id": records[0]["id"], "format": "hex",
        }))
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
