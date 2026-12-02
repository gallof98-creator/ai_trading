"""Static checks as a quality gate of the suite (plan P2-2).

Rules, and why each one is here:
  F     pyflakes: undefined names, unused imports and variables (a name that is never used is often a value that should be).
  B     bugbear: late-binding closures in loops, mutable defaults, unused loop variables, zip() without strict= (a zip of
        sequences of different lengths silently drops data: every zip says whether that is intended).
  E722  bare `except:`.
  S110, S112  `except ...: pass` / `continue` without a log line: failures that disappear (ROOT_CAUSE_ANALYSIS RC-5).
B008 (a call in an argument default) is ignored: `Depends()` in route signatures is FastAPI's documented idiom.
"""
import shutil
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
RULES = ["--select", "F,B,E722,S110,S112", "--ignore", "B008"]


def test_the_application_code_passes_the_static_checks():
    try:
        import ruff  # noqa: F401
    except ImportError:
        assert shutil.which("ruff"), "ruff is not installed: pip install -r requirements-dev.txt (the static checks are part of the suite)"
        cmd = ["ruff"]
    else:
        cmd = [sys.executable, "-m", "ruff"]
    result = subprocess.run([*cmd, "check", "app", *RULES, "--output-format", "concise"], cwd=BACKEND, capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, "static checks failed:\n" + result.stdout[-4000:] + result.stderr[-1000:]
