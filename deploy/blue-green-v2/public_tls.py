"""Transfer the existing explicit public issuer policy to the listener without changing its handlers."""
from copy import deepcopy

def _public_listener_copy(static_listener):
    cfg=deepcopy(static_listener)
    tls=cfg['apps']['tls']
    if set(tls) != {'certificates'} or set(tls['certificates']) != {'load_files'}:
        raise ValueError('Unexpected initial public certificate lifecycle')
    if set(cfg['apps']['http']['servers']) != {'stable','public-http'} or 'storage' in cfg:
        raise ValueError('80/443 listener with local storage required')
    return cfg

def for_native_public_defaults(static_listener, legacy_config, hosts):
    """Preserve the pinned binary's implicit public issuer chain of Phase 3's empty TLS directive."""
    cfg=_public_listener_copy(static_listener)
    if len(hosts)!=2 or len(set(hosts))!=2 or any(not h or '*' in h for h in hosts):
        raise ValueError('Two exact public names required')
    if 'storage' in legacy_config or 'tls' in legacy_config['apps']:
        raise ValueError('Legacy does not use the unmodified native TLS defaults')
    servers=legacy_config['apps']['http']['servers']
    if set(servers)!={'preview-blue','preview-green','public','redirect'}:
        raise ValueError('Unexpected legacy listeners')
    for server in servers.values():
        seen={h for route in server['routes'] for match in route.get('match',[]) for h in match.get('host',[])}
        if seen!=set(hosts):raise ValueError('Unreviewed legacy public host scope')
    named={h for route in cfg['apps']['http']['servers']['stable']['routes'] for match in route.get('match',[]) for h in match.get('host',[])}
    if named!=set(hosts):
        raise ValueError('Unreviewed listener public host scope')
    # No issuer, ACME directory, account, fallback or policy is added.
    cfg['apps']['tls']={'certificates':{'automate':list(hosts)}}
    return cfg

def for_listener(static_listener, hosts, tls_automation):
    cfg=_public_listener_copy(static_listener)
    tls=cfg['apps']['tls']
    managed=set()
    for policy in tls_automation['policies']:
        names=policy.get('subjects',[])
        if not names or not policy.get('issuers') or managed.intersection(names):
            raise ValueError('Explicit unique issuer policy for public hosts required')
        managed.update(names)
    if set(hosts)!=managed or len(hosts)!=2 or len(set(hosts))!=2:
        raise ValueError('Unexpected issuer scope')
    # On this listener automatic HTTPS redirects/configuration are deliberately disabled;
    # explicitly register both names with CertMagic. Keep the tested explicit :80 routes.
    tls['certificates']={'automate':list(hosts)}
    tls['automation']=deepcopy(tls_automation)
    return cfg

def private_issuer_authority(derived_authority, hosts):
    """Strip public issuance after the private authority's routes/mTLS were derived."""
    cfg=deepcopy(derived_authority)
    tls=cfg['apps'].get('tls',{})
    if set(tls) - {'certificates','automation'}:
        raise ValueError('Unreviewed authority TLS settings')
    for policy in tls.get('automation',{}).get('policies',[]):
        if set(policy.get('subjects',[])) != set(hosts):
            raise ValueError('Unreviewed issuer subjects')
    if set(tls.get('certificates',{})) - {'automate'}:
        raise ValueError('Private authority must not inherit public loaders')
    if cfg.get('storage'):
        raise ValueError('Separate local storage required on authority')
    cfg['apps']['tls']={'automation':{'policies':[{'subjects':list(hosts),'issuers':[{'module':'internal'}]}]}}
    cfg['apps']['pki']={'certificate_authorities':{'local':{'install_trust':False}}}
    return cfg

