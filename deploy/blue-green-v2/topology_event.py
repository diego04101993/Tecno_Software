"""Typed, exact first-install journal; never advances routing generation or changes slots."""
from contextlib import ExitStack
from copy import deepcopy
from release_state import (Stop, TOPOLOGY_ADOPT, TOPOLOGY_RESTORE, TOPOLOGY_EVENTS, digest,
                          edge_config_revision, next_edge_config_revision, now, read_private, require, validate_hash)
from routectl import BLUE_PAIR, RouteConfig

def ensure(value):
    require(value, 'STOP_AMBIGUOUS')

def verify_plan(event):
    plan = event['plan']
    required = {'anchor', 'generation', 'mono', 'authority', 'listener', 'image', 'mono_hash',
                'split_hash', 'listener_hash', 'listener_ip', 'public_endpoint','public_store','private_store'}
    ensure(type(plan) is dict and set(plan) == required and digest(plan) == event['plan_sha256'])
    for name in ('anchor', 'mono', 'authority', 'listener', 'mono_hash', 'split_hash', 'listener_hash'):
        validate_hash(plan[name])
    ensure(len({plan[k] for k in ('mono', 'authority', 'listener')}) == 3)
    ensure(isinstance(plan['image'], str) and plan['image'].startswith('sha256:'))
    validate_hash(plan['image'][7:])
    from ipaddress import IPv4Address
    ensure(str(IPv4Address(plan['listener_ip'])) == plan['listener_ip'])
    ensure(isinstance(plan['public_endpoint'],str) and 0 < len(plan['public_endpoint']) < 256)
    ensure(all(isinstance(plan[k],str) and 0<len(plan[k])<256 for k in ('public_store','private_store'))
           and plan['public_store']!=plan['private_store'])
    ensure(event['active'] == BLUE_PAIR and event['routing_generation'] == plan['generation'])
    source, target = ('mono_hash','split_hash') if event['type'] == TOPOLOGY_ADOPT else ('split_hash','mono_hash')
    ensure(event['previous_hash'] == plan[source] and event['next_hash'] == plan[target])

def verify_observation(plan, seen, split):
    # Contract with the trusted local inventory reader. No secrets or PEM/leaf serial in the journal.
    ensure(seen == {'ids': {k:plan[k] for k in ('mono','authority','listener')},
                    'images': {k:plan['image'] for k in ('mono','authority','listener')},
                    'listener_config':plan['listener_hash'], 'public_endpoint':plan['public_endpoint'],
                    'public_owners':[plan['listener' if split else 'mono']],
                    'store_mounts':{k:plan['private_store' if k=='authority' else 'public_store'] for k in ('mono','authority','listener')},
                    'public_store_rw_owners':[plan['listener' if split else 'mono']],
                    'running':{'mono':not split,'authority':True,'listener':split},
                    'restart_counts':{k:0 for k in ('mono','authority','listener')}})

def verify_native_endpoint(edge, state):
    # Written only by the privileged installer after container/volume inspection; bound to this
    # specific admin socket directory. Stable over a Caddy process restart, not a container replacement.
    rows = [r for r in state['history'] if r.get('event',{}).get('type') in TOPOLOGY_EVENTS]
    if rows:
        e = rows[-1]['event']
        expected = e['plan']['authority' if e['type'] == TOPOLOGY_ADOPT and rows[-1]['result']=='COMMITTED' else 'mono']
        try:
            identity = read_private(edge.ingress_marker.with_name('topology-container-id')).decode()
        except (AttributeError, ValueError, OSError, Stop):
            raise Stop('STOP_AMBIGUOUS') from None
        ensure(identity == expected + '\n')

def derive_authority(mono, listener_ip):
    from origin_link import authority_config as with_mtls
    from config_fence import authority_config as with_dispatch
    cfg = with_dispatch(with_mtls(mono,listener_ip))
    # The public issuer/account remains in the single shared public store. The private authority
    # never copies a public issuer, account, storage backend or leaf from that store.
    ensure('storage' not in mono)
    hosts = ['api.tecnocontrolcloud.com','app.tecnocontrolcloud.com']
    RouteConfig(mono)
    if 'tls' in mono['apps']:
        tls = mono['apps']['tls']
        ensure(set(tls) == {'automation'} and set(tls['automation'])=={'policies'})
        policies=tls['automation']['policies']
        ensure(all(p.get('issuers') for p in policies) and sorted(h for p in policies for h in p['subjects'])==hosts)
    else:
        # Native Caddy default issuers with no user policy are supported only for these exact names.
        for srv in ('public','preview-blue','preview-green'):
            routes=mono['apps']['http']['servers'][srv]['routes']
            ensure(sorted(h for r in routes for m in r.get('match',[]) for h in m.get('host',[]))==hosts)
    from public_tls import private_issuer_authority
    return private_issuer_authority(cfg,hosts)

def transition(mono, authority, plan, plan_pin, operation, observe, transfer):
    from generation_interlock import blocked_for_install
    ensure(operation in TOPOLOGY_EVENTS and digest(plan) == plan_pin)
    split = operation == TOPOLOGY_ADOPT
    source, target = (mono,authority) if split else (authority,mono)
    ensure(source.store.directory == target.store.directory)
    store = source.store
    with ExitStack() as resources:
        resources.enter_context(blocked_for_install())
        resources.enter_context(store.lock())
        state = store.load()
        ensure(state['pending'] is None)
        before_history = state['history']
        ensure(state['routing']['generation'] == plan['generation'] and state['routing']['active'] == BLUE_PAIR)
        if split:
            ensure(digest(state) == plan['anchor'])
            revision = next_edge_config_revision(state)
        else:
            origin = before_history[-1].get('event',{}) if before_history else {}
            ensure(origin.get('type') == TOPOLOGY_ADOPT and origin['plan_sha256'] == plan_pin)
            revision = origin['previous_revision']
        base = store.load_config(plan['mono_hash'])
        ensure(digest(derive_authority(base,plan['listener_ip'])) == plan['split_hash'])
        def check_sides(is_split):
            for ctl,name,hash_name in ((mono,'mono','mono_hash'),(authority,'authority','split_hash')):
                ensure(read_private(ctl.edge.ingress_marker.with_name('topology-container-id')).decode() == plan[name]+'\n')
                view = ctl.edge.persisted()
                ensure(view.hash == plan[hash_name])
                if name != 'mono' or not is_split:
                    effective, token = ctl.edge.effective()
                    again, second = ctl.edge.effective()
                    ensure(view.hash == effective.hash == again.hash and token == second)
                ensure(view.active == BLUE_PAIR and view.generation == plan['generation'])
                ctl._require_legacy_binding(state,view)
                verify_blue(ctl,state,view)
        with mono.edge.lock(), authority.edge.lock():
            verify_observation(plan,observe(),not split)
            old, etag = source._current(state)
            check_sides(not split)
            to = target.edge.persisted()
        store.seal_config(to.config)
        event = {'type':operation, 'reason':'INSTALL_TOPOLOGY','previous_revision':edge_config_revision(state),
                 'new_revision':revision,'routing_generation':plan['generation'],'active':deepcopy(BLUE_PAIR),
                 'previous_hash':old.hash,'next_hash':to.hash,'previous_autosave_hash':old.hash,
                 'next_autosave_hash':to.hash,'expected_etag':etag,'payload_sha256':to.hash,'timestamp':now(),
                 'previous_record_hash':digest(before_history[-1]) if before_history else None,
                 'edge_boot_id':source._edge_boot_id(),'plan':deepcopy(plan),'plan_sha256':plan_pin}
        event['event_hash'] = digest(event)
        state['pending'] = {'stage':'PREPARED','event':event}
        store.save(state)
        ensure(store.load() == state)
        state['pending']['stage'] = 'DISPATCHED'
        store.save(state)
        transfer(split)
        evidence = observe()
        verify_observation(plan,evidence,split)
        with mono.edge.lock(), authority.edge.lock():
            if not split:
                # The exact enrolled container has just reacquired its public bindings. On bootstrap
                # only, restore the sealed old config; ingress stays closed until the commit is durable.
                from edge_boot import BOOTSTRAP
                raw, token = mono.edge.raw_effective()
                ensure(raw == BOOTSTRAP and not mono.edge.ingress_open())
                ensure(mono.edge.persisted().hash == plan['mono_hash'])
                ensure(mono.edge.patch(base,token) == 200)
            check_sides(split)
        ensure(store.load() == state)
        state['routing']['config_hash'] = to.hash
        state['edge_config_revision'] = revision
        state['history'].append({'event':event,'result':'COMMITTED','recorded_at':now(),'observation':evidence})
        state['pending'] = None
        store.save(state)
        ensure(store.load() == state)
        if not split:
            with mono.edge.lock():
                mono.edge.open_ingress(to.hash)
        return state

def verify_abort_opening(plan, observation, stage):
    ensure(stage in ('PREPARED','DISPATCHED'))
    running = observation.get('running',{})
    if running.get('mono') is True:
        verify_observation(plan,observation,False)
    elif running.get('listener') is True:
        ensure(stage == 'DISPATCHED')
        verify_observation(plan,observation,True)
    else:
        # Proven gap after old owner stopped and before listener started. Unknown owners, active
        # competing renewal processes, restarts, missing roles or changed configs still block.
        ensure(stage=='DISPATCHED' and observation.get('public_owners')==[] and observation.get('public_store_rw_owners')==[]
               and running=={'mono':False,'authority':True,'listener':False})
        as_mono = dict(observation,public_owners=[plan['mono']],public_store_rw_owners=[plan['mono']],running=dict(running,mono=True))
        verify_observation(plan,as_mono,False)

def abort_first_install(mono, authority, plan, pin, pending_event_hash, observe, restore):
    """Privileged explicit recovery, separately invoked only with a sealed pending ADOPT and HOLD."""
    from generation_interlock import blocked_for_install
    from edge_boot import BOOTSTRAP
    store=mono.store
    ensure(store.directory==authority.store.directory and digest(plan)==pin)
    with blocked_for_install(), store.lock():
        state=store.load()
        pending=state['pending']
        ensure(pending and 'event' in pending)
        e=pending['event']
        ensure(e['type']==TOPOLOGY_ADOPT and e['plan']==plan and e['plan_sha256']==pin
               and e['event_hash']==pending_event_hash and state['routing']['active']==BLUE_PAIR
               and state['routing']['generation']==plan['generation'] and digest(dict(state,pending=None))==plan['anchor'])
        before=observe()
        verify_abort_opening(plan,before,pending['stage'])
        base=store.load_config(plan['mono_hash'])
        split=store.load_config(plan['split_hash'])
        ensure(derive_authority(base,plan['listener_ip'])==split)
        def check_private():
            for ctl,role in ((mono,'mono'),(authority,'authority')):
                ensure(read_private(ctl.edge.ingress_marker.with_name('topology-container-id')).decode()==plan[role]+'\n')
            prv,_=authority.edge.effective()
            ensure(prv.hash==authority.edge.persisted().hash==plan['split_hash']
                   and mono.edge.persisted().hash==plan['mono_hash'])
            verify_blue(authority,state,prv)
        with mono.edge.lock(), authority.edge.lock():
            check_private()
        if not before['running']['mono']:
            restore(before['running']['listener'])
        after=observe()
        verify_observation(plan,after,False)
        with mono.edge.lock(), authority.edge.lock():
            check_private()
            raw,etag=mono.edge.raw_effective()
            if raw==BOOTSTRAP:
                ensure(not mono.edge.ingress_open() and mono.edge.patch(base,etag)==200)
            else:
                ensure(raw==base)
            view,_=mono.edge.effective()
            ensure(view.hash==mono.edge.persisted().hash==e['previous_hash'])
            mono._require_legacy_binding(state,view)
            verify_blue(mono,state,view)
            ensure(store.load()==state and observe()==after)
            state['pending']=None
            state['edge_config_revision']=e['previous_revision']
            state['history'].append({'event':e,'result':'ROLLED_BACK','recorded_at':now(),
                'observation':after,'abort_opening':before,'abort_stage':pending['stage']})
            store.save(state)
            ensure(store.load()==state)
            if not mono.edge.ingress_open():
                mono.edge.open_ingress(view.hash)
        return state

def verify_blue(ctl,state,view):
    ctl._require_legacy_binding(state,view)
    ctl._verify_route_bindings(state,view)
    for role,slot in BLUE_PAIR.items():
        ctl._assert_ready(state,role,slot,mark_failed=False)

