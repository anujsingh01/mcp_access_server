"""Go4WhatsUp OTP registration gate (HTTP to Go4WhatsUp is mocked, no real API call)."""
from unittest.mock import patch

from odoo.exceptions import RedirectWarning, UserError

from ..models import mcp_registration as reg
from .common import McpHttpCase

REQUESTS_POST = 'odoo.addons.mcp_access_server.models.mcp_registration.requests.post'


class FakeResponse:
    def __init__(self, body, status=200):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class TestRegistration(McpHttpCase):

    def setUp(self):
        super().setUp()
        self.env['ir.config_parameter'].sudo().set_param(reg.REGISTERED_PARAM, False)
        self.Reg = self.env['mcp.registration'].with_context(mcp_check_registration=True)
        self.uae = self.env.ref('base.ae')

    def _wizard(self, **vals):
        return self.Reg.create(dict({'name': 'Test User', 'email': 'test@example.com',
                                     'country_id': self.uae.id, 'phone': '+971 50 123 4567'}, **vals))

    def _register(self):
        wizard = self._wizard()
        with patch(REQUESTS_POST, return_value=FakeResponse({'ErrorCode': 200})):
            wizard.action_send_otp()
            wizard.otp = '654321'
            return wizard.action_verify_otp()

    # ---- popup ----------------------------------------------------------------------------------
    def test_install_popup_todo(self):
        todo = self.env.ref('mcp_access_server.todo_mcp_registration')
        self.assertEqual(todo.action_id.id, self.env.ref('mcp_access_server.action_mcp_registration').id)

    # ---- OTP flow -------------------------------------------------------------------------------
    def test_signup_and_verify(self):
        wizard = self._wizard()
        with patch(REQUESTS_POST, return_value=FakeResponse({'ErrorCode': 200})) as post:
            wizard.action_send_otp()
        self.assertEqual(post.call_args.kwargs['json'], {
            'moduleName': 'MCP_SERVER', 'email': 'test@example.com', 'name': 'Test User',
            'mobile': '501234567', 'countryCode': '+971'})
        self.assertEqual(wizard.state, 'otp')

        wizard.otp = '123456'
        with patch(REQUESTS_POST, return_value=FakeResponse({'ErrorCode': 400,
                                                             'ErrorMessage': 'please enter valid otp.'})):
            wizard.action_verify_otp()
        self.assertEqual(wizard.attempts, 1)
        self.assertIn('Invalid OTP', wizard.error_message)
        self.assertFalse(self.Reg._is_registered())

        wizard.otp = '654321'
        with patch(REQUESTS_POST, return_value=FakeResponse({'ErrorCode': '200'})) as post:
            action = wizard.action_verify_otp()
        self.assertEqual(post.call_args.kwargs['json'], {
            'moduleName': 'MCP_SERVER', 'email': 'test@example.com', 'mobile': '501234567', 'otp': '654321'})
        self.assertTrue(self.Reg._is_registered())
        self.assertEqual(action['res_model'], 'res.config.settings')
        self.assertEqual(action['target'], 'main')
        self.Reg._ensure_registered()  # no longer raises

    def test_module_name_override(self):
        self.env['ir.config_parameter'].sudo().set_param(reg.MODULE_NAME_PARAM, 'OTHER')
        with patch(REQUESTS_POST, return_value=FakeResponse({'ErrorCode': 200})) as post:
            self._wizard().action_send_otp()
        self.assertEqual(post.call_args.kwargs['json']['moduleName'], 'OTHER')

    def test_resend_cooldown_and_attempt_limit(self):
        wizard = self._wizard()
        with patch(REQUESTS_POST, return_value=FakeResponse({'ErrorCode': 200})):
            wizard.action_send_otp()
            with self.assertRaisesRegex(UserError, 'Please wait'):
                wizard.action_resend_otp()
        wizard.attempts = reg.MAX_VERIFY_ATTEMPTS
        wizard.otp = '111111'
        with self.assertRaisesRegex(UserError, 'Too many'):
            wizard.action_verify_otp()

    def test_signup_api_error(self):
        wizard = self._wizard()
        with patch(REQUESTS_POST, return_value=FakeResponse({'ErrorCode': 500, 'ErrorMessage': 'Mobile blocked'})):
            with self.assertRaisesRegex(UserError, 'Mobile blocked'):
                wizard.action_send_otp()
        with patch(REQUESTS_POST, return_value=FakeResponse({}, status=502)):
            with self.assertRaises(UserError):
                wizard.action_send_otp()

    def test_invalid_details(self):
        with self.assertRaises(UserError):
            self._wizard(email='not-an-email').action_send_otp()
        with self.assertRaises(UserError):
            self._wizard(phone='+91 9876543210').action_send_otp()  # wrong country prefix
        with self.assertRaises(UserError):
            self._wizard(phone='').action_send_otp()

    # ---- what is blocked ------------------------------------------------------------------------
    def test_admin_gets_activate_button_others_do_not(self):
        with self.assertRaises(RedirectWarning):
            self.Reg.with_user(self.mcp_admin)._ensure_registered()
        with self.assertRaises(UserError) as cm:
            self.Reg.with_user(self.mcp_user)._ensure_registered()
        self.assertNotIsInstance(cm.exception, RedirectWarning)
        with self.assertRaises(UserError):
            self._wizard().with_user(self.mcp_user).action_send_otp()

    def test_admin_without_settings_lands_on_access_groups(self):
        action = self.Reg.with_user(self.mcp_admin)._action_after_registration()
        self.assertEqual(action['res_model'], 'mcp.access.group')

    def test_enabling_server_needs_registration(self):
        settings = self.env['res.config.settings'].with_context(mcp_check_registration=True)
        with self.assertRaises(RedirectWarning):
            settings.create({'mcp_enabled': True}).execute()
        settings.create({'mcp_enabled': False}).execute()  # switching off is always allowed
        self._register()
        settings.create({'mcp_enabled': True}).execute()

    def test_approving_app_needs_registration(self):
        app = self.env['mcp.oauth.app'].create({'name': 'Pending app', 'match_type': 'redirect',
                                                'match_value': 'https://pending.example', 'state': 'pending'})
        with self.assertRaises(RedirectWarning):
            app.with_context(mcp_check_registration=True).action_approve()
        self.assertEqual(app.state, 'pending')

    def test_mcp_endpoint_refuses_until_registered(self):
        token = self.make_key(self.mcp_user)
        with patch.object(reg, 'CHECK_IN_TESTS', True):
            response = self.rpc('tools/list', token=token)
            self.assertEqual(response.status_code, 403)
            self.assertIn('not activated', response.text)
            self.assertEqual(self.last_log().result, 'refused')
            self._register()
            response = self.rpc('tools/list', token=token)
            self.assertEqual(response.status_code, 200, response.text)

    def test_oauth_authorize_refuses_until_registered(self):
        self.authenticate('mcp_user', 'mcp_user_pw_123')
        with patch.object(reg, 'CHECK_IN_TESTS', True):
            page = self.url_open('/mcp-access/oauth/authorize', params={'client_id': 'x'})
        self.assertEqual(page.status_code, 403)
        self.assertIn('not activated', page.text)

    def test_gate_off_in_ordinary_tests(self):
        self.assertTrue(self.env['mcp.registration']._is_active())
