"""Change tools: create_record, update_record, post_note.

None of them writes business data. Each one checks the request (as the user,
within their groups) and stores a pending change. The change is applied only
when the user confirms it in Odoo, or a manager approves it where a group
requires that; it is then checked again and applied as the user.
"""
from odoo import fields as odoo_fields
from odoo.exceptions import AccessError
from odoo.osv import expression

from .tools import MAX_RECORD_ID, ToolError, clean_record, field_accessible

MAX_FIELDS = 50
MAX_TEXT = 10_000
MAX_LINES = 100
# Fields that are never changed through MCP: business steps (state), archive
# (a soft delete) and technical fields.
BLOCKED_FIELDS = {'id', 'state', 'active', 'create_uid', 'create_date', 'write_uid', 'write_date',
                  'display_name', 'company_id', 'message_ids', 'activity_ids', 'message_follower_ids'}
UNSUPPORTED_TYPES = {'binary', 'reference', 'many2one_reference', 'properties', 'properties_definition', 'json'}
OPERATION_TOOL = {'create': 'create_record', 'update': 'update_record', 'note': 'post_note'}


def check_operation(ctx, model_name, operation):
    Model = ctx.get_model(model_name)
    if not ctx.policy.allows(model_name, operation):
        raise ToolError('Your MCP access group does not allow %s on %s.'
                        % ({'create': 'creating records', 'update': 'updating records',
                            'note': 'posting notes'}[operation], model_name))
    # Odoo's own access rights apply on top: refuse early what Odoo would refuse.
    odoo_operation = {'create': 'create', 'update': 'write'}.get(operation)
    if odoo_operation and not Model.check_access_rights(odoo_operation, raise_exception=False):
        raise ToolError('Your Odoo access rights do not allow %s on %s.'
                        % ('creating records' if operation == 'create' else 'changing records', model_name))
    return Model


def check_record_access(record, operation):
    """Record rules for an existing record: write for updates (Odoo's own check)."""
    if operation == 'update':
        try:
            record.check_access_rights('write')
            record.check_access_rule('write')
        except AccessError:
            raise ToolError('Your Odoo access rights do not allow changing %s/%s.'
                            % (record._name, record.id)) from None


def validate_values(ctx, Model, values, operation, depth=0):
    """Check values for create/update and return them in ORM format."""
    if not isinstance(values, dict) or not values:
        raise ToolError('values must be a non-empty object of field: value.')
    if len(values) > MAX_FIELDS:
        raise ToolError('Too many fields (max %s).' % MAX_FIELDS)
    result = {}
    for name, value in values.items():
        field = ctx.field(Model, name)
        if name in BLOCKED_FIELDS or field.type in UNSUPPORTED_TYPES:
            raise ToolError('Field %r cannot be changed through MCP.' % name)
        if field.readonly or not field.store and not field.inverse:
            raise ToolError('Field %r is read-only.' % name)
        if not field_accessible(Model, field):
            raise ToolError('Field %r cannot be changed.' % name)
        result[name] = _convert(ctx, Model, field, value, depth)
    return result


def _convert(ctx, Model, field, value, depth):
    name = field.name
    kind = field.type
    if value is None or value is False:
        if kind in ('one2many', 'many2many'):
            raise ToolError('Use a list for %r.' % name)
        if field.required:
            raise ToolError('Field %r is required.' % name)
        return False
    if kind in ('char', 'text', 'html'):
        if not isinstance(value, str) or len(value) > MAX_TEXT:
            raise ToolError('Field %r needs a text of at most %s characters.' % (name, MAX_TEXT))
        return value
    if kind == 'selection':
        selection = field._description_selection(Model.env)
        if value not in [key for key, _label in selection]:
            raise ToolError('Field %r must be one of: %s.' % (name, ', '.join(str(k) for k, _l in selection)))
        return value
    if kind == 'boolean':
        if not isinstance(value, bool):
            raise ToolError('Field %r needs true or false.' % name)
        return value
    if kind == 'integer':
        if not isinstance(value, int) or isinstance(value, bool):
            raise ToolError('Field %r needs a whole number.' % name)
        return value
    if kind in ('float', 'monetary'):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ToolError('Field %r needs a number.' % name)
        return value
    if kind in ('date', 'datetime'):
        parsed = None
        if isinstance(value, str):
            try:
                parsed = odoo_fields.Date.to_date(value) if kind == 'date' else odoo_fields.Datetime.to_datetime(value)
            except ValueError:
                parsed = None
        if not parsed:
            raise ToolError('Field %r needs a date like 2026-12-31%s.' % (name, '' if kind == 'date' else ' 14:30:00'))
        return value
    if kind == 'many2one':
        if not isinstance(value, int) or isinstance(value, bool):
            raise ToolError('Field %r needs the ID of a %s record.' % (name, field.comodel_name))
        _check_visible(ctx, field.comodel_name, [value], name)
        return value
    if kind == 'many2many':
        if not isinstance(value, list) or not all(isinstance(v, int) and not isinstance(v, bool) for v in value):
            raise ToolError('Field %r needs a list of IDs.' % name)
        _check_visible(ctx, field.comodel_name, value, name)
        return [(6, 0, value)]
    if kind == 'one2many':
        # Only new lines (e.g. quotation lines), each checked against the line model.
        if depth > 0:
            raise ToolError('Nested lines are not supported.')
        if not isinstance(value, list) or len(value) > MAX_LINES or not all(isinstance(v, dict) for v in value):
            raise ToolError('Field %r needs a list of new lines (objects of field: value).' % name)
        comodel = ctx.get_model(field.comodel_name)
        if not ctx.policy.allows(field.comodel_name, 'create'):
            raise ToolError('Your MCP access group does not allow creating %s lines.' % field.comodel_name)
        inverse = field.inverse_name
        commands = []
        for line in value:
            if inverse in line:
                raise ToolError('Do not set %r on lines.' % inverse)
            commands.append((0, 0, validate_values(ctx, comodel, line, 'create', depth + 1)))
        return commands
    raise ToolError('Field %r cannot be changed through MCP.' % name)


def _check_visible(ctx, model_name, ids, field_name):
    if not ids:
        return
    Comodel = ctx.env[model_name]
    found = Comodel.search(expression.AND([[('id', 'in', [i for i in ids if i <= MAX_RECORD_ID])],
                                           ctx.scope(Comodel)]))
    if set(found.ids) != set(ids):
        raise ToolError('Field %r: record(s) %s do not exist or you have no access to them.'
                        % (field_name, sorted(set(ids) - set(found.ids))))


def find_record(ctx, Model, record_id):
    if not isinstance(record_id, int) or isinstance(record_id, bool) or record_id < 1:
        raise ToolError('id must be a positive integer.')
    record = Model.search(expression.AND([[('id', '=', record_id)], ctx.scope(Model)]), limit=1) \
        if record_id <= MAX_RECORD_ID else Model.browse()
    if not record:
        raise ToolError('Record %s/%s does not exist or you have no access to it.' % (Model._name, record_id))
    return record


def snapshot(ctx, record, names):
    """Current values of some fields, as the user sees them."""
    return clean_record(ctx, record, record.read(names, load=None)[0]) if names else {}


# ----------------------------------------------------------------------
# Tool handlers
# ----------------------------------------------------------------------
def _create_record(ctx, model, values):
    Model = check_operation(ctx, model, 'create')
    validate_values(ctx, Model, values, 'create')
    return _pending(ctx, 'create', Model, False, values, {})


def _update_record(ctx, model, id, values):  # noqa: A002
    Model = check_operation(ctx, model, 'update')
    record = find_record(ctx, Model, id)
    check_record_access(record, 'update')
    validate_values(ctx, Model, values, 'update')
    if any(Model._fields[name].type == 'one2many' for name in values):
        raise ToolError('Lines cannot be changed through update_record in this version.')
    old = snapshot(ctx, record, list(values))
    return _pending(ctx, 'update', Model, record.id, values, old)


def _post_note(ctx, model, id, body):  # noqa: A002
    Model = check_operation(ctx, model, 'note')
    record = find_record(ctx, Model, id)
    if not isinstance(body, str) or not body.strip() or len(body) > MAX_TEXT:
        raise ToolError('body must be a text of at most %s characters.' % MAX_TEXT)
    return _pending(ctx, 'note', Model, record.id, {'body': body}, {})


def _pending(ctx, operation, Model, res_id, values, old):
    change = ctx.env['mcp.pending.change'].sudo()._create_from_tool(
        user=ctx.env.user, app=ctx.app, app_name=ctx.app_name, operation=operation,
        model_name=Model._name, res_id=res_id, values=values, old_values=old,
        needs_approval=ctx.policy.needs_approval(Model._name))
    ctx.model_name = Model._name
    ctx.record_ids = [res_id] if res_id else []
    ctx.pending_change = change.name
    waiting = 'a manager to approve it' if change.state == 'to_approve' else 'you to confirm it in Odoo'
    return {
        'pending_change': change.name,
        'state': change.state,
        'link': change._link(),
        'expires': odoo_fields.Datetime.to_string(change.expires_at) if change.expires_at else None,
        'message': 'Nothing has been changed yet. The change waits for %s: %s' % (waiting, change._link()),
    }


CHANGE_HANDLERS = {
    'create_record': _create_record,
    'update_record': _update_record,
    'post_note': _post_note,
}

CHANGE_ANNOTATIONS = {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': False,
                      'openWorldHint': False}

CHANGE_TOOLS = [
    {
        'name': 'create_record',
        'title': 'Create record',
        'description': 'Propose a new record, e.g. a contact or a draft quotation with lines. Nothing is '
                       'created yet: Odoo stores a pending change and returns a link where the user '
                       'confirms it (or a manager approves it). Lines: give a list of objects for a '
                       'one2many field, e.g. "order_line": [{"product_id": 7, "product_uom_qty": 2}].',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'model': {'type': 'string'},
                'values': {'type': 'object', 'description': 'field: value. Use IDs for related records.'},
            },
            'required': ['model', 'values'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'update_record',
        'title': 'Update record',
        'description': 'Propose changes to fields of one record. Nothing is changed yet: Odoo stores a '
                       'pending change (with the old and new values) and returns a link where the user '
                       'confirms it (or a manager approves it).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'model': {'type': 'string'},
                'id': {'type': 'integer', 'minimum': 1},
                'values': {'type': 'object'},
            },
            'required': ['model', 'id', 'values'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'post_note',
        'title': 'Post note',
        'description': 'Propose an internal note on a record (visible to employees only). It is posted '
                       'when the user confirms it in Odoo (or a manager approves it).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'model': {'type': 'string'},
                'id': {'type': 'integer', 'minimum': 1},
                'body': {'type': 'string', 'description': 'Plain text.'},
            },
            'required': ['model', 'id', 'body'],
            'additionalProperties': False,
        },
    },
]
for _tool in CHANGE_TOOLS:
    _tool['annotations'] = dict(CHANGE_ANNOTATIONS)
