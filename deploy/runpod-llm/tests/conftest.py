"""Make the worker modules and endpoint.py importable without installing them."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
for path in (ROOT, ROOT / "worker"):
    sys.path.insert(0, str(path))
