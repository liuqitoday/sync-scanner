"""Canonical path-safety predicates shared by every layer.

A relative path is a source-relative, POSIX-style object name. It must be
usable both as a local path and as an rclone object name, so empty, dot and
parent segments are rejected. Control characters that cannot be represented
in logs or SQLite text are rejected as well.
"""


def is_safe_relative_path(value):
    """Return True for a non-empty, source-relative path with safe segments."""
    if not isinstance(value, str) or not value or value.startswith("/"):
        return False
    if any(part in ("", ".", "..") for part in value.split("/")):
        return False
    if any(char in value for char in ("\x00", "\n", "\r")):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def is_safe_remote_base(value):
    """Return True for an absolute, normalized rclone remote base path."""
    if not isinstance(value, str) or not value.startswith("/"):
        return False
    if any(char in value for char in ("\x00", "\n", "\r", "\\", ":")):
        return False
    parts = value.split("/")
    if any(part in (".", "..") for part in parts):
        return False
    if "//" in value:
        return False
    return True
