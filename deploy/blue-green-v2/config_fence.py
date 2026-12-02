"""Local candidate. Add two fixed Unix-socket checks without replacing any business proxy."""
from copy import deepcopy

TICKET = 'X-Tc-Dispatch-Id'
ISSUE = '/run/edge-dispatch/issue/sock'
ADMIT = '/run/edge-dispatch/admit/sock'


def _forward_auth(socket_path, request_id):
    """Only a bodyless GET /<uuid> and a dedicated fixed Host cross this socket."""
    def answer(code):
        return [{'handle': [{'handler': 'static_response', 'status_code': code}]}]

    return {
        'handle': [{
            'handler': 'reverse_proxy',
            'upstreams': [{'dial': 'unix/' + socket_path}],
            'rewrite': {'method': 'GET', 'uri': '/' + request_id + '?'},
            'headers': {'request': {'delete': ['*'], 'set': {'Host': ['dispatch.invalid']}}},
            'transport': {'protocol': 'http', 'versions': ['1.1'],
                          'keep_alive': {'enabled': False}, 'compression': False},
            'load_balancing': {'retries': 0, 'try_duration': 0},
            'handle_response': [
                {'match': {'status_code': [204]}, 'routes': [{'handle': [{'handler': 'vars'}]}]},
                {'match': {'status_code': [409]}, 'routes': answer(409)},
                {'routes': answer(503)},
            ],
        }],
    }


def _attach(server, name, gate):
    routes = server.setdefault('named_routes', {})
    if name in routes:
        raise ValueError('Dispatch fence already configured')
    routes[name] = gate


def _business_proxy(chain):
    proxies = [h for h in chain if h.get('handler') == 'reverse_proxy']
    if len(proxies) != 1 or chain[-1] is not proxies[0]:
        raise ValueError('Unrecognized business proxy chain')
    return proxies[0]


def _proxy_chains(route):
    chain = route.get('handle', [])
    if any(handler.get('handler') == 'reverse_proxy' for handler in chain):
        yield chain
    for handler in chain:
        for child in handler.get('routes', []):
            yield from _proxy_chains(child)


def _strip(proxy, direction):
    fields = proxy.setdefault('headers', {}).setdefault(direction, {}).setdefault('delete', [])
    if TICKET.lower() not in {f.lower() for f in fields}:
        fields.append(TICKET)


def stable_config(original):
    config = deepcopy(original)
    server = config['apps']['http']['servers']['stable']
    _attach(server, 'dispatch_issue', _forward_auth(ISSUE, '{http.request.uuid}'))
    if len(server['routes']) != 2:
        raise ValueError('Unrecognized stable listener routes')
    for route in server['routes']:
        chain = route['handle']
        proxy = _business_proxy(chain)
        proxy['headers']['request']['set'][TICKET] = ['{http.request.uuid}']
        _strip(proxy, 'response')
        chain.insert(-1, {'handler': 'invoke', 'name': 'dispatch_issue'})
    return config


def authority_config(original):
    config = deepcopy(original)
    servers = config['apps']['http']['servers']
    _attach(servers['public'], 'dispatch_admit',
            _forward_auth(ADMIT, '{http.request.header.X-Tc-Dispatch-Id}'))
    # Private previews never participate. They still strip the internal boundary
    # header; then the sealed RouteConfig checks identical business proxy policies.
    for name in ('public', 'preview-blue', 'preview-green'):
        roles = 0
        for route in servers[name]['routes']:
            if not any('host' in matcher for matcher in route.get('match', [])):
                continue
            chain, = _proxy_chains(route)
            proxy = _business_proxy(chain)
            _strip(proxy, 'request')
            _strip(proxy, 'response')
            if name == 'public':
                chain.insert(-1, {'handler': 'invoke', 'name': 'dispatch_admit'})
            roles += 1
        if roles != 2:
            raise ValueError('Unrecognized authority host routes')
    return config
