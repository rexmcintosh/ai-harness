"""One owner action through the existing queue's locks and durable writer."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from backlogrun import cli as backlog


class StaleDecision(ValueError):
    pass


def revision(item):
    return hashlib.sha256(json.dumps(item, sort_keys=True, default=str).encode()).hexdigest()


def hold(config, item_id, expected_revision, reason, decision_id):
    cfg = backlog.Config(backlog_path=config['BACKLOG_PATH'], state_dir=config['STATE_ROOT'],
                         projects=config['PROJECTS_ROOT'])
    outcome = {}

    def decide(item):
        prior = item.get('cockpit_decision') or {}
        if prior.get('id') == decision_id and item.get('status') == 'held' and item.get('note') == reason:
            outcome.update(status='held', replayed=True)
            return
        public = {k: v for k, v in item.items() if not str(k).startswith('_')}   # store bookkeeping
        if revision(public) != expected_revision or item.get('status') not in ('open', 'in_review'):
            raise StaleDecision('The work changed. Refresh and review its current state.')
        item.update(status='held', note=reason, cockpit_decision={
            'id': decision_id, 'action': 'hold', 'at': datetime.now(timezone.utc).isoformat(),
            'source_revision': expected_revision, 'reason': reason, 'owner': 'Rex',
        })
        outcome.update(status='held', replayed=False)

    # Through the shared store (YAML files, or Notion since the 2026-12 move): it re-reads
    # the item under its own lock and writes only what changed.
    # A finished item fails the status check below; a missing one is a KeyError. Any other
    # store error (for example two pages with one Item ID) surfaces as it is, to be repaired.
    with backlog.RunLock(cfg):
        try:
            backlog.mutate_backlog(cfg, item_id, decide, lock_wait=0)   # fail fast, as before
        except KeyError:
            raise StaleDecision('The queue changed. Refresh before deciding.') from None
        return outcome
