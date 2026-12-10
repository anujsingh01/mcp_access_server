"""Claude custom connectors (claude.ai, Claude Desktop and mobile, Claude Code).

The metadata documents below are the ones Claude publishes at its client_id
URLs. Claude picks the Client ID Metadata Document flow because the
authorization server metadata says client_id_metadata_document_supported and
lists "none" as a token endpoint auth method.
"""
from unittest.mock import patch

from odoo.tests import tagged

from ..server import oauth_utils
from .common import MCP_PATH, McpHttpCase, csrf_from, pkce_pair, query_of

CLAUDE_URL = 'https://claude.ai/oauth/mcp-oauth-client-metadata'
CLAUDE_CALLBACK = 'https://claude.ai/api/mcp/auth_callback'
CLAUDE_DOC = {
    'client_id': CLAUDE_URL, 'client_name': 'Claude', 'client_uri': 'https://claude.ai',
    'redirect_uris': [CLAUDE_CALLBACK],
    'grant_types': ['authorization_code', 'refresh_token', 'urn:ietf:params:oauth:grant-type:jwt-bearer'],
    'response_types': ['code'], 'token_endpoint_auth_method': 'none',
}
CODE_URL = 'https://claude.ai/oauth/claude-code-client-metadata'
CODE_DOC = {
    'client_id': CODE_URL, 'client_name': 'Claude Code', 'client_uri': 'https://claude.ai',
    'redirect_uris': ['http://localhost/callback', 'http://127.0.0.1/callback'],
    'grant_types': ['authorization_code', 'refresh_token'],
    'response_types': ['code'], 'token_endpoint_auth_method': 'none',
}
DOCS = {CLAUDE_URL: CLAUDE_DOC, CODE_URL: CODE_DOC}


def fake_fetch(url):
    return oauth_utils.validate_cimd(url, DOCS[url])


@tagged('post_install', '-at_install', 'mcp_access')
class TestClaudeConnector(McpHttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['mcp.config'].set_setting('oauth_enabled', True)

    def setUp(self):
        super().setUp()
        patcher = patch.object(oauth_utils, 'fetch_cimd', side_effect=fake_fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _resource(self):
        return self.base_url() + MCP_PATH

    def _consent(self, client_id, redirect_uri, challenge):
        self.authenticate('mcp_user', 'mcp_user_pw_123')
        params = {'response_type': 'code', 'client_id': client_id, 'redirect_uri': redirect_uri,
                  'code_challenge': challenge, 'code_challenge_method': 'S256', 'state': 'claude-state',
                  'scope': 'mcp', 'resource': self._resource()}
        page = self.url_open(MCP_PATH + '/oauth/authorize', params=params)
        return params, page

    def _sign_in(self, client_id, redirect_uri):
        verifier, challenge = pkce_pair()
        params, page = self._consent(client_id, redirect_uri, challenge)
        self.assertEqual(page.status_code, 200, page.text[:500])
        response = self.url_open(MCP_PATH + '/oauth/authorize', method='POST', allow_redirects=False,
                                 data=dict(params, decision='allow', csrf_token=csrf_from(page.text)))
        self.assertEqual(response.status_code, 302, response.text[:500])
        self.assertTrue(response.headers['Location'].startswith(redirect_uri))
        query = query_of(response.headers['Location'])
        self.assertEqual((query['state'], query['iss']), ('claude-state', self._resource()))
        # Claude sends the token request form-encoded, as a public client.
        token = self.url_open(MCP_PATH + '/oauth/token', method='POST', data={
            'grant_type': 'authorization_code', 'code': query['code'], 'client_id': client_id,
            'redirect_uri': redirect_uri, 'code_verifier': verifier, 'resource': self._resource()})
        self.assertEqual(token.status_code, 200, token.text)
        return page, token.json()

    # ------------------------------------------------------------------
    def test_discovery_as_claude_reads_it(self):
        response = self.rpc('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {},
                                           'clientInfo': {'name': 'claude-ai', 'version': '1'}})
        self.assertEqual(response.status_code, 401)
        challenge = response.headers.get('WWW-Authenticate', '')
        self.assertIn('Bearer', challenge)
        self.assertIn('resource_metadata="%s/.well-known/oauth-protected-resource' % self.base_url(), challenge)

        resource = self.url_open('/.well-known/oauth-protected-resource' + MCP_PATH).json()
        # Claude needs the resource to equal the URL the user typed, and uses the first server only.
        self.assertEqual(resource['resource'], self._resource())
        self.assertEqual(resource['authorization_servers'][0], self._resource())

        server = self.url_open('/.well-known/oauth-authorization-server' + MCP_PATH).json()
        self.assertEqual(server['issuer'], self._resource())
        self.assertTrue(server['client_id_metadata_document_supported'])
        self.assertIn('none', server['token_endpoint_auth_methods_supported'])
        self.assertIn('S256', server['code_challenge_methods_supported'])
        self.assertIn('refresh_token', server['grant_types_supported'])
        self.assertTrue(server['registration_endpoint'])   # fallback when CIMD is not used

    def test_claude_web_signs_in_with_its_metadata_document(self):
        client = self.env['mcp.oauth.client'].sudo()._resolve(CLAUDE_URL)
        app = client.app_id
        self.assertEqual((app.name, app.state, app.match_value), ('Claude', 'pending', 'https://claude.ai/'))
        # Not approved yet: the user sees the waiting page and the admin sees who asked.
        _params, page = self._consent(CLAUDE_URL, CLAUDE_CALLBACK, pkce_pair()[1])
        self.assertEqual(page.status_code, 403)
        self.assertIn('Waiting for approval', page.text)
        self.assertIn(self.mcp_user, app.access_request_ids.user_id)

        app.with_user(self.mcp_admin).action_approve()
        page, tokens_ = self._sign_in(CLAUDE_URL, CLAUDE_CALLBACK)
        self.assertIn('Connect Claude to Odoo', page.text)
        # Verified app address and return address are both claude.ai.
        self.assertIn('Verified app address: <strong>claude.ai</strong>', page.text)
        self.assertEqual(page.text.count('<strong>claude.ai</strong>'), 2)
        self.assertTrue(tokens_['refresh_token'])

        # Claude's backend may send its own Origin: still accepted with a valid token.
        response = self.rpc('tools/list', {}, token=tokens_['access_token'],
                            headers={'Origin': 'https://claude.ai'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['result']['tools'])
        self.assertEqual(self.last_log().app_name, 'Claude')

        # Refresh with rotation, form-encoded.
        refreshed = self.url_open(MCP_PATH + '/oauth/token', method='POST', data={
            'grant_type': 'refresh_token', 'refresh_token': tokens_['refresh_token'], 'client_id': CLAUDE_URL})
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertNotEqual(refreshed.json()['refresh_token'], tokens_['refresh_token'])
        reused = self.url_open(MCP_PATH + '/oauth/token', method='POST', data={
            'grant_type': 'refresh_token', 'refresh_token': tokens_['refresh_token'], 'client_id': CLAUDE_URL})
        self.assertEqual((reused.status_code, reused.json()['error']), (400, 'invalid_grant'))

    def test_claude_code_uses_a_local_port_and_the_same_claude_app(self):
        # Claude Code connects first: the app is still called "Claude".
        code_client = self.env['mcp.oauth.client'].sudo()._resolve(CODE_URL)
        self.assertEqual(code_client.app_id.name, 'Claude')
        code_client.app_id.action_approve()
        redirect = 'http://localhost:53682/callback'
        page, tokens_ = self._sign_in(CODE_URL, redirect)
        self.assertIn('<strong>this computer</strong> (localhost)', page.text)
        self.assertEqual(self.rpc('ping', token=tokens_['access_token']).status_code, 200)
        # Claude on the web is the same, already approved app.
        web_client = self.env['mcp.oauth.client'].sudo()._resolve(CLAUDE_URL)
        self.assertEqual(web_client.app_id, code_client.app_id)
        self.assertEqual(web_client.app_id.state, 'approved')

    def test_claude_code_redirect_must_stay_local(self):
        self.env['mcp.oauth.client'].sudo()._resolve(CODE_URL).app_id.action_approve()
        _params, page = self._consent(CODE_URL, 'http://evil.example:53682/callback', pkce_pair()[1])
        self.assertEqual(page.status_code, 403)
        self.assertIn('not registered', page.text)

    def test_other_origins_still_refused(self):
        token = self.make_key(self.mcp_user)
        for origin in ('https://claude.ai.evil.example', 'http://claude.ai', 'https://evil.example'):
            with self.subTest(origin=origin):
                self.assertEqual(self.rpc('ping', token=token, headers={'Origin': origin}).status_code, 403)

    def test_sign_in_from_before_proxy_mode_keeps_working(self):
        """A token issued while Odoo announced the other scheme still works and moves on refresh."""
        client = self.env['mcp.oauth.client'].sudo()._resolve(CLAUDE_URL)
        client.app_id.action_approve()
        current = self._resource()
        other_scheme = ('https://' + current[len('http://'):]) if current.startswith('http://') \
            else 'http://' + current[len('https://'):]
        Token = self.env['mcp.oauth.token'].sudo()
        issued = Token._issue(client, self.mcp_user, other_scheme, 'mcp')
        self.assertEqual(self.rpc('ping', token=issued['access_token']).status_code, 200)
        refreshed = self.url_open(MCP_PATH + '/oauth/token', method='POST', data={
            'grant_type': 'refresh_token', 'refresh_token': issued['refresh_token'], 'client_id': CLAUDE_URL})
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        new = Token.search([], order='id desc', limit=1)
        self.assertEqual(new.resource, current)
        # Another host is still refused.
        foreign = Token._issue(client, self.mcp_user, 'https://other.example/mcp-access', 'mcp')
        self.assertEqual(self.rpc('ping', token=foreign['access_token']).status_code, 401)
