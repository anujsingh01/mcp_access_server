import time
from urllib.parse import urlsplit

from odoo import http
from odoo.http import request

from ..server import oauth_utils, protocol, tokens
from ..server.tools import ToolContext
from . import common


class McpController(http.Controller):

    @http.route([common.MCP_PATH, common.MCP_PATH + '/'], type='http', auth='public',
                methods=['GET', 'POST', 'DELETE'], csrf=False, save_session=False, readonly=False)
    def mcp_endpoint(self, **kwargs):
        started = time.monotonic()
        settings = common.settings()
        if not settings['enabled']:
            return request.not_found()

        httpreq = request.httprequest
        log = {'auth_method': 'none', 'http_status': 0}

        def finish(response, **values):
            log.update(values)
            log['http_status'] = response.status_code
            log['duration_ms'] = int((time.monotonic() - started) * 1000)
            common.write_log(log)
            return response

        # Stateless server: no GET stream and no sessions to delete.
        if httpreq.method != 'POST':
            return common.empty_response(405, {'Allow': 'POST'})

        # Not activated yet (OTP registration): refuse everything.
        if not common.activated():
            return finish(common.json_response(
                protocol.error_body(None, protocol.INVALID_REQUEST, common.NOT_ACTIVATED_MESSAGE), 403),
                result='refused', reason='MCP Server not activated (OTP registration pending)')

        # Origin check (protects against DNS rebinding from a browser).
        origin = httpreq.headers.get('Origin')
        if origin and origin != 'null':
            parts = urlsplit(common.base_url())
            origin = origin.rstrip('/')
            if origin != '%s://%s' % (parts.scheme, parts.netloc) \
                    and origin not in oauth_utils.TRUSTED_CLIENT_ORIGINS:
                return finish(common.json_response(
                    protocol.error_body(None, protocol.INVALID_REQUEST, 'Origin not allowed'), 403),
                    result='refused', reason='origin %s not allowed' % origin)

        # ------------------------------------------------------------------
        # Who is calling?
        # ------------------------------------------------------------------
        user, app, refusal, status = self._authenticate(settings, log)
        if refusal:
            headers = {}
            if status == 401:
                challenge = 'Bearer resource_metadata="%s", scope="%s"' % (
                    common.resource_metadata_url(), common.SCOPE)
                if refusal != 'no bearer token':
                    challenge += ', error="invalid_token"'
                headers['WWW-Authenticate'] = challenge
            return finish(common.json_response(
                protocol.error_body(None, protocol.INVALID_REQUEST,
                                    'Unauthorized' if status == 401 else 'Forbidden: ' + refusal),
                status, headers), result='refused', reason=refusal)

        # ------------------------------------------------------------------
        # Request limit per user per minute (shared across workers via PostgreSQL)
        # ------------------------------------------------------------------
        limit = settings['rate_limit_per_minute']
        if limit and common.rate_hit('user:%s' % user.id) > limit:
            return finish(common.json_response(
                protocol.error_body(None, protocol.INVALID_REQUEST,
                                    'Request limit reached (%s per minute). Try again shortly.' % limit),
                429, {'Retry-After': '60'}), result='refused', reason='request limit reached')

        # ------------------------------------------------------------------
        # Handle the MCP message as the signed-in user (never sudo)
        # ------------------------------------------------------------------
        request.update_env(user=user.id)
        user_env = request.env(context=dict(request.env['res.users'].context_get()))
        # The groups are the module's own settings: read with sudo. Business data
        # is only ever read with user_env.
        policy = request.env['mcp.access.group'].sudo()._build_policy(user, app)
        tool_ctx = ToolContext(user_env, settings['max_records'], policy)
        tool_ctx.app = app
        tool_ctx.app_name = log.get('app_name')
        status, body, info = protocol.handle(httpreq.get_data(), httpreq.headers, tool_ctx)
        log.update({k: v for k, v in info.items() if v is not None})
        if body is None:
            return finish(common.empty_response(status))
        return finish(common.json_response(body, status))

    # ----------------------------------------------------------------------
    def _authenticate(self, settings, log):
        """Return (user, oauth_app_or_None, refusal_reason, http_status)."""
        env = request.env
        header = request.httprequest.headers.get('Authorization', '')
        scheme, _sep, secret = header.partition(' ')
        secret = secret.strip()
        if scheme.lower() != 'bearer' or not secret:
            return None, None, 'no bearer token', 401

        user = None
        app = None
        if secret.startswith(tokens.ACCESS_TOKEN_PREFIX):
            log['auth_method'] = 'oauth'
            token, reason = env['mcp.oauth.token'].sudo()._authenticate(secret, common.resource_url())
            if token:
                user = token.user_id
                app = token.app_id
                log.update(user_id=user.id, app_name=app.name)
            if not settings['oauth_enabled']:
                return None, None, 'OAuth sign-in is switched off', 401
            if reason:
                return None, None, reason, 401
            common.touch_last_used('mcp_oauth_token', token.id)
        else:
            return None, None, 'unknown token type', 401

        if not user.active or user.share:
            return None, None, 'user is not an active internal user', 403
        Groups = request.env['mcp.access.group'].sudo()
        if not Groups._user_has_access(user):
            return None, None, 'user is in no MCP access group', 403
        if app and not Groups._user_has_access(user, app):
            return None, None, 'no access group of this user allows %s' % app.name, 403
        return user, app, None, 200

