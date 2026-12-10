"""Shared helpers for the MCP and OAuth controllers."""
import contextlib
import json
import logging

import psycopg2

from odoo import SUPERUSER_ID, api, sql_db
from odoo.http import request
from odoo.tools import SQL, config

from ..models.mcp_registration import NOT_ACTIVATED_MESSAGE  # noqa: F401 (used by the controllers)

_logger = logging.getLogger(__name__)

MCP_PATH = '/mcp-access'
OAUTH_PATH = MCP_PATH + '/oauth'
SCOPE = 'mcp'
LOG_TEXT_LIMIT = 4000


def base_url():
    """The address the client used to reach Odoo (honours proxy_mode).

    Odoo applies the proxy headers only when X-Forwarded-Host is present.
    Some proxies (e.g. Cloudflare Tunnel) send only X-Forwarded-Proto, so
    with proxy_mode on we also take the scheme from that header. Without
    it Claude and ChatGPT would be told to use http:// and refuse.
    """
    url = request.httprequest.url_root.rstrip('/')
    if config['proxy_mode'] and url.startswith('http://'):
        proto = (request.httprequest.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower()
        if proto == 'https':
            url = 'https://' + url[len('http://'):]
    return url


def resource_url():
    return base_url() + MCP_PATH


def issuer_url():
    # The issuer carries our own path, so its metadata lives under
    # /.well-known/oauth-authorization-server/mcp-access and never clashes
    # with another OAuth server on the same Odoo.
    return base_url() + MCP_PATH


def resource_metadata_url():
    return base_url() + '/.well-known/oauth-protected-resource' + MCP_PATH


def settings():
    return request.env['mcp.config'].sudo().get_settings()


def activated():
    """False until an administrator has done the OTP registration."""
    return request.env['mcp.registration'].sudo()._is_active()


def json_response(data, status=200, headers=None):
    headers = dict(headers or {})
    headers.setdefault('Cache-Control', 'no-store')
    return request.make_json_response(data, headers=list(headers.items()), status=status)


def empty_response(status, headers=None):
    return request.make_response('', headers=list((headers or {}).items()), status=status)


def client_ip():
    return request.httprequest.remote_addr


def write_log(values):
    """Write a log entry in its own transaction, so it is kept even if the
    request itself fails and rolls back."""
    values = dict(values)
    for key in ('arguments', 'reason'):
        value = values.get(key)
        if value is not None and not isinstance(value, str):
            value = json.dumps(value, default=str, ensure_ascii=False)
        if value and len(value) > LOG_TEXT_LIMIT:
            value = value[:LOG_TEXT_LIMIT] + '...'
        values[key] = value
    ids = values.get('record_ids')
    if isinstance(ids, list):
        values['record_count'] = len(ids)
        text = ','.join(str(i) for i in ids)
        values['record_ids'] = text[:LOG_TEXT_LIMIT]
    values.setdefault('ip_address', client_ip())
    try:
        with request.env.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            env['mcp.request.log'].create(values)
    except Exception:
        _logger.exception('MCP: could not write request log')


@contextlib.contextmanager
def counter_cursor():
    """A short separate transaction at READ COMMITTED.

    Odoo cursors use REPEATABLE READ, where two workers updating the same row
    get a serialization error (logged as an ERROR by Odoo). For a counter
    upsert or a last_used stamp, READ COMMITTED is correct and simply waits
    for the other worker instead.
    """
    with request.env.registry.cursor() as cr:
        # Test cursors share the test transaction: leave their isolation alone.
        if type(cr) is sql_db.Cursor:
            cr.execute('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')
        yield cr


def touch_last_used(table, record_id):
    """Set last_used (at most once a minute) in its own short transaction.

    Two workers may serve the same key at once; a write conflict here is
    harmless and must not make Odoo retry the whole MCP request.
    """
    assert table in ('mcp_oauth_token',)
    try:
        with counter_cursor() as cr:
            cr.execute(SQL(
                "UPDATE %s SET last_used = now() at time zone 'utc' "
                "WHERE id = %s AND (last_used IS NULL OR last_used < (now() at time zone 'utc') - interval '1 minute')",
                SQL.identifier(table), record_id))
    except psycopg2.Error:
        _logger.debug('MCP: last_used update skipped for %s %s', table, record_id)


def rate_hit(bucket_key):
    """Count one request for this key in the current minute (own transaction).

    The upsert is atomic; under concurrent load PostgreSQL may still ask us to
    retry it (serialization failure), which we do a few times.
    """
    for attempt in range(5):
        try:
            with counter_cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {})
                return env['mcp.rate.counter']._hit(bucket_key)
        except psycopg2.errors.SerializationFailure:
            if attempt == 4:
                raise
    return 0
