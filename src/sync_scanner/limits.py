"""The single definition of destination-level transfer limit overrides.

`config.py` validates these keys, `rclone.py` consumes the resolved values,
and the dashboard displays them. No other module should implement the
fallback precedence or keep a parallel key list.
"""

DESTINATION_LIMIT_KEYS = ("bwlimit", "max_transfer", "max_duration", "timeout", "contimeout")


def effective_limits(general, destination=None):
    """Resolve destination overrides over already-validated general defaults."""
    if destination is None:
        return {key: general[key] for key in DESTINATION_LIMIT_KEYS}
    return {key: destination.get(key, general[key]) for key in DESTINATION_LIMIT_KEYS}


def overridden_limits(destination):
    """Return the limit keys explicitly overridden by one destination."""
    return [key for key in DESTINATION_LIMIT_KEYS if key in destination]
