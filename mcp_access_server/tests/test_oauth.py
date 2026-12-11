import json
from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged

from ..server import oauth_utils
from ..server.oauth_utils import OAuthError
from .common import McpHttpCase, csrf_from, pkce_pair, query_of

CALLBACK = 'https://claude.ai/api/mcp/auth_callback'
CIMD_URL = 'https://claude.ai/oauth/mcp-client-metadata.json'


@tagged('post_install', '-at_install', 'mcp_access')
class TestOAuth(McpHttpCase):

    def _register(self, redirect_uris=(CALLBACK,), name='Claude'):
        response = self.url_open('/mcp-access/oauth/register', method='POST',
                                 data=json.dumps({'client_name': name, 'redirect_uris': list(redirect_uris),
                                                  'token_endpoint_auth_method': 'none'}),
                                 headers={'Content-Type': 'application/json'})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()['client_id']

    def _authorize_params(self, client_id, challenge, redirect_uri=CALLBACK):
        return {'response_type': 'code', 'client_id': client_id, 'redirect_uri': redirect_uri,
                'code_challenge': challenge, 'code_challenge_method': 'S256', 'state': 'st-123',
                'scope': 'mcp', 'resource': self.base_url() + '/mcp-access'}

    def _approve_app(self, client_id):
        client = self.env['mcp.oauth.client'].sudo().search([('client_id', '=', client_id)])
        client.app_id.with_user(self.mcp_admin).action_approve()
        return client.app_id

    def _get_code(self, client_id, challenge, login='mcp_user', password='mcp_user_pw_123',
                  redirect_uri=CALLBACK):
        self.authenticate(login, password)
        params = self._authorize_params(client_id, challenge, redirect_uri)
        page = self.url_open('/mcp-access/oauth/authorize', params=params)
        self.assertEqual(page.status_code, 200, page.text[:500])
        self.assertIn('Allow', page.text)
        self.assertEqual(page.headers.get('X-Frame-Options'), 'DENY')
        response = self.url_open('/mcp-access/oauth/authorize', method='POST', allow_redirects=False,
                                 data=dict(params, decision='allow', csrf_token=csrf_from(page.text)))
        self.assertEqual(response.status_code, 302, response.text[:500])
        location = response.headers['Location']
        self.assertTrue(location.startswith(redirect_uri))
        query = query_of(location)
        self.assertEqual(query['state'], 'st-123')
        self.assertEqual(query['iss'], self.base_url() + '/mcp-access')
        return query['code']

    def _token(self, **form):
        return self.url_open('/mcp-access/oauth/token', method='POST', data=form)

    def _full_sign_in(self, client_id):
        verifier, challenge = pkce_pair()
        code = self._get_code(client_id, challenge)
        response = self._token(grant_type='authorization_code', code=code, client_id=client_id,
                               redirect_uri=CALLBACK, code_verifier=verifier,
                               resource=self.base_url() + '/mcp-access')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    # ------------------------------------------------------------------
    def test_unapproved_app_is_refused_and_logged(self):
        client_id = self._register()
        app = self.env['mcp.oauth.client'].sudo().search([('client_id', '=', client_id)]).app_id
        self.assertEqual((app.state, app.match_type, app.match_value), ('pending', 'redirect', 'https://claude.ai'))
        self.authenticate('mcp_user', 'mcp_user_pw_123')
        _verifier, challenge = pkce_pair()
        page = self.url_open('/mcp-access/oauth/authorize', params=self._authorize_params(client_id, challenge))
        self.assertEqual(page.status_code, 403)
        self.assertIn('Waiting for approval', page.text)
        log = self.last_log()
        self.assertEqual((log.result, log.user_id, log.app_name), ('refused', self.mcp_user, 'Claude'))
        # The administrator sees who asked for the app, once per user.
        self.assertEqual(app.access_request_ids.user_id, self.mcp_user)
        self.url_open('/mcp-access/oauth/authorize', params=self._authorize_params(client_id, challenge))
        self.assertEqual((len(app.access_request_ids), app.access_request_ids.attempts), (1, 2))
        self.assertEqual(app.with_user(self.mcp_admin).access_request_count, 1)
        response = self._token(grant_type='authorization_code', code='x', client_id=client_id)
        self.assertEqual(response.json()['error'], 'unauthorized_client')
        log = self.last_log()
        self.assertEqual((log.rpc_method, log.result, log.app_name), ('oauth/token', 'refused', 'Claude'))
        self.assertIn('unauthorized_client', log.reason)
        self.assertNotIn('"x"', log.arguments or '', 'parameter values are never logged')

    def test_full_sign_in_reads_as_user(self):
        client_id = self._register()
        self._approve_app(client_id)
        tokens_ = self._full_sign_in(client_id)
        self.assertEqual(tokens_['token_type'], 'Bearer')
        response = self.rpc('tools/list', token=tokens_['access_token'])
        self.assertEqual(response.status_code, 200, response.text)
        log = self.last_log()
        self.assertEqual((log.user_id, log.auth_method, log.app_name), (self.mcp_user, 'oauth', 'Claude'))

    def test_new_registration_of_approved_app_needs_no_new_approval(self):
        first = self._register()
        app = self._approve_app(first)
        second = self._register(name='Claude again')
        client = self.env['mcp.oauth.client'].sudo().search([('client_id', '=', second)])
        self.assertEqual(client.app_id, app)
        self.assertEqual(client.app_id.state, 'approved')

    def test_pkce_and_code_replay(self):
        client_id = self._register()
        self._approve_app(client_id)
        verifier, challenge = pkce_pair()
        code = self._get_code(client_id, challenge)
        wrong = self._token(grant_type='authorization_code', code=code, client_id=client_id,
                            redirect_uri=CALLBACK, code_verifier='a' * 64)
        self.assertEqual(wrong.json()['error'], 'invalid_grant')
        # The code is now spent, even with the right verifier.
        again = self._token(grant_type='authorization_code', code=code, client_id=client_id,
                            redirect_uri=CALLBACK, code_verifier=verifier)
        self.assertEqual(again.json()['error'], 'invalid_grant')

    def test_pkce_required(self):
        client_id = self._register()
        self._approve_app(client_id)
        self.authenticate('mcp_user', 'mcp_user_pw_123')
        params = self._authorize_params(client_id, 'x')
        params.pop('code_challenge')
        response = self.url_open('/mcp-access/oauth/authorize', params=params, allow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(query_of(response.headers['Location'])['error'], 'invalid_request')

    def test_unregistered_redirect_never_redirected_to(self):
        client_id = self._register()
        self._approve_app(client_id)
        self.authenticate('mcp_user', 'mcp_user_pw_123')
        _v, challenge = pkce_pair()
        params = self._authorize_params(client_id, challenge, redirect_uri='https://evil.example/cb')
        response = self.url_open('/mcp-access/oauth/authorize', params=params, allow_redirects=False)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('Location', response.headers)

    def test_refresh_rotation_and_reuse_detection(self):
        client_id = self._register()
        self._approve_app(client_id)
        first = self._full_sign_in(client_id)
        second = self._token(grant_type='refresh_token', refresh_token=first['refresh_token'],
                             client_id=client_id).json()
        self.assertIn('access_token', second)
        self.assertNotEqual(second['refresh_token'], first['refresh_token'])
        self.assertEqual(self.rpc('ping', token=second['access_token']).status_code, 200)
        # Re-using the old refresh token ends every sign-in of this user with this app.
        reuse = self._token(grant_type='refresh_token', refresh_token=first['refresh_token'], client_id=client_id)
        self.assertEqual(reuse.json()['error'], 'invalid_grant')
        self.assertEqual(self.rpc('ping', token=second['access_token']).status_code, 401)

    def test_blocking_app_ends_sign_ins(self):
        client_id = self._register()
        app = self._approve_app(client_id)
        tokens_ = self._full_sign_in(client_id)
        app.with_user(self.mcp_admin).action_block()
        response = self.rpc('ping', token=tokens_['access_token'])
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.last_log().result, 'refused')

    def test_token_for_other_address_refused(self):
        client_id = self._register()
        self._approve_app(client_id)
        tokens_ = self._full_sign_in(client_id)
        token = self.env['mcp.oauth.token'].sudo().search([], limit=1, order='id desc')
        self.env.cr.execute('UPDATE mcp_oauth_token SET resource = %s WHERE id = %s',
                            ['https://other.example/mcp-access', token.id])
        self.env.invalidate_all()
        response = self.rpc('ping', token=tokens_['access_token'])
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.last_log().reason, 'access token was issued for another address')

    def test_user_without_mcp_access_cannot_sign_in(self):
        client_id = self._register()
        self._approve_app(client_id)
        self.authenticate('plain_user', 'plain_user_pw_123')
        _v, challenge = pkce_pair()
        page = self.url_open('/mcp-access/oauth/authorize', params=self._authorize_params(client_id, challenge))
        self.assertEqual(page.status_code, 403)
        self.assertIn('no MCP access', page.text)

    def test_cimd_client(self):
        document = {'client_id': CIMD_URL, 'client_name': 'Claude', 'redirect_uris': [CALLBACK],
                    'token_endpoint_auth_method': 'none'}
        with patch.object(oauth_utils, 'fetch_cimd', side_effect=lambda url: oauth_utils.validate_cimd(url, document)):
            client = self.env['mcp.oauth.client'].sudo()._resolve(CIMD_URL)
            self.assertEqual((client.registration, client.app_id.match_type), ('cimd', 'cimd'))
            client.app_id.action_approve()
            verifier, challenge = pkce_pair()
            code = self._get_code(CIMD_URL, challenge)
            response = self._token(grant_type='authorization_code', code=code, client_id=CIMD_URL,
                                   redirect_uri=CALLBACK, code_verifier=verifier)
            self.assertEqual(response.status_code, 200, response.text)

    def test_cimd_vendor_grouping(self):
        """Only the listed vendor hosts are grouped; anything else stays one app per URL."""
        key = oauth_utils.cimd_app_key
        self.assertEqual(key('https://chatgpt.com/oauth/x1/client.json'), 'https://chatgpt.com/oauth/')
        self.assertEqual(key(CIMD_URL), 'https://claude.ai/')
        for url in ('https://evil.example/oauth/x/client.json', 'https://chatgpt.com.evil.example/oauth/x.json',
                    'https://chatgpt.com/other/x.json'):
            with self.subTest(url=url):
                self.assertEqual(key(url), url)

    def test_cimd_legacy_connector_apps_moved_to_vendor_app(self):
        """Connectors recorded as separate apps keep their decision when moved to the vendor app."""
        App, Client = self.env['mcp.oauth.app'].sudo(), self.env['mcp.oauth.client'].sudo()

        def legacy(n, state):
            url = 'https://chatgpt.com/oauth/old%s/client.json' % n
            app = App.create({'name': 'ChatGPT', 'match_type': 'cimd', 'match_value': url, 'state': state})
            return Client.create({'client_id': url, 'name': 'ChatGPT', 'app_id': app.id, 'registration': 'cimd',
                                  'redirect_uris': '[]', 'fetched_date': fields.Datetime.now()})

        approved, pending = legacy(1, 'approved'), legacy(2, 'pending')
        approved.app_id.action_approve()
        self.assertEqual(Client._resolve(pending.client_id).app_id.state, 'approved')
        self.assertEqual(pending.app_id.match_value, 'https://chatgpt.com/oauth/')
        self.assertEqual(Client._resolve(approved.client_id).app_id, pending.app_id)
        # A blocked earlier connector wins: the vendor app starts blocked.
        pending.app_id.unlink()
        legacy(3, 'blocked')
        self.assertEqual(Client._resolve(legacy(4, 'pending').client_id).app_id.state, 'blocked')

    def test_cimd_client_preferring_private_key_jwt(self):
        """ChatGPT's document prefers private_key_jwt but also lists "none": it signs in as a public client."""
        url = 'https://chatgpt.com/oauth/abc123/client.json'
        callback = 'https://chatgpt.com/connector/oauth/abc123'
        document = {'client_id': url, 'client_name': 'ChatGPT', 'redirect_uris': [callback],
                    'token_endpoint_auth_method': 'private_key_jwt',
                    'token_endpoint_auth_methods_supported': ['none', 'private_key_jwt'],
                    'token_endpoint_auth_signing_alg': 'RS256',
                    'jwks_uri': 'https://chatgpt.com/oauth/jwks.json'}
        with patch.object(oauth_utils, 'fetch_cimd', side_effect=lambda u: oauth_utils.validate_cimd(u, document)):
            client = self.env['mcp.oauth.client'].sudo()._resolve(url)
            self.assertEqual(client.app_id.state, 'pending')
            client.app_id.action_approve()
            verifier, challenge = pkce_pair()
            code = self._get_code(url, challenge, redirect_uri=callback)
            # PKCE is still required: a wrong verifier is refused.
            bad = self._token(grant_type='authorization_code', code=code, client_id=url,
                              redirect_uri=callback, code_verifier='x' * 50)
            self.assertEqual(bad.status_code, 400, bad.text)
            code = self._get_code(url, challenge, redirect_uri=callback)
            response = self._token(grant_type='authorization_code', code=code, client_id=url,
                                   redirect_uri=callback, code_verifier=verifier)
            self.assertEqual(response.status_code, 200, response.text)
        # A second ChatGPT connector is the same, already approved AI app.
        url2 = 'https://chatgpt.com/oauth/def456/client.json'
        document2 = dict(document, client_id=url2, redirect_uris=['https://chatgpt.com/connector/oauth/def456'])
        with patch.object(oauth_utils, 'fetch_cimd', side_effect=lambda u: oauth_utils.validate_cimd(u, document2)):
            client2 = self.env['mcp.oauth.client'].sudo()._resolve(url2)
        self.assertEqual(client2.app_id, client.app_id)
        self.assertEqual((client2.app_id.match_value, client2.app_id.state),
                         ('https://chatgpt.com/oauth/', 'approved'))
        # A client that supports only confidential methods is still refused.
        with self.assertRaises(OAuthError):
            oauth_utils.validate_cimd(url, dict(document, token_endpoint_auth_methods_supported=['private_key_jwt']))
        with self.assertRaises(OAuthError):
            oauth_utils.validate_cimd(url, {k: v for k, v in document.items()
                                            if k != 'token_endpoint_auth_methods_supported'})

    def test_https_behind_proxy_without_forwarded_host(self):
        """Cloudflare Tunnel sends X-Forwarded-Proto but no X-Forwarded-Host: addresses must still be https."""
        from odoo.tools import config
        url = '/.well-known/oauth-protected-resource/mcp-access'
        headers = {'X-Forwarded-Proto': 'https'}
        with patch.dict(config._runtime_options, {'proxy_mode': False}):
            data = self.url_open(url, headers=headers).json()
        self.assertTrue(data['resource'].startswith('http://'), 'header ignored without proxy_mode')
        with patch.dict(config._runtime_options, {'proxy_mode': True}):
            data = self.url_open(url, headers=headers).json()
            self.assertTrue(data['resource'].startswith('https://'), data)
            self.assertTrue(all(u.startswith('https://') for u in data['authorization_servers']))
            meta = self.url_open('/.well-known/oauth-authorization-server/mcp-access', headers=headers).json()
            self.assertTrue(meta['token_endpoint'].startswith('https://'), meta)

    def test_cimd_validation_and_ssrf_guard(self):
        with self.assertRaises(OAuthError):
            oauth_utils.validate_cimd(CIMD_URL, {'client_id': 'https://other.example/x.json',
                                                 'redirect_uris': [CALLBACK]})
        with self.assertRaises(OAuthError):
            oauth_utils.validate_cimd(CIMD_URL, {'client_id': CIMD_URL, 'redirect_uris': ['http://evil.example/cb']})
        for url in ('https://127.0.0.1/client.json', 'https://10.0.0.5/client.json', 'https://localhost/c.json'):
            with self.assertRaises(OAuthError):
                oauth_utils.fetch_cimd(url)
        self.assertFalse(oauth_utils.is_cimd_client_id('http://example.com/c.json'))

    def test_dcr_validation(self):
        for uris in ([], ['http://evil.example/cb'], [CALLBACK, 'https://chatgpt.com/cb']):
            response = self.url_open('/mcp-access/oauth/register', method='POST',
                                     data=json.dumps({'redirect_uris': uris}),
                                     headers={'Content-Type': 'application/json'})
            self.assertEqual(response.status_code, 400, uris)
        # Loopback callbacks on any port belong to one app.
        self._register(['http://127.0.0.1:33418/callback'], name='Claude Code')
        self._register(['http://localhost:51234/callback'], name='Cursor')
        apps = self.env['mcp.oauth.app'].sudo().search([('match_value', '=', 'http://localhost')])
        self.assertEqual(len(apps), 1)
        self.assertTrue(oauth_utils.redirect_matches('http://127.0.0.1:1/callback', 'http://127.0.0.1:9/callback'))
        self.assertFalse(oauth_utils.redirect_matches(CALLBACK, CALLBACK + '/x'))
