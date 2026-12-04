import copy
import unittest

from origin_link import authority_config


def route(host=None):
    handler = {'handler': 'reverse_proxy', 'upstreams': [{'dial': 'backend-blue:8000'}],
               'headers': {'request': {'set': {'X-Forwarded-For': ['{http.request.remote.host}']},
                                       'delete': []}}}
    result = {'handle': [{'handler': 'subroute', 'routes': [{'handle': [handler]}]}]}
    if host is not None:
        result['match'] = [{'host': [host]}]
    return result


class ClientSerialEvidence(unittest.TestCase):
    def test_only_named_authority_public_routes_emit_the_authenticated_client_serial(self):
        api = 'api.tecnocontrolcloud.com'
        front = 'app.tecnocontrolcloud.com'
        source = {'apps': {'http': {'servers': {
            'public': {'routes': [route(api), route(front), route()]},
            'preview-blue': {'routes': [route(api)]},
        }}}}
        before = copy.deepcopy(source)
        result = authority_config(source, '192.0.2.10')
        self.assertEqual(source, before)
        public, preview = (result['apps']['http']['servers'][n] for n in ('public', 'preview-blue'))
        wanted = {'handler': 'log_append', 'key': 'mtls_client_serial',
                  'value': '{http.request.tls.client.serial}', 'early': True}
        for r in public['routes'][:2]:
            self.assertEqual(r['handle'][0], wanted)
            self.assertEqual(len(r['handle']), 2)
            upstream = r['handle'][1]['routes'][0]['handle'][0]['upstreams']
            self.assertEqual(upstream, [{'dial': 'backend-blue:8000'}])
        for r in (public['routes'][2], preview['routes'][0]):
            self.assertEqual([h['handler'] for h in r['handle']], ['subroute'])
        auth = public['tls_connection_policies'][0]['client_authentication']
        self.assertEqual(auth['mode'], 'require_and_verify')
