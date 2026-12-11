"""Go4WhatsUp OTP registration gate.

Right after installation a popup asks for name / email / country / mobile, calls the Go4WhatsUp
``signup`` API (sends an OTP) and then ``verifyOtp``. Until the OTP is verified the MCP server is
blocked: the /mcp-access endpoint and the OAuth sign-in refuse every request, the server cannot be
switched on in Settings and AI apps cannot be approved.

The registration is instance-wide and stored in ``ir.config_parameter``.
"""
import logging
import re
import time

import requests

import odoo.modules.module
from odoo import _, api, fields, models
from odoo.exceptions import RedirectWarning, UserError

try:  # optional: better per-country phone validation when available
    import phonenumbers
except ImportError:  # pragma: no cover - depends on the server
    phonenumbers = None

_logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Go4WhatsUp API
# ---------------------------------------------------------------------------
GO4_SIGNUP_URL = 'https://oclapi.go4whatsup.com/custom/signup'
GO4_VERIFY_URL = 'https://oclapi.go4whatsup.com/custom/verifyOtp'
GO4_TIMEOUT = (5, 20)  # (connect, read) seconds
GO4_SUCCESS_CODE = 200  # Go4WhatsUp success flag in the JSON body ("ErrorCode")
GO4_INVALID_OTP_MESSAGE = 'please enter valid otp.'

#: ``moduleName`` sent to Go4WhatsUp. Can be overridden with the system parameter below.
GO4_MODULE_NAME = 'MCP_SERVER'
MODULE_NAME_PARAM = 'mcp_access_server.go4_module_name'

# registration state (ir.config_parameter)
REGISTERED_PARAM = 'mcp_access_server.registered'
REGISTERED_EMAIL_PARAM = 'mcp_access_server.registered_email'
REGISTERED_MOBILE_PARAM = 'mcp_access_server.registered_mobile'
REGISTERED_NAME_PARAM = 'mcp_access_server.registered_name'
REGISTERED_AT_PARAM = 'mcp_access_server.registered_at'

REGISTRATION_GROUPS = ('mcp_access_server.group_mcp_admin',)

OTP_LENGTH = 6
RESEND_COOLDOWN = 30  # seconds between two OTP requests
MAX_VERIFY_ATTEMPTS = 5  # wrong OTPs allowed per sent OTP
NAME_MAX_LENGTH = 100

NOT_ACTIVATED_MESSAGE = ('MCP Server is not activated yet. An Odoo administrator must verify a mobile '
                         'number with an OTP (MCP Server > Access > Activate (OTP)) first.')

#: Tests set this to True to check the gate (it is skipped in automated tests otherwise).
CHECK_IN_TESTS = False

#: When True, the MCP server answers only after the OTP registration is done.
#: Set to False to switch the gate off (automated tests check the gate either way).
OTP_GATE_ENABLED = True

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                       r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.[A-Za-z]{2,63}$")
_PHONE_FORMATTING_RE = re.compile(r'[\s\-().]')
_DIGITS_RE = re.compile(r'^[0-9]+$')


class Go4ApiError(Exception):
    """Transport / format error. ``args[0]`` is safe to show to the user."""


def _call_go4(env, url, payload, endpoint):
    """POST ``payload`` to Go4WhatsUp and return the decoded JSON dict (payload is never logged)."""
    try:
        response = requests.post(url, json=payload, timeout=GO4_TIMEOUT,
                                 headers={'Content-Type': 'application/json'})
    except requests.exceptions.Timeout:
        _logger.warning('Go4WhatsUp %s: request timed out', endpoint)
        raise Go4ApiError(env._('The OTP service is taking too long to respond. Please try again in a moment.'))
    except requests.exceptions.RequestException as exc:
        _logger.warning('Go4WhatsUp %s: connection error (%s)', endpoint, type(exc).__name__)
        raise Go4ApiError(env._('We could not reach the OTP service. Please try again in a moment.'))
    if response.status_code != 200:
        _logger.warning('Go4WhatsUp %s: HTTP %s', endpoint, response.status_code)
        raise Go4ApiError(env._('The OTP service is temporarily unavailable. Please try again later.'))
    try:
        result = response.json()
    except ValueError:
        result = None
    if not isinstance(result, dict):
        _logger.warning('Go4WhatsUp %s: unexpected response', endpoint)
        raise Go4ApiError(env._('The OTP service sent an unexpected response. Please try again later.'))
    _logger.info('Go4WhatsUp %s: ErrorCode=%s', endpoint, result.get('ErrorCode'))
    return result


def _is_success(result):
    code = result.get('ErrorCode')
    return code == GO4_SUCCESS_CODE or code == str(GO4_SUCCESS_CODE)


def _api_message(result):
    message = result.get('ErrorMessage')
    if isinstance(message, str) and message.strip() and len(message) <= 200:
        return message.strip()
    return None


def _clean_phone(env, raw, country):
    """Return (national number digits, error) for ``country``."""
    raw = (raw or '').strip()
    if not raw:
        return '', env._('Please enter your mobile number.')
    code = str(country.phone_code)
    number = _PHONE_FORMATTING_RE.sub('', raw)
    wrong_prefix = env._('This number does not match the selected country (+%s).', code)
    if number.startswith('+'):
        number = number[1:]
        if not number.startswith(code):
            return raw, wrong_prefix
        number = number[len(code):]
    elif number.startswith('00'):
        if not number.startswith('00' + code):
            return raw, wrong_prefix
        number = number[2 + len(code):]
    if not _DIGITS_RE.match(number):
        return raw, env._('The mobile number can only contain digits.')
    number = number.lstrip('0')
    invalid = env._('Please enter a valid mobile number for %(country)s (+%(code)s).',
                    country=country.name, code=code)
    if phonenumbers is not None:
        try:
            parsed = phonenumbers.parse(number, country.code)
        except phonenumbers.NumberParseException:
            return raw, invalid
        if parsed.country_code != int(code) or not phonenumbers.is_valid_number(parsed):
            return raw, invalid
        return str(parsed.national_number), None
    if 4 <= len(number) <= 14 and len(code) + len(number) <= 15:
        return number, None
    return raw, invalid


class McpRegistration(models.TransientModel):
    _name = 'mcp.registration'
    _description = 'MCP Server - OTP registration'

    state = fields.Selection([('details', 'Details'), ('otp', 'OTP')], default='details', required=True)
    name = fields.Char('Name', default=lambda self: self.env.user.name)
    email = fields.Char('Email', default=lambda self: self.env.user.email or self.env.company.email)
    country_id = fields.Many2one('res.country', 'Country', default=lambda self: self.env.company.country_id)
    phone = fields.Char('Mobile Number')
    otp = fields.Char('OTP')
    # snapshot of what the OTP was sent for (verification never uses the editable fields)
    sent_name = fields.Char(readonly=True)
    sent_email = fields.Char(readonly=True)
    sent_mobile = fields.Char(readonly=True)
    sent_country_code = fields.Char(readonly=True)
    sent_at = fields.Float(readonly=True)
    attempts = fields.Integer(readonly=True)
    info_message = fields.Char(readonly=True)
    error_message = fields.Char(readonly=True)

    # ---- registration state -----------------------------------------------------------------------
    @api.model
    def _is_registered(self):
        return self.env['ir.config_parameter'].sudo().get_param(REGISTERED_PARAM) == 'True'

    @api.model
    def _gate_skipped(self):
        """The gate is skipped in automated tests (unless ``CHECK_IN_TESTS`` or the
        ``mcp_check_registration`` context key is set) so the existing test-suite runs unchanged."""
        return bool(odoo.modules.module.current_test) and not CHECK_IN_TESTS \
            and not self.env.context.get('mcp_check_registration')

    @api.model
    def _is_active(self):
        """True when the MCP server may serve requests (used by the controllers)."""
        if not OTP_GATE_ENABLED and not odoo.modules.module.current_test:
            return True
        return self._is_registered() or self._gate_skipped()

    @api.model
    def _can_register(self):
        return any(self.env.user.has_group(g) for g in REGISTRATION_GROUPS)

    @api.model
    def _module_name(self):
        return self.env['ir.config_parameter'].sudo().get_param(MODULE_NAME_PARAM) or GO4_MODULE_NAME

    @api.model
    def _action_register(self):
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'view_mode': 'form',
                'views': [(self.env.ref('mcp_access_server.view_mcp_registration_form').id, 'form')],
                'target': 'new', 'name': _('MCP Server - User Verification')}

    @api.model
    def _ensure_registered(self):
        """Raise unless the OTP registration is done."""
        if self._is_active():
            return
        message = _('MCP Server is not activated yet. Verify your mobile number with an OTP '
                    'to start using the module.')
        if self._can_register():
            raise RedirectWarning(message, self.env.ref('mcp_access_server.action_mcp_registration').id,
                                  _('Activate now'))
        raise UserError(message + '\n' + _('Please ask your administrator to activate it.'))

    # ---- wizard helpers ---------------------------------------------------------------------------
    def _check_access_register(self):
        if not self._can_register():
            raise UserError(_('Only an MCP Server administrator can activate the module.'))

    def _reopen(self, **vals):
        vals.setdefault('error_message', False)
        self.write(vals)
        action = self._action_register()
        action['res_id'] = self.id
        return action

    def _signup_payload(self):
        return {
            'moduleName': self._module_name(),
            'email': self.sent_email,
            'name': self.sent_name,
            'mobile': self.sent_mobile,
            'countryCode': self.sent_country_code,
        }

    def _validate_details(self):
        name = ' '.join((self.name or '').split())
        if not name:
            raise UserError(_('Please enter your name.'))
        if len(name) > NAME_MAX_LENGTH:
            raise UserError(_('Name must be at most %s characters.', NAME_MAX_LENGTH))
        email = (self.email or '').strip().lower()
        if not email:
            raise UserError(_('Please enter your email address.'))
        if len(email) > 254 or not _EMAIL_RE.match(email):
            raise UserError(_('Please enter a valid email address (for example name@company.com).'))
        country = self.country_id
        if not country:
            raise UserError(_('Please select your country.'))
        if not country.phone_code:
            raise UserError(_('The selected country has no calling code. Please select another country.'))
        mobile, error = _clean_phone(self.env, self.phone, country)
        if error:
            raise UserError(error)
        return {'sent_name': name, 'sent_email': email, 'sent_mobile': mobile,
                'sent_country_code': '+%s' % country.phone_code}

    # ---- buttons ----------------------------------------------------------------------------------
    def action_send_otp(self):
        self.ensure_one()
        self._check_access_register()
        self.write(self._validate_details())
        try:
            result = _call_go4(self.env, GO4_SIGNUP_URL, self._signup_payload(), 'signup')
        except Go4ApiError as exc:
            raise UserError(exc.args[0])
        if not _is_success(result):
            raise UserError(_api_message(result) or _('We could not send the OTP. Please check your details '
                                                       'and try again.'))
        return self._reopen(state='otp', sent_at=time.time(), attempts=0, otp=False,
                            info_message=_('An OTP has been sent to your email %s.', self.sent_email))

    def action_resend_otp(self):
        self.ensure_one()
        self._check_access_register()
        if self.state != 'otp' or not self.sent_mobile:
            return self._reopen(state='details')
        wait = int(self.sent_at + RESEND_COOLDOWN - time.time())
        if wait > 0:
            raise UserError(_('Please wait %s seconds before requesting a new OTP.', wait))
        try:
            result = _call_go4(self.env, GO4_SIGNUP_URL, self._signup_payload(), 'signup (resend)')
        except Go4ApiError as exc:
            raise UserError(exc.args[0])
        if not _is_success(result):
            raise UserError(_api_message(result) or _('We could not resend the OTP. Please try again later.'))
        return self._reopen(sent_at=time.time(), attempts=0, otp=False,
                            info_message=_('A new OTP has been sent to your email %s.', self.sent_email))

    def action_back(self):
        self.ensure_one()
        return self._reopen(state='details', otp=False, info_message=False)

    def action_verify_otp(self):
        self.ensure_one()
        self._check_access_register()
        if self.state != 'otp' or not self.sent_mobile:
            return self._reopen(state='details')
        otp = (self.otp or '').strip()
        if not otp:
            raise UserError(_('Please enter the OTP.'))
        if not _DIGITS_RE.match(otp) or len(otp) != OTP_LENGTH:
            raise UserError(_('The OTP must be exactly %s digits.', OTP_LENGTH))
        if self.attempts >= MAX_VERIFY_ATTEMPTS:
            raise UserError(_('Too many incorrect attempts. Please request a new OTP.'))

        payload = {'moduleName': self._module_name(), 'email': self.sent_email,
                   'mobile': self.sent_mobile, 'otp': otp}
        try:
            result = _call_go4(self.env, GO4_VERIFY_URL, payload, 'verifyOtp')
        except Go4ApiError as exc:
            raise UserError(exc.args[0])

        if not _is_success(result):
            attempts = self.attempts + 1
            message = _api_message(result) or ''
            lowered = message.lower()
            if 'expire' in lowered:
                error = _('This OTP has expired. Please click "Resend OTP" to get a new one.')
            elif lowered == GO4_INVALID_OTP_MESSAGE or 'invalid' in lowered or 'valid otp' in lowered:
                left = MAX_VERIFY_ATTEMPTS - attempts
                error = (_('Invalid OTP. Please check the code and try again (%s attempts left).', left)
                         if left > 0 else _('Invalid OTP. Too many incorrect attempts, please request a new OTP.'))
            else:
                error = message or _('We could not verify the OTP. Please try again or request a new OTP.')
            # keep the attempt counter (a UserError would roll it back)
            return self._reopen(attempts=attempts, otp=False, info_message=False, error_message=error)

        icp = self.env['ir.config_parameter'].sudo()
        icp.set_param(REGISTERED_PARAM, 'True')
        icp.set_param(REGISTERED_NAME_PARAM, self.sent_name)
        icp.set_param(REGISTERED_EMAIL_PARAM, self.sent_email)
        icp.set_param(REGISTERED_MOBILE_PARAM, '%s %s' % (self.sent_country_code, self.sent_mobile))
        icp.set_param(REGISTERED_AT_PARAM, fields.Datetime.to_string(fields.Datetime.now()))
        _logger.info('MCP Server activated via Go4WhatsUp OTP (uid %s)', self.env.uid)
        return self._action_after_registration()

    @api.model
    def _action_after_registration(self):
        """After activation: straight to the MCP Server settings (where the server is switched on),
        replacing the popup. MCP administrators without Settings access go to the Access Groups."""
        xml_id = ('mcp_access_server.action_mcp_settings' if self.env.user.has_group('base.group_system')
                  else 'mcp_access_server.action_mcp_access_group')
        action = self.env['ir.actions.act_window']._for_xml_id(xml_id)
        action['target'] = 'main'
        return action
