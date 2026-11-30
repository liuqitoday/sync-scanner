"""Allowlisted classification of transport errors.

The classifier is deliberately independent of retry policy so the rclone
adapter and the dashboard can describe a failure without importing retry
state or creating a storage dependency.
"""

import re
import time
from email.utils import parsedate_to_datetime


def classify_error(message, now=None):
    """Extract only allowlisted diagnostics, never store provider URLs/bodies."""
    text = str(message)
    codes = re.findall(r"(?i)(?:HTTP(?:/\d(?:\.\d)?)?\s+|status(?:\s+code)?[\s:=]+|:\s*)([45]\d\d)\b", text)
    # rclone's WebDAV errors include e.g. "429 Too Many Requests".
    known = re.findall(r"\b(401|403|408|413|423|429|500|502|503|504|507)\s+(?:Unauthorized|Forbidden|Request|Payload|Locked|Too|Internal|Bad|Service|Gateway|Insufficient)", text, re.I)
    code = int((codes + known)[-1]) if codes or known else None
    permanent = code in (401, 403, 413, 507)
    # HTTP 500 and a slow per-object response are often object-specific
    # (for example OpenList refusing or timing out one oversized PUT). Keep
    # them file-scoped; the service promotes a batch to destination failure
    # only when no file in that batch succeeded. Auth/rate/transport failures
    # remain destination-wide.
    shared = code in (401, 403, 408, 423, 429, 502, 503, 504, 507)
    if code is None and re.search(
            r"(?i)connection refused|connection reset|no such host|network is unreachable|dial tcp.*timeout|i/o timeout|connection timed out", text):
        shared = True
    result = {"kind": "permanent" if permanent else "transient", "scope": "destination" if shared else "file",
              "reason": "HTTP %s" % code if code else "传输失败（未获得可识别的 HTTP 状态）", "retry_after": 0.0}
    match = re.search(r"(?i)retry-after\s*[:=]\s*([^\r\n]+)", text)
    if match:
        value = match.group(1).strip()
        try:
            if re.fullmatch(r"\d+", value):
                result["retry_after"] = min(float(value), 31536000)
            else:
                date = parsedate_to_datetime(value)
                if date.tzinfo is not None:
                    result["retry_after"] = max(0, min(date.timestamp() - (time.time() if now is None else now), 31536000))
        except (ValueError, TypeError, OverflowError):
            pass
    return result
