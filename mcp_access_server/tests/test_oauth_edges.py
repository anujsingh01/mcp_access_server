"""OAuth edge cases: every parameter and branch of the sign-in flow.

The happy paths live in test_oauth.py; here each refusal is checked on its
own, with the exact error, whether it redirects, and what is logged.
The network is never used: metadata document fetches are mocked.
"""
import json
import socket
from datetime import timedelta
from itertools import count
from unittest.mock import MagicMock, patch

import requests

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged
from odoo.tools import config

from ..controllers import common as ctrl_common
from ..controllers.oauth import DCR_PER_IP_PER_MINUTE
from ..models.mcp_config import (ACCESS_TOKEN_LIFETIME_MINUTES, CODE_LIFETIME_MINUTES,
                                 REFRESH_TOKEN_LIFETIME_DAYS)
from ..models.mcp_oauth import CIMD_REFRESH_HOURS
from ..server import oauth_utils, tokens
from ..server.oauth_utils import OAuthError
from .common import McpHttpCase, csrf_from, pkce_pair, query_of

AUTHORIZE = '/mcp-access/oauth/authorize'
TOKEN = '/mcp-access/oauth/token'
REGISTER = '/mcp-access/oauth/register'
CALLBACK = 'https://edge-app.example/cb'
CIMD_URL = 'https://cimd-app.example/oauth/client.json'
_ip_counter = count(1)


def _fresh_ip():
    n = next(_ip_counter)
    return '198.51.100.%d' % (n % 250 + 1) if n < 250 else '203.0.%d.%d' % (n // 250, n % 250 + 1)


def _addrinfo(*ips):
    def fake(host, port, *args, **kwargs):
        return [(socket.AF_INET6 if ':' in ip else socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, port))
                for ip in ips]
    return fake


def _http_response(status=200, body=b''):
    response = MagicMock()
    response.status_code = status
    response.raw.read.return_value = body
    return response


@tagged('post_install', '-at_install', 'mcp_access')
class TestOAuthEdges(McpHttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mcp_user2 = new_test_user(cls.env, login='mcp_user2', password='mcp_user2_pw_123',
                                      groups='base.group_user,mcp_access_server.group_mcp_user')
        cls.test_group.write({'user_ids': [(4, cls.mcp_user2.id)]})
        cls.app_seq = count(1)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    @property
    def resource(self):
        return self.base_url() + '/mcp-access'

    def _client(self, redirect_uris=(CALLBACK,), state='approved', name=None, app=None, client_id=None):
        n = next(self.app_seq)
        if not app:
            app = self.env['mcp.oauth.app'].sudo().create({
                'name': name or 'Edge app %s' % n, 'match_type': 'redirect',
                'match_value': 'https://edge-%s.example' % n, 'state': state})
        return self.env['mcp.oauth.client'].sudo().create({
            'client_id': client_id or 'mcp-edge-%s' % n, 'name': app.name, 'app_id': app.id,
            'registration': 'dcr', 'redirect_uris': json.dumps(list(redirect_uris))})

    def _params(self, client, challenge, **over):
        params = {'response_type': 'code', 'client_id': client.client_id, 'redirect_uri': CALLBACK,
                  'code_challenge': challenge, 'code_challenge_method': 'S256', 'state': 'st-9',
                  'scope': 'mcp', 'resource': self.resource}
        params.update(over)
        return {k: v for k, v in params.items() if v is not None}

    def _get(self, params, headers=None):
        return self.url_open(AUTHORIZE, params=params, allow_redirects=False, headers=headers)

    def _post(self, params, decision='allow', csrf=True, headers=None):
        data = dict(params)
        if decision is not None:
            data['decision'] = decision
        if csrf is True:
            page = self._get(params, headers=headers)
            self.assertEqual(page.status_code, 200, page.text[:300])
            data['csrf_token'] = csrf_from(page.text)
        elif csrf:
            data['csrf_token'] = csrf
        return self.url_open(AUTHORIZE, method='POST', data=data, allow_redirects=False, headers=headers)

    def _login(self, login='mcp_user'):
        self.authenticate(login, login + '_pw_123')

    def _assert_error_page(self, response, text=None):
        self.assertEqual(response.status_code, 403, response.text[:300])
        self.assertNotIn('Location', response.headers)
        self.assertEqual(response.headers.get('X-Frame-Options'), 'DENY')
        if text:
            self.assertIn(text, response.text)

    def _assert_redirect_error(self, response, error, state='st-9', base=CALLBACK):
        self.assertEqual(response.status_code, 302, response.text[:300])
        location = response.headers['Location']
        self.assertTrue(location.startswith(base + '?'), location)
        query = query_of(location)
        self.assertEqual(query.get('error'), error, location)
        self.assertEqual(query['iss'], self.resource)
        self.assertNotIn('code', query)
        if state:
            self.assertEqual(query['state'], state)
        else:
            self.assertNotIn('state', query)
        return query

    def _code(self, client, user=None, redirect_uri=CALLBACK, resource=None):
        verifier, challenge = pkce_pair()
        code = self.env['mcp.oauth.code'].sudo()._issue(client, user or self.mcp_user, redirect_uri, challenge,
                                                        resource or self.resource, 'mcp')
        return code, verifier

    def _token(self, **form):
        return self.url_open(TOKEN, method='POST', data=form)

    def _exchange(self, client, code, verifier, **over):
        form = {'grant_type': 'authorization_code', 'code': code, 'client_id': client.client_id,
                'redirect_uri': CALLBACK, 'code_verifier': verifier, 'resource': self.resource}
        form.update(over)
        return self._token(**{k: v for k, v in form.items() if v is not None})

    def _sign_in(self, client, user=None):
        code, verifier = self._code(client, user)
        response = self._exchange(client, code, verifier)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _token_row(self, access_token):
        return self.env['mcp.oauth.token'].sudo().search(
            [('access_index', '=', tokens.secret_index(access_token))])

    def _dcr(self, payload=None, raw=None, ip=None):
        data = raw if raw is not None else json.dumps(payload)
        with patch.object(ctrl_common, 'client_ip', return_value=ip or _fresh_ip()):
            return self.url_open(REGISTER, method='POST', data=data,
                                 headers={'Content-Type': 'application/json'})

    def _log(self):
        self.env.invalidate_all()
        return self.last_log()

    # ------------------------------------------------------------------
    # Metadata documents
    # ------------------------------------------------------------------
    def test_metadata_all_paths_and_content(self):
        base = self.base_url()
        documents = [self.url_open(path) for path in (
            '/.well-known/oauth-authorization-server/mcp-access',
            '/mcp-access/.well-known/oauth-authorization-server',
            '/.well-known/oauth-authorization-server')]
        for response in documents:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), documents[0].json())
        meta = documents[0].json()
        self.assertEqual(meta['issuer'], base + '/mcp-access')
        self.assertEqual(meta['authorization_endpoint'], base + AUTHORIZE)
        self.assertEqual(meta['token_endpoint'], base + TOKEN)
        self.assertEqual(meta['registration_endpoint'], base + REGISTER)
        self.assertEqual(meta['response_types_supported'], ['code'])
        self.assertEqual(set(meta['grant_types_supported']), {'authorization_code', 'refresh_token'})
        self.assertEqual(meta['code_challenge_methods_supported'], ['S256'])
        self.assertEqual(meta['token_endpoint_auth_methods_supported'], ['none'])
        self.assertEqual(meta['scopes_supported'], ['mcp'])
        for path in ('/.well-known/oauth-protected-resource/mcp-access', '/.well-known/oauth-protected-resource'):
            prm = self.url_open(path).json()
            self.assertEqual(prm['resource'], base + '/mcp-access')
            self.assertEqual(prm['authorization_servers'], [meta['issuer']])
            self.assertEqual(prm['bearer_methods_supported'], ['header'])
            self.assertEqual(prm['scopes_supported'], ['mcp'])

    def test_metadata_forwarded_proto_variants(self):
        prm_path = '/.well-known/oauth-protected-resource/mcp-access'
        as_path = '/.well-known/oauth-authorization-server/mcp-access'
        with patch.dict(config._runtime_options, {'proxy_mode': True}):
            for header, scheme in (('https', 'https'), ('HTTPS', 'https'), ('https, http', 'https'),
                                   ('http', 'http'), (None, 'http')):
                headers = {'X-Forwarded-Proto': header} if header else {}
                prm = self.url_open(prm_path, headers=headers).json()
                meta = self.url_open(as_path, headers=headers).json()
                for url in [prm['resource'], meta['issuer'], meta['authorization_endpoint'],
                            meta['token_endpoint'], meta['registration_endpoint']] + prm['authorization_servers']:
                    self.assertTrue(url.startswith(scheme + '://'), (header, url))

    def test_authorize_behind_https_proxy(self):
        client = self._client()
        self._login()
        _v, challenge = pkce_pair()
        https_resource = 'https://' + self.resource[len('http://'):]
        headers = {'X-Forwarded-Proto': 'https'}
        with patch.dict(config._runtime_options, {'proxy_mode': True}):
            # The client was told the https address, so it asks for that resource.
            response = self._post(self._params(client, challenge, resource=https_resource), headers=headers)
            self.assertEqual(response.status_code, 302, response.text[:300])
            query = query_of(response.headers['Location'])
            self.assertEqual(query['iss'], https_resource)
            self.assertIn('code', query)
            # The plain-http resource is another address behind the proxy.
            response = self._get(self._params(client, challenge), headers=headers)
            self.assertEqual(query_of(response.headers['Location'])['error'], 'invalid_target')

    def test_oauth_switched_off(self):
        client = self._client()
        access = self._sign_in(client)['access_token']
        self.env['mcp.config'].set_setting('oauth_enabled', False)
        prm = self.url_open('/.well-known/oauth-protected-resource/mcp-access')
        self.assertEqual(prm.status_code, 200)
        self.assertNotIn('authorization_servers', prm.json())
        for path in ('/.well-known/oauth-authorization-server/mcp-access',
                     '/mcp-access/.well-known/oauth-authorization-server',
                     '/.well-known/oauth-authorization-server'):
            self.assertEqual(self.url_open(path).status_code, 404, path)
        _v, challenge = pkce_pair()
        self._login()
        self.assertEqual(self._get(self._params(client, challenge)).status_code, 404)
        self.assertEqual(self._dcr({'redirect_uris': [CALLBACK]}).status_code, 404)
        code, verifier = self._code(client)
        self.assertEqual(self._exchange(client, code, verifier).status_code, 404)
        response = self.rpc('ping', token=access)
        self.assertEqual(response.status_code, 401)
        self.assertIn('error="invalid_token"', response.headers['WWW-Authenticate'])
        self.assertEqual(self._log().reason, 'OAuth sign-in is switched off')
        # Switched back on, the same sign-in works again.
        self.env['mcp.config'].set_setting('oauth_enabled', True)
        self.assertEqual(self.rpc('ping', token=access).status_code, 200)

    def test_server_disabled_hides_all_metadata(self):
        self.env['mcp.config'].set_setting('enabled', False)
        for path in ('/.well-known/oauth-protected-resource/mcp-access',
                     '/.well-known/oauth-authorization-server/mcp-access'):
            self.assertEqual(self.url_open(path).status_code, 404, path)
        self.assertEqual(self._dcr({'redirect_uris': [CALLBACK]}).status_code, 404)

    # ------------------------------------------------------------------
    # 401 from /mcp-access
    # ------------------------------------------------------------------
    def test_401_challenges(self):
        client = self._client()
        access = self._sign_in(client)['access_token']
        metadata = 'resource_metadata="%s/.well-known/oauth-protected-resource/mcp-access"' % self.base_url()
        # Scheme is case-insensitive.
        self.assertEqual(self.post({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
                                   headers={'Authorization': 'bearer ' + access}).status_code, 200)
        cases = [
            ({'Authorization': 'Basic ' + access}, 'no bearer token', False),
            ({'Authorization': 'Bearer '}, 'no bearer token', False),
            ({'Authorization': 'Bearer mcpo_doesnotexist0000000000'}, 'unknown access token', True),
            ({'Authorization': 'Bearer somethingelse'}, 'unknown token type', True),
        ]
        for headers, reason, invalid in cases:
            response = self.post({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, headers=headers)
            self.assertEqual(response.status_code, 401, headers)
            challenge = response.headers['WWW-Authenticate']
            self.assertTrue(challenge.startswith('Bearer '), challenge)
            self.assertIn(metadata, challenge)
            self.assertIn('scope="mcp"', challenge)
            self.assertEqual('error="invalid_token"' in challenge, invalid, headers)
            self.assertEqual(self._log().reason, reason)
        row = self._token_row(access)
        row.write({'access_expires': fields.Datetime.now() - timedelta(seconds=1)})
        response = self.rpc('ping', token=access)
        self.assertEqual(response.status_code, 401)
        self.assertIn('error="invalid_token"', response.headers['WWW-Authenticate'])
        self.assertEqual(self._log().reason, 'access token expired')
        row.write({'access_expires': fields.Datetime.now() + timedelta(minutes=5)})
        self.assertEqual(self.rpc('ping', token=access).status_code, 200)
        row._revoke()
        response = self.rpc('ping', token=access)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self._log().reason, 'sign-in revoked')

    # ------------------------------------------------------------------
    # /authorize: errors that must not redirect
    # ------------------------------------------------------------------
    def test_authorize_client_errors_never_redirect(self):
        self._login()
        _v, challenge = pkce_pair()
        base = {'response_type': 'code', 'redirect_uri': CALLBACK, 'code_challenge': challenge,
                'code_challenge_method': 'S256', 'state': 'st-9'}
        for client_id in (None, '', 'mcp-dcr-unknown', 'x' * 513):
            params = dict(base, client_id=client_id) if client_id is not None else base
            self._assert_error_page(self._get(params), 'could not be identified')
        with patch.object(oauth_utils, 'fetch_cimd',
                          side_effect=OAuthError('invalid_client', 'Cannot fetch client metadata')):
            response = self._get(dict(base, client_id=CIMD_URL))
        self._assert_error_page(response, 'Cannot fetch client metadata')
        self.assertFalse(self.env['mcp.oauth.client'].sudo().search([('client_id', '=', CIMD_URL)]))

    def test_authorize_redirect_uri_rules(self):
        self._login()
        _v, challenge = pkce_pair()
        one = self._client()
        # Absent with exactly one registered address: that address is used.
        response = self._post(self._params(one, challenge, redirect_uri=None))
        self.assertEqual(response.status_code, 302, response.text[:300])
        self.assertTrue(response.headers['Location'].startswith(CALLBACK + '?'))
        self.assertIn('code', query_of(response.headers['Location']))
        # Absent with several: refused without redirect.
        two = self._client(redirect_uris=(CALLBACK, CALLBACK + '2'))
        self._assert_error_page(self._get(self._params(two, challenge, redirect_uri=None)), 'not registered')
        # Exact match only (no prefix, no other scheme or host, no extra query).
        for uri in (CALLBACK + '/x', CALLBACK + '?a=1', 'http://edge-app.example/cb', 'https://EDGE-app.example.evil/cb',
                    'https://edge-app.example/c', 'javascript:alert(1)'):
            self._assert_error_page(self._get(self._params(one, challenge, redirect_uri=uri)), 'not registered')
        # Loopback: any port, same path.
        loop = self._client(redirect_uris=('http://127.0.0.1:33418/callback',))
        response = self._post(self._params(loop, challenge, redirect_uri='http://127.0.0.1:5555/callback'))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].startswith('http://127.0.0.1:5555/callback?'))
        for uri in ('http://127.0.0.1:5555/other', 'http://localhost:5555/callback', 'https://127.0.0.1/callback'):
            self._assert_error_page(self._get(self._params(loop, challenge, redirect_uri=uri)), 'not registered')
        # A registered address with a query keeps it.
        with_query = self._client(redirect_uris=(CALLBACK + '?tenant=a',))
        response = self._get(self._params(with_query, challenge, redirect_uri=CALLBACK + '?tenant=a',
                                          response_type='token'))
        query = query_of(response.headers['Location'])
        self.assertEqual((query['tenant'], query['error']), ('a', 'unsupported_response_type'))

    # ------------------------------------------------------------------
    # /authorize: errors sent back to the app
    # ------------------------------------------------------------------
    def test_authorize_errors_redirect_with_state_and_iss(self):
        client = self._client()
        self._login()
        _v, challenge = pkce_pair()
        cases = [
            ({'response_type': 'token'}, 'unsupported_response_type'),
            ({'response_type': 'code id_token'}, 'unsupported_response_type'),
            ({'code_challenge_method': 'plain'}, 'invalid_request'),
            ({'code_challenge_method': None}, 'invalid_request'),
            ({'code_challenge_method': 's256'}, 'invalid_request'),
            ({'code_challenge': None}, 'invalid_request'),
            ({'code_challenge': challenge[:42]}, 'invalid_request'),
            ({'code_challenge': challenge + 'A'}, 'invalid_request'),
            ({'code_challenge': challenge[:42] + '='}, 'invalid_request'),
            ({'code_challenge': challenge[:42] + '+'}, 'invalid_request'),
            ({'resource': 'https://other.example/mcp-access'}, 'invalid_target'),
            ({'resource': self.base_url() + '/mcp-access/other'}, 'invalid_target'),
            ({'resource': self.base_url()}, 'invalid_target'),
            ({'scope': 'admin'}, 'invalid_scope'),
            ({'scope': 'mcp offline_access'}, 'invalid_scope'),
        ]
        codes_before = self.env['mcp.oauth.code'].sudo().search_count([])
        for over, error in cases:
            with self.subTest(over=over):
                self._assert_redirect_error(self._get(self._params(client, challenge, **over)), error)
        # Without state, no state is sent back.
        self._assert_redirect_error(self._get(self._params(client, challenge, state=None, scope='x')),
                                    'invalid_scope', state=None)
        # These errors are reported even before the user signs in.
        self.logout()
        self._assert_redirect_error(self._get(self._params(client, challenge, code_challenge_method='plain')),
                                    'invalid_request')
        self.assertEqual(self.env['mcp.oauth.code'].sudo().search_count([]), codes_before)

    def test_authorize_missing_response_type_is_invalid_request(self):
        """RFC 6749 4.1.2.1: a missing required parameter is invalid_request."""
        client = self._client()
        self._login()
        _v, challenge = pkce_pair()
        self._assert_redirect_error(self._get(self._params(client, challenge, response_type=None)),
                                    'invalid_request')

    def test_authorize_resource_and_scope_defaults(self):
        client = self._client()
        self._login()
        _v, challenge = pkce_pair()
        Code = self.env['mcp.oauth.code'].sudo()
        for over in ({'resource': self.resource + '/'}, {'resource': None, 'scope': None}, {'scope': 'mcp mcp'},
                     {'scope': ''}):
            with self.subTest(over=over):
                response = self._post(self._params(client, challenge, **over))
                self.assertEqual(response.status_code, 302, response.text[:300])
                self.assertIn('code', query_of(response.headers['Location']))
                code = Code.search([], order='id desc', limit=1)
                self.assertEqual(code.resource, self.resource)
                self.assertIn(code.scope, ('mcp', 'mcp mcp'))
                self.assertEqual(code.code_challenge, challenge)
                self.assertEqual(code.user_id, self.mcp_user)

    # ------------------------------------------------------------------
    # /authorize: the user
    # ------------------------------------------------------------------
    def test_authorize_not_logged_in_redirects_to_login(self):
        client = self._client(state='pending')
        _v, challenge = pkce_pair()
        logs_before = self.env['mcp.request.log'].sudo().search_count([])
        response = self._get(self._params(client, challenge))
        self.assertEqual(response.status_code, 302)
        location = response.headers['Location']
        self.assertIn('/web/login?', location)
        back = query_of(location)['redirect']
        self.assertTrue(back.startswith(AUTHORIZE + '?'), back)
        self.assertEqual(query_of(back)['client_id'], client.client_id)
        self.assertEqual(query_of(back)['code_challenge'], challenge)
        self.assertEqual(query_of(back)['state'], 'st-9')
        # Nothing is recorded for an anonymous visitor.
        self.env.invalidate_all()
        self.assertFalse(client.app_id.access_request_ids)
        self.assertEqual(self.env['mcp.request.log'].sudo().search_count([]), logs_before)

    def test_authorize_portal_user_refused(self):
        portal = new_test_user(self.env, login='portal_edge', password='portal_edge_pw_123',
                               groups='base.group_portal')
        self.test_group.write({'user_ids': [(4, portal.id)]})
        client = self._client()
        self._login('portal_edge')
        _v, challenge = pkce_pair()
        self._assert_error_page(self._get(self._params(client, challenge)), 'no MCP access')
        log = self._log()
        self.assertEqual((log.rpc_method, log.result, log.user_id, log.reason),
                         ('oauth/authorize', 'refused', portal, 'user is in no MCP access group'))
        # Even a token obtained some other way is not usable by a portal user.
        token = self.make_key(portal)
        response = self.rpc('ping', token=token)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self._log().reason, 'user is not an active internal user')

    def test_authorize_app_restricted_by_group(self):
        client = self._client(name='Restricted app')
        other = self._client().app_id
        self.test_group.app_ids = [(6, 0, other.ids)]
        self._login()
        _v, challenge = pkce_pair()
        self._assert_error_page(self._get(self._params(client, challenge)), 'does not include Restricted app')
        self.assertEqual(self._log().reason, 'no access group of this user allows Restricted app')
        self.test_group.app_ids = [(4, client.app_id.id)]
        self.assertEqual(self._get(self._params(client, challenge)).status_code, 200)

    def test_deny_and_missing_decision(self):
        client = self._client()
        self._login()
        _v, challenge = pkce_pair()
        Code = self.env['mcp.oauth.code'].sudo()
        before = Code.search_count([])
        for decision in ('deny', None, 'ALLOW', 'yes'):
            with self.subTest(decision=decision):
                self._assert_redirect_error(self._post(self._params(client, challenge), decision=decision),
                                            'access_denied')
                log = self._log()
                self.assertEqual((log.result, log.reason, log.user_id), ('refused', 'user denied access', self.mcp_user))
        self.assertEqual(Code.search_count([]), before)

    def test_consent_post_csrf(self):
        client = self._client()
        self._login()
        _v, challenge = pkce_pair()
        Code = self.env['mcp.oauth.code'].sudo()
        before = Code.search_count([])
        for csrf in (False, 'deadbeef' * 5 + 'o1234567890'):
            response = self._post(self._params(client, challenge), csrf=csrf)
            self.assertEqual(response.status_code, 400, response.text[:300])
            self.assertNotIn('Location', response.headers)
        # A valid token from another session is refused too.
        self._login('mcp_user2')
        other_csrf = csrf_from(self._get(self._params(client, challenge)).text)
        self._login()
        self.assertEqual(self._post(self._params(client, challenge), csrf=other_csrf).status_code, 400)
        self.assertEqual(Code.search_count([]), before)

    def test_consent_page_content(self):
        client = self._client(name='<script>alert("x")</script>Evil')
        self._login()
        _v, challenge = pkce_pair()
        page = self._get(self._params(client, challenge))
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('<script>alert', page.text)
        self.assertIn('&lt;script&gt;', page.text)
        self.assertEqual(page.headers.get('X-Frame-Options'), 'DENY')
        self.assertIn("frame-ancestors 'none'", page.headers.get('Content-Security-Policy', ''))
        self.assertIn('no-store', page.headers.get('Cache-Control', ''))
        for name in ('client_id', 'redirect_uri', 'response_type', 'code_challenge', 'code_challenge_method',
                     'state', 'scope', 'resource'):
            self.assertIn('name="%s"' % name, page.text)
        self.assertIn(self.mcp_user.name, page.text)

    # ------------------------------------------------------------------
    # Pending / blocked apps and the "Asked by" lines
    # ------------------------------------------------------------------
    def test_pending_and_blocked_app_pages_and_request_lines(self):
        pending = self._client(state='pending', name='Pending app')
        blocked = self._client(state='blocked', name='Blocked app')
        Request = self.env['mcp.oauth.app.request'].sudo()
        _v, challenge = pkce_pair()
        self._login()
        page = self._get(self._params(pending, challenge))
        self._assert_error_page(page, 'Waiting for approval')
        log = self._log()
        self.assertEqual((log.result, log.http_status, log.app_name, log.reason),
                         ('refused', 403, 'Pending app', 'AI app waiting for approval'))
        page = self._get(self._params(blocked, challenge))
        self._assert_error_page(page, 'AI app blocked')
        self.assertEqual(self._log().reason, 'AI app blocked')
        # Consent POST on a pending app issues no code either.
        csrf = csrf_from(self._get(self._params(self._client(), challenge)).text)
        page = self.url_open(AUTHORIZE, method='POST', allow_redirects=False,
                             data=dict(self._params(pending, challenge), decision='allow', csrf_token=csrf))
        self.assertEqual(page.status_code, 403)
        self.assertFalse(self.env['mcp.oauth.code'].sudo().search([('client_id', '=', pending.id)]))
        self.env.invalidate_all()
        line = Request.search([('app_id', '=', pending.app_id.id)])
        self.assertEqual((line.user_id, line.attempts), (self.mcp_user, 2))
        self.assertEqual(Request.search([('app_id', '=', blocked.app_id.id)]).user_id, self.mcp_user)
        # Repeated attempts update the same line: first stays, last moves on.
        old = fields.Datetime.now() - timedelta(days=3)
        self.env.cr.execute('UPDATE mcp_oauth_app_request SET first_request = %s, last_request = %s WHERE id = %s',
                            [old, old, line.id])
        self.env.invalidate_all()
        self._get(self._params(pending, challenge))
        self.env.invalidate_all()
        self.assertEqual(line.first_request, old)
        self.assertGreater(line.last_request, old)
        self.assertEqual(line.attempts, 3)
        # One line per user.
        self._login('plain_user')
        self._get(self._params(pending, challenge))
        self._get(self._params(pending, challenge))
        self.env.invalidate_all()
        lines = Request.search([('app_id', '=', pending.app_id.id)])
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines.filtered(lambda r: r.user_id == self.plain_user).attempts, 2)
        self.assertEqual(pending.app_id.access_request_count, 2)
        self.assertEqual(lines[0].app_state, 'pending')
        # Approving keeps the lines; the user can now continue.
        pending.app_id.with_user(self.mcp_admin).action_approve()
        self._login()
        self.assertEqual(self._get(self._params(pending, challenge)).status_code, 200)

    def test_request_lines_access_rights(self):
        client = self._client(state='pending')
        self.env['mcp.oauth.app.request']._note(client.app_id, self.mcp_user)
        line = self.env['mcp.oauth.app.request'].search([('app_id', '=', client.app_id.id)])
        self.assertEqual(line.with_user(self.mcp_admin).user_id, self.mcp_user)
        with self.assertRaises(AccessError):
            line.with_user(self.mcp_user).read(['user_id'])
        with self.assertRaises(AccessError):
            self.env['mcp.oauth.app.request'].with_user(self.mcp_admin).create(
                {'app_id': client.app_id.id, 'user_id': self.mcp_admin.id})
        with self.assertRaises(AccessError):
            line.with_user(self.mcp_admin).write({'attempts': 99})

    # ------------------------------------------------------------------
    # App approve / block buttons
    # ------------------------------------------------------------------
    def test_app_buttons_and_access_rights(self):
        client = self._client(state='pending')
        app = client.app_id
        for user in (self.mcp_user, self.plain_user):
            for method in ('action_approve', 'action_block'):
                with self.assertRaises(AccessError):
                    getattr(app.with_user(user), method)()
            with self.assertRaises(AccessError):
                app.with_user(user).read(['name'])
        app.with_user(self.mcp_admin).action_approve()
        self.assertEqual((app.state, app.approved_by_id), ('approved', self.mcp_admin))
        self.assertTrue(app.approved_date)
        # Block ends sign-ins of every registration of the app.
        second = self._client(app=app)
        first_tokens = self._sign_in(client)
        second_tokens = self._sign_in(second, self.mcp_user2)
        app.with_user(self.mcp_admin).action_block()
        self.assertEqual(app.state, 'blocked')
        for data in (first_tokens, second_tokens):
            self.assertTrue(self._token_row(data['access_token']).revoked_date)
            self.assertEqual(self.rpc('ping', token=data['access_token']).status_code, 401)
        response = self._token(grant_type='refresh_token', refresh_token=first_tokens['refresh_token'],
                               client_id=client.client_id)
        self.assertEqual(response.json()['error'], 'unauthorized_client')
        # Approving again does not bring old sign-ins back.
        app.with_user(self.mcp_admin).action_approve()
        self.assertEqual(self.rpc('ping', token=first_tokens['access_token']).status_code, 401)
        response = self._token(grant_type='refresh_token', refresh_token=first_tokens['refresh_token'],
                               client_id=client.client_id)
        self.assertEqual(response.json()['error'], 'invalid_grant')

    # ------------------------------------------------------------------
    # /token: authorization_code
    # ------------------------------------------------------------------
    def test_token_client_errors_logged(self):
        for form, description in (({'grant_type': 'authorization_code'}, 'Missing or invalid client_id'),
                                  ({'grant_type': 'authorization_code', 'client_id': 'nope'}, 'Unknown client_id'),
                                  ({'grant_type': 'authorization_code', 'client_id': 'y' * 600},
                                   'Missing or invalid client_id')):
            response = self._token(**form)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json(), {'error': 'invalid_client', 'error_description': description})
            log = self._log()
            self.assertEqual((log.rpc_method, log.auth_method, log.result, log.http_status),
                             ('oauth/token', 'oauth', 'refused', 401))
            self.assertEqual(log.reason, 'invalid_client: ' + description)
            self.assertFalse(log.app_name)
            self.assertNotIn('y' * 50, log.arguments)
        pending = self._client(state='pending', name='Pending token app')
        response = self._token(grant_type='authorization_code', client_id=pending.client_id, code='mcpc_secret')
        self.assertEqual((response.status_code, response.json()['error']), (400, 'unauthorized_client'))
        log = self._log()
        self.assertEqual(log.app_name, 'Pending token app')
        self.assertNotIn('mcpc_secret', log.arguments)

    def test_token_unsupported_grant_type(self):
        client = self._client()
        for grant in ('password', 'client_credentials', 'implicit', 'urn:ietf:params:oauth:grant-type:jwt-bearer'):
            response = self._token(grant_type=grant, client_id=client.client_id)
            self.assertEqual((response.status_code, response.json()['error']), (400, 'unsupported_grant_type'))
            log = self._log()
            self.assertEqual((log.result, log.reason), ('refused', 'unsupported_grant_type'))
            self.assertEqual(json.loads(log.arguments)['grant_type'], grant)

    def test_token_missing_grant_type_is_invalid_request(self):
        """RFC 6749 5.2: a missing required parameter is invalid_request."""
        client = self._client()
        response = self._token(client_id=client.client_id, code='x')
        self.assertEqual((response.status_code, response.json()['error']), (400, 'invalid_request'))

    def test_token_code_errors_each_logged(self):
        client = self._client(name='Token edge app')
        other = self._client()
        cases = []
        # (description, code factory, override form, expected error, expected description)
        code, verifier = self._code(client)
        cases.append(('unknown code', 'mcpc_unknowncode123456789', verifier, {}, 'invalid_grant',
                      'Unknown authorization code'))
        cases.append(('empty code', '', verifier, {}, 'invalid_grant', 'Unknown authorization code'))
        code, verifier = self._code(other)
        cases.append(('code of another client', code, verifier, {}, 'invalid_grant', 'Unknown authorization code'))
        code, verifier = self._code(client)
        self.env['mcp.oauth.code'].sudo().search([('code_index', '=', tokens.secret_index(code))]).write(
            {'expires': fields.Datetime.now() - timedelta(minutes=20)})
        cases.append(('expired', code, verifier, {}, 'invalid_grant', 'Authorization code expired'))
        code, verifier = self._code(client)
        cases.append(('redirect mismatch', code, verifier, {'redirect_uri': CALLBACK + '/x'}, 'invalid_grant',
                      'redirect_uri does not match'))
        code, verifier = self._code(client)
        cases.append(('wrong verifier', code, 'a' * 64, {}, 'invalid_grant', 'PKCE verification failed'))
        code, verifier = self._code(client)
        cases.append(('no verifier', code, None, {}, 'invalid_grant', 'PKCE verification failed'))
        # A verifier that hashes to the challenge but is too short is still refused.
        short = 'abc'
        short_code = self.env['mcp.oauth.code'].sudo()._issue(client, self.mcp_user, CALLBACK,
                                                              tokens.pkce_s256(short), self.resource, 'mcp')
        cases.append(('short verifier', short_code, short, {}, 'invalid_grant', 'PKCE verification failed'))
        code, verifier = self._code(client)
        cases.append(('resource mismatch', code, verifier, {'resource': 'https://other.example/mcp-access'},
                      'invalid_target', 'Unknown resource'))
        for label, code, verifier, over, error, description in cases:
            with self.subTest(label):
                response = self._exchange(client, code, verifier, **over)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json(), {'error': error, 'error_description': description})
                self.assertIn('no-store', response.headers.get('Cache-Control', ''))
                log = self._log()
                self.assertEqual((log.rpc_method, log.result, log.http_status, log.app_name),
                                 ('oauth/token', 'refused', 400, 'Token edge app'))
                self.assertEqual(log.reason, '%s: %s' % (error, description))
                arguments = json.loads(log.arguments)
                self.assertEqual(arguments['grant_type'], 'authorization_code')
                self.assertEqual(arguments['params'], sorted(arguments['params']))
                self.assertIn('client_id', arguments['params'])
                for secret in (code, verifier):
                    if secret and len(secret) > 3:
                        self.assertNotIn(secret, log.arguments)
                        self.assertNotIn(secret, log.reason)
        # Every refused code is spent: even the right verifier no longer works.
        response = self._exchange(client, cases[5][1], cases[5][2])  # the wrong-verifier code
        self.assertEqual(response.json()['error'], 'invalid_grant')

    def test_token_accepts_resource_variants_and_no_redirect_uri(self):
        client = self._client()
        for over in ({'resource': self.resource + '/'}, {'resource': None}, {'redirect_uri': None}):
            with self.subTest(over=over):
                code, verifier = self._code(client)
                response = self._exchange(client, code, verifier, **over)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(self._token_row(response.json()['access_token']).resource, self.resource)

    def test_code_replay_revokes_issued_tokens(self):
        client = self._client()
        code, verifier = self._code(client)
        first = self._exchange(client, code, verifier).json()
        self.assertEqual(self.rpc('ping', token=first['access_token']).status_code, 200)
        replay = self._exchange(client, code, verifier)
        self.assertEqual(replay.json(), {'error': 'invalid_grant', 'error_description': 'Authorization code already used'})
        self.assertEqual(self.rpc('ping', token=first['access_token']).status_code, 401)
        response = self._token(grant_type='refresh_token', refresh_token=first['refresh_token'],
                               client_id=client.client_id)
        self.assertEqual(response.json()['error'], 'invalid_grant')

    def test_token_user_changes_between_authorize_and_token(self):
        client = self._client()
        # User removed from all groups.
        code, verifier = self._code(client)
        self.test_group.write({'user_ids': [(3, self.mcp_user.id)]})
        response = self._exchange(client, code, verifier)
        self.assertEqual(response.json(), {'error': 'invalid_grant', 'error_description': 'User has no MCP access'})
        self.test_group.write({'user_ids': [(4, self.mcp_user.id)]})
        # Group restricted to another app.
        code, verifier = self._code(client)
        self.test_group.app_ids = [(6, 0, self._client().app_id.ids)]
        self.assertEqual(self._exchange(client, code, verifier).json()['error'], 'invalid_grant')
        self.test_group.app_ids = [(5, 0, 0)]
        # User archived.
        code, verifier = self._code(client)
        self.mcp_user.active = False
        response = self._exchange(client, code, verifier)
        self.assertEqual(response.json()['error_description'], 'User has no MCP access')
        self.assertEqual(self._log().reason, 'invalid_grant: User has no MCP access')

    def test_token_body_formats_logged(self):
        client = self._client()
        code, verifier = self._code(client)
        form = {'grant_type': 'authorization_code', 'code': code, 'client_id': client.client_id,
                'redirect_uri': CALLBACK, 'code_verifier': verifier}
        # The token endpoint takes form-encoded bodies (RFC 6749 3.2); JSON is not read.
        response = self.url_open(TOKEN, method='POST', data=json.dumps(form),
                                 headers={'Content-Type': 'application/json'})
        self.assertGreaterEqual(response.status_code, 400)
        self.assertNotIn('access_token', response.json())
        log = self._log()
        self.assertEqual(log.result, 'refused')
        arguments = json.loads(log.arguments)
        self.assertEqual(arguments['content_type'], 'application/json')
        self.assertNotIn(code, log.arguments)
        # Client credentials in a Basic header are noted (we only offer public clients).
        response = self.url_open(TOKEN, method='POST', data={'grant_type': 'authorization_code', 'code': code},
                                 headers={'Authorization': 'Basic Y2xpZW50OnNlY3JldA=='})
        self.assertEqual(response.json()['error'], 'invalid_client')
        arguments = json.loads(self._log().arguments)
        self.assertTrue(arguments['basic_auth'])
        self.assertNotIn('Y2xpZW50OnNlY3JldA', self._log().arguments)
        # The same request as a form works.
        response = self._token(**form)
        self.assertEqual(response.status_code, 200, response.text)
        log = self._log()
        self.assertEqual((log.result, log.http_status, log.reason), ('ok', 200, 'token issued (authorization_code)'))
        arguments = json.loads(log.arguments)
        self.assertEqual(arguments['params'], sorted(form))
        self.assertTrue(arguments['content_type'].startswith('application/x-www-form-urlencoded'))
        self.assertFalse(arguments['basic_auth'])
        data = response.json()
        for secret in (code, verifier, data['access_token'], data['refresh_token']):
            self.assertNotIn(secret, log.arguments)
            self.assertNotIn(secret, log.reason)

    def test_token_response_and_lifetimes(self):
        client = self._client()
        code, verifier = self._code(client)
        row = self.env['mcp.oauth.code'].sudo().search([('code_index', '=', tokens.secret_index(code))])
        now = fields.Datetime.now()
        self.assertAlmostEqual(row.expires, now + timedelta(minutes=CODE_LIFETIME_MINUTES), delta=timedelta(minutes=1))
        self.assertNotEqual(row.code_hash, code, 'only the hash is stored')
        response = self._exchange(client, code, verifier)
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertEqual(response.headers.get('Pragma'), 'no-cache')
        data = response.json()
        self.assertEqual((data['token_type'], data['scope'], data['expires_in']),
                         ('Bearer', 'mcp', ACCESS_TOKEN_LIFETIME_MINUTES * 60))
        self.assertTrue(data['access_token'].startswith(tokens.ACCESS_TOKEN_PREFIX))
        self.assertTrue(data['refresh_token'].startswith(tokens.REFRESH_TOKEN_PREFIX))
        token = self._token_row(data['access_token'])
        now = fields.Datetime.now()
        self.assertAlmostEqual(token.access_expires, now + timedelta(minutes=ACCESS_TOKEN_LIFETIME_MINUTES),
                               delta=timedelta(minutes=2))
        self.assertAlmostEqual(token.refresh_expires, now + timedelta(days=REFRESH_TOKEN_LIFETIME_DAYS),
                               delta=timedelta(minutes=2))
        self.assertNotIn(data['access_token'], (token.access_hash, token.access_index))

    # ------------------------------------------------------------------
    # /token: refresh_token
    # ------------------------------------------------------------------
    def _refresh(self, client, refresh_token):
        return self._token(grant_type='refresh_token', refresh_token=refresh_token, client_id=client.client_id)

    def test_refresh_errors(self):
        client = self._client(name='Refresh app')
        sibling = self._client(app=client.app_id)  # another registration of the same app
        data = self._sign_in(client)
        cases = [('unknown', client, 'mcpr_unknown000000000000', 'Unknown refresh token'),
                 ('empty', client, '', 'Unknown refresh token'),
                 ('access token as refresh', client, data['access_token'], 'Unknown refresh token'),
                 ('other client', sibling, data['refresh_token'], 'Unknown refresh token')]
        for label, used_client, secret, description in cases:
            with self.subTest(label):
                response = self._refresh(used_client, secret)
                self.assertEqual(response.json(), {'error': 'invalid_grant', 'error_description': description})
                log = self._log()
                self.assertEqual((log.rpc_method, log.result, log.app_name), ('oauth/token', 'refused', 'Refresh app'))
                self.assertEqual(json.loads(log.arguments)['grant_type'], 'refresh_token')
                if secret:
                    self.assertNotIn(secret, log.arguments)
        # None of these spent the refresh token.
        self.assertFalse(self._token_row(data['access_token']).rotated)
        renewed = self._refresh(client, data['refresh_token'])
        self.assertEqual(renewed.status_code, 200, renewed.text)
        self.assertEqual(self._log().reason, 'token issued (refresh_token)')

    def test_refresh_expiry_and_state_changes(self):
        client = self._client()

        def fresh():
            return self._sign_in(client)

        data = fresh()
        self._token_row(data['access_token']).write({'refresh_expires': fields.Datetime.now() - timedelta(seconds=1)})
        self.assertEqual(self._refresh(client, data['refresh_token']).json(),
                         {'error': 'invalid_grant', 'error_description': 'Refresh token expired'})
        # Revoked by the user.
        data = fresh()
        self._token_row(data['access_token']).with_user(self.mcp_user).action_revoke()
        self.assertEqual(self._refresh(client, data['refresh_token']).json()['error_description'],
                         'Refresh token is no longer valid')
        # User removed from all groups / group restricted to another app / user archived.
        data = fresh()
        self.test_group.write({'user_ids': [(3, self.mcp_user.id)]})
        self.assertEqual(self._refresh(client, data['refresh_token']).json()['error_description'],
                         'User has no MCP access')
        self.test_group.write({'user_ids': [(4, self.mcp_user.id)]})
        self.test_group.app_ids = [(6, 0, self._client().app_id.ids)]
        self.assertEqual(self._refresh(client, data['refresh_token']).json()['error_description'],
                         'User has no MCP access')
        self.test_group.app_ids = [(5, 0, 0)]
        self.mcp_user.active = False
        self.assertEqual(self._refresh(client, data['refresh_token']).json()['error_description'],
                         'User has no MCP access')
        self.mcp_user.active = True
        # The refused attempts did not spend it.
        self.assertEqual(self._refresh(client, data['refresh_token']).status_code, 200)

    # ------------------------------------------------------------------
    # Revoke (Disconnect)
    # ------------------------------------------------------------------
    def test_revoke_by_owner_other_user_and_admin(self):
        client = self._client()
        data = self._sign_in(client)
        token = self._token_row(data['access_token'])
        # Another MCP user cannot end it.
        # Refused either by the button (UserError) or, earlier, by the record rule (AccessError).
        try:
            token.with_user(self.mcp_user2).action_revoke()
        except (UserError, AccessError):
            pass
        else:
            self.fail('another user ended a sign-in that is not theirs')
        with self.assertRaises(AccessError):
            token.with_user(self.plain_user).action_revoke()
        self.assertFalse(token.revoked_date)
        # The owner can.
        self.assertTrue(token.with_user(self.mcp_user).action_revoke())
        self.assertTrue(token.revoked_date)
        self.assertFalse(token.active_sign_in)
        self.assertEqual(self.rpc('ping', token=data['access_token']).status_code, 401)
        # Revoking twice keeps the first date.
        first_date = token.revoked_date
        self.env.cr.execute('UPDATE mcp_oauth_token SET revoked_date = %s WHERE id = %s',
                            [first_date - timedelta(hours=1), token.id])
        self.env.invalidate_all()
        token.with_user(self.mcp_user).action_revoke()
        self.assertEqual(token.revoked_date, first_date - timedelta(hours=1))
        # An administrator can end anyone's sign-in.
        data2 = self._sign_in(client, self.mcp_user2)
        token2 = self._token_row(data2['access_token'])
        self.assertTrue(token2.active_sign_in)
        token2.with_user(self.mcp_admin).action_revoke()
        self.assertTrue(token2.revoked_date)
        # Users see only their own sign-ins.
        Token = self.env['mcp.oauth.token']
        self.assertEqual(Token.with_user(self.mcp_user).search([]).user_id, self.mcp_user)
        self.assertEqual(Token.with_user(self.mcp_admin).search([('id', 'in', (token | token2).ids)]),
                         token | token2)
        with self.assertRaises(AccessError):
            token.with_user(self.mcp_user).write({'revoked_date': False})

    # ------------------------------------------------------------------
    # Dynamic Client Registration
    # ------------------------------------------------------------------
    def test_dcr_validation_matrix(self):
        cases = [
            (None, 'not json', 'invalid_client_metadata'),
            (None, '[1, 2]', 'invalid_client_metadata'),
            (None, '"text"', 'invalid_client_metadata'),
            ({}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': CALLBACK}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': {'a': CALLBACK}}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': []}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': [123]}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': [None]}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': [CALLBACK, 5]}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': ['%s/%d' % (CALLBACK, i) for i in range(11)]}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': [CALLBACK, 'https://other.example/cb']}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': [CALLBACK, 'https://edge-app.example:8443/cb']}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': ['http://edge-app.example/cb']}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': ['http://192.168.1.5/cb']}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': [CALLBACK + '#frag']}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': ['https:///cb']}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': ['com.example.app:/cb']}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': ['javascript:alert(1)']}, None, 'invalid_redirect_uri'),
            ({'redirect_uris': [CALLBACK], 'grant_types': ['client_credentials']}, None, 'invalid_client_metadata'),
            ({'redirect_uris': [CALLBACK], 'grant_types': ['authorization_code', 'implicit']}, None,
             'invalid_client_metadata'),
            ({'redirect_uris': [CALLBACK], 'grant_types': 'authorization_code'}, None, 'invalid_client_metadata'),
        ]
        before = self.env['mcp.oauth.client'].sudo().search_count([])
        for payload, raw, error in cases:
            with self.subTest(payload=payload, raw=raw):
                response = self._dcr(payload, raw=raw)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()['error'], error)
                self.assertIn('no-store', response.headers.get('Cache-Control', ''))
        self.assertEqual(self.env['mcp.oauth.client'].sudo().search_count([]), before)

    def test_dcr_grant_types_of_wrong_type_is_400(self):
        """grant_types that is not a list of strings must be refused cleanly, not crash with a 500."""
        for grant_types in (5, [['authorization_code']], [{'a': 1}], True):
            with self.subTest(grant_types=grant_types):
                response = self._dcr({'redirect_uris': [CALLBACK], 'grant_types': grant_types})
                self.assertEqual(response.status_code, 400, response.text[:300])
                self.assertEqual(response.json()['error'], 'invalid_client_metadata')

    def test_dcr_accepted_variants(self):
        uris = ['https://many.example/cb/%d' % i for i in range(10)]
        response = self._dcr({'redirect_uris': uris, 'client_name': 'Many', 'grant_types': ['authorization_code'],
                              'token_endpoint_auth_method': 'client_secret_basic', 'client_uri': 'https://many.example',
                              'software_id': 'sw-1', 'logo_uri': 5})
        self.assertEqual(response.status_code, 201, response.text)
        data = response.json()
        self.assertEqual(data['redirect_uris'], uris)
        self.assertEqual(data['token_endpoint_auth_method'], 'none')
        self.assertEqual(data['grant_types'], ['authorization_code', 'refresh_token'])
        self.assertEqual(data['response_types'], ['code'])
        self.assertIsInstance(data['client_id_issued_at'], int)
        self.assertNotIn('client_secret', data)
        self.assertTrue(data['client_id'].startswith('mcp-dcr-'))
        client = self.env['mcp.oauth.client'].sudo().search([('client_id', '=', data['client_id'])])
        self.assertEqual((client.registration, client.app_id.match_value, client.app_id.state),
                         ('dcr', 'https://many.example', 'pending'))
        self.assertEqual(json.loads(client.metadata),
                         {'client_name': 'Many', 'client_uri': 'https://many.example', 'software_id': 'sw-1'})
        # Default :443 and explicit :443 are one origin.
        response = self._dcr({'redirect_uris': ['https://many.example:443/x']})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.env['mcp.oauth.client'].sudo().search(
            [('client_id', '=', response.json()['client_id'])]).app_id, client.app_id)
        # A name that is not text is ignored; the app is named after its address.
        for name in (123, ['x'], None):
            response = self._dcr({'redirect_uris': ['https://noname.example/cb'], 'client_name': name})
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()['client_name'], 'https://noname.example')
        # Long names are cut.
        response = self._dcr({'redirect_uris': ['https://long.example/cb'], 'client_name': 'N' * 500})
        self.assertEqual(len(response.json()['client_name']), 128)
        # Loopback addresses on any port and host spelling are one app.
        loop_ids = []
        for uri in ('http://127.0.0.1:1234/cb', 'http://localhost/cb', 'http://[::1]:9999/cb'):
            response = self._dcr({'redirect_uris': [uri]})
            self.assertEqual(response.status_code, 201, (uri, response.text))
            loop_ids.append(response.json()['client_id'])
        apps = self.env['mcp.oauth.client'].sudo().search([('client_id', 'in', loop_ids)]).app_id
        self.assertEqual(apps.match_value, 'http://localhost')
        self.assertEqual(len(apps), 1)

    def test_dcr_rate_limit_per_ip(self):
        payload = {'redirect_uris': [CALLBACK]}
        ip = '192.0.2.77'
        for _i in range(DCR_PER_IP_PER_MINUTE):
            self.assertEqual(self._dcr(payload, ip=ip).status_code, 201)
        response = self._dcr(payload, ip=ip)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()['error'], 'slow_down')
        # Another address is not affected.
        self.assertEqual(self._dcr(payload, ip='192.0.2.78').status_code, 201)

    # ------------------------------------------------------------------
    # Client ID Metadata Documents
    # ------------------------------------------------------------------
    def _doc(self, **over):
        document = {'client_id': CIMD_URL, 'client_name': 'CIMD app', 'redirect_uris': [CALLBACK]}
        document.update(over)
        return {k: v for k, v in document.items() if v is not None}

    def test_cimd_fetch_guards(self):
        get = oauth_utils.requests.get
        good = json.dumps(self._doc()).encode()
        public = _addrinfo('93.184.216.34')
        with patch.object(oauth_utils.socket, 'getaddrinfo', side_effect=public), \
                patch.object(oauth_utils.requests, 'get', return_value=_http_response(200, good)) as mock_get:
            self.assertEqual(oauth_utils.fetch_cimd(CIMD_URL)['client_name'], 'CIMD app')
            args, kwargs = mock_get.call_args
            self.assertEqual(args[0], CIMD_URL)
            self.assertIs(kwargs['allow_redirects'], False)
            self.assertTrue(0 < kwargs['timeout'] <= 10)
        self.assertIs(oauth_utils.requests.get, get)
        # Hosts that resolve to private, loopback, link-local or mixed addresses are never fetched.
        for ips in (('127.0.0.1',), ('10.0.0.5',), ('192.168.1.1',), ('172.16.0.1',), ('169.254.169.254',),
                    ('::1',), ('fd00::1',), ('::ffff:127.0.0.1',), ('100.64.0.1',), ('0.0.0.0',),
                    ('93.184.216.34', '10.0.0.1')):
            with self.subTest(ips=ips), patch.object(oauth_utils.socket, 'getaddrinfo', side_effect=_addrinfo(*ips)), \
                    patch.object(oauth_utils.requests, 'get') as mock_get:
                with self.assertRaises(OAuthError) as caught:
                    oauth_utils.fetch_cimd(CIMD_URL)
                self.assertEqual(caught.exception.error, 'invalid_client')
                mock_get.assert_not_called()
        with patch.object(oauth_utils.socket, 'getaddrinfo', side_effect=socket.gaierror('no')), \
                patch.object(oauth_utils.requests, 'get') as mock_get:
            with self.assertRaisesRegex(OAuthError, 'resolve'):
                oauth_utils.fetch_cimd(CIMD_URL)
            mock_get.assert_not_called()
        # Answers that are refused.
        answers = [
            (_http_response(404, good), 'answered 404'),
            (_http_response(302, b''), 'answered 302'),
            (_http_response(500, good), 'answered 500'),
            (_http_response(200, b' ' * (oauth_utils.CIMD_MAX_BYTES + 1)), 'too large'),
            (_http_response(200, b'<html>'), 'not JSON'),
            (_http_response(200, b''), 'not JSON'),
            (_http_response(200, json.dumps(self._doc(client_id='https://other.example/c.json')).encode()),
             'does not match'),
            (_http_response(200, b'[]'), 'does not match'),
            (requests.Timeout('slow'), 'Cannot fetch'),
            (requests.ConnectionError('down'), 'Cannot fetch'),
        ]
        for answer, message in answers:
            kwargs = {'side_effect': answer} if isinstance(answer, Exception) else {'return_value': answer}
            with self.subTest(message=message), patch.object(oauth_utils.socket, 'getaddrinfo', side_effect=public), \
                    patch.object(oauth_utils.requests, 'get', **kwargs):
                with self.assertRaisesRegex(OAuthError, message):
                    oauth_utils.fetch_cimd(CIMD_URL)
        # Not a metadata URL at all: nothing is resolved or fetched.
        for url in ('http://cimd-app.example/client.json', 'https://cimd-app.example/', 'https://cimd-app.example',
                    'ftp://cimd-app.example/c.json', 'mcp-dcr-abc'):
            with self.subTest(url=url), patch.object(oauth_utils.socket, 'getaddrinfo') as resolver:
                with self.assertRaises(OAuthError):
                    oauth_utils.fetch_cimd(url)
                resolver.assert_not_called()

    def test_cimd_document_validation(self):
        bad = [
            self._doc(redirect_uris=None),
            self._doc(redirect_uris=[]),
            self._doc(redirect_uris=CALLBACK),
            self._doc(redirect_uris=[CALLBACK, 7]),
            self._doc(redirect_uris=['http://evil.example/cb']),
            self._doc(redirect_uris=[CALLBACK + '#x']),
            self._doc(client_id=None),
            self._doc(client_id=CIMD_URL + '/'),
        ]
        for document in bad:
            with self.subTest(document=document), self.assertRaises(OAuthError):
                oauth_utils.validate_cimd(CIMD_URL, document)
        self.assertTrue(oauth_utils.validate_cimd(CIMD_URL, self._doc(redirect_uris=['http://localhost:8080/cb'])))

    def test_cimd_token_endpoint_auth_methods(self):
        accepted = [
            {},
            {'token_endpoint_auth_method': 'none'},
            {'token_endpoint_auth_method': 'private_key_jwt', 'token_endpoint_auth_methods_supported': ['private_key_jwt', 'none']},
            {'token_endpoint_auth_method': 'client_secret_basic', 'token_endpoint_auth_methods_supported': ['none']},
        ]
        refused = [
            {'token_endpoint_auth_method': 'private_key_jwt'},
            {'token_endpoint_auth_method': 'private_key_jwt', 'token_endpoint_auth_methods_supported': ['private_key_jwt']},
            {'token_endpoint_auth_method': 'client_secret_basic'},
            {'token_endpoint_auth_method': 'client_secret_basic',
             'token_endpoint_auth_methods_supported': ['client_secret_basic', 'client_secret_post']},
            {'token_endpoint_auth_method': 'private_key_jwt', 'token_endpoint_auth_methods_supported': 'none'},
            {'token_endpoint_auth_method': 'private_key_jwt', 'token_endpoint_auth_methods_supported': []},
        ]
        for extra in accepted:
            with self.subTest(accepted=extra):
                self.assertTrue(oauth_utils.validate_cimd(CIMD_URL, self._doc(**extra)))
        for extra in refused:
            with self.subTest(refused=extra), self.assertRaisesRegex(OAuthError, 'public clients'):
                oauth_utils.validate_cimd(CIMD_URL, self._doc(**extra))

    def test_cimd_client_id_url_rules(self):
        """draft-ietf-oauth-client-id-metadata-document: no fragment, no user info, no dot segments."""
        self.assertTrue(oauth_utils.is_cimd_client_id(CIMD_URL))
        self.assertTrue(oauth_utils.is_cimd_client_id(CIMD_URL + '?v=1'))
        for url in (CIMD_URL + '#frag', 'https://user:pw@cimd-app.example/c.json',
                    'https://cimd-app.example/a/../c.json', 'https://cimd-app.example/./c.json'):
            with self.subTest(url=url):
                self.assertFalse(oauth_utils.is_cimd_client_id(url))

    def test_cimd_refresh_after_hours(self):
        documents = [self._doc(), self._doc(redirect_uris=[CALLBACK, CALLBACK + '2'], client_name='Renamed')]
        calls = []

        def fake_fetch(url):
            calls.append(url)
            return oauth_utils.validate_cimd(url, documents[min(len(calls), 2) - 1])

        Client = self.env['mcp.oauth.client'].sudo()
        with patch.object(oauth_utils, 'fetch_cimd', side_effect=fake_fetch):
            client = Client._resolve(CIMD_URL)
            self.assertEqual(len(calls), 1)
            self.assertEqual((client.registration, client.app_id.match_type, client.app_id.match_value,
                              client.app_id.state), ('cimd', 'cimd', CIMD_URL, 'pending'))
            self.assertEqual(Client._resolve(CIMD_URL), client)
            client.write({'fetched_date': fields.Datetime.now() - timedelta(hours=CIMD_REFRESH_HOURS - 1)})
            Client._resolve(CIMD_URL)
            self.assertEqual(len(calls), 1, 'fresh document is not fetched again')
            client.write({'fetched_date': fields.Datetime.now() - timedelta(hours=CIMD_REFRESH_HOURS + 1)})
            self.assertEqual(Client._resolve(CIMD_URL), client)
            self.assertEqual(len(calls), 2)
            self.assertEqual(client._redirect_uri_list(), [CALLBACK, CALLBACK + '2'])
            self.assertEqual(client.name, 'Renamed')
            self.assertAlmostEqual(client.fetched_date, fields.Datetime.now(), delta=timedelta(minutes=1))
        self.assertEqual(Client.search_count([('client_id', '=', CIMD_URL)]), 1)
        # A stale document that can no longer be fetched makes the client unusable.
        client.write({'fetched_date': fields.Datetime.now() - timedelta(hours=CIMD_REFRESH_HOURS + 1)})
        client.app_id.action_approve()
        self._login()
        _v, challenge = pkce_pair()
        with patch.object(oauth_utils, 'fetch_cimd', side_effect=OAuthError('invalid_client', 'Cannot fetch client metadata')):
            self._assert_error_page(self._get(self._params(client, challenge)), 'could not be identified')
            response = self._token(grant_type='authorization_code', client_id=CIMD_URL, code='mcpc_x')
            self.assertEqual((response.status_code, response.json()['error']), (401, 'invalid_client'))
