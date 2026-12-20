"""Shared path checks for workers and the standard-library wheel builder."""

from __future__ import annotations

import re
from pathlib import Path


class WorkerError(ValueError):
    code = "worker_error"

    def __init__(self, message: str, *, code: str | None = None, details: dict | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code
        self.details = details or {}

    def as_dict(self) -> dict:
        payload = {"code": self.code, "message": str(self)}
        if self.details:
            payload["details"] = self.details
        return payload


def safe_relative_path(value: str | Path, *, label: str = "path") -> str:
    """Validate a relative POSIX path with no traversal, drive or empty pieces."""
    if not isinstance(value, (str, Path)):
        raise WorkerError(f"Invalid {label}", code="invalid_path")
    text = str(value)
    if not text:
        raise WorkerError(f"Empty {label}", code="invalid_path")
    if "\x00" in text or "\n" in text or "\r" in text:
        raise WorkerError(f"Control character in {label}", code="invalid_path")
    if "\\" in text:
        raise WorkerError(f"Backslashes are not allowed in {label}", code="invalid_path")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise WorkerError(f"Absolute {label} is not allowed", code="invalid_path")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise WorkerError(f"Unsafe {label}: {text}", code="invalid_path")
    return "/".join(parts)
