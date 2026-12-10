"""Settings, crons, request log, rate counter, controller helpers, groups, menus and actions."""
import json
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import psycopg2

from lxml import etree

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import Form, new_test_user, tagged
from odoo.tools import config, mute_logger
from odoo.tools.safe_eval import safe_eval

from ..controllers import common as ctl
from ..models.mcp_config import PARAM_PREFIX, SETTINGS
from .common import MCP_PATH, McpHttpCase

DEFAULTS = {
    'enabled': False,
    'oauth_enabled': True,
    'max_records': 100,
    'rate_limit_per_minute': 60,
    'log_retention_months': 12,
    'pending_expiry_hours': 24,
}

OAUTH_GET_URLS = (
    '/.well-known/oauth-protected-resource' + MCP_PATH,
    '/.well-known/oauth-protected-resource',
    '/.well-known/oauth-authorization-server' + MCP_PATH,
    MCP_PATH + '/.well-known/oauth-authorization-server',
    '/.well-known/oauth-authorization-server',
    MCP_PATH + '/oauth/authorize',
)
OAUTH_POST_URLS = (MCP_PATH + '/oauth/register', MCP_PATH + '/oauth/token')


class SettingsCase(McpHttpCase):
    """Shared helpers."""

    def clear_settings(self, *keys):
        keys = keys or tuple(SETTINGS)
        self.env['ir.config_parameter'].sudo().search(
            [('key', 'in', [PARAM_PREFIX + k for k in keys])]).unlink()

    def param(self, key):
        return self.env['ir.config_parameter'].sudo().get_param(PARAM_PREFIX + key)

    def log_count(self):
        return self.env['mcp.request.log'].sudo().search_count([])

    def search_partners(self, token, prefix, limit=None):
        arguments = {'model': 'res.partner', 'domain': [['name', '=like', prefix + '%']],
                     'fields': ['name']}
        if limit is not None:
            arguments['limit'] = limit
        return self.call_tool(token, 'search_records', arguments)['structuredContent']

    def make_partners(self, prefix, count):
        return self.env['res.partner'].create([{'name': '%s %03d' % (prefix, i)} for i in range(count)])

    def set_counter(self, user, count):
        key = 'user:%s' % user.id
        self.env.cr.execute('DELETE FROM mcp_rate_counter WHERE bucket_key = %s', [key])
        self.env.cr.execute("""
            INSERT INTO mcp_rate_counter (bucket_key, window_start, count)
            VALUES (%s, date_trunc('minute', now() at time zone 'utc'), %s)""", [key, count])

    def counter_value(self, key):
        self.env.cr.execute('SELECT coalesce(sum(count), 0) FROM mcp_rate_counter WHERE bucket_key = %s', [key])
        return self.env.cr.fetchone()[0]

    def make_change(self, user, partner=None):
        partner = partner or self.env['res.partner'].create({'name': 'Change target'})
        return self.env['mcp.pending.change'].sudo()._create_from_tool(
            user, False, 'Test AI app', 'update', 'res.partner', partner.id,
            {'name': 'New name'}, {'name': partner.name}, False)

    @contextmanager
    def fake_request(self, url_root='http://odoo.example.com/', headers=None, remote_addr='10.1.2.3'):
        httpreq = SimpleNamespace(url_root=url_root, headers=headers or {}, remote_addr=remote_addr)
        with patch.object(ctl, 'request', SimpleNamespace(env=self.env, httprequest=httpreq)):
            yield


# ======================================================================
# Settings: defaults, parsing, res.config.settings
# ======================================================================
@tagged('post_install', '-at_install', 'mcp_access')
class TestSettingsAndAdmin(SettingsCase):

    def test_setting_keys_and_defaults(self):
        self.assertEqual(set(SETTINGS), set(DEFAULTS))
        self.clear_settings()
        self.assertEqual(self.env['mcp.config'].get_settings(), DEFAULTS)
        # Empty value also means "use the default".
        for key in SETTINGS:
            self.env['ir.config_parameter'].sudo().set_param(PARAM_PREFIX + key, '')
        self.assertEqual(self.env['mcp.config'].get_settings(), DEFAULTS)

    def test_settings_are_parsed(self):
        config_model = self.env['mcp.config']
        for raw, expected in (('True', True), ('true', True), ('1', True),
                              ('False', False), ('0', False), ('yes', False)):
            self.env['ir.config_parameter'].sudo().set_param(PARAM_PREFIX + 'oauth_enabled', raw)
            self.assertIs(config_model.get_settings()['oauth_enabled'], expected, raw)
        for raw, expected in (('7', 7), ('-5', 0), ('abc', 100), ('0', 0)):
            self.env['ir.config_parameter'].sudo().set_param(PARAM_PREFIX + 'max_records', raw)
            self.assertEqual(config_model.get_settings()['max_records'], expected, raw)

    def test_set_setting_writes_parameter_and_rejects_unknown_keys(self):
        self.env['mcp.config'].set_setting('max_records', 42)
        self.assertEqual(self.param('max_records'), '42')
        self.env['mcp.config'].set_setting('enabled', False)
        self.assertEqual(self.param('enabled'), 'False')
        self.assertFalse(self.env['mcp.config'].get_settings()['enabled'])
        with self.assertRaises(AssertionError):
            self.env['mcp.config'].set_setting('not_a_setting', 1)

    def test_config_settings_show_defaults(self):
        self.clear_settings()
        settings = self.env['res.config.settings'].create({})
        for key, default in DEFAULTS.items():
            self.assertEqual(settings['mcp_' + key], default, key)

    def test_config_settings_show_stored_values(self):
        values = {'enabled': True, 'oauth_enabled': False, 'max_records': 7,
                  'rate_limit_per_minute': 9, 'log_retention_months': 3, 'pending_expiry_hours': 5}
        for key, value in values.items():
            self.env['mcp.config'].set_setting(key, value)
        settings = self.env['res.config.settings'].create({})
        for key, value in values.items():
            self.assertEqual(settings['mcp_' + key], value, key)

    def test_config_settings_save_every_setting(self):
        values = {'enabled': False, 'oauth_enabled': False, 'max_records': 11,
                  'rate_limit_per_minute': 12, 'log_retention_months': 13, 'pending_expiry_hours': 14}
        self.env['res.config.settings'].create({'mcp_' + k: v for k, v in values.items()}).execute()
        self.assertEqual(self.env['mcp.config'].get_settings(), values)
        self.assertEqual(self.param('enabled'), 'False')
        self.assertEqual(self.param('max_records'), '11')
        # And back on.
        self.env['res.config.settings'].create({'mcp_enabled': True, 'mcp_oauth_enabled': True}).execute()
        self.assertTrue(self.env['mcp.config'].get_settings()['enabled'])
        self.assertTrue(self.env['mcp.config'].get_settings()['oauth_enabled'])

    def test_config_settings_clamp_numbers_to_one(self):
        ints = ('max_records', 'rate_limit_per_minute', 'log_retention_months', 'pending_expiry_hours')
        for value in (0, -3):
            self.env['res.config.settings'].create({'mcp_' + k: value for k in ints}).execute()
            for key in ints:
                self.assertEqual(self.param(key), '1', (key, value))
        # Booleans are not clamped: False stays False.
        self.env['res.config.settings'].create({'mcp_enabled': False, 'mcp_oauth_enabled': False}).execute()
        self.assertEqual(self.param('enabled'), 'False')
        self.assertEqual(self.param('oauth_enabled'), 'False')

    def test_server_url(self):
        icp = self.env['ir.config_parameter'].sudo()
        for base in ('https://odoo.example.com', 'https://odoo.example.com/'):
            icp.set_param('web.base.url', base)
            settings = self.env['res.config.settings'].create({})
            self.assertEqual(settings.mcp_server_url, 'https://odoo.example.com/mcp-access')

    def test_settings_form_as_administrator(self):
        admin = self.env.ref('base.user_admin')
        self.env['ir.config_parameter'].sudo().set_param('web.base.url', 'https://odoo.example.com')
        form = Form(self.env['res.config.settings'].with_user(admin))
        self.assertEqual(form.mcp_server_url, 'https://odoo.example.com/mcp-access')
        form.mcp_enabled = True
        form.mcp_oauth_enabled = False
        form.mcp_max_records = 0
        form.mcp_rate_limit_per_minute = 30
        form.mcp_log_retention_months = 6
        form.mcp_pending_expiry_hours = 48
        form.save().execute()
        self.assertEqual(self.env['mcp.config'].get_settings(), {
            'enabled': True, 'oauth_enabled': False, 'max_records': 1, 'rate_limit_per_minute': 30,
            'log_retention_months': 6, 'pending_expiry_hours': 48})

    def test_settings_view_has_mcp_block(self):
        admin = self.env.ref('base.user_admin')
        arch = self.env['res.config.settings'].with_user(admin).get_views([(False, 'form')])['views']['form']['arch']
        self.assertIn('name="mcp_access_server"', arch)
        for name in ('mcp_enabled', 'mcp_server_url', 'mcp_oauth_enabled', 'mcp_max_records',
                     'mcp_rate_limit_per_minute', 'mcp_pending_expiry_hours', 'mcp_log_retention_months'):
            self.assertIn('name="%s"' % name, arch)


# ======================================================================
# Each setting changes behaviour end to end
# ======================================================================
@tagged('post_install', '-at_install', 'mcp_access')
class TestSettingsAndAdminEffects(SettingsCase):

    def setUp(self):
        super().setUp()
        self.key = self.make_key(self.mcp_user)

    # --- enabled ---------------------------------------------------------
    def test_server_off_hides_everything(self):
        self.env['mcp.config'].set_setting('enabled', False)
        before = self.log_count()
        for path in (MCP_PATH, MCP_PATH + '/'):
            response = self.url_open(path, data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}),
                                     headers={'Content-Type': 'application/json',
                                              'Authorization': 'Bearer ' + self.key}, method='POST')
            self.assertEqual(response.status_code, 404, path)
            self.assertEqual(self.url_open(path, method='GET').status_code, 404, path)
        for url in OAUTH_GET_URLS:
            self.assertEqual(self.url_open(url).status_code, 404, url)
        for url in OAUTH_POST_URLS:
            self.assertEqual(self.url_open(url, data='{}', method='POST').status_code, 404, url)
        self.assertEqual(self.log_count(), before, 'nothing is logged while the server is off')

    def test_server_off_by_default(self):
        self.clear_settings('enabled')
        self.assertEqual(self.rpc('ping', token=self.key).status_code, 404)
        self.assertEqual(self.url_open(OAUTH_GET_URLS[0]).status_code, 404)

    def test_server_on(self):
        self.assertEqual(self.rpc('ping', token=self.key).status_code, 200)
        self.assertEqual(self.post({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, token=self.key).status_code, 200)
        data = self.url_open(OAUTH_GET_URLS[0]).json()
        self.assertEqual(data['resource'], self.base_url() + MCP_PATH)
        self.assertEqual(data['authorization_servers'], [self.base_url() + MCP_PATH])
        for url in OAUTH_GET_URLS[2:5]:
            response = self.url_open(url)
            self.assertEqual(response.status_code, 200, url)
            self.assertEqual(response.json()['issuer'], self.base_url() + MCP_PATH)

    # --- oauth_enabled ---------------------------------------------------
    def test_oauth_off_refuses_tokens(self):
        self.env['mcp.config'].set_setting('oauth_enabled', False)
        response = self.rpc('ping', token=self.key)
        self.assertEqual(response.status_code, 401)
        self.assertIn('error="invalid_token"', response.headers['WWW-Authenticate'])
        log = self.last_log()
        self.assertEqual((log.result, log.reason, log.http_status, log.auth_method),
                         ('refused', 'OAuth sign-in is switched off', 401, 'oauth'))
        self.assertEqual(log.user_id, self.mcp_user)
        self.assertEqual(log.app_name, 'Test AI app')
        # Even an unknown token gets this reason: OAuth is off for everyone.
        self.rpc('ping', token='mcpo_unknown')
        self.assertEqual(self.last_log().reason, 'OAuth sign-in is switched off')
        self.assertFalse(self.last_log().user_id)

    def test_oauth_off_hides_oauth_endpoints_but_not_resource_metadata(self):
        self.env['mcp.config'].set_setting('oauth_enabled', False)
        for url in OAUTH_GET_URLS[:2]:
            response = self.url_open(url)
            self.assertEqual(response.status_code, 200, url)
            self.assertNotIn('authorization_servers', response.json())
        for url in OAUTH_GET_URLS[2:]:
            self.assertEqual(self.url_open(url).status_code, 404, url)
        for url in OAUTH_POST_URLS:
            self.assertEqual(self.url_open(url, data='{}', method='POST').status_code, 404, url)

    def test_oauth_on_by_default(self):
        self.clear_settings('oauth_enabled')
        self.assertEqual(self.rpc('ping', token=self.key).status_code, 200)
        self.assertEqual(self.url_open(OAUTH_GET_URLS[2]).status_code, 200)

    # --- max_records -----------------------------------------------------
    def test_max_records_caps_results(self):
        self.make_partners('MaxRec', 8)
        self.env['mcp.config'].set_setting('max_records', 3)
        result = self.search_partners(self.key, 'MaxRec')
        self.assertEqual((result['count'], result['limit'], result['total']), (3, 3, 8))
        result = self.search_partners(self.key, 'MaxRec', limit=50)
        self.assertEqual((result['count'], result['limit']), (3, 3))
        result = self.search_partners(self.key, 'MaxRec', limit=2)
        self.assertEqual((result['count'], result['limit']), (2, 2))
        self.assertEqual(self.last_log().record_count, 2)

    def test_max_records_zero_means_one(self):
        self.make_partners('MaxZero', 3)
        self.env['mcp.config'].set_setting('max_records', 0)
        result = self.search_partners(self.key, 'MaxZero', limit=10)
        self.assertEqual((result['count'], result['limit']), (1, 1))

    def test_max_records_default_is_100(self):
        self.make_partners('MaxDef', 105)
        self.clear_settings('max_records')
        result = self.search_partners(self.key, 'MaxDef', limit=500)
        self.assertEqual((result['count'], result['limit'], result['total']), (100, 100, 105))

    # --- rate_limit_per_minute ------------------------------------------
    def test_rate_limit(self):
        self.env['mcp.config'].set_setting('rate_limit_per_minute', 2)
        self.env.cr.execute('DELETE FROM mcp_rate_counter')
        responses = [self.rpc('ping', token=self.key) for _i in range(3)]
        self.assertEqual([r.status_code for r in responses], [200, 200, 429])
        refused = responses[2]
        self.assertEqual(refused.headers.get('Retry-After'), '60')
        self.assertIn('Request limit reached (2 per minute)', refused.json()['error']['message'])
        log = self.last_log()
        self.assertEqual((log.result, log.reason, log.http_status, log.user_id),
                         ('refused', 'request limit reached', 429, self.mcp_user))
        self.assertEqual(self.counter_value('user:%s' % self.mcp_user.id), 3)

    def test_rate_limit_default_is_60(self):
        self.clear_settings('rate_limit_per_minute')
        self.set_counter(self.mcp_user, 59)
        self.assertEqual(self.rpc('ping', token=self.key).status_code, 200)
        response = self.rpc('ping', token=self.key)
        self.assertEqual(response.status_code, 429)
        self.assertIn('(60 per minute)', response.json()['error']['message'])

    def test_rate_limit_zero_means_unlimited(self):
        self.env['mcp.config'].set_setting('rate_limit_per_minute', 0)
        self.set_counter(self.mcp_user, 100000)
        self.assertEqual(self.rpc('ping', token=self.key).status_code, 200)
        # Nothing is counted when there is no limit.
        self.assertEqual(self.counter_value('user:%s' % self.mcp_user.id), 100000)

    def test_refused_requests_are_not_counted(self):
        self.env['mcp.config'].set_setting('rate_limit_per_minute', 5)
        self.env.cr.execute('DELETE FROM mcp_rate_counter')
        self.env['mcp.config'].set_setting('oauth_enabled', False)
        self.rpc('ping', token=self.key)
        self.assertEqual(self.counter_value('user:%s' % self.mcp_user.id), 0)

    # --- pending_expiry_hours -------------------------------------------
    def assertAbout(self, value, expected):
        self.assertLess(abs((value - expected).total_seconds()), 120, (value, expected))

    def test_pending_expiry_hours(self):
        self.env['mcp.config'].set_setting('pending_expiry_hours', 5)
        change = self.make_change(self.mcp_user)
        self.assertAbout(change.expires_at, fields.Datetime.now() + timedelta(hours=5))

    def test_pending_expiry_default_and_zero_mean_24(self):
        self.clear_settings('pending_expiry_hours')
        change = self.make_change(self.mcp_user)
        self.assertAbout(change.expires_at, fields.Datetime.now() + timedelta(hours=24))
        self.env['mcp.config'].set_setting('pending_expiry_hours', 0)
        change = self.make_change(self.mcp_user)
        self.assertAbout(change.expires_at, fields.Datetime.now() + timedelta(hours=24))

    def test_expiry_cron(self):
        cron = self.env.ref('mcp_access_server.ir_cron_mcp_expire_changes')
        self.assertTrue(cron.active)
        self.assertEqual((cron.interval_number, cron.interval_type), (1, 'hours'))
        self.env['mcp.config'].set_setting('pending_expiry_hours', 1)
        old, fresh, done = (self.make_change(self.mcp_user) for _i in range(3))
        past = fields.Datetime.now() - timedelta(minutes=5)
        old._set({'expires_at': past})
        done._set({'expires_at': past, 'state': 'applied'})
        cron.method_direct_trigger()
        self.env.invalidate_all()
        self.assertEqual(old.state, 'expired')
        self.assertFalse(old.decided_by_id)
        self.assertTrue(old.decided_date)
        self.assertEqual(fresh.state, 'pending')
        self.assertEqual(done.state, 'applied')
        log = self.env['mcp.request.log'].sudo().search([('reason', '=like', old.name + ':%')])
        self.assertEqual(len(log), 1)
        self.assertEqual((log.result, log.reason, log.user_id, log.model_name, log.rpc_method),
                         ('refused', '%s: change expired before anyone acted' % old.name, self.mcp_user,
                          'res.partner', 'change/update'))
        # A second run changes nothing more.
        cron.method_direct_trigger()
        self.assertEqual(self.env['mcp.request.log'].sudo().search_count(
            [('reason', '=like', old.name + ':%')]), 1)

    def test_expiry_cron_uses_the_hours_setting(self):
        """With 2 hours, a change made 3 hours ago expires and one made 1 hour ago does not."""
        self.env['mcp.config'].set_setting('pending_expiry_hours', 2)
        older, newer = self.make_change(self.mcp_user), self.make_change(self.mcp_user)
        self.env.cr.execute("UPDATE mcp_pending_change SET expires_at = expires_at - interval '3 hours' "
                            "WHERE id = %s", [older.id])
        self.env.cr.execute("UPDATE mcp_pending_change SET expires_at = expires_at - interval '1 hours' "
                            "WHERE id = %s", [newer.id])
        self.env.invalidate_all()
        self.env.ref('mcp_access_server.ir_cron_mcp_expire_changes').method_direct_trigger()
        self.env.invalidate_all()
        self.assertEqual((older.state, newer.state), ('expired', 'pending'))

    # --- log_retention_months + cleanup cron -----------------------------
    def _aged_logs(self, *days):
        logs = []
        for age in days:
            self.rpc('ping', token=self.key)
            log = self.last_log()
            self.env.cr.execute("UPDATE mcp_request_log SET create_date = now() - %s * interval '1 day' "
                                "WHERE id = %s", [age, log.id])
            logs.append(log)
        self.env.invalidate_all()
        return logs

    def _alive(self, records):
        return records.browse(records.ids).sudo().exists()

    def test_cleanup_cron_uses_log_retention(self):
        cron = self.env.ref('mcp_access_server.ir_cron_mcp_cleanup')
        self.assertTrue(cron.active)
        self.assertEqual((cron.interval_number, cron.interval_type), (1, 'days'))
        self.env['mcp.config'].set_setting('log_retention_months', 2)
        recent, kept, removed = self._aged_logs(1, 50, 70)
        cron.method_direct_trigger()
        self.assertTrue(self._alive(recent))
        self.assertTrue(self._alive(kept))
        self.assertFalse(self._alive(removed))

    def test_log_retention_default_and_zero_mean_12_months(self):
        for setup in (lambda: self.clear_settings('log_retention_months'),
                      lambda: self.env['mcp.config'].set_setting('log_retention_months', 0)):
            setup()
            kept, removed = self._aged_logs(300, 400)
            self.env.ref('mcp_access_server.ir_cron_mcp_cleanup').method_direct_trigger()
            self.assertTrue(self._alive(kept))
            self.assertFalse(self._alive(removed))

    def test_cleanup_cron_removes_old_counters_and_codes(self):
        self.env.cr.execute('DELETE FROM mcp_rate_counter')
        self.env.cr.execute("""
            INSERT INTO mcp_rate_counter (bucket_key, window_start, count) VALUES
            ('user:old', (now() at time zone 'utc') - interval '2 hours', 3),
            ('user:recent', (now() at time zone 'utc') - interval '30 minutes', 4)""")
        client = self.env['mcp.oauth.client'].sudo().search([('client_id', '=', 'mcp-test-client')])
        Code = self.env['mcp.oauth.code'].sudo()
        codes = []
        for age in (timedelta(days=2), timedelta(hours=1)):
            Code._issue(client, self.mcp_user, 'https://test-ai-app.example/cb', 'x' * 43,
                        self.base_url() + MCP_PATH, 'mcp')
            code = Code.search([], order='id desc', limit=1)
            code.write({'expires': fields.Datetime.now() - age})
            codes.append(code)
        self.env.ref('mcp_access_server.ir_cron_mcp_cleanup').method_direct_trigger()
        self.assertEqual(self.counter_value('user:old'), 0)
        self.assertEqual(self.counter_value('user:recent'), 4)
        self.assertFalse(self._alive(codes[0]), 'codes expired more than a day ago are removed')
        self.assertTrue(self._alive(codes[1]))


# ======================================================================
# Request log
# ======================================================================
@tagged('post_install', '-at_install', 'mcp_access')
class TestSettingsAndAdminLog(SettingsCase):

    def setUp(self):
        super().setUp()
        self.key = self.make_key(self.mcp_user)

    def test_log_ok_tool_call(self):
        partners = self.make_partners('LogOk', 2)
        arguments = {'model': 'res.partner', 'domain': [['id', 'in', partners.ids]], 'fields': ['name']}
        response = self.modern('tools/call', {'name': 'search_records', 'arguments': arguments},
                               token=self.key, name='search_records')
        self.assertEqual(response.status_code, 200, response.text)
        log = self.last_log()
        self.assertEqual(log.user_id, self.mcp_user)
        self.assertEqual(log.app_name, 'Test AI app')
        self.assertEqual(log.auth_method, 'oauth')
        self.assertEqual(log.ip_address, '127.0.0.1')
        self.assertEqual(log.http_status, 200)
        self.assertEqual(log.protocol_version, '2026-07-28')
        self.assertEqual(log.rpc_method, 'tools/call')
        self.assertEqual(log.tool_name, 'search_records')
        self.assertEqual(log.model_name, 'res.partner')
        self.assertEqual(set(log.record_ids.split(',')), {str(i) for i in partners.ids})
        self.assertEqual(log.record_count, 2)
        self.assertEqual(json.loads(log.arguments), arguments)
        self.assertEqual(log.result, 'ok')
        self.assertFalse(log.reason)
        self.assertIsInstance(log.duration_ms, int)
        self.assertGreaterEqual(log.duration_ms, 0)
        self.assertTrue(log.create_date)

    def test_log_refused_tool_call(self):
        self.call_tool(self.key, 'search_records', {'model': 'ir.config_parameter'})
        log = self.last_log()
        self.assertEqual((log.result, log.http_status, log.tool_name, log.rpc_method, log.user_id),
                         ('refused', 200, 'search_records', 'tools/call', self.mcp_user))
        self.assertIn('ir.config_parameter', log.reason)
        self.assertEqual(json.loads(log.arguments), {'model': 'ir.config_parameter'})
        self.assertFalse(log.record_ids)
        self.assertEqual(log.record_count, 0)

    def test_log_error_request(self):
        response = self.post(None, token=self.key, raw='this is not json')
        self.assertEqual(response.status_code, 400)
        log = self.last_log()
        self.assertEqual((log.result, log.reason, log.http_status, log.user_id, log.auth_method),
                         ('error', 'invalid JSON', 400, self.mcp_user, 'oauth'))

    def test_log_refused_without_token(self):
        self.rpc('ping')
        log = self.last_log()
        self.assertEqual((log.result, log.reason, log.http_status, log.auth_method),
                         ('refused', 'no bearer token', 401, 'none'))
        self.assertFalse(log.user_id)
        self.assertFalse(log.app_name)
        self.assertEqual(log.ip_address, '127.0.0.1')

    def test_long_text_is_cut_in_the_log(self):
        long_name = 'x' * 5000
        self.call_tool(self.key, 'search_records', {'model': long_name})
        log = self.last_log()
        self.assertEqual(log.result, 'refused')
        self.assertEqual(len(log.reason), ctl.LOG_TEXT_LIMIT + 3)
        self.assertTrue(log.reason.endswith('...'))
        self.assertEqual(len(log.arguments), ctl.LOG_TEXT_LIMIT + 3)
        self.assertTrue(log.arguments.endswith('...'))

    def test_log_cannot_be_changed_even_with_sudo(self):
        self.rpc('ping', token=self.key)
        log = self.last_log()
        admin = self.env.ref('base.user_admin')
        for env_log in (log.sudo(), log.with_user(admin), log.with_user(self.mcp_admin)):
            with self.assertRaises(UserError):
                env_log.write({'reason': 'changed'})
            with self.assertRaises(UserError):
                env_log.unlink()
        self.assertTrue(log.exists())

    def test_only_mcp_admins_read_the_log(self):
        self.rpc('ping', token=self.key)
        Log = self.env['mcp.request.log']
        self.assertTrue(Log.with_user(self.mcp_admin).search([]))
        system_only = new_test_user(self.env, login='sys_not_mcp', groups='base.group_user,base.group_system')
        for user in (self.mcp_user, self.plain_user, system_only):
            with self.assertRaises(AccessError, msg=user.login):
                Log.with_user(user).search([])
        for mode in ('write', 'create', 'unlink'):
            self.assertFalse(self.env['ir.model.access'].with_user(self.mcp_admin).check(
                'mcp.request.log', mode, raise_exception=False), mode)


# ======================================================================
# Controller helpers and the rate counter
# ======================================================================
@tagged('post_install', '-at_install', 'mcp_access')
class TestSettingsAndAdminHelpers(SettingsCase):

    def test_write_log_values(self):
        with self.fake_request():
            ctl.write_log({'result': 'ok', 'arguments': {'a': 'é', 'n': 1}, 'reason': ['x'],
                           'record_ids': [3, 1, 2], 'rpc_method': 'test/one'})
        log = self.last_log()
        self.assertEqual(log.rpc_method, 'test/one')
        self.assertEqual(json.loads(log.arguments), {'a': 'é', 'n': 1})
        self.assertIn('é', log.arguments, 'written with ensure_ascii=False')
        self.assertEqual(log.reason, '["x"]')
        self.assertEqual((log.record_ids, log.record_count), ('3,1,2', 3))
        self.assertEqual(log.ip_address, '10.1.2.3')

    def test_write_log_keeps_given_ip_and_none_values(self):
        with self.fake_request():
            ctl.write_log({'result': 'refused', 'ip_address': '192.0.2.1', 'record_ids': '7'})
        log = self.last_log()
        self.assertEqual(log.ip_address, '192.0.2.1')
        self.assertEqual(log.record_ids, '7')
        self.assertFalse(log.arguments)
        self.assertFalse(log.reason)

    def test_write_log_truncates(self):
        limit = ctl.LOG_TEXT_LIMIT
        with self.fake_request():
            ctl.write_log({'result': 'ok', 'arguments': 'a' * (limit + 10), 'reason': 'r' * limit,
                           'record_ids': list(range(100000, 102000))})
        log = self.last_log()
        self.assertEqual(log.arguments, 'a' * limit + '...')
        self.assertEqual(log.reason, 'r' * limit, 'text of exactly the limit is not cut')
        self.assertEqual(log.record_count, 2000)
        self.assertEqual(len(log.record_ids), limit)

    def test_write_log_never_raises(self):
        before = self.log_count()
        with self.fake_request(), self.assertLogs(ctl.__name__, level='ERROR'):
            ctl.write_log({'result': 'not-a-valid-result'})
        self.assertEqual(self.log_count(), before)

    def test_client_ip(self):
        with self.fake_request(remote_addr='198.51.100.4'):
            self.assertEqual(ctl.client_ip(), '198.51.100.4')

    def test_base_url(self):
        cases = [
            # (proxy_mode, url_root, headers, expected)
            (False, 'http://odoo.example.com/', {}, 'http://odoo.example.com'),
            (False, 'http://odoo.example.com/', {'X-Forwarded-Proto': 'https'}, 'http://odoo.example.com'),
            (True, 'http://odoo.example.com/', {}, 'http://odoo.example.com'),
            (True, 'http://odoo.example.com/', {'X-Forwarded-Proto': 'https'}, 'https://odoo.example.com'),
            (True, 'http://odoo.example.com/', {'X-Forwarded-Proto': ' HTTPS , http'}, 'https://odoo.example.com'),
            (True, 'http://odoo.example.com/', {'X-Forwarded-Proto': 'http'}, 'http://odoo.example.com'),
            (True, 'https://odoo.example.com/', {'X-Forwarded-Proto': 'http'}, 'https://odoo.example.com'),
            (False, 'https://odoo.example.com:8443/', {}, 'https://odoo.example.com:8443'),
        ]
        for proxy, root, headers, expected in cases:
            with patch.dict(config.options, {'proxy_mode': proxy}), self.fake_request(root, headers):
                self.assertEqual(ctl.base_url(), expected, (proxy, root, headers))
                self.assertEqual(ctl.resource_url(), expected + '/mcp-access')
                self.assertEqual(ctl.issuer_url(), expected + '/mcp-access')
                self.assertEqual(ctl.resource_metadata_url(),
                                 expected + '/.well-known/oauth-protected-resource/mcp-access')

    def test_settings_helper(self):
        with self.fake_request():
            self.assertEqual(ctl.settings(), self.env['mcp.config'].get_settings())

    def test_proxy_mode_end_to_end(self):
        url = OAUTH_GET_URLS[0]
        headers = {'X-Forwarded-Proto': 'https'}
        plain = self.base_url()
        with patch.dict(config.options, {'proxy_mode': False}):
            self.assertEqual(self.url_open(url, headers=headers).json()['resource'], plain + MCP_PATH)
        with patch.dict(config.options, {'proxy_mode': True}):
            secure = 'https://' + plain[len('http://'):]
            self.assertEqual(self.url_open(url, headers=headers).json()['resource'], secure + MCP_PATH)
            data = self.url_open(OAUTH_GET_URLS[2], headers=headers).json()
            self.assertEqual(data['token_endpoint'], secure + MCP_PATH + '/oauth/token')
            data = self.url_open(url, headers=dict(headers, **{'X-Forwarded-Host': 'odoo.example.com'})).json()
            self.assertEqual(data['resource'], 'https://odoo.example.com/mcp-access')

    def test_client_ip_end_to_end(self):
        key = self.make_key(self.mcp_user)
        host = self.base_url()[len('http://'):]
        headers = {'X-Forwarded-For': '203.0.113.7', 'X-Forwarded-Host': host}
        with patch.dict(config.options, {'proxy_mode': False}):
            self.assertEqual(self.rpc('ping', token=key, headers=headers).status_code, 200)
            self.assertEqual(self.last_log().ip_address, '127.0.0.1')
        with patch.dict(config.options, {'proxy_mode': True}):
            self.assertEqual(self.rpc('ping', token=key, headers=headers).status_code, 200)
            self.assertEqual(self.last_log().ip_address, '203.0.113.7')

    def test_rate_hit(self):
        self.env.cr.execute('DELETE FROM mcp_rate_counter')
        with self.fake_request():
            self.assertEqual([ctl.rate_hit('k:a') for _i in range(3)], [1, 2, 3])
            self.assertEqual(ctl.rate_hit('k:b'), 1)
        self.assertEqual((self.counter_value('k:a'), self.counter_value('k:b')), (3, 1))

    def test_rate_hit_retries_serialization_failures(self):
        Counter = type(self.env['mcp.rate.counter'])
        calls = []

        def flaky(model, key):
            calls.append(key)
            if len(calls) < 3:
                raise psycopg2.errors.SerializationFailure('conflict')
            return 7

        with self.fake_request(), patch.object(Counter, '_hit', flaky):
            self.assertEqual(ctl.rate_hit('k:retry'), 7)
        self.assertEqual(len(calls), 3)

        def always(model, key):
            calls.append(key)
            raise psycopg2.errors.SerializationFailure('conflict')

        calls.clear()
        with self.fake_request(), patch.object(Counter, '_hit', always):
            with self.assertRaises(psycopg2.errors.SerializationFailure):
                ctl.rate_hit('k:retry')
        self.assertEqual(len(calls), 5)

    def test_rate_counter_gc(self):
        Counter = self.env['mcp.rate.counter']
        self.env.cr.execute('DELETE FROM mcp_rate_counter')
        Counter._hit('k:now')
        self.env.cr.execute("""INSERT INTO mcp_rate_counter (bucket_key, window_start, count) VALUES
            ('k:61min', (now() at time zone 'utc') - interval '61 minutes', 1),
            ('k:59min', (now() at time zone 'utc') - interval '59 minutes', 1)""")
        Counter._gc()
        self.assertEqual([self.counter_value(k) for k in ('k:now', 'k:61min', 'k:59min')], [1, 0, 1])

    def test_rate_counter_unique_per_minute(self):
        self.env.cr.execute('DELETE FROM mcp_rate_counter')
        self.env['mcp.rate.counter']._hit('k:unique')
        with self.assertRaises(psycopg2.errors.UniqueViolation), self.env.cr.savepoint(), \
                mute_logger('odoo.sql_db'):
            self.env.cr.execute("""INSERT INTO mcp_rate_counter (bucket_key, window_start, count)
                VALUES ('k:unique', date_trunc('minute', now() at time zone 'utc'), 1)""")

    def _token(self, user):
        self.make_key(user)
        return self.env['mcp.oauth.token'].sudo().search([('user_id', '=', user.id)], order='id desc', limit=1)

    def _last_used_is_now(self, token):
        self.env.cr.execute("SELECT last_used = (now() at time zone 'utc') FROM mcp_oauth_token WHERE id = %s",
                            [token.id])
        return self.env.cr.fetchone()[0]

    def test_touch_last_used(self):
        token = self._token(self.mcp_user)
        with self.fake_request():
            self.env.cr.execute('UPDATE mcp_oauth_token SET last_used = NULL WHERE id = %s', [token.id])
            ctl.touch_last_used('mcp_oauth_token', token.id)
            self.assertTrue(self._last_used_is_now(token))
            # Less than a minute ago: left alone.
            self.env.cr.execute("UPDATE mcp_oauth_token SET last_used = (now() at time zone 'utc') "
                                "- interval '30 seconds' WHERE id = %s", [token.id])
            ctl.touch_last_used('mcp_oauth_token', token.id)
            self.assertFalse(self._last_used_is_now(token))
            # More than a minute ago: updated.
            self.env.cr.execute("UPDATE mcp_oauth_token SET last_used = (now() at time zone 'utc') "
                                "- interval '2 minutes' WHERE id = %s", [token.id])
            ctl.touch_last_used('mcp_oauth_token', token.id)
            self.assertTrue(self._last_used_is_now(token))
            with self.assertRaises(AssertionError):
                ctl.touch_last_used('res_users', token.id)

    def test_touch_last_used_ignores_database_errors(self):
        @contextmanager
        def broken():
            raise psycopg2.OperationalError('could not serialize')
            yield  # pragma: no cover

        with self.fake_request(), patch.object(ctl, 'counter_cursor', broken):
            ctl.touch_last_used('mcp_oauth_token', 1)  # no exception

    def test_request_sets_last_used(self):
        key = self.make_key(self.mcp_user)
        token = self.env['mcp.oauth.token'].sudo().search([('user_id', '=', self.mcp_user.id)],
                                                          order='id desc', limit=1)
        self.assertFalse(token.last_used)
        self.assertEqual(self.rpc('ping', token=key).status_code, 200)
        self.env.invalidate_all()
        self.assertTrue(token.last_used)


# ======================================================================
# Groups: menus, model access, record rules, actions
# ======================================================================
MENUS = ('menu_mcp_root', 'menu_mcp_admin', 'menu_mcp_groups', 'menu_mcp_model_config',
         'menu_mcp_connections', 'menu_mcp_ai_apps', 'menu_mcp_activity', 'menu_mcp_all_changes',
         'menu_mcp_log', 'menu_mcp_config', 'menu_mcp_settings')
ADMIN_MENUS = set(MENUS) - {'menu_mcp_config', 'menu_mcp_settings'}

# model: (read, write, create, unlink) for MCP admin / MCP user / internal user
ACL = {
    'mcp.oauth.app': ('1111', '0000', '0000'),
    'mcp.oauth.client': ('1001', '0000', '0000'),
    'mcp.oauth.code': ('1000', '0000', '0000'),
    'mcp.oauth.token': ('1000', '1000', '0000'),
    'mcp.oauth.app.request': ('1000', '0000', '0000'),
    'mcp.request.log': ('1000', '0000', '0000'),
    'mcp.rate.counter': ('1000', '0000', '0000'),
    'mcp.tool': ('1000', '0000', '0000'),
    'mcp.model.config': ('1111', '0000', '0000'),
    'mcp.access.group': ('1111', '0000', '0000'),
    'mcp.access.group.model': ('1111', '0000', '0000'),
    'mcp.pending.change': ('1000', '1000', '1000'),
    'mcp.add.app.models': ('1110', '0000', '0000'),
}
MODES = ('read', 'write', 'create', 'unlink')

ADMIN_ACTIONS = ('action_mcp_access_group', 'action_mcp_model_config', 'action_mcp_oauth_app',
                 'action_mcp_pending_change', 'action_mcp_request_log')


@tagged('post_install', '-at_install', 'mcp_access')
class TestSettingsAndAdminSecurity(SettingsCase):

    def visible_menus(self, user):
        """MCP menus the user can reach: the menu and all its parents are visible."""
        visible = self.env['ir.ui.menu'].with_user(user)._visible_menu_ids()
        reachable = set()
        for name in MENUS:
            menu = self.env.ref('mcp_access_server.' + name)
            while menu and menu.id in visible:
                menu = menu.parent_id
            if not menu:
                reachable.add(name)
        return reachable

    def test_group_hierarchy(self):
        admin_group = self.env.ref('mcp_access_server.group_mcp_admin')
        user_group = self.env.ref('mcp_access_server.group_mcp_user')
        self.assertIn(user_group, admin_group.implied_ids)
        self.assertIn(self.env.ref('base.group_user'), user_group.implied_ids)
        self.assertIn(self.env.ref('base.user_admin'), admin_group.user_ids)
        self.assertTrue(self.mcp_admin.has_group('mcp_access_server.group_mcp_user'))

    def test_menus_per_group(self):
        self.assertEqual(self.visible_menus(self.plain_user), set())
        # MCP users have no MCP menu (the personal menus were removed on purpose).
        self.assertEqual(self.visible_menus(self.mcp_user), set())
        self.assertEqual(self.visible_menus(self.mcp_admin), ADMIN_MENUS)
        self.assertEqual(self.visible_menus(self.env.ref('base.user_admin')), set(MENUS))

    def test_model_access_per_group(self):
        Access = self.env['ir.model.access']
        for model, expected in ACL.items():
            for user, rights in zip((self.mcp_admin, self.mcp_user, self.plain_user), expected):
                got = ''.join('1' if Access.with_user(user).check(model, mode, raise_exception=False) else '0'
                              for mode in MODES)
                self.assertEqual(got, rights, '%s for %s' % (model, user.login))

    def test_token_rules(self):
        self.make_key(self.mcp_user)
        self.make_key(self.mcp_admin)
        Token = self.env['mcp.oauth.token']
        self.assertEqual(Token.with_user(self.mcp_user).search([]).user_id, self.mcp_user)
        self.assertEqual(Token.with_user(self.mcp_admin).search([]).user_id, self.mcp_user | self.mcp_admin)

    def test_pending_change_rules(self):
        mine = self.make_change(self.plain_user)
        other = self.make_change(self.mcp_user)
        Change = self.env['mcp.pending.change']
        self.assertEqual(Change.with_user(self.plain_user).search([('id', 'in', (mine | other).ids)]), mine)
        self.assertEqual(Change.with_user(self.mcp_user).search([('id', 'in', (mine | other).ids)]), other)
        self.assertEqual(Change.with_user(self.mcp_admin).search([('id', 'in', (mine | other).ids)]), mine | other)

    # --- actions ---------------------------------------------------------
    def view_spec(self, model_name, result, view_type):
        """The fields the web client reads for one view (top-level fields of its arch)."""
        model_fields = result['models'][model_name]
        model_fields = model_fields.get('fields', model_fields)
        arch = etree.fromstring(result['views'][view_type]['arch'])
        spec = {}
        for node in arch.xpath('//field[not(ancestor::field)]'):
            name = node.get('name')
            ftype = model_fields[name]['type']
            if ftype == 'many2one':
                spec[name] = {'fields': {'display_name': {}}}
            elif ftype in ('one2many', 'many2many'):
                spec[name] = {'fields': {}}
            else:
                spec[name] = {}
        if view_type == 'form':
            spec['display_name'] = {}  # breadcrumbs
        return spec

    def open_action(self, user, xmlid):
        """Load an action as the web client would: views, the list, then the first record's form."""
        action = self.env['ir.actions.actions'].with_user(user)._for_xml_id('mcp_access_server.' + xmlid)
        eval_ctx = {'uid': user.id, 'context_today': fields.Date.context_today}
        context = safe_eval(action.get('context') or '{}', eval_ctx)
        model_name = action['res_model']
        Model = self.env[model_name].with_user(user).with_context(context)
        view_types = action['view_mode'].split(',')
        result = Model.get_views([(False, v) for v in view_types] + [(False, 'search')])
        for view_type in view_types:
            self.assertIn(view_type, result['views'])
        domain = safe_eval(action.get('domain') or '[]', eval_ctx)
        records = Model.web_search_read(domain, self.view_spec(model_name, result, view_types[0]),
                                        limit=80)['records']
        if records and 'form' in view_types:
            Model.browse(records[0]['id']).web_read(self.view_spec(model_name, result, 'form'))
        return action, records

    def test_admin_actions_open_for_mcp_admin(self):
        self.make_key(self.mcp_user)
        self.rpc('ping', token=self.make_key(self.mcp_user))
        self.make_change(self.mcp_user)
        for xmlid in ADMIN_ACTIONS:
            _action, records = self.open_action(self.mcp_admin, xmlid)
            self.assertTrue(records, xmlid)

    def test_admin_actions_refused_for_users(self):
        for user in (self.mcp_user, self.plain_user):
            for xmlid in ('action_mcp_access_group', 'action_mcp_model_config', 'action_mcp_oauth_app',
                          'action_mcp_request_log'):
                with self.assertRaises(AccessError, msg='%s %s' % (user.login, xmlid)):
                    self.open_action(user, xmlid)

    def test_settings_action_for_system_admin(self):
        admin = self.env.ref('base.user_admin')
        action, _records = self.open_action(admin, 'action_mcp_settings')
        self.assertEqual(action['res_model'], 'res.config.settings')
        self.assertEqual(safe_eval(action['context'])['module'], 'mcp_access_server')

    def test_change_link_action_for_requester(self):
        """The link sent with each pending change opens Changes; the requester sees only their own."""
        mine = self.make_change(self.plain_user)
        self.make_change(self.mcp_user)
        self.assertIn('action-mcp_access_server.action_mcp_pending_change/%s' % mine.id, mine._link())
        _action, records = self.open_action(self.plain_user, 'action_mcp_pending_change')
        self.assertEqual([r['id'] for r in records if r['id'] >= mine.id], [mine.id])

    def test_actions_without_menu_still_open(self):
        """My Pending Changes, To Approve and Sign-ins have no menu (removed by decision) but still work."""
        mine = self.make_change(self.mcp_user)
        _action, records = self.open_action(self.mcp_user, 'action_mcp_my_pending_change')
        self.assertIn(mine.id, [r['id'] for r in records])
        _action, records = self.open_action(self.mcp_admin, 'action_mcp_pending_change_to_approve')
        self.make_key(self.mcp_user)
        self.make_key(self.mcp_admin)
        _action, records = self.open_action(self.mcp_user, 'action_mcp_oauth_token')
        tokens = self.env['mcp.oauth.token'].browse([r['id'] for r in records])
        self.assertEqual(tokens.user_id, self.mcp_user)

    def test_wizard_view_loads(self):
        result = self.env['mcp.add.app.models'].with_user(self.mcp_admin).get_views([(False, 'form')])
        self.assertIn('action_add', result['views']['form']['arch'])

    def test_example_groups_server_action(self):
        """The "Create example groups" action is offered to MCP administrators, so it must work for
        one who is not also an Odoo Settings administrator."""
        action = self.env.ref('mcp_access_server.action_mcp_create_example_groups')
        Group = self.env['mcp.access.group']
        ctx = {'active_model': 'mcp.access.group'}
        with self.assertRaises(AccessError):
            action.with_user(self.mcp_user).with_context(ctx).run()
        result = action.with_user(self.mcp_admin).with_context(ctx).run()
        self.assertEqual(result['res_model'], 'mcp.access.group')
        self.assertEqual(Group.with_context(active_test=False).search_count([('example_key', '!=', False)]), 5)
