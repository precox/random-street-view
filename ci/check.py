"""Run the same offline checks locally and in GitHub Actions."""

import os
import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def main():
    if sys.version_info[:2] != (3, 12):
        sys.exit("Run this check with Python 3.12.")

    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    sys.dont_write_bytecode = True
    for directory in (ROOT, ROOT / "ci", ROOT / "deploy"):
        for path in sorted(directory.glob("*.py")):
            compile(path.read_bytes(), str(path), "exec")

    from street_sources import load_regions

    load_regions(ROOT / "regions.json")
    print("Python syntax and regions.json OK", flush=True)

    with (
        patch.dict(os.environ, {"TZ": "UTC"}, clear=True),
        patch.object(socket.socket, "connect", side_effect=AssertionError("Tests must run offline")),
        patch.object(socket, "getaddrinfo", side_effect=AssertionError("Tests must run offline")),
    ):
        tests = unittest.defaultTestLoader.discover(str(ROOT))
        return int(not unittest.TextTestRunner(verbosity=2).run(tests).wasSuccessful())


if __name__ == "__main__":
    sys.exit(main())
