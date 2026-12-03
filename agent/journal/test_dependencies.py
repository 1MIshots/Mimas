import tempfile
from pathlib import Path
import unittest

from check_dependencies import check


class Pins(unittest.TestCase):
    def test_only_the_sqlite_libc_pair_is_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "go.mod"
            path.write_text("module modernc.org/sqlite\nrequire modernc.org/libc v1.80.1\n", encoding="utf-8")
            self.assertEqual(check({"GoMod": str(path)}, {"Version": "v1.80.1"}), "v1.80.1")
            with self.assertRaises(ValueError):
                check({"GoMod": str(path)}, {"Version": "v1.80.2"})
            path.write_text("module unexpected\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                check({"GoMod": str(path)}, {"Version": "v1.80.1"})


if __name__ == "__main__":
    unittest.main()
