"""MCP JSON-RPC handling over Streamable HTTP, stateless, for both protocol eras.

* Legacy era (2025-03-26, 2025-06-18, 2025-11-25): the client starts with
  ``initialize``. We never issue an ``Mcp-Session-Id``, so every request is
  handled on its own; this is allowed by those versions.
* Modern era (2026-07-28): no handshake; every request carries
  ``_meta["io.modelcontextprotocol/protocolVersion"]`` and the
  ``MCP-Protocol-Version`` / ``Mcp-Method`` / ``Mcp-Name`` headers.

``handle`` returns ``(http_status, body_or_None, log_info)``; the controller
turns it into an HTTP response and a log entry.
"""
import json

from . import tools

MODERN_VERSIONS = ('2026-07-28',)
LEGACY_VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26')
SUPPORTED_VERSIONS = MODERN_VERSIONS + LEGACY_VERSIONS
LATEST_LEGACY = LEGACY_VERSIONS[0]

META_VERSION = 'io.modelcontextprotocol/protocolVersion'
META_CAPABILITIES = 'io.modelcontextprotocol/clientCapabilities'
META_SERVER_INFO = 'io.modelcontextprotocol/serverInfo'

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020
UNSUPPORTED_VERSION = -32022

SERVER_INFO = {'name': 'odoo-mcp-access-server', 'title': 'Odoo MCP Access Server', 'version': '19.0.1.0.0'}
INSTRUCTIONS = (
    'This server gives access to Odoo business data as the signed-in Odoo user. '
    'Start with list_models to find a model, then list_fields to see its fields, then '
    'search_records, read_record or count_records. Results are limited per request. '
    'Every result is already narrowed to the records this user may see: when the user\'s '
    'access is "own records", a search without filters returns only their own records (for '
    'example their own sales orders). So for "my orders" or "my customers", search without '
    'a user or salesperson filter; fields not listed by list_fields cannot be used. '
    'If create_record, update_record or post_note are available, they never change data '
    'directly: they return a link where the user confirms the change in Odoo (or a manager '
    'approves it). Tell the user to open that link.'
)
TOOLS_TTL_MS = 300_000


class LogInfo(dict):
    """Details for the request log, filled while handling the request."""


def error_body(request_id, code, message, data=None):
    error = {'code': code, 'message': message}
    if data is not None:
        error['data'] = data
    return {'jsonrpc': '2.0', 'id': request_id, 'error': error}


def handle(raw_body, headers, tool_ctx):
    """Handle one HTTP POST body. ``headers`` is a case-insensitive mapping."""
    log = LogInfo(result='ok')
    try:
        message = json.loads(raw_body or b'')
    except (ValueError, UnicodeDecodeError):
        log.update(result='error', reason='invalid JSON')
        return 400, error_body(None, PARSE_ERROR, 'Parse error'), log
    if isinstance(message, list):
        log.update(result='error', reason='JSON-RPC batch')
        return 400, error_body(None, INVALID_REQUEST, 'Batch requests are not supported'), log
    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
        log.update(result='error', reason='invalid JSON-RPC message')
        return 400, error_body(None, INVALID_REQUEST, 'Invalid Request'), log

    method = message.get('method')
    request_id = message.get('id')
    log['rpc_method'] = method if isinstance(method, str) else None
    if method is None:
        # A response from the client: nothing to do in a stateless server.
        return 202, None, log
    if not isinstance(method, str):
        log.update(result='error', reason='method is not a string')
        return 400, error_body(request_id, INVALID_REQUEST, 'Invalid Request'), log
    params = message.get('params') or {}
    if not isinstance(params, dict):
        log.update(result='error', reason='params is not an object')
        return 400, error_body(request_id, INVALID_PARAMS, 'params must be an object'), log
    is_notification = 'id' not in message

    meta = params.get('_meta') if isinstance(params.get('_meta'), dict) else {}
    header_version = headers.get('MCP-Protocol-Version')
    modern = META_VERSION in meta

    # ------------------------------------------------------------------
    # Version and header checks
    # ------------------------------------------------------------------
    if modern:
        version = meta.get(META_VERSION)
        log['protocol_version'] = version
        if version not in SUPPORTED_VERSIONS:
            log.update(result='error', reason='unsupported protocol version %r' % (version,))
            return 400, error_body(request_id, UNSUPPORTED_VERSION, 'Unsupported protocol version',
                                   {'supported': list(SUPPORTED_VERSIONS), 'requested': version}), log
        if version in LEGACY_VERSIONS:
            modern = False
        else:
            if not isinstance(meta.get(META_CAPABILITIES), dict):
                log.update(result='error', reason='missing clientCapabilities')
                return 400, error_body(request_id, INVALID_PARAMS,
                                       'Missing _meta "%s"' % META_CAPABILITIES), log
            mismatch = _header_mismatch(headers, version, method, params)
            if mismatch:
                log.update(result='error', reason=mismatch)
                return 400, error_body(request_id, HEADER_MISMATCH, 'Header mismatch: ' + mismatch), log
    else:
        version = header_version or None
        log['protocol_version'] = version
        if header_version and header_version not in SUPPORTED_VERSIONS:
            log.update(result='error', reason='unsupported protocol version %r' % header_version)
            return 400, error_body(request_id, UNSUPPORTED_VERSION, 'Unsupported protocol version',
                                   {'supported': list(SUPPORTED_VERSIONS), 'requested': header_version}), log

    # ------------------------------------------------------------------
    # Notifications: accepted, nothing to do (stateless)
    # ------------------------------------------------------------------
    if is_notification:
        return 202, None, log

    # ------------------------------------------------------------------
    # Methods
    # ------------------------------------------------------------------
    def ok(result):
        if modern:
            result = dict(result, resultType='complete')
        return 200, {'jsonrpc': '2.0', 'id': request_id, 'result': result}, log

    if method == 'initialize':
        requested = params.get('protocolVersion')
        negotiated = requested if requested in LEGACY_VERSIONS else LATEST_LEGACY
        log['protocol_version'] = negotiated
        return 200, {'jsonrpc': '2.0', 'id': request_id, 'result': {
            'protocolVersion': negotiated,
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': SERVER_INFO,
            'instructions': INSTRUCTIONS,
        }}, log

    if method == 'server/discover':
        return ok({
            'supportedVersions': list(SUPPORTED_VERSIONS),
            'capabilities': {'tools': {}},
            'instructions': INSTRUCTIONS,
            'ttlMs': TOOLS_TTL_MS,
            'cacheScope': 'public',
            '_meta': {META_SERVER_INFO: SERVER_INFO},
        })

    if method == 'ping':
        return ok({})

    if method == 'tools/list':
        result = {'tools': tools.list_tools(tool_ctx)}
        if modern:
            # The tool list depends on who is signed in: never share it between users.
            result.update(ttlMs=TOOLS_TTL_MS, cacheScope='private')
        return ok(result)

    if method == 'tools/call':
        name = params.get('name')
        arguments = params.get('arguments')
        log['tool_name'] = name if isinstance(name, str) else None
        log['arguments'] = arguments
        if not isinstance(name, str):
            log.update(result='error', reason='missing tool name')
            return 400 if modern else 200, error_body(request_id, INVALID_PARAMS, 'Missing tool name'), log
        if name not in tools.TOOL_NAMES or name not in tool_ctx.policy.tools:
            log.update(result='refused', reason='unknown or hidden tool')
            return 200, error_body(request_id, INVALID_PARAMS, 'Unknown tool: %s' % name), log
        try:
            data = tools.call_tool(tool_ctx, name, arguments)
        except tools.ToolError as e:
            log.update(result='refused', reason=str(e))
            log['model_name'] = tool_ctx.model_name
            return ok({'content': [{'type': 'text', 'text': str(e)}], 'isError': True})
        log['model_name'] = tool_ctx.model_name
        log['record_ids'] = tool_ctx.record_ids
        if tool_ctx.pending_change:
            log['reason'] = 'pending change %s created; nothing written yet' % tool_ctx.pending_change
        return ok({
            'content': [{'type': 'text', 'text': json.dumps(data, default=str, ensure_ascii=False)}],
            'structuredContent': data,
            'isError': False,
        })

    log.update(result='error', reason='method not found')
    return (404 if modern else 200), error_body(request_id, METHOD_NOT_FOUND, 'Method not found: %s' % method), log


def _header_mismatch(headers, version, method, params):
    """Modern-era header checks. Returns a description of the problem, or None."""
    header_version = headers.get('MCP-Protocol-Version')
    if header_version != version:
        return 'MCP-Protocol-Version header %r does not match body value %r' % (header_version, version)
    header_method = headers.get('Mcp-Method')
    if header_method != method:
        return 'Mcp-Method header %r does not match body value %r' % (header_method, method)
    if method in ('tools/call', 'resources/read', 'prompts/get'):
        body_name = params.get('uri') if method == 'resources/read' else params.get('name')
        header_name = headers.get('Mcp-Name')
        if header_name != body_name:
            return 'Mcp-Name header %r does not match body value %r' % (header_name, body_name)
    return None
