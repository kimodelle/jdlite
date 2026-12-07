#!/usr/bin/env python3
"""Run the JDLite copy installed next to this file."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from jdlite.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
