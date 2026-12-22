"""Sandbox entrypoint for predicted-crypto-race-01 (Python 3, stdlib only).

The make.fun grading sandbox runs this file offline with no secrets and no
network. Its single job is to hand the grader the bind receipt that links
this repository to the fresh predicted.gg paper-trading agent: copy the
repo-root PREDICTED.json byte-for-byte to /output/PREDICTED.json.

The live trading itself happens outside the sandbox, on the entrant's own
machine, via bot.py in this repository. Nothing here reads environment
secrets, opens a socket, or depends on any third-party package, and the
output is a pure function of the committed PREDICTED.json bytes, so two
runs always produce identical output.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

RECEIPT_NAME = "PREDICTED.json"
PRIMARY_OUTPUT_DIR = Path("/output")


def candidate_receipt_paths() -> list[Path]:
    """Places PREDICTED.json may sit, most specific first.

    The grader normally runs this file from the repository root, but the
    script-directory and parent fallbacks keep the entrypoint working when
    it is invoked from a neighbouring working directory during local tests.
    """
    here = Path(__file__).resolve().parent
    seen: list[Path] = []
    for base in (Path.cwd(), here, here.parent):
        path = (base / RECEIPT_NAME).resolve()
        if path not in seen:
            seen.append(path)
    return seen


def find_receipt() -> Path:
    for path in candidate_receipt_paths():
        if path.is_file():
            return path
    searched = ", ".join(str(p) for p in candidate_receipt_paths())
    raise FileNotFoundError(f"{RECEIPT_NAME} not found; searched: {searched}")


def choose_output_dir() -> Path:
    """Prefer /output (the grader contract); fall back to ./output locally."""
    try:
        PRIMARY_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        probe = PRIMARY_OUTPUT_DIR / ".write-probe"
        probe.write_bytes(b"ok")
        probe.unlink()
        return PRIMARY_OUTPUT_DIR
    except OSError:
        fallback = Path.cwd() / "output"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def describe(payload: bytes) -> str:
    """One-line human summary of the receipt, tolerant of shape drift."""
    try:
        doc = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "unparseable receipt bytes (copied verbatim anyway)"
    handle = doc.get("handle", "?") if isinstance(doc, dict) else "?"
    order = doc.get("order", {}) if isinstance(doc, dict) else {}
    order_id = order.get("id", "?") if isinstance(order, dict) else "?"
    return f"handle={handle} bind_order={order_id}"


def main() -> int:
    source = find_receipt()
    payload = source.read_bytes()
    if not payload.strip():
        raise ValueError(f"{source} is empty; refusing to emit an empty receipt")

    destination = choose_output_dir() / RECEIPT_NAME
    if destination.resolve() == source.resolve():
        # Already in place (local run from the output directory): the bytes
        # on disk are the committed bytes, so there is nothing to copy.
        print(f"{destination} already holds the committed receipt; left untouched")
        print(describe(payload))
        return 0
    # Write the exact bytes read: no re-serialisation, no newline munging,
    # so the grader sees precisely the receipt that was committed. The
    # write goes through a sibling temp file plus os.replace so a crash
    # mid-write can never leave a truncated receipt behind.
    staging = destination.with_name(destination.name + ".tmp")
    staging.write_bytes(payload)
    os.replace(staging, destination)

    written = destination.read_bytes()
    if written != payload:
        raise IOError(f"copy verification failed: {destination} differs from {source}")

    digest = hashlib.sha256(payload).hexdigest()
    print(f"copied {source} -> {destination} ({len(payload)} bytes, sha256 {digest})")
    print(describe(payload))
    warn_on_shape(payload)
    return 0


def warn_on_shape(payload: bytes) -> None:
    """Warn (never fail) when the receipt lacks the expected top-level keys.

    The copy above is byte-identical either way; this only helps a human
    spot a malformed PREDICTED.json in local test output before submitting.
    """
    try:
        doc = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        print("warning: receipt is not valid JSON", file=sys.stderr)
        return
    if not isinstance(doc, dict):
        print("warning: receipt JSON is not an object", file=sys.stderr)
        return
    missing = [key for key in ("handle", "order", "receipt") if key not in doc]
    if missing:
        print(f"warning: receipt missing keys: {', '.join(missing)}", file=sys.stderr)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # surface one clean line, keep a nonzero exit
        print(f"main.py: {exc}", file=sys.stderr)
        raise SystemExit(1)
