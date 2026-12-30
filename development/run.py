"""Execute optional development tests from an isolated, clean checkout."""
from pathlib import Path
import sys
import unittest

if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here.parent / "tools"))
    tests = unittest.defaultTestLoader.discover(str(here))
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(tests).wasSuccessful())
