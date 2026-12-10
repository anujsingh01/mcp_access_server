import json
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..server import oauth_utils, tokens
from .mcp_config import (ACCESS_TOKEN_LIFETIME_MINUTES, CODE_LIFETIME_MINUTES,
                         REFRESH_TOKEN_LIFETIME_DAYS)

CIMD_REFRESH_HOURS = 24


class McpOAuthApp(models.Model):
    """An AI app that the administrator approves or blocks.

    Apps are recognised by their Client ID Metadata Document URL (Claude,
    ChatGPT, Claude Code) or, for apps that register themselves (DCR, e.g.
    Cursor), by the origin of their sign-in return address. Every new
    registration of an approved app is accepted at once; an unknown app
    waits as pending.
    """
    _name = 'mcp.oauth.app'
    _description = 'MCP AI App'
    _order = 'state, name'

    name = fields.Char(required=True)
    match_type = fields.Selection(
        [('cimd', 'Client metadata URL'), ('redirect', 'Sign-in return address')],
        required=True, string='Recognised by')
    match_value = fields.Char(required=True, string='URL / address')
    state = fields.Selection(
        [('pending', 'Waiting for approval'), ('approved', 'Approved'), ('blocked', 'Blocked')],
        default='pending', required=True)
    approved_by_id = fields.Many2one('res.users', readonly=True)
    approved_date = fields.Datetime(readonly=True)
    client_ids = fields.One2many('mcp.oauth.client', 'app_id', string='Registrations')
    access_request_ids = fields.One2many('mcp.oauth.app.request', 'app_id', string='Asked by')
    access_request_count = fields.Integer(compute='_compute_access_request_count', string='Users asking')
    token_ids = fields.One2many('mcp.oauth.token', 'app_id', string='Sign-ins')
    user_count = fields.Integer(compute='_compute_usage', string='Users')
    last_sign_in = fields.Datetime(compute='_compute_usage')

    _match_unique = models.Constraint('UNIQUE (match_type, match_value)',
                                      'This AI app is already registered.')

    @api.depends('access_request_ids')
    def _compute_access_request_count(self):
        for app in self:
            app.access_request_count = len(app.access_request_ids)

    @api.depends('token_ids')
    def _compute_usage(self):
        for app in self:
            tokens_ = app.token_ids
            app.user_count = len(tokens_.user_id)
            app.last_sign_in = max(tokens_.mapped('create_date'), default=False)

    def action_approve(self):
        self.env['mcp.registration']._ensure_registered()
        self.write({'state': 'approved', 'approved_by_id': self.env.uid,
                    'approved_date': fields.Datetime.now()})

    def action_block(self):
        self.write({'state': 'blocked'})
        # Blocking ends every sign-in of this app at once.
        self.sudo().token_ids.filtered(lambda t: not t.revoked_date)._revoke()

    @api.model
    def _find_or_create(self, match_type, match_value, name):
        app = self.sudo().search([('match_type', '=', match_type), ('match_value', '=', match_value)], limit=1)
        if not app:
            if match_type == 'cimd' and match_value in oauth_utils.CIMD_VENDOR_NAMES:
                name = oauth_utils.CIMD_VENDOR_NAMES[match_value]
            vals = {'name': (name or match_value)[:128], 'match_type': match_type, 'match_value': match_value}
            if match_type == 'cimd' and match_value in oauth_utils.CIMD_VENDOR_PREFIXES:
                # Apps of this vendor recorded one per connector (before vendors
                # were grouped) keep their decision: blocked wins over approved.
                earlier = self.sudo().search([('match_type', '=', 'cimd'),
                                              ('match_value', '=like', match_value + '%')])
                approved = earlier.filtered(lambda a: a.state == 'approved')[:1]
                if 'blocked' in earlier.mapped('state'):
                    vals['state'] = 'blocked'
                elif approved:
                    vals.update(state='approved', approved_by_id=approved.approved_by_id.id,
                                approved_date=approved.approved_date)
            app = self.sudo().create(vals)
        return app


class McpOAuthAppRequest(models.Model):
    """An Odoo user who tried to sign in with an AI app that is not approved.

    Shown on the AI app so the administrator sees who is asking before approving.
    One line per user and app; repeated attempts update it.
    """
    _name = 'mcp.oauth.app.request'
    _description = 'MCP AI App Access Request'
    _order = 'last_request desc, id desc'

    app_id = fields.Many2one('mcp.oauth.app', required=True, ondelete='cascade', index=True, readonly=True)
    user_id = fields.Many2one('res.users', required=True, ondelete='cascade', readonly=True)
    first_request = fields.Datetime('First asked', readonly=True)
    last_request = fields.Datetime('Last asked', readonly=True)
    attempts = fields.Integer(readonly=True, default=1)
    app_state = fields.Selection(related='app_id.state', string='App status')

    _app_user_unique = models.Constraint('UNIQUE (app_id, user_id)', 'One line per user and AI app.')

    @api.model
    def _note(self, app, user):
        now = fields.Datetime.now()
        line = self.sudo().search([('app_id', '=', app.id), ('user_id', '=', user.id)], limit=1)
        if line:
            line.write({'last_request': now, 'attempts': line.attempts + 1})
        else:
            self.sudo().create({'app_id': app.id, 'user_id': user.id,
                                'first_request': now, 'last_request': now})


class McpOAuthClient(models.Model):
    """One OAuth client registration (from DCR or a fetched metadata document)."""
    _name = 'mcp.oauth.client'
    _description = 'MCP OAuth Client Registration'
    _order = 'create_date desc, id desc'

    client_id = fields.Char(required=True, index=True, readonly=True)
    name = fields.Char(readonly=True)
    app_id = fields.Many2one('mcp.oauth.app', required=True, ondelete='cascade', index=True, readonly=True)
    registration = fields.Selection([('cimd', 'Metadata document'), ('dcr', 'Self-registered')],
                                    required=True, readonly=True)
    redirect_uris = fields.Text(readonly=True, help='JSON list')
    metadata = fields.Text(readonly=True)
    fetched_date = fields.Datetime(readonly=True)

    _client_id_unique = models.Constraint('UNIQUE (client_id)', 'Client ID must be unique.')

    def _redirect_uri_list(self):
        self.ensure_one()
        try:
            return json.loads(self.redirect_uris or '[]')
        except ValueError:
            return []

    # ------------------------------------------------------------------
    @api.model
    def _register_dcr(self, payload):
        """Dynamic Client Registration (RFC 7591). Returns the new client."""
        if not isinstance(payload, dict):
            raise oauth_utils.OAuthError('invalid_client_metadata', 'Body must be a JSON object')
        redirect_uris = payload.get('redirect_uris')
        if not isinstance(redirect_uris, list) or not redirect_uris or len(redirect_uris) > 10 \
                or not all(isinstance(u, str) and oauth_utils.valid_redirect_uri(u) for u in redirect_uris):
            raise oauth_utils.OAuthError('invalid_redirect_uri',
                                         'redirect_uris must be HTTPS or loopback addresses')
        origins = {oauth_utils.redirect_origin(u) for u in redirect_uris}
        if len(origins) != 1:
            raise oauth_utils.OAuthError('invalid_redirect_uri',
                                         'All redirect_uris must use the same address')
        grant_types = payload.get('grant_types') or ['authorization_code', 'refresh_token']
        if not isinstance(grant_types, list) or not all(isinstance(g, str) for g in grant_types) \
                or not set(grant_types) <= {'authorization_code', 'refresh_token'}:
            raise oauth_utils.OAuthError('invalid_client_metadata', 'Unsupported grant_types')
        name = payload.get('client_name') if isinstance(payload.get('client_name'), str) else ''
        app = self.env['mcp.oauth.app']._find_or_create('redirect', origins.pop(), name)
        return self.sudo().create({
            'client_id': 'mcp-dcr-' + tokens.new_secret('')[:32],
            'name': (name or app.name)[:128],
            'app_id': app.id,
            'registration': 'dcr',
            'redirect_uris': json.dumps(redirect_uris),
            'metadata': json.dumps({k: payload[k] for k in ('client_name', 'client_uri', 'software_id')
                                    if isinstance(payload.get(k), str)}),
        })

    @api.model
    def _resolve(self, client_id):
        """Find a client by client_id; fetch the metadata document for URL client IDs."""
        if not client_id or not isinstance(client_id, str) or len(client_id) > 512:
            raise oauth_utils.OAuthError('invalid_client', 'Missing or invalid client_id')
        client = self.sudo().search([('client_id', '=', client_id)], limit=1)
        if not oauth_utils.is_cimd_client_id(client_id):
            if not client:
                raise oauth_utils.OAuthError('invalid_client', 'Unknown client_id')
            return client
        stale = not client or not client.fetched_date or \
            client.fetched_date < fields.Datetime.now() - timedelta(hours=CIMD_REFRESH_HOURS)
        if stale:
            document = oauth_utils.fetch_cimd(client_id)
            vals = {
                'name': str(document.get('client_name') or client_id)[:128],
                'redirect_uris': json.dumps(document['redirect_uris']),
                'metadata': json.dumps(document)[:8000],
                'fetched_date': fields.Datetime.now(),
            }
            if client:
                client.write(vals)
            else:
                app = self.env['mcp.oauth.app']._find_or_create(
                    'cimd', oauth_utils.cimd_app_key(client_id), vals['name'])
                client = self.sudo().create(dict(vals, client_id=client_id, app_id=app.id,
                                                 registration='cimd'))
        key = oauth_utils.cimd_app_key(client_id)
        if client.app_id.match_type == 'cimd' and client.app_id.match_value != key:
            # Registered before the vendor's connectors were grouped into one app.
            client.sudo().app_id = self.env['mcp.oauth.app']._find_or_create('cimd', key, client.name)
        return client


class McpOAuthCode(models.Model):
    _name = 'mcp.oauth.code'
    _description = 'MCP OAuth Authorization Code'

    code_index = fields.Char(required=True, index=True)
    code_hash = fields.Char(required=True)
    client_id = fields.Many2one('mcp.oauth.client', required=True, ondelete='cascade')
    user_id = fields.Many2one('res.users', required=True, ondelete='cascade')
    redirect_uri = fields.Char(required=True)
    code_challenge = fields.Char(required=True)
    resource = fields.Char(required=True)
    scope = fields.Char()
    expires = fields.Datetime(required=True)
    used = fields.Boolean()

    @api.model
    def _issue(self, client, user, redirect_uri, code_challenge, resource, scope):
        code = tokens.new_secret(tokens.CODE_PREFIX)
        self.sudo().create({
            'code_index': tokens.secret_index(code),
            'code_hash': tokens.hash_secret(code),
            'client_id': client.id,
            'user_id': user.id,
            'redirect_uri': redirect_uri,
            'code_challenge': code_challenge,
            'resource': resource,
            'scope': scope or 'mcp',
            'expires': fields.Datetime.now() + timedelta(minutes=CODE_LIFETIME_MINUTES),
        })
        return code

    @api.model
    def _gc(self):
        self.sudo().search([('expires', '<', fields.Datetime.now() - timedelta(days=1))]).unlink()


class McpOAuthToken(models.Model):
    """An OAuth sign-in: one access token and its refresh token.

    Refreshing replaces the row (rotation). Presenting a refresh token that
    was already used revokes every sign-in of that user with that app.
    """
    _name = 'mcp.oauth.token'
    _description = 'MCP Sign-in'
    _order = 'create_date desc, id desc'

    user_id = fields.Many2one('res.users', required=True, index=True, ondelete='cascade', readonly=True)
    client_id = fields.Many2one('mcp.oauth.client', required=True, ondelete='cascade', readonly=True)
    app_id = fields.Many2one(related='client_id.app_id', store=True, index=True)
    access_index = fields.Char(index=True, readonly=True)
    access_hash = fields.Char(readonly=True, groups='base.group_system')
    access_expires = fields.Datetime(readonly=True)
    refresh_index = fields.Char(index=True, readonly=True)
    refresh_hash = fields.Char(readonly=True, groups='base.group_system')
    refresh_expires = fields.Datetime(readonly=True)
    resource = fields.Char(readonly=True)
    scope = fields.Char(readonly=True)
    rotated = fields.Boolean(readonly=True, help='Replaced by a newer token after a refresh.')
    revoked_date = fields.Datetime(readonly=True)
    last_used = fields.Datetime(readonly=True)
    active_sign_in = fields.Boolean(compute='_compute_active_sign_in', string='Active')

    @api.depends('revoked_date', 'rotated', 'refresh_expires')
    def _compute_active_sign_in(self):
        now = fields.Datetime.now()
        for token in self:
            token.active_sign_in = not token.revoked_date and not token.rotated and \
                bool(token.refresh_expires and token.refresh_expires > now)

    @api.model
    def _issue(self, client, user, resource, scope):
        access = tokens.new_secret(tokens.ACCESS_TOKEN_PREFIX)
        refresh = tokens.new_secret(tokens.REFRESH_TOKEN_PREFIX)
        now = fields.Datetime.now()
        self.sudo().create({
            'user_id': user.id,
            'client_id': client.id,
            'access_index': tokens.secret_index(access),
            'access_hash': tokens.hash_secret(access),
            'access_expires': now + timedelta(minutes=ACCESS_TOKEN_LIFETIME_MINUTES),
            'refresh_index': tokens.secret_index(refresh),
            'refresh_hash': tokens.hash_secret(refresh),
            'refresh_expires': now + timedelta(days=REFRESH_TOKEN_LIFETIME_DAYS),
            'resource': resource,
            'scope': scope or 'mcp',
        })
        return {
            'access_token': access,
            'token_type': 'Bearer',
            'expires_in': ACCESS_TOKEN_LIFETIME_MINUTES * 60,
            'refresh_token': refresh,
            'scope': scope or 'mcp',
        }

    def _revoke(self):
        self.sudo().write({'revoked_date': fields.Datetime.now()})

    def action_revoke(self):
        is_admin = self.env.user.has_group('mcp_access_server.group_mcp_admin')
        if not is_admin and self.user_id - self.env.user:
            raise UserError(_('You can only end your own sign-ins.'))
        self.filtered(lambda t: not t.revoked_date)._revoke()
        return True

    @api.model
    def _authenticate(self, secret, resource):
        """Check an access token. Returns (token, None) or (token_or_empty, reason)."""
        candidates = self.sudo().search([('access_index', '=', tokens.secret_index(secret))])
        token = candidates.filtered(lambda t: tokens.same_hash(secret, t.access_hash))[:1]
        if not token:
            return self.browse(), 'unknown access token'
        if token.revoked_date:
            return token, 'sign-in revoked'
        if token.access_expires < fields.Datetime.now():
            return token, 'access token expired'
        if not oauth_utils.same_resource(token.resource, resource):
            return token, 'access token was issued for another address'
        if token.app_id.state != 'approved':
            return token, 'AI app not approved by the administrator'
        return token, None

    @api.model
    def _refresh(self, secret, client, resource=None):
        """Rotate a refresh token. Returns the new token response dict."""
        candidates = self.sudo().search([('refresh_index', '=', tokens.secret_index(secret))])
        token = candidates.filtered(lambda t: tokens.same_hash(secret, t.refresh_hash))[:1]
        if not token or token.client_id != client:
            raise oauth_utils.OAuthError('invalid_grant', 'Unknown refresh token')
        if token.rotated or token.revoked_date:
            if token.rotated and not token.revoked_date:
                # A used refresh token was presented again: treat as stolen.
                self.sudo().search([('user_id', '=', token.user_id.id),
                                    ('app_id', '=', token.app_id.id),
                                    ('revoked_date', '=', False)])._revoke()
            raise oauth_utils.OAuthError('invalid_grant', 'Refresh token is no longer valid')
        if token.refresh_expires < fields.Datetime.now():
            raise oauth_utils.OAuthError('invalid_grant', 'Refresh token expired')
        if token.app_id.state != 'approved':
            raise oauth_utils.OAuthError('invalid_grant', 'AI app not approved by the administrator')
        user = token.user_id
        if not user.active or user.share \
                or not self.env['mcp.access.group'].sudo()._user_has_access(user, token.app_id):
            raise oauth_utils.OAuthError('invalid_grant', 'User has no MCP access')
        token.write({'rotated': True})
        # A sign-in made while Odoo announced http:// moves to the current address.
        if resource and oauth_utils.same_resource(token.resource, resource):
            return self._issue(client, user, resource, token.scope)
        return self._issue(client, user, token.resource, token.scope)
