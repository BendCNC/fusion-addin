import hashlib
import json
import os
import tempfile
import unittest
import zlib

from test_export_geometry import EXPORTER


class CompressedBendFileTest(unittest.TestCase):
    def test_write_is_compressed_and_round_trips(self):
        data = {"schemaVersion": 5, "bends": [{"id": 1, "angle": 90.25}], "note": "ñ"}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.bend")
            _, digest, size = EXPORTER.write_bend_file(data, path)
            with open(path, "rb") as f:
                raw = f.read()
            self.assertEqual(raw[:4], b"BCZ1")
            text = zlib.decompress(raw[8:])
            self.assertEqual(int.from_bytes(raw[4:8], "big"), len(text))
            self.assertEqual(text, EXPORTER.bend_json_bytes(data))
            self.assertEqual((digest, size), (hashlib.sha256(raw).hexdigest(), len(raw)))
            self.assertEqual(EXPORTER.read_bend_file(path), data)

    def test_plain_json_still_reads(self):
        data = {"a": [1, 2.5]}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.bend")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            self.assertEqual(EXPORTER.read_bend_file(path), data)


if __name__ == "__main__":
    unittest.main()
