"""Source-version labels that can be resolved without importing indexing dependencies."""

from __future__ import annotations

import os
import re
from pathlib import Path


def source_label(src: Path) -> str:
    """Version label of a source directory: $DELPHI_PAM_LABEL, else the release and dstana
    version found in the resolved path (CVMFS layout), else the resolved path itself."""
    if os.environ.get("DELPHI_PAM_LABEL"):
        return os.environ["DELPHI_PAM_LABEL"]
    path = str(src.resolve())
    bits = re.findall(r"/(v\d{8}(?:-\d+)?)(?=/)", path) + [f"dstana/{v}" for v in re.findall(r"/dstana/([^/]+)/", path)]
    return " ".join(bits) or path
