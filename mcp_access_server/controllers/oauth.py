"""OAuth 2.1 authorization server for the MCP address.

Endpoints:
* /.well-known/oauth-protected-resource[/mcp-access]       (RFC 9728)
* /.well-known/oauth-authorization-server[/mcp-access]     (RFC 8414)
* /mcp-access/oauth/register    Dynamic Client Registration (RFC 7591)
* /mcp-access/oauth/authorize   login + consent, PKCE S256 required
* /mcp-access/oauth/token       authorization_code and refresh_token grants

Clients are public (no client secret) and identified either by a Client ID
Metadata Document URL or by a client_id issued at registration.
"""
import json
import re
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

from werkzeug.utils import redirect

from odoo import http
from odoo.http import request

from ..server import oauth_utils, tokens
from ..server.oauth_utils import OAuthError
from . import common

PKCE_VERIFIER_RE = re.compile(r'^[A-Za-z0-9\-._~]{43,128}$')
PKCE_CHALLENGE_RE = re.compile(r'^[A-Za-z0-9\-_]{43}$')
DCR_PER_IP_PER_MINUTE = 10


def _oauth_error(error, description='', status=400):
    body = {'error': error}
    if description:
        body['error_description'] = description
    return common.json_response(body, status)


def _with_params(url, params):
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True) + list(params.items())
    return urlunsplit(parts._replace(query=urlencode(query)))


class McpOAuthController(http.Controller):

    def _oauth_available(self):
        settings = common.settings()
        return settings['enabled'] and settings['oauth_enabled']

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------
    @http.route(['/.well-known/oauth-protected-resource' + common.MCP_PATH,
                 '/.well-known/oauth-protected-resource'],
                type='http', auth='public', methods=['GET'], csrf=False, save_session=False)
    def protected_resource_metadata(self, **kwargs):
        if not common.settings()['enabled']:
            return request.not_found()
        data = {
            'resource': common.resource_url(),
            'bearer_methods_supported': ['header'],
            'scopes_supported': [common.SCOPE],
            'resource_name': 'Odoo MCP Access Server',
        }
        if self._oauth_available():
            data['authorization_servers'] = [common.issuer_url()]
        return common.json_response(data, headers={'Cache-Control': 'public, max-age=3600'})

    @http.route(['/.well-known/oauth-authorization-server' + common.MCP_PATH,
                 common.MCP_PATH + '/.well-known/oauth-authorization-server',
                 '/.well-known/oauth-authorization-server'],
                type='http', auth='public', methods=['GET'], csrf=False, save_session=False)
    def authorization_server_metadata(self, **kwargs):
        if not self._oauth_available():
            return request.not_found()
        base = common.base_url() + common.OAUTH_PATH
        data = {
            'issuer': common.issuer_url(),
            'authorization_endpoint': base + '/authorize',
            'token_endpoint': base + '/token',
            'registration_endpoint': base + '/register',
            'response_types_supported': ['code'],
            'grant_types_supported': ['authorization_code', 'refresh_token'],
            'code_challenge_methods_supported': ['S256'],
            'token_endpoint_auth_methods_supported': ['none'],
            'scopes_supported': [common.SCOPE],
            'client_id_metadata_document_supported': True,
            'authorization_response_iss_parameter_supported': True,
        }
        return common.json_response(data, headers={'Cache-Control': 'public, max-age=3600'})

    # ------------------------------------------------------------------
    # Dynamic Client Registration
    # ------------------------------------------------------------------
    @http.route(common.OAUTH_PATH + '/register', type='http', auth='public', methods=['POST'],
                csrf=False, save_session=False)
    def register(self, **kwargs):
        if not self._oauth_available():
            return request.not_found()
        if common.rate_hit('dcr:%s' % common.client_ip()) > DCR_PER_IP_PER_MINUTE:
            return _oauth_error('slow_down', 'Too many registrations', 429)
        try:
            payload = json.loads(request.httprequest.get_data() or b'{}')
            client = request.env['mcp.oauth.client'].sudo()._register_dcr(payload)
        except ValueError:
            return _oauth_error('invalid_client_metadata', 'Body must be JSON')
        except OAuthError as e:
            return _oauth_error(e.error, e.description)
        return common.json_response({
            'client_id': client.client_id,
            'client_id_issued_at': int(client.create_date.timestamp()),
            'client_name': client.name,
            'redirect_uris': client._redirect_uri_list(),
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'],
            'token_endpoint_auth_method': 'none',
        }, 201)

    # ------------------------------------------------------------------
    # Authorization (browser)
    # ------------------------------------------------------------------
    @http.route(common.OAUTH_PATH + '/authorize', type='http', auth='public', methods=['GET', 'POST'],
                readonly=False)
    def authorize(self, **params):
        if not self._oauth_available():
            return request.not_found()
        if not common.activated():
            return self._page('error', message=common.NOT_ACTIVATED_MESSAGE)
        # 1. Errors that must NOT be sent back to the redirect URI (it is not trusted yet).
        try:
            client = request.env['mcp.oauth.client'].sudo()._resolve(params.get('client_id'))
        except OAuthError as e:
            return self._page('error', message='This AI app could not be identified (%s).' % e.description)
        redirect_uri = params.get('redirect_uri') or ''
        registered = client._redirect_uri_list()
        if not redirect_uri and len(registered) == 1:
            redirect_uri = registered[0]
        if not any(oauth_utils.redirect_matches(r, redirect_uri) for r in registered):
            return self._page('error', message='The sign-in return address of this AI app is not registered.')

        state = params.get('state')

        def back(**values):
            values['iss'] = common.issuer_url()
            if state:
                values['state'] = state
            return redirect(_with_params(redirect_uri, values), code=302, Response=http.Response)

        # 2. Errors returned to the AI app.
        if not params.get('response_type'):
            return back(error='invalid_request', error_description='response_type is required')
        if params.get('response_type') != 'code':
            return back(error='unsupported_response_type')
        challenge = params.get('code_challenge') or ''
        if params.get('code_challenge_method') != 'S256' or not PKCE_CHALLENGE_RE.match(challenge):
            return back(error='invalid_request', error_description='PKCE with S256 is required')
        resource = params.get('resource') or common.resource_url()
        if resource.rstrip('/') != common.resource_url():
            return back(error='invalid_target', error_description='Unknown resource')
        resource = common.resource_url()
        scope = params.get('scope') or common.SCOPE
        if set(scope.split()) - {common.SCOPE}:
            return back(error='invalid_scope')

        # 3. The user must be signed in to Odoo.
        user = request.env.user
        if not request.session.uid or user._is_public():
            return redirect('/web/login?' + urlencode({'redirect': request.httprequest.full_path}),
                            code=302, Response=http.Response)

        app = client.app_id
        log = {'user_id': user.id, 'app_name': app.name, 'auth_method': 'oauth',
               'rpc_method': 'oauth/authorize'}
        if app.state != 'approved':
            common.write_log(dict(log, result='refused', http_status=403,
                                  reason='AI app %s' % dict(app._fields['state'].selection)[app.state].lower()))
            if not user.share:   # portal users can never get MCP access: not worth asking about
                request.env['mcp.oauth.app.request'].sudo()._note(app, user)
            return self._page('pending' if app.state == 'pending' else 'blocked', app=app)
        Groups = request.env['mcp.access.group'].sudo()
        if user.share or not Groups._user_has_access(user):
            common.write_log(dict(log, result='refused', http_status=403, reason='user is in no MCP access group'))
            return self._page('error', message='Your Odoo user has no MCP access. Ask your administrator.')
        if not Groups._user_has_access(user, app):
            common.write_log(dict(log, result='refused', http_status=403,
                                  reason='no access group of this user allows %s' % app.name))
            return self._page('error', message='Your MCP access does not include %s. Ask your administrator.'
                              % app.name)

        # 4. Consent.
        if request.httprequest.method == 'GET':
            client_host = oauth_utils.host_label(client.client_id) if client.registration == 'cimd' else ''
            redirect_host = oauth_utils.host_label(redirect_uri)
            return self._page('consent', app=app, client=client, user=user, params=params,
                              client_host=client_host, redirect_host=redirect_host,
                              redirect_local=redirect_host in oauth_utils.LOOPBACK_HOSTS)
        if params.get('decision') != 'allow':
            common.write_log(dict(log, result='refused', http_status=302, reason='user denied access'))
            return back(error='access_denied')
        code = request.env['mcp.oauth.code'].sudo()._issue(client, user, redirect_uri, challenge,
                                                           resource, scope)
        common.write_log(dict(log, result='ok', http_status=302, reason='sign-in approved by user'))
        return back(code=code)

    def _page(self, kind, **values):
        values['kind'] = kind
        # The consent page must never be shown inside another site's frame (clickjacking).
        headers = {'X-Frame-Options': 'DENY', 'Content-Security-Policy': "frame-ancestors 'none'",
                   'Cache-Control': 'no-store'}
        return request.render('mcp_access_server.oauth_page', values,
                              status=200 if kind == 'consent' else 403, headers=headers)

    # ------------------------------------------------------------------
    # Token
    # ------------------------------------------------------------------
    @http.route(common.OAUTH_PATH + '/token', type='http', auth='public', methods=['POST'],
                csrf=False, save_session=False)
    def token(self, **params):
        if not self._oauth_available():
            return request.not_found()
        params = request.httprequest.form.to_dict() or params
        grant_type = params.get('grant_type')
        # Log every token request, refused ones too. Only parameter names are
        # written, never codes, verifiers or tokens.
        log = {'auth_method': 'oauth', 'rpc_method': 'oauth/token',
               'arguments': {'grant_type': grant_type, 'params': sorted(params),
                             'content_type': request.httprequest.content_type,
                             'basic_auth': bool(request.httprequest.authorization)}}

        def refuse(error, description=None, status=400):
            common.write_log(dict(log, result='refused', http_status=status,
                                  reason='%s: %s' % (error, description) if description else error))
            return _oauth_error(error, description, status)

        try:
            client = request.env['mcp.oauth.client'].sudo()._resolve(params.get('client_id'))
        except OAuthError as e:
            return refuse('invalid_client', e.description, 401)
        log['app_name'] = client.app_id.name
        if client.app_id.state != 'approved':
            return refuse('unauthorized_client', 'AI app not approved by the administrator')
        try:
            if grant_type == 'authorization_code':
                data = self._exchange_code(client, params)
            elif grant_type == 'refresh_token':
                secret = params.get('refresh_token') or ''
                data = request.env['mcp.oauth.token'].sudo()._refresh(secret, client, common.resource_url())
            elif not grant_type:
                return refuse('invalid_request', 'grant_type is required')
            else:
                return refuse('unsupported_grant_type')
        except OAuthError as e:
            return refuse(e.error, e.description)
        common.write_log(dict(log, result='ok', http_status=200, reason='token issued (%s)' % grant_type))
        return common.json_response(data, headers={'Pragma': 'no-cache'})

    def _exchange_code(self, client, params):
        Code = request.env['mcp.oauth.code'].sudo()
        secret = params.get('code') or ''
        record = Code.search([('code_index', '=', tokens.secret_index(secret))]) \
            .filtered(lambda c: tokens.same_hash(secret, c.code_hash))[:1]
        if not record or record.client_id != client:
            raise OAuthError('invalid_grant', 'Unknown authorization code')
        if record.used:
            # Code replay: end the sign-ins made with it.
            request.env['mcp.oauth.token'].sudo().search([
                ('user_id', '=', record.user_id.id), ('client_id', '=', client.id),
                ('create_date', '>=', record.create_date), ('revoked_date', '=', False)])._revoke()
            raise OAuthError('invalid_grant', 'Authorization code already used')
        record.write({'used': True})
        if record.expires < request.env.cr.now():
            raise OAuthError('invalid_grant', 'Authorization code expired')
        if not oauth_utils.redirect_matches(record.redirect_uri, params.get('redirect_uri') or record.redirect_uri):
            raise OAuthError('invalid_grant', 'redirect_uri does not match')
        verifier = params.get('code_verifier') or ''
        if not PKCE_VERIFIER_RE.match(verifier) or tokens.pkce_s256(verifier) != record.code_challenge:
            raise OAuthError('invalid_grant', 'PKCE verification failed')
        resource = params.get('resource')
        if resource and resource.rstrip('/') != record.resource:
            raise OAuthError('invalid_target', 'Unknown resource')
        user = record.user_id
        if not user.active or user.share \
                or not request.env['mcp.access.group'].sudo()._user_has_access(user, client.app_id):
            raise OAuthError('invalid_grant', 'User has no MCP access')
        return request.env['mcp.oauth.token'].sudo()._issue(client, user, record.resource, record.scope)
