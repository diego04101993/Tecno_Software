"""QA integration at the native, writer-locked routing transition; no public retries."""
import http.client
import json
import socket
from uuid import uuid4

from release_state import require
from routectl import Controller


class PrivateControl(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        try:
            self.sock.connect('/run/edge-dispatch/control/sock')
        except BaseException:
            self.sock.close()
            raise


def command(action, **fields):
    conn = PrivateControl('localhost', timeout=6)
    try:
        conn.request('POST', '/' + action, json.dumps(fields).encode(),
                     {'Content-Type': 'application/json'})
        reply = conn.getresponse()
        require(reply.status == 200, 'DISPATCH_FENCE_' + action.upper() + '_REJECTED')
        raw = reply.read(2049)
        require(len(raw) <= 2048, 'DISPATCH_FENCE_BAD_REPLY')
        return json.loads(raw)
    finally:
        conn.close()


def arm_after_private_reconcile(controller):
    with controller._locked():
        state = controller.store.load()
        current, _ = controller._current(state)
        require(current.active == {'api':'BLUE','frontend':'BLUE'}, 'DISPATCH_BOOT_REQUIRES_BLUE')
        require(command('status')['phase'] == 'closed', 'DISPATCH_ALREADY_INITIALIZED')
        result = command('initialize', seal=current.hash)
        require(result['phase'] == 'open' and result['seal'] == current.hash, 'DISPATCH_BOOT_FAILED')


class FencedController(Controller):
    authority_kind = 'split'
    def _switch(self, state, effective, etag, operation, target, baseline_hash=None, player_gate_hash=None):
        # Called under the native writer lock. On ambiguity leave dispatch closed.
        owner = str(uuid4())
        frozen = command('freeze', seal=effective.hash, owner=owner)
        require(frozen['phase'] == 'frozen' and frozen['issued'] == 0
                and frozen['seal'] == effective.hash, 'DISPATCH_NOT_DRAINED')
        final = super()._switch(state, effective, etag, operation, target, baseline_hash, player_gate_hash)
        current, _ = self._current(self.store.load())
        require(current.active == target and current.hash == final['routing']['config_hash']
                and current.generation == final['routing']['generation'], 'DISPATCH_ROUTE_UNVERIFIED')
        opened = command('commit', seal=current.hash, owner=owner)
        require(opened['phase'] == 'open' and opened['seal'] == current.hash, 'DISPATCH_NOT_OPEN')
        return final

