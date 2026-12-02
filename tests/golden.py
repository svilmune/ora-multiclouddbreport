"""Golden-file helpers: normalise volatile values, compare, and (only on request) update."""
import os
import re
from pathlib import Path

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"

_DT = r"\d{2}-[A-Z][a-z]{2}-\d{4}(?: \d{2}:\d{2}:\d{2})?"
# Anchored to the run-specific places only (datetime.now() and the script mtime), so fixture
# timestamps such as maintenance and patch times stay visible in the goldens.
_TS_PATTERNS = (
    re.compile(rf"(Generated: ){_DT}"),                      # HTML meta, CSV header comment
    re.compile(rf"(Oracle Database Cloud Report  \u2014  ){_DT}"),  # text panel header
    re.compile(rf'("generated": "){_DT}'),                   # JSON top-level key (2.x)
    re.compile(r'("generated": ")\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00'),  # JSON 3.0, ISO UTC
    re.compile(r'(")\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00'),    # CSV 3.0 REPORT row, quoted ISO UTC
    re.compile(rf"(Script last updated: ){_DT}"),            # HTML footer (script mtime)
)
_VERSION = re.compile(r"Version [^\s<]+")


def normalise(text: str) -> str:
    """Replace run-specific timestamps and the script version, which change run to run or release to release."""
    for pattern in _TS_PATTERNS:
        text = pattern.sub(r"\1<TS>", text)
    return _VERSION.sub("Version <VER>", text)


def assert_matches_golden(name: str, text: str) -> None:
    """Compare normalised text to tests/golden/<name>. Only UPDATE_GOLDEN=1 writes a golden."""
    path = GOLDEN_DIR / name
    actual = normalise(text)
    if os.environ.get("UPDATE_GOLDEN") == "1":
        GOLDEN_DIR.mkdir(exist_ok=True)
        path.write_text(actual, encoding="utf-8", newline="")
        return
    assert path.exists(), f"missing golden: {name}"
    expected = path.read_text(encoding="utf-8")
    assert actual == expected, f"output differs from golden {name} (rerun with UPDATE_GOLDEN=1 to review the change)"
