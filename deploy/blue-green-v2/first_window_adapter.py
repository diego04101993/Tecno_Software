"""Docker bindings and native journal entry point for a BLUE-only first installation."""
from hashlib import sha256
from pathlib import Path
from uuid import UUID
import json
import ipaddress
import re
import http.client
import socket
import ssl
import subprocess
import time
from first_window_lease import RenewalLease


EDGE = ('mono', 'authority', 'listener')
ROUTES = ('api', 'frontend')


class HandoffStop(RuntimeError):
    pass


def local_docker(endpoint):
    """Connect exclusively through a local Unix socket or Windows named pipe."""
    if not endpoint.startswith(('unix:///', 'npipe:////./pipe/')):
        raise ValueError('Local Docker engine required')
    def call(*argv):
        if argv[0] not in ('ps','inspect','logs','exec','stop','start'):
            raise ValueError('Unexpected Docker operation')
        proc=subprocess.run(['docker','--host',endpoint,*argv],capture_output=True,timeout=50)
        if proc.returncode:
            raise HandoffStop('DOCKER_'+argv[0].upper()+'_FAILED')
        raw=proc.stdout+(b'\n'+proc.stderr if argv[0]=='logs' else b'')
        return raw.decode().strip()
    return call


def tls_probe(ip,port,hosts,ca_pem,ca_pin):
    """Fresh verified GET for each role at a pinned ingress, no DNS or ambient proxy."""
    ip=str(ipaddress.ip_address(ip))
    require(sha256(ca_pem).hexdigest()==ca_pin and set(hosts)==set(ROUTES), 'PROBE_TRUST_DRIFT')
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=ca_pem.decode('ascii'))
    def read():
        result={}
        for role,host in hosts.items():
            require(host.isascii() and all(c.isalnum() or c in '.-' for c in host),'INVALID_PROBE_HOST')
            with socket.create_connection((ip,port),timeout=3) as raw:
                with ctx.wrap_socket(raw,server_hostname=host) as tls:
                    tls.sendall(('GET / HTTP/1.1\r\nHost: '+host+'\r\nConnection: close\r\n\r\n').encode())
                    res=http.client.HTTPResponse(tls);res.begin()
                    body=res.read(1048577)
                    require(len(body)<=1048576,'PROBE_RESPONSE_TOO_LARGE')
                    result[role]=dict(status=res.status,uuid=res.getheader('X-Request-ID'),
                                      body_sha256=sha256(body).hexdigest())
        return result
    return read


def require(ok, code):
    if not ok:
        raise HandoffStop(code)


def digest(value):
    data = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return sha256(data).hexdigest()


def mount_digest(container):
    mounts = container['Mounts']
    require(len({item['Destination'] for item in mounts}) == len(mounts), 'AMBIGUOUS_MOUNTS')
    return digest(sorted(mounts, key=lambda item: item['Destination']))


def has_uuid(value):
    try:
        return str(UUID(value)) == value and UUID(value).version == 4
    except (ValueError, AttributeError, TypeError):
        return False


def _at(obj, path):
    mounts = [m for m in obj['Mounts'] if m['Destination'] == path]
    require(len(mounts) == 1, 'BOUND_MOUNT_MISSING')
    return mounts[0]


def _started(obj):
    state = obj['State']
    return state['Running'] is True and state['Pid'] > 0


def _projection(command, ids):
    # Dump only fields used by the adapter. Never collect env or service credentials.
    if not ids:
        return []
    fmt = '{"Id":{{json .Id}},"Image":{{json .Image}},"Mounts":{{json .Mounts}},' + \
          '"labels":{{json .Config.Labels}},"Name":{{json .Name}},"running":{{.State.Running}},' + \
          '"pid":{{.State.Pid}},"started":{{json .State.StartedAt}},"oom":{{.State.OOMKilled}},' + \
          '"health":{{with (index .State "Health")}}{{json .Status}}{{else}}null{{end}},' + \
          '"restarts":{{.RestartCount}},"ports":{{json .NetworkSettings.Ports}},' + \
          '"networks":{{json .NetworkSettings.Networks}},"bindings":{{json .HostConfig.PortBindings}},' + \
          '"restart":{{json .HostConfig.RestartPolicy.Name}}}'
    rows = []
    for line in command('inspect', '--type', 'container', '--format', fmt, *sorted(ids)).splitlines():
        row = json.loads(line)
        row['State'] = {'Running': row['running'], 'Pid': row['pid']}
        rows.append(row)
    require({r['Id'] for r in rows} == set(ids), 'INVENTORY_CHANGED')
    return rows


def _port_rows(bindings):
    return [(key, entry['HostIp'], entry['HostPort']) for key, entries in (bindings or {}).items()
            for entry in entries or ()]


def _overlap(a, b):
    return a == b or a in ('', '0.0.0.0', '::') or b in ('', '0.0.0.0', '::')


def _verify_literal_backend(address, pin, owned, rows):
    require(isinstance(pin, dict) and isinstance(pin.get('name'), str) and pin['name']
            and isinstance(pin.get('id'), str) and re.fullmatch(r'[0-9a-f]{64}', pin['id']),
            'INVALID_API_UPSTREAM_NETWORK_PIN')
    networks = owned['authority']['networks']
    require(networks.get(pin['name'], {}).get('NetworkID') == pin['id'],
            'API_UPSTREAM_NETWORK_MISMATCH')
    # A second assignment on another authority-facing network is also ambiguous.
    endpoints = [(name, info.get('NetworkID'), row['Id'])
                 for row in rows if row['running']
                 for name, info in row['networks'].items()
                 if name in networks and info.get('IPAddress') == address]
    require(endpoints == [(pin['name'], pin['id'], owned['backend-blue']['Id'])],
            'AMBIGUOUS_BLUE_UPSTREAM_backend-blue')


class EdgeHandoffAdapter:
    """Host-side callbacks. Both plan pins come from the independent approval record.

    docker is an argv-based connection to the chosen local engine. The two probes must
    connect to the pinned addresses using strict SNI/CA verification and a fresh GET.
    Their responses are joined here to fresh Caddy access logs on the enrolled IDs.
    """

    def __init__(self, docker, spec, spec_pin, plan, plan_pin, private_probe, public_probe):
        require(digest(spec) == spec_pin and digest(plan) == plan_pin, 'APPROVAL_HASH_MISMATCH')
        self.docker, self.spec, self.plan = docker, json.loads(json.dumps(spec)), json.loads(json.dumps(plan))
        self.private_probe, self.public_probe = private_probe, public_probe
        self.proofs = []
        self._uuids = set()
        roles = self.spec['roles']
        require(set(roles) == {*EDGE, 'preview', 'backend-blue', 'frontend-blue'}, 'INCOMPLETE_ROLES')
        require(len({r['id'] for r in roles.values()}) == len(roles), 'DUPLICATE_PIN')
        require(all(len(r['id']) == 64 and r['labels'] and r['image'] for r in roles.values()), 'INVALID_ROLE_PIN')
        require(all(roles[k]['id'] == plan[k] and roles[k]['image'] == plan['image'] for k in EDGE)
                and roles['preview']['image'] == plan['image'], 'PLAN_IDENTITY_MISMATCH')
        require(set(self.spec['bindings']) == {'80/tcp','443/tcp'}, 'BINDINGS_NOT_EXACT')
        require(all(len(ports) > 0 for ports in self.spec['bindings'].values()), 'EMPTY_BINDING')
        addresses={ip for _,ip,_ in _port_rows(self.spec['bindings'])}
        expected_endpoint=','.join(sorted(addresses))+'/'+','.join(
            ','.join(sorted({v['HostPort'] for v in self.spec['bindings'][k]})) for k in ('80/tcp','443/tcp'))
        require(expected_endpoint==plan['public_endpoint'], 'PUBLIC_ENDPOINT_PLAN_MISMATCH')
        self.lease=RenewalLease(docker,self.spec['renewal_lease'],self.plan,self.spec['config_target'])

    def _inventory(self):
        specs = self.spec['roles']
        common = set.intersection(*(set(r['labels'].items()) for r in specs.values()))
        if common:
            filters = [tuple(sorted(common))]
        else:
            filters = sorted({tuple(sorted(r['labels'].items())) for r in specs.values()})
        candidates = set()
        for query in filters:
            opts = [v for k, val in query for v in ('--filter', 'label='+k+'='+val)]
            candidates.update(self.docker('ps','-aq','--no-trunc',*opts).split())
        running = set(self.docker('ps','-q','--no-trunc').split())
        rows = _projection(self.docker, candidates | running)
        owned = {}
        for role, pin in specs.items():
            found = [row for row in rows if all((row['labels'] or {}).get(k)==v for k,v in pin['labels'].items())
                     and ('name' not in pin or row['Name'].lstrip('/')==pin['name'])]
            require(len(found)==1 and found[0]['Id']==pin['id'], 'ROLE_IDENTITY_MISMATCH_'+role)
            row = found[0]
            require(row['Image']==pin['image'] and mount_digest(row)==pin['mounts']
                    and sorted(row['networks'])==pin['networks'], 'ROLE_CONFIG_DRIFT_'+role)
            require(not row['oom'] and row['restarts']==0, 'ROLE_RESTART_OR_OOM_'+role)
            if row['running']:
                require(_started(row) and row['health'] in (None,'healthy'), 'ROLE_UNHEALTHY_'+role)
            owned[role]=row
        for name in ('authority','backend-blue','frontend-blue'):
            require(_started(owned[name]), 'REQUIRED_SERVICE_DOWN_'+name)
        for name, route in [('backend-blue','api'),('frontend-blue','frontend')]:
            alias = self.spec['upstreams'][route].split(':')[0]
            if route == 'api':
                try:
                    ipaddress.IPv4Address(alias)
                except ipaddress.AddressValueError:
                    pass  # Resolve Docker names and aliases below.
                else:
                    _verify_literal_backend(alias, self.spec.get('api_upstream_network'), owned, rows)
                    continue
            matches = {row['Id'] for row in rows if row['running']
                       and any(n in owned['authority']['networks'] and
                               alias in set((info.get('Aliases') or [])+(info.get('DNSNames') or [])+[row['Name'].lstrip('/')])
                               for n,info in row['networks'].items())}
            require(matches == {owned[name]['Id']}, 'AMBIGUOUS_BLUE_UPSTREAM_'+name)
        for role in ('listener','mono'):
            require(sorted(_port_rows(owned[role]['bindings']))==sorted(_port_rows(self.spec['bindings'])),
                    'PORT_CONFIGURATION_DRIFT_'+role)
        require(not _port_rows(owned['authority']['bindings']) and not _port_rows(owned['preview']['bindings']),
                'PRIVATE_ROLE_PUBLISHES')
        return owned, [r for r in rows if r['running']]

    def _config(self, row):
        cfgfile=Path(self.spec['config_file']).resolve(strict=True)
        mount=_at(row,self.spec['config_target'])
        candidates={str(cfgfile),cfgfile.as_posix()}
        if cfgfile.drive:
            candidates.add('/run/desktop/mnt/host/'+cfgfile.drive[0].lower()+'/'+cfgfile.as_posix()[3:])
        require(mount['Type']=='bind' and not mount['RW'] and mount['Source'] in candidates,'LISTENER_CONFIG_MOUNT')
        cfg=json.loads(cfgfile.read_bytes())
        require(digest(cfg)==self.plan['listener_hash'],'LISTENER_CONFIG_DRIFT')
        if row['running']:
            saved=self.docker('exec',row['Id'],'cat','/config/caddy/autosave.json')
            require(digest(json.loads(saved))==self.plan['listener_hash'],'LISTENER_AUTOSAVE_DRIFT')
        return cfg

    def _read(self):
        owned, running=self._inventory()
        config=self._config(owned['listener'])
        self._config(owned['preview'])
        routes=config['apps']['http']['servers']['stable']['routes']
        dials={p['upstreams'][0]['dial'] for route in routes for p in route['handle']
               if p['handler']=='reverse_proxy' and len(p['upstreams'])==1}
        require(len(dials)==1, 'INTERNAL_DIAL_AMBIGUOUS')
        alias, port=next(iter(dials)).rsplit(':',1)
        require(port=='443', 'UNEXPECTED_INTERNAL_PORT')
        for role in ('listener','preview'):
            row=owned[role]
            matches={r['Id'] for r in running if any(n in row['networks']
                and alias in (info.get('Aliases') or [])+(info.get('DNSNames') or [])+[r['Name'].lstrip('/')]
                for n,info in r['networks'].items())}
            require(matches=={owned['authority']['Id']}, 'INTERNAL_AUTHORITY_DNS_DRIFT')
            links=[info for n,info in row['networks'].items() if n in owned['authority']['networks']]
            require(len(links)==1, 'INTERNAL_LINK_AMBIGUOUS')
            net=links[0]
            assigned=(net.get('IPAMConfig') or {}).get('IPv4Address')
            require(assigned==self.plan['listener_ip'] and (not row['running'] or
                    net.get('IPAddress')==assigned),'TRUSTED_LISTENER_ADDRESS_DRIFT')
        for target in ('/run/edge-dispatch/issue','/listener'):
            actual=_at(owned['listener'],target)
            preview=_at(owned['preview'],target)
            require(actual==preview and not actual['RW'],'PRIVATE_PROBE_MOUNT_DRIFT')
        require(_at(owned['authority'],'/run/edge-dispatch/issue')['Source']==_at(owned['listener'],'/run/edge-dispatch/issue')['Source'],
                'DISPATCH_SOCKET_MOUNT_DRIFT')
        pubs={}
        expected=_port_rows(self.spec['bindings'])
        for key, address, port in expected:
            holders=[o['Id'] for o in running for name,ip,p in _port_rows(o['ports'])
                     if p==port and name.endswith('/tcp') and _overlap(ip,address)]
            require(len(set(holders))<=1, 'CONTRADICTORY_BINDING')
            pubs[(key,address,port)]=set(holders)
        holders=next(iter(pubs.values()))
        require(all(v==holders for v in pubs.values()) and len(holders)<=1,'PARTIAL_PORT_TRANSFER')
        require(holders <= {self.plan['mono'],self.plan['listener']}, 'FOREIGN_PORT_OWNER')
        stores={k:_at(owned[k],'/data') for k in EDGE}
        require(all(v['Type']=='volume' and v['RW'] for v in stores.values()),'DATA_VOLUME_DRIFT')
        source=stores['mono']['Source']
        require(stores['listener']['Source']==source and stores['authority']['Source']!=source,'STORE_ISOLATION_DRIFT')
        rw_owners=sorted({r['Id'] for r in running for m in r['Mounts']
                          if m['RW'] and (m.get('Name')==self.plan['public_store'] or m['Source']==source
                          or m['Type']=='bind' and (source.startswith(m['Source'].rstrip('/')+'/')
                          or m['Source'].startswith(source.rstrip('/')+'/')))})
        evidence=dict(ids={k:owned[k]['Id'] for k in EDGE},images={k:owned[k]['Image'] for k in EDGE},
            listener_config=self.plan['listener_hash'],public_endpoint=self.plan['public_endpoint'],
            public_owners=sorted(holders),store_mounts={k:m['Name'] for k,m in stores.items()},
            public_store_rw_owners=rw_owners,running={k:owned[k]['running'] for k in EDGE},
            restart_counts={k:owned[k]['restarts'] for k in EDGE})
        return evidence,owned

    def observe(self):
        return self._read()[0]

    def blue_receivers(self):
        slots,_=self._inventory()
        return {'api':slots['backend-blue']['Id'],'frontend':slots['frontend-blue']['Id']}

    def _side(self, split):
        e,owned=self._read()
        holder='listener' if split else 'mono'
        require(e['public_owners']==e['public_store_rw_owners']==[self.plan[holder]]
                and e['running']=={'mono':not split,'authority':True,'listener':split},'PUBLIC_OWNER_DRIFT')
        require(all(e['store_mounts'][k]==self.plan['private_store' if k=='authority' else 'public_store']
                    for k in EDGE),'CERTIFICATE_STORE_DRIFT')
        self.lease.verify(holder)
        return owned

    def _logs(self,cid,start):
        raw=self.docker('logs','--since',str(start),cid)
        return [json.loads(line) for line in raw.splitlines() if line.startswith('{')]

    def _paths(self,split,private):
        start=time.time_ns()//10**9-1
        hits=(self.private_probe if private else self.public_probe)()
        require(set(hits)==set(ROUTES),'INCOMPLETE_PATH_PROBES')
        for role in ROUTES:
            hit=hits[role]
            require(hit['status']==200,'NOT_READY_'+role+'_'+str(hit['status']))
            require(has_uuid(hit['uuid']) and hit['body_sha256']==self.spec['bodies'][role],
                    'INVALID_RESPONSE_'+role)
        uuids={hit['uuid'] for hit in hits.values()}
        require(len(uuids)==2 and uuids.isdisjoint(self._uuids),'STALE_PROBE')
        self._uuids.update(uuids)
        via=private or split
        ids=self.spec['roles']
        deadline=time.monotonic()+2
        while True:
            inners=self._logs(ids['authority' if via else 'mono']['id'],start)
            outers=self._logs(ids['preview' if private else 'listener']['id'],start) if via else []
            proof={}
            for role in ROUTES:
                uid=hits[role]['uuid']
                inner=[x for x in inners if x.get('request_id')==uid]
                outer=[x for x in outers if x.get('authority_uuid')==uid]
                require(len(inner)<=1 and len(outer)<=1,'DUPLICATE_PATH_OBSERVATION')
                if not inner or (via and not outer):continue
                row=inner[0]
                require(str(row['route_generation'])==str(self.plan['generation']) and row['slot']=='BLUE'
                        and row['ingress']=='public' and row['status']==row['upstream_status']==200
                        and row['upstream']==self.spec['upstreams'][role] and row['proxy_retries']==0,'WRONG_BLUE_ROUTE')
                if via:
                    require(has_uuid(outer[0]['outer_uuid']) and outer[0]['outer_uuid']!=uid
                            and outer[0]['status']==200 and outer[0]['proxy_retries']==0,'WRONG_LISTENER_PATH')
                proof[role]=dict(uuid=uid,status=200,outer_uuid=outer[0]['outer_uuid'] if via else None,
                                 generation=self.plan['generation'],slot='BLUE',upstream=row['upstream'])
            if len(proof)==2: break
            require(time.monotonic()<deadline,'MISSING_UUID_PATH')
            time.sleep(.05)
        self.proofs.append(dict(private=private,split=split,checks=proof))
        return proof

    def verify_public(self,split):
        self._side(split)
        return self._paths(split,False)

    def _first_boot(self,owned):
        authority=owned['authority']['Id']
        custody=json.loads(self.docker('exec',authority,'cat','/var/lib/bgv2-generation-interlock/custody.json'))
        state=custody['state'];permit=state.get('first_blue_boot') or {}
        live=json.loads(self.docker('exec',authority,'curl','-fsS','--max-time','2','--unix-socket',
                       '/run/edge-dispatch/control/sock','--data','{}','http://localhost/status'))
        require(digest(state)==custody['sha256'] and state['mode']=='HOLD' and
                permit.get('plan_sha256')==digest(self.plan) and permit.get('generation')==self.plan['generation']
                and live.get('incarnation')==permit.get('incarnation') and has_uuid(live.get('incarnation'))
                and live.get('phase')=='open' and live.get('first_install_blue') is True and
                live.get('seal')==permit.get('seal')==self.plan['split_hash'],'FIRST_BOOT_ATTESTATION_DRIFT')

    def precheck(self,split=False):
        owned=self._side(split)
        if split:
            # A dead dispatcher is itself a reason to return to the enrolled BLUE monolith.
            # The native transaction checks its autosave, bootstrap and IDs before and after transfer.
            return {'restoring_to':owned['mono']['Id'],'old_owner':owned['listener']['Id']}
        require(_started(owned['preview']), 'PRIVATE_PREVIEW_DOWN')
        self._paths(False,True)
        public=self._paths(False,False)
        self._first_boot(self._side(split))
        return public

    def transfer(self,split):
        self.precheck(not split)
        owned=self._side(not split)
        current='mono' if split else 'listener'
        target='listener' if split else 'mono'
        require(all(owned[k]['restart'] in ('','no') for k in ('mono','listener','preview')),
                'AUTO_RESTART_NOT_INHIBITED')
        if split:
            self.docker('stop',owned['preview']['Id'])
            owned=self._side(False)
            require(not owned['preview']['running'],'PRIVATE_PREVIEW_STILL_RUNNING')
            self._first_boot(owned)
        self.docker('stop',owned[current]['Id'])
        e,_=self._read()
        require(not e['public_owners'] and not e['public_store_rw_owners'],'PORT_OR_STORAGE_STILL_OWNED')
        # Verify both TCP ports from the local Docker host before starting anything.
        sockets=[]
        try:
            for key,addr,port in _port_rows(self.spec['bindings']):
                sock=socket.socket(socket.AF_INET6 if ':' in addr else socket.AF_INET,socket.SOCK_STREAM)
                sockets.append(sock)
                if ':' in addr: sock.setsockopt(socket.IPPROTO_IPV6,socket.IPV6_V6ONLY,1)
                if hasattr(socket,'SO_EXCLUSIVEADDRUSE'): sock.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
                sock.bind((addr or '0.0.0.0',int(port)))
        finally:
            for sock in sockets:sock.close()
        self.lease.handover(split)
        self.docker('start',owned[target]['Id'])
        deadline=time.monotonic()+12
        while True:
            try:
                if split:
                    self.verify_public(True)
                else:
                    self._side(False)
                    # The native ledger call restores the sealed config from this bootstrap.
                    self.docker('exec',owned['mono']['Id'],'curl','-fsS','--unix-socket',
                                '/run/bgv2/admin.sock','http://localhost/config/')
                break
            except Exception:
                if time.monotonic()>=deadline: raise
                time.sleep(.15)


def run_first_window(mono,authority,plan,plan_pin,operation,host):
    """Run the native ledger transaction and attest the two public BLUE routes on return.

    Supply the enrolled EdgeHandoffAdapter, directly or across a privileged local IPC.
    """
    from release_state import TOPOLOGY_ADOPT,TOPOLOGY_RESTORE
    from generation_interlock import blocked_for_install, read_state
    from fenced_controller import command
    from topology_event import transition, verify_observation
    require(operation in (TOPOLOGY_ADOPT,TOPOLOGY_RESTORE) and digest(plan)==plan_pin,'PLAN_NOT_APPROVED')
    split=operation==TOPOLOGY_RESTORE
    def match_blue_receivers(state):
        actual=host.blue_receivers()
        for ctl in (mono,authority):
            ready={role:ctl._assert_ready(state,role,'BLUE',mark_failed=False)['container_id'] for role in ROUTES}
            require(ready==actual,'NATIVE_BLUE_RECEIVER_ID_MISMATCH')
    def verify_broker():
        permit=read_state().get('first_blue_boot') or {}
        current=command('status')
        require(permit.get('plan_sha256')==plan_pin and permit.get('seal')==plan['split_hash']
                and current.get('seal')==permit['seal'] and current.get('incarnation')==permit['incarnation']
                and current.get('first_install_blue') is True and current.get('phase')=='open',
                'PRIVATE_BLUE_BROKER_NOT_READY')
    with blocked_for_install():
        state=mono.store.load()
        expected=plan['split_hash' if split else 'mono_hash']
        require(not state['pending'] and state['routing']['active']=={'api':'BLUE','frontend':'BLUE'}
                and state['routing']['generation']==plan['generation'] and state['routing']['config_hash']==expected,
                'NATIVE_ROUTING_DRIFT')
        if not split:require(digest(state)==plan['anchor'],'LEDGER_ANCHOR_DRIFT')
        verify_observation(plan,host.observe(),split)
        match_blue_receivers(state)
        host.precheck(split)
        if not split:verify_broker()
    def checked_move(to_split):
        current=mono.store.load()
        pending=current['pending'] or {}
        event=pending.get('event') or {}
        require(pending.get('stage')=='DISPATCHED' and event.get('plan_sha256')==plan_pin
                and event.get('type')==operation and to_split==(operation==TOPOLOGY_ADOPT),'UNBOUND_PORT_TRANSFER')
        match_blue_receivers(current)
        if to_split:verify_broker()
        return host.transfer(to_split)
    committed=transition(mono,authority,plan,plan_pin,operation,host.observe,checked_move)
    with blocked_for_install(), mono.store.lock():
        require(mono.store.load()==committed,'POSTCOMMIT_LEDGER_CHANGED')
        match_blue_receivers(committed)
        host.verify_public(not split)
    return committed
