import json

from odoo.tests import tagged

from .common import MODERN, McpHttpCase


@tagged('post_install', '-at_install', 'mcp_access')
class TestProtocol(McpHttpCase):

    def setUp(self):
        super().setUp()
        self.key = self.make_key(self.mcp_user)

    def test_disabled_server_is_not_found(self):
        self.env['mcp.config'].set_setting('enabled', False)
        response = self.rpc('tools/list', token=self.key)
        self.assertEqual(response.status_code, 404)

    def test_no_token_gives_401_with_resource_metadata(self):
        response = self.rpc('tools/list')
        self.assertEqual(response.status_code, 401)
        challenge = response.headers['WWW-Authenticate']
        self.assertIn('resource_metadata="%s/.well-known/oauth-protected-resource/mcp-access"'
                      % self.base_url(), challenge)
        self.assertNotIn('invalid_token', challenge)
        log = self.last_log()
        self.assertEqual(log.result, 'refused')
        self.assertEqual(log.reason, 'no bearer token')

    def test_bad_token_says_invalid_token(self):
        response = self.rpc('tools/list', token='mcpa_notarealkeyatall')
        self.assertEqual(response.status_code, 401)
        self.assertIn('error="invalid_token"', response.headers['WWW-Authenticate'])

    def test_get_and_delete_are_405(self):
        for method in ('GET', 'DELETE'):
            response = self.url_open('/mcp-access', method=method,
                                     headers={'Authorization': 'Bearer ' + self.key})
            self.assertEqual(response.status_code, 405, method)
            self.assertEqual(response.headers.get('Allow'), 'POST')

    def test_legacy_initialize_negotiates_version(self):
        response = self.rpc('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {},
                                           'clientInfo': {'name': 'test', 'version': '1'}}, token=self.key)
        self.assertEqual(response.status_code, 200)
        result = response.json()['result']
        self.assertEqual(result['protocolVersion'], '2025-06-18')
        self.assertEqual(result['capabilities'], {'tools': {'listChanged': False}})
        self.assertNotIn('Mcp-Session-Id', response.headers)
        # Unknown version: server answers with its latest legacy version.
        result = self.rpc('initialize', {'protocolVersion': '2024-01-01'}, token=self.key).json()['result']
        self.assertEqual(result['protocolVersion'], '2025-11-25')

    def test_notification_is_202(self):
        response = self.post({'jsonrpc': '2.0', 'method': 'notifications/initialized'}, token=self.key)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.content, b'')

    def test_legacy_tools_list(self):
        result = self.rpc('tools/list', token=self.key).json()['result']
        names = [t['name'] for t in result['tools']]
        self.assertEqual(names, ['list_models', 'list_fields', 'search_records', 'read_record', 'count_records'])
        for tool in result['tools']:
            self.assertTrue(tool['annotations']['readOnlyHint'])
        self.assertNotIn('resultType', result)

    def test_modern_tools_list_and_discover(self):
        response = self.modern('tools/list', token=self.key)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()['result']
        self.assertEqual(result['resultType'], 'complete')
        self.assertEqual(result['cacheScope'], 'private')
        self.assertGreater(result['ttlMs'], 0)
        result = self.modern('server/discover', token=self.key).json()['result']
        self.assertIn(MODERN, result['supportedVersions'])
        self.assertIn('2025-11-25', result['supportedVersions'])
        self.assertEqual(result['resultType'], 'complete')

    def test_modern_tool_call_needs_matching_name_header(self):
        params = {'name': 'list_models', 'arguments': {}}
        response = self.modern('tools/call', params, token=self.key, name='list_models')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['result']['resultType'], 'complete')
        response = self.modern('tools/call', params, token=self.key, name='read_record')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], -32020)

    def test_modern_header_mismatch(self):
        response = self.modern('tools/list', token=self.key, headers={'MCP-Protocol-Version': '2025-11-25'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], -32020)
        response = self.modern('tools/list', token=self.key, headers={'Mcp-Method': 'ping'})
        self.assertEqual(response.json()['error']['code'], -32020)

    def test_unsupported_version(self):
        body = {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/list',
                'params': {'_meta': {'io.modelcontextprotocol/protocolVersion': '1900-01-01',
                                     'io.modelcontextprotocol/clientCapabilities': {}}}}
        response = self.post(body, token=self.key, headers={'MCP-Protocol-Version': '1900-01-01'})
        self.assertEqual(response.status_code, 400)
        error = response.json()['error']
        self.assertEqual(error['code'], -32022)
        self.assertEqual(error['data']['requested'], '1900-01-01')
        self.assertIn(MODERN, error['data']['supported'])

    def test_unknown_method(self):
        self.assertEqual(self.rpc('resources/list', token=self.key).json()['error']['code'], -32601)
        response = self.modern('resources/list', token=self.key)
        self.assertEqual(response.status_code, 404)

    def test_bad_json_and_batch(self):
        response = self.post(None, token=self.key, raw='{not json')
        self.assertEqual(response.json()['error']['code'], -32700)
        response = self.post([{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}], token=self.key)
        self.assertEqual(response.json()['error']['code'], -32600)

    def test_foreign_origin_refused(self):
        response = self.rpc('ping', token=self.key, headers={'Origin': 'https://evil.example'})
        self.assertEqual(response.status_code, 403)
        response = self.rpc('ping', token=self.key, headers={'Origin': self.base_url()})
        self.assertEqual(response.status_code, 200)

    def test_user_without_mcp_group_gets_nothing(self):
        """Security test: a user in no group gets no tools and no data."""
        key = self.key
        self.test_group.user_ids = [(3, self.mcp_user.id)]
        # Leaving the last group also removes the MCP menus.
        self.assertFalse(self.mcp_user.has_group('mcp_access_server.group_mcp_user'))
        for method in ('tools/list', 'tools/call'):
            response = self.rpc(method, {'name': 'list_models', 'arguments': {}}, token=key)
            self.assertEqual(response.status_code, 403)
            self.assertNotIn('result', response.json())
        log = self.last_log()
        self.assertEqual((log.result, log.user_id), ('refused', self.mcp_user))

    def test_metadata_documents(self):
        prm = self.url_open('/.well-known/oauth-protected-resource/mcp-access').json()
        self.assertEqual(prm['resource'], self.base_url() + '/mcp-access')
        self.assertEqual(prm['authorization_servers'], [self.base_url() + '/mcp-access'])
        asm = self.url_open('/.well-known/oauth-authorization-server/mcp-access').json()
        self.assertEqual(asm['issuer'], self.base_url() + '/mcp-access')
        self.assertEqual(asm['code_challenge_methods_supported'], ['S256'])
        self.assertIn('none', asm['token_endpoint_auth_methods_supported'])
        self.assertTrue(asm['client_id_metadata_document_supported'])
        self.assertTrue(asm['authorization_response_iss_parameter_supported'])
        self.assertTrue(json.dumps(asm))
