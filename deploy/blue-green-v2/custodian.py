"""Offline privileged recovery; writers, public Caddy and the broker receive read-only custody mounts."""
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
from uuid import uuid4, UUID

from generation_interlock import ROOT, canonical, check, lock, read_state, sha


def authorize_first_blue_boot(mono, authority, plan, plan_pin, observe):
    """Open admission only for the first private BLUE dispatcher, without arming any writer."""
    from fenced_controller import command
    from release_state import TOPOLOGY_ADOPT, TOPOLOGY_EVENTS, digest, read_private
    from routectl import BLUE_PAIR
    from topology_event import derive_authority, verify_blue, verify_observation, verify_plan

    with lock(exclusive=True), mono.store.lock(), mono.edge.lock(), authority.edge.lock():
        custody = read_state()
        check(custody['mode'] == 'HOLD' and custody['parent'] is None
              and custody['inventory'] is None and custody['capture_closed'] is False)
        check(mono.store.directory == authority.store.directory and digest(plan) == plan_pin)
        state = mono.store.load()
        check(digest(state) == plan['anchor'] and state['pending'] is None
              and not any(row.get('event', {}).get('type') in TOPOLOGY_EVENTS for row in state['history']))
        old, _ = mono._current(state)
        private, tag = authority.edge.effective()
        verify_plan(dict(type=TOPOLOGY_ADOPT, plan=plan, plan_sha256=plan_pin, active=old.active,
                         routing_generation=old.generation, previous_hash=old.hash, next_hash=private.hash))
        verify_observation(plan, observe(), False)
        check(old.active == private.active == BLUE_PAIR and old.generation == private.generation
              and private.hash == authority.edge.persisted().hash
              and digest(derive_authority(old.config, plan['listener_ip'])) == private.hash)
        for label, ctl, view in (('mono', mono, old), ('authority', authority, private)):
            marker = ctl.edge.ingress_marker.with_name('topology-container-id')
            check(read_private(marker) == (plan[label] + '\n').encode())
            check(read_private(ctl.edge.ingress_marker) == (view.hash + '\n').encode())
            verify_blue(ctl, state, view)
        broker = command('status')
        instance = str(UUID(broker['incarnation']))
        check(instance == broker['incarnation'] and broker['phase'] == 'closed' and broker['seal'] is None
              and broker['issued'] == broker['waiting'] == 0)
        permit = dict(incarnation=instance, generation=old.generation, seal=private.hash, plan_sha256=plan_pin)
        # Persist before opening. A replacement process can never reuse the old incarnation.
        previous = custody.get('first_blue_boot')
        check(previous is None or previous == permit)
        again, etag = authority.edge.effective()
        check(again.hash == private.hash and etag == tag)
        if previous is None:
            put(dict(custody, first_blue_boot=permit))
        opened = command('initialize-blue', **permit)
        check(opened['incarnation'] == instance and opened['seal'] == private.hash
              and opened['phase'] == 'open' and opened.get('first_install_blue') is True)
        return opened


def put(value):
    fd, name = tempfile.mkstemp(dir=ROOT)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(canonical({'state': value, 'sha256': sha(value)}))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, ROOT / 'custody.json')
        dfd = os.open(ROOT, os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        Path(name).unlink(missing_ok=True)


def commission():
    # Offline one-time provisioning in a new exclusive docket. Never an automatic boot operation.
    ROOT.mkdir(mode=0o700, exist_ok=True)
    check(not list(ROOT.iterdir()))
    fd = os.open(ROOT / 'custody.lock', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    with lock(exclusive=True):
        put({'version': 1, 'incident': str(uuid4()), 'mode': 'HOLD', 'inventory': None,
             'capture_closed': False, 'parent': None})


def hold_after_loss(previous_pin):
    """One-way operational recovery, never an authorization. Losing more evidence prolongs HOLD."""
    with lock(exclusive=True):
        state = read_state()
        check(sha(state) == previous_pin and state['mode'] == 'ARMED')
        # Retain the full previously adjudicated record. Its evidence cannot be reused for this incident.
        record = ROOT / ('receipt-' + previous_pin + '.json')
        fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600) if not record.exists() else None
        if fd is not None:
            with os.fdopen(fd,'wb') as stream:
                stream.write(canonical(state))
                stream.flush()
                os.fsync(stream.fileno())
        check(record.read_bytes() == canonical(state))
        put({'version': 1, 'incident': str(uuid4()), 'mode': 'HOLD', 'inventory': None,
             'capture_closed': True, 'parent': previous_pin})


def close_capture():
    with lock(exclusive=True):
        state = read_state()
        check(state['mode'] == 'HOLD')
        put(dict(state, capture_closed=True))


def pin_before_loss(inventory):
    # Operations must have been independently inventoried BEFORE any loss. Installing a pin twice is forbidden.
    with lock(exclusive=True):
        state = read_state()
        check(state['mode'] == 'HOLD' and state['inventory'] is None and not state['capture_closed'])
        check(inventory['incident'] == state['incident'] and type(inventory['generation']) is int
              and inventory['generation'] >= 0)
        check(inventory['active'] == {'api': 'BLUE', 'frontend': 'BLUE'})
        check(inventory['complete'] is True and isinstance(inventory['operations'], list))
        check(inventory['source_sealed'] is True and inventory['no_new_admissions'] is True)
        for op in inventory['operations']:
            check(str(UUID(op['event'])) == op['event'])
        check(len({op['event'] for op in inventory['operations']}) == len(inventory['operations']))
        put(dict(state, inventory=sha(inventory)))


def reconcile(inventory, evidence, *, evidence_pin):
    """Privileged reviewer passes independently verified evidence hash (not supplied by a writer)."""
    with lock(exclusive=True):
        state = read_state()
        check(state['mode'] == 'HOLD' and state['capture_closed'] and state['inventory'] == sha(inventory))
        check(inventory['incident'] == state['incident'] == evidence['incident'])
        check(evidence_pin == sha(evidence))
        check(evidence['generation'] == inventory['generation'] and evidence['active'] == inventory['active'])
        check(evidence['seal'] == inventory['seal'] and evidence['native_seals_unchanged'] is True)
        check(evidence['exclusive_producer_stopped'] is True and evidence['old_internal_connections'] == 0)
        check(evidence['public_blue_verified'] is True and evidence['new_dispatcher_closed'] is True)
        check(str(UUID(evidence['next_incarnation'])) == evidence['next_incarnation'])
        check(evidence['next_incarnation'] != inventory['old_incarnation'])
        actions = inventory['operations']; outcomes = evidence['outcomes']
        check(len(outcomes) == len(actions) and {row['event'] for row in outcomes} == {op['event'] for op in actions})
        for op in actions:
            result = next(row for row in outcomes if row['event'] == op['event'])
            check(result['uuid'] == op['uuid'] and result['replays'] == 0)
            if result['outcome'] == 'committed':
                check(result['commit_count'] == 1 and result['receiver_join'] == op['uuid'])
            else:
                check(result['outcome'] == 'not_dispatched' and result['commit_count'] == 0
                      and result['late_admit_rejected'] is True and result['original_finished'] is True)
        put(dict(state, mode='ARMED', writer='split', seal=evidence['seal'],
                 incarnation=evidence['next_incarnation'], evidence=sha(evidence)))
