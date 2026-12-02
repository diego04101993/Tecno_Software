"""Generation authority independent of the dispatcher, Caddy and their writer locks (POSIX only)."""
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
import fcntl
import hashlib
import json
import os
import stat
from uuid import UUID

from release_state import Stop

ROOT = Path('/var/lib/bgv2-generation-interlock')


def check(ok):
    if not ok:
        raise Stop('GENERATION_INHIBITED')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def sha(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def private_file(name):
    fd = os.open(ROOT / name, os.O_RDONLY | os.O_NOFOLLOW)
    st = os.fstat(fd)
    if not (stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == 0
            and stat.S_IMODE(st.st_mode) == 0o600):
        os.close(fd)
        check(False)
    return os.fdopen(fd, 'rb')


@contextmanager
def lock(*, exclusive=False):
    st = ROOT.lstat()
    check(stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and stat.S_IMODE(st.st_mode) == 0o700)
    # Pre-created inode outside either writer namespace. Never create a missing lock or permit here.
    with private_file('custody.lock') as stream:
        try:
            fcntl.flock(stream, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            check(False)
        yield


def read_state():
    with private_file('custody.json') as stream:
        body = json.load(stream)
    value = body['state']
    check(body['sha256'] == sha(value) and value['version'] == 1)
    check(value['mode'] in ('HOLD', 'ARMED'))
    return value


@contextmanager
def blocked_for_install():
    with lock():
        check(read_state()['mode'] == 'HOLD')
        yield


@contextmanager
def generation_allowed(controller):
    # A newly restarted dispatcher has a random new incarnation even when its map is empty.
    # Both writers depend on the same external volume; only the elected writer is authorized.
    from fenced_controller import command
    with lock():
        state = read_state()
        check(state['mode'] == 'ARMED' and controller.authority_kind == state['writer'])
        live = command('status')
        check(str(UUID(live['incarnation'])) == state['incarnation'])
        check(live['phase'] == 'open' and 'first_install_blue' not in live)
        yield


def guarded(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with generation_allowed(self):
            return method(self, *args, **kwargs)
    return wrapper
