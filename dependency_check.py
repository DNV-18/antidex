"""Read-only dependency probe for the menu app. No account or quota requests."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

if __name__ == "__main__":
    if sys.version_info < (3, 9):
        sys.exit(1)
    # Isolated mode omits the script directory. Only load the bundled modules.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

# Import the same standard library dependencies as a real service launch.
from antidex import antigravity, codex, codex_resets


def optional(probe, fallback):
    # Inaccessible directories and broken executables must not mask a usable Python.
    try:
        return probe()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return fallback


def zstd_support():
    module, binary = codex._zstd_support()
    return "builtin" if module else "command" if binary else "missing"


def agy_version():
    executable = antigravity._agy_binary()
    if not executable:
        return "missing", False
    output = subprocess.run(
        [executable, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, cwd="/", timeout=3, check=True,
        env={**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
    ).stdout
    match = re.search(rb"\bv?(\d+)\.(\d+)\.(\d+)\b", output)
    if not match:
        return "unknown", False
    version = tuple(map(int, match.groups()))
    return ".".join(map(str, version)), version >= antigravity.CLI_MIN_VERSION


def codex_logs():
    found = False
    root = codex._codex_home()
    for name in ("archived_sessions", "sessions"):
        try:
            for path in (root / name).rglob("rollout-*.jsonl*"):
                if path.suffix == ".zst" and path.is_file():
                    return True, True
                if not found and path.suffix == ".jsonl" and path.is_file():
                    found = True
        except OSError:
            continue
    return found, False


def antigravity_logs():
    for root in antigravity._roots():
        try:
            for folder in (root / "brain").glob("*/.system_generated/logs"):
                if any((folder / name).is_file() for name in ("transcript.jsonl", "transcript_full.jsonl")):
                    return True
        except OSError:
            continue
    return False


def check():
    logs, archives = optional(codex_logs, (False, False))
    version, compatible = optional(agy_version, ("unknown", False))
    return {"python": ".".join(map(str, sys.version_info[:3])), "zstd": optional(zstd_support, "missing"),
            "codexCLI": bool(optional(codex_resets._binary, None)), "agy": version, "agyOK": compatible,
            "codexLogs": logs, "archives": archives, "antigravityLogs": optional(antigravity_logs, False)}


if __name__ == "__main__":
    print(json.dumps(check()))
