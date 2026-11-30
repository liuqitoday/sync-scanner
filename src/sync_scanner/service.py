"""Command workflow facade.

The facade preserves the public Service.plan/adopt/run/verify/status methods
used by the CLI and dashboard. Workflow modules own the implementation and
are composed here with the shared ledger, transport and guard services.
"""

import time

from . import adoption, maintenance, planning, status as status_workflow, transfer, verification
from .change_guard import ChangeGuard
from .config import configured_blacklist
from .domain import selected_sources
from .retry import RetryState


class Service:
    def __init__(self, config, manifest, transport=None, artifacts=None, clock=None):
        self.config = config
        self.db = manifest
        self.transport = transport
        self.artifacts = artifacts
        self.sources = {s["name"]: s for s in config["sources"]}
        self.change_guard = ChangeGuard(config, manifest)
        self.clock = clock or time
        self.retry = RetryState(config, manifest, self.clock)

    @property
    def blacklist(self):
        """Exact source-relative paths that must never enter an upload batch."""
        return configured_blacklist(self.config)

    def observe(self, destinations):
        sources = self.config["sources"] if self.change_guard.active else selected_sources(self.config, destinations)
        return self.db.observe(sources)

    def plan(self, destinations, limit=0, observe=True):
        return planning.build_plan(self, destinations, limit, observe)

    def missing_count(self, destinations):
        return planning.missing_count(self, destinations)

    def parity(self, destinations, sample):
        return adoption.parity(self, destinations, sample)

    def adopt(self, destinations, mode, sample, cloudsync_dir=None, cloudsync_session=None):
        return adoption.adopt(self, destinations, mode, sample, cloudsync_dir, cloudsync_session)

    def recover(self):
        return transfer.recover(self)

    def run(self, destinations, run_id, started, max_transfer=None, max_duration=None):
        return transfer.run(self, destinations, run_id, started, max_transfer, max_duration)

    def scan(self, destinations):
        return maintenance.scan(self, destinations)

    def retry_reset(self, destinations):
        return maintenance.retry_reset(self, destinations)

    def approve_changes(self, token):
        return maintenance.approve_changes(self, token)

    def verify(self, destinations, sample, downloads):
        return verification.verify(self, destinations, sample, downloads)

    def status(self, destinations):
        return status_workflow.read_status(self.config, self.db, destinations, self.change_guard, self.retry)
