"""Configuration delta for the stable listener and its private, mutually authenticated authority."""
import copy
import json

ORIGIN = 'X-Tc-Edge-Origin'

def fields(key,value,early=True):
    return {'handler':'log_append','key':key,'value':value,'early':early}

def authority_config(original, listener_ip):
    c=copy.deepcopy(original)
    srv=c['apps']['http']['servers']['public']
    srv['tls_connection_policies']=[{'client_authentication':{'mode':'require_and_verify',
        'ca':{'provider':'file','pem_files':['/origin-trust/listener-ca.pem']}}}]
    srv['trusted_proxies']={'source':'static','ranges':[listener_ip+'/32']}
    srv['trusted_proxies_strict']=1
    srv['client_ip_headers']=[ORIGIN]
    for route in srv['routes']:
        if any('host' in matcher for matcher in route.get('match', [])):
            route['handle'].insert(0, fields('mtls_client_serial', '{http.request.tls.client.serial}'))
    def changed(node):
        if isinstance(node,list):
            for x in node: changed(x)
        elif isinstance(node,dict):
            if node.get('handler')=='reverse_proxy':
                request=node['headers']['request']
                assert request['set']['X-Forwarded-For']==['{http.request.remote.host}']
                request['set']['X-Forwarded-For']=['{http.vars.client_ip}']
                request['delete'].append(ORIGIN)
            for x in node.values(): changed(x)
    changed(c['apps']['http']['servers'])
    return c

def stable_config(prior):
    c=copy.deepcopy(prior)
    ca_path='/listener/authority-root.pem'
    for sub in c['apps']['http']['servers']['stable']['routes']:
        chain=sub['handle']
        proxy,=[x for x in chain if x['handler']=='reverse_proxy']
        proxy['upstreams']=[{'dial':'ipload-private-authority:443'}]
        proxy['transport']['tls'].update(client_certificate_file='/listener/client.pem',
                client_certificate_key_file='/listener/client.key',
                ca={'provider':'file','pem_files':[ca_path]})
        proxy['headers']['request']['set'][ORIGIN]=['{http.request.remote.host}']
        chain.insert(-1,fields('observed_origin','{http.request.remote.host}'))
    c['apps']['tls']['certificates']['load_files']=[{'certificate':'/listener/public.pem','key':'/listener/public.key'}]
    return c
