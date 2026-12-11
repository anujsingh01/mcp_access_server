import json
import re
from urllib.parse import parse_qs, urlsplit

from odoo.tests import HttpCase, new_test_user

from ..server import tokens

MCP_PATH = '/mcp-access'
BASE_MODELS = ('res.partner', 'res.users', 'res.company', 'res.currency', 'res.country')
MODERN = '2026-07-28'


class McpHttpCase(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The OTP activation gate is tested in test_registration; elsewhere the server is active.
        cls.env['ir.config_parameter'].sudo().set_param('mcp_access_server.registered', 'True')
        config = cls.env['mcp.config']
        config.set_setting('enabled', True)
        config.set_setting('rate_limit_per_minute', 1000)
        config.set_setting('max_records', 5)
        cls.mcp_user = new_test_user(cls.env, login='mcp_user', password='mcp_user_pw_123',
                                     groups='base.group_user,mcp_access_server.group_mcp_user')
        cls.plain_user = new_test_user(cls.env, login='plain_user', password='plain_user_pw_123',
                                       groups='base.group_user')
        cls.mcp_admin = new_test_user(cls.env, login='mcp_admin', password='mcp_admin_pw_123',
                                      groups='base.group_user,mcp_access_server.group_mcp_admin')
        # Stage 1 tests run with one broad group; Stage 2 tests build their own.
        cls.test_group = cls.make_group('Test all', 'all', BASE_MODELS, users=cls.mcp_user | cls.mcp_admin)

    @classmethod
    def make_group(cls, name, scope, models, users=None, hidden=None, tools=None, **vals):
        """Create an MCP Access Group. hidden: {model: [field names]}."""
        hidden = hidden or {}
        lines = []
        for model in models:
            field_ids = cls.env['ir.model.fields'].search(
                [('model', '=', model), ('name', 'in', hidden.get(model, []))]).ids
            lines.append((0, 0, {'model_id': cls.env['ir.model']._get(model).id,
                                 'hidden_field_ids': [(6, 0, field_ids)]}))
        values = {'name': name, 'data_scope': scope, 'model_line_ids': lines,
                  'user_ids': [(6, 0, users.ids if users else [])]}
        if tools is not None:
            values['tool_ids'] = [(6, 0, cls.env['mcp.tool'].search([('name', 'in', tools)]).ids)]
        values.update(vals)
        return cls.env['mcp.access.group'].create(values)

    # ------------------------------------------------------------------
    def url_open(self, url, data=None, files=None, timeout=12, headers=None, json=None, params=None,
                 allow_redirects=True, cookies=None, method=None):
        """Odoo 19's url_open (method, params, json, cookies), which the tests use.
        Odoo 17's version only sends GET, or POST when there is a body."""
        if not method and (data or files or json):
            method = 'POST'
        method = method or 'GET'
        if url.startswith('/'):
            url = self.base_url() + url
        return self.opener.request(method, url, params=params, data=data, json=json, files=files,
                                   timeout=timeout, headers=headers, cookies=cookies,
                                   allow_redirects=allow_redirects)

    def make_key(self, user):
        """An OAuth access token for user, as if signed in through an approved test app.

        No group check here, like a token issued before the user's access changed.
        """
        Client = self.env['mcp.oauth.client'].sudo()
        client = Client.search([('client_id', '=', 'mcp-test-client')])
        if not client:
            app = self.env['mcp.oauth.app'].sudo().create({
                'name': 'Test AI app', 'match_type': 'redirect',
                'match_value': 'https://test-ai-app.example', 'state': 'approved'})
            client = Client.create({'client_id': 'mcp-test-client', 'name': 'Test AI app', 'app_id': app.id,
                                    'registration': 'dcr',
                                    'redirect_uris': '["https://test-ai-app.example/cb"]'})
        return self.env['mcp.oauth.token'].sudo()._issue(client, user, self.base_url() + MCP_PATH, 'mcp')['access_token']

    def post(self, body, token=None, headers=None, raw=None):
        all_headers = {'Content-Type': 'application/json',
                       'Accept': 'application/json, text/event-stream'}
        if token:
            all_headers['Authorization'] = 'Bearer ' + token
        all_headers.update(headers or {})
        data = raw if raw is not None else json.dumps(body)
        return self.url_open(MCP_PATH, data=data, headers=all_headers, method='POST')

    def rpc(self, method, params=None, token=None, request_id=1, headers=None):
        body = {'jsonrpc': '2.0', 'id': request_id, 'method': method}
        if params is not None:
            body['params'] = params
        return self.post(body, token=token, headers=headers)

    def modern(self, method, params=None, token=None, name=None, headers=None):
        params = dict(params or {})
        params['_meta'] = {'io.modelcontextprotocol/protocolVersion': MODERN,
                           'io.modelcontextprotocol/clientCapabilities': {}}
        all_headers = {'MCP-Protocol-Version': MODERN, 'Mcp-Method': method}
        if name:
            all_headers['Mcp-Name'] = name
        all_headers.update(headers or {})
        return self.rpc(method, params, token=token, headers=all_headers)

    def call_tool(self, token, name, arguments):
        response = self.rpc('tools/call', {'name': name, 'arguments': arguments}, token=token)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['result']

    def last_log(self):
        return self.env['mcp.request.log'].sudo().search([], limit=1, order='id desc')


def pkce_pair():
    verifier = tokens.new_secret('')[:64].replace('-', 'a').replace('_', 'b')
    verifier = (verifier + 'x' * 64)[:64]
    return verifier, tokens.pkce_s256(verifier)


def csrf_from(html):
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return match and match.group(1)


def query_of(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
