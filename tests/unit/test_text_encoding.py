"""Every text-mode file open in koza's source names its encoding (koza#274).

Without it Python falls back to the platform locale encoding (e.g. cp1252 on
Windows), so the same ingest could read or write different bytes per platform.
Checked with ruff's `unspecified-encoding` rule (PLW1514, preview-only). PLW1514 does not
flag `gzip`/`bz2`/`lzma.open(..., "rt")`, so give those an encoding by hand.
"""

import subprocess
from pathlib import Path

import pytest

ruff = pytest.importorskip("ruff")

SRC = Path(__file__).resolve().parents[2] / "src"


def test_text_opens_specify_encoding():
    from ruff.__main__ import find_ruff_bin

    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [find_ruff_bin(), "check", "--no-cache", "--isolated", "--preview", "--select", "PLW1514", str(SRC)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
