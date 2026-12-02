"""Exclusive TLS-renewal custody for the first BLUE installation and its reversal."""
import json
import re
import time


LOCK = 'exec 9>>/lease/renewal.lock; flock -xn 9 || exit 75; '
GUARDIAN = LOCK + 'exec sleep infinity'
FD_CHECK = ('test /proc/1/fd/9 -ef /lease/renewal.lock && '
            "grep -Eq '^lock:[[:space:]]+[0-9]+: FLOCK[[:space:]]+ADVISORY"
            "[[:space:]]+WRITE[[:space:]].* 0 EOF$' /proc/1/fdinfo/9")


class RenewalLease:
    def __init__(self, docker, pin, plan, config_target):
        def check(ok, failure):
            if not ok:
                raise RuntimeError('RENEWAL_LEASE_'+failure)
        self.check = check
        self.docker = docker
        self.guardian = pin['guardian_id']
        self.listener = plan['listener']
        self.image = pin['image']
        self.volume = pin['volume']
        check(self.guardian != self.listener and
              all(re.fullmatch(r'[a-f0-9]{64}', v) for v in (self.guardian,self.listener)) and
              self.image == plan['image'] and re.fullmatch(r'sha256:[a-f0-9]{64}', self.image) and
              re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', self.volume), 'ENROLLMENT')
        check(re.fullmatch(r'(?:/[A-Za-z0-9_.-]+)+', config_target)
              and not {'.', '..'}.intersection(config_target.split('/')), 'CONFIG_TARGET')
        self.listener_command = 'umask 077; ' + LOCK + 'exec caddy run --config ' + config_target

    def _owners(self):
        # Project the Docker fields we need; do not collect the processes' environment.
        fmt = ('{"id":{{json .Id}},"image":{{json .Image}},"entry":{{json .Config.Entrypoint}},'
               '"cmd":{{json .Config.Cmd}},"mounts":{{json .Mounts}},'
               '"net":{{json .HostConfig.NetworkMode}},"restart":{{json .HostConfig.RestartPolicy.Name}},'
               '"running":{{.State.Running}}}')
        raw = self.docker('inspect', '--format', fmt, self.guardian, self.listener)
        rows = {r['id']: r for r in map(json.loads, raw.splitlines())}
        self.check(set(rows) == {self.guardian, self.listener}, 'ID_DRIFT')
        for cid, cmd in ((self.guardian, GUARDIAN), (self.listener, self.listener_command)):
            r = rows[cid]
            mounts = [m for m in r['mounts'] if m['Destination'] == '/lease']
            self.check(len(mounts) == 1 and mounts[0]['Type'] == 'volume'
                       and mounts[0]['Name'] == self.volume and mounts[0]['RW'] is True, 'VOLUME_DRIFT')
            self.check(r['image'] == self.image and r['entry'] == ['sh'] and
                       r['cmd'] == ['-ec', cmd] and r['restart'] in ('','no'), 'WRAPPER_DRIFT')
        self.check(rows[self.guardian]['net'] == 'none', 'GUARDIAN_NETWORK')
        running = {cid for cid, row in rows.items() if row['running']}
        consumers = set(self.docker('ps','-q','--no-trunc','--filter','volume='+self.volume).split())
        self.check(consumers == running and len(running) <= 1, 'FOREIGN_OR_CONCURRENT_HOLDER')
        return running

    def _held(self, holder):
        self.check(self._owners() == {holder}, 'WRONG_HOLDER')
        # With flock on inherited FD 9, the kernel's fdinfo for PID 1 identifies
        # both the inode and the exclusive whole-file lock of this exact process.
        self.docker('exec', holder, 'sh', '-ec', FD_CHECK)

    def verify(self, side):
        self.check(side in ('mono','listener'), 'UNKNOWN_SIDE')
        self._held(self.guardian if side == 'mono' else self.listener)

    def handover(self, to_listener):
        """Called only after both public ports and the RW certificate store are free."""
        self.check(type(to_listener) is bool, 'INVALID_DIRECTION')
        if to_listener:
            self._held(self.guardian)
            self.docker('stop', self.guardian)
            self.check(not self._owners(), 'GUARDIAN_NOT_STOPPED')
        else:
            self.check(not self._owners(), 'LEASE_NOT_RELEASED')
            self.docker('start', self.guardian)
            deadline = time.monotonic() + 3
            while True:
                try:
                    self._held(self.guardian)
                    return
                except Exception:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.05)
