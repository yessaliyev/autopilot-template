import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import todo  # noqa: E402


class Smoke(unittest.TestCase):
    def test_version(self):
        self.assertTrue(todo.__version__)


if __name__ == "__main__":
    unittest.main()
