"""Pure byte and duration budget arithmetic for one upload run."""

from .config import parse_duration, parse_size
from .limits import effective_limits


class RunBudget:
    """Track global and current-destination limits against a monotonic clock."""

    def __init__(self, general, max_transfer, max_duration, started, day_deadline, clock):
        self.clock = clock
        self.started = started
        self.day_deadline = day_deadline
        self.general = general
        limits = effective_limits(general)
        self.byte_limit = parse_size(max_transfer if max_transfer is not None else limits["max_transfer"])
        self.seconds_limit = parse_duration(max_duration if max_duration is not None else limits["max_duration"])
        self.spent = 0
        self.dest_spent = 0
        self.dest_limit = self.byte_limit
        self.dest_seconds = self.seconds_limit
        self.dest_start = started

    def start_destination(self, dest):
        self.dest_spent = 0
        self.dest_start = self.clock.monotonic()
        limits = effective_limits(self.general, dest)
        self.dest_limit = parse_size(limits["max_transfer"])
        self.dest_seconds = parse_duration(limits["max_duration"])

    def available(self):
        return min(self.byte_limit - self.spent, self.dest_limit - self.dest_spent)

    def remaining(self):
        current = self.clock.monotonic()
        return min(self.seconds_limit - (current - self.started),
                   self.dest_seconds - (current - self.dest_start),
                   self.day_deadline - current)

    def charge(self, bytes_transferred):
        self.spent += bytes_transferred
        self.dest_spent += bytes_transferred
