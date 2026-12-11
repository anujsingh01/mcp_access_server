"""Read tools.

Every tool runs on an environment of the signed-in user (never sudo), so
Odoo access rights and record rules apply. On top of that, the user's MCP
Access Groups (a ``Policy``) only narrow access:

* Only the group models exist for the AI app; relations to other models
  are not offered.
* Hidden fields are removed from ``allowed_fields``. Every field named in a
  domain, order, group-by or aggregate is checked against it, so a hidden
  field cannot be read, filtered, sorted or grouped on.
* The name of a linked record is only shown when it is not built from a
  field hidden for this user (e.g. a product's internal reference).
* The data scope of the groups is added to every search.
"""
import datetime
import json
import re

import babel
import babel.dates
import pytz
from markupsafe import Markup

from odoo.exceptions import AccessError, MissingError, UserError, ValidationError
from odoo import fields as odoo_fields
from odoo.models import READ_GROUP_DISPLAY_FORMAT, READ_GROUP_TIME_GRANULARITY
from odoo.osv import expression
from odoo.tools import DEFAULT_SERVER_DATE_FORMAT, DEFAULT_SERVER_DATETIME_FORMAT, get_lang

from .policy import Policy

# Technical models that the AI app never needs, even if a group lists them.
EXCLUDED_MODEL_PREFIXES = ('ir.', 'base.', 'bus.', 'mcp.', 'res.users.', 'auth_', 'iap.',
                           'web_editor.', 'web_tour.', 'html_field_history', 'spreadsheet.')
EXCLUDED_MODELS = {'res.users.apikeys', 'res.users.apikeys.description', 'res.config',
                   'res.config.settings', 'res.config.installer', 'mail.alias', '_unknown'}
EXCLUDED_FIELD_TYPES = {'binary', 'properties_definition'}

DOMAIN_OPERATORS = {'=', '!=', '<', '>', '<=', '>=', '=?', 'in', 'not in', 'like', 'not like',
                    'ilike', 'not ilike', '=like', '=ilike', 'child_of', 'parent_of',
                    'any', 'not any'}
AGGREGATE_FUNCTIONS = {'sum', 'avg', 'min', 'max', 'count', 'count_distinct'}
GROUPBY_GRANULARITIES = {'day', 'week', 'month', 'quarter', 'year'}
_NUMERIC = ('integer', 'float', 'monetary')
# Odoo 17 sends ids above PostgreSQL's integer range to the database, which fails;
# Odoo 19 simply finds nothing. Such ids cannot exist, so they are "not found".
MAX_RECORD_ID = 2 ** 31 - 1


def field_accessible(model, field):
    """Whether the current user may access a field restricted with groups=
    (Odoo 17 version of Odoo 18's ``field.is_accessible(env)``)."""
    return model.env.su or not field.groups or model.user_has_groups(field.groups)
_ORDERED = _NUMERIC + ('date', 'datetime')
_ANY_STORED = _ORDERED + ('char', 'boolean', 'selection', 'many2one', 'text', 'html')
AGGREGATE_TYPES = {'sum': _NUMERIC, 'avg': _NUMERIC, 'min': _ORDERED, 'max': _ORDERED,
                   'count': _ANY_STORED, 'count_distinct': _ANY_STORED}
UNSORTABLE_TYPES = ('one2many', 'many2many', 'properties', 'properties_definition', 'binary', 'json')
UNGROUPABLE_TYPES = ('one2many', 'many2many', 'text', 'html', 'properties', 'properties_definition', 'binary',
                     'json')
X2MANY_ID_LIMIT = 50
MAX_RESULT_CHARS = 100_000
ORDER_RE = re.compile(r'^\s*([\w.]+)(?:\s+(asc|desc))?(?:\s+nulls\s+(first|last))?\s*$', re.I)


class ToolError(Exception):
    """An error shown to the AI app as a tool result with isError (not a protocol error)."""


class ToolContext:
    """What a tool needs: the user's env and the server limits."""

    def __init__(self, env, max_records, policy):
        self.env = env
        self.max_records = max(int(max_records or 1), 1)
        self.policy = policy or Policy()
        # Who is asking, for pending changes and the log.
        self.app = None
        self.app_name = None
        self.pending_change = None
        self._fields_cache = {}
        self._hidden_cache = {}
        self._any_hidden = any(rule.hidden for rule in self.policy.models.values())
        # Records read by the call, for the request log.
        self.model_name = None
        self.record_ids = []

    # ------------------------------------------------------------------
    # Access narrowing
    # ------------------------------------------------------------------
    def model_allowed(self, model_name):
        if model_name in EXCLUDED_MODELS or model_name.startswith(EXCLUDED_MODEL_PREFIXES):
            return False
        if not self.policy.allows_model(model_name):
            return False
        model = self.env.registry.get(model_name)
        if model is None or model._abstract or model._transient:
            return False
        return self.env[model_name].check_access_rights('read', raise_exception=False)

    def get_model(self, model_name):
        if not isinstance(model_name, str) or not self.model_allowed(model_name):
            raise ToolError('Model %r does not exist or you have no access to it.' % (model_name,))
        self.model_name = model_name
        return self.env[model_name]

    def allowed_fields(self, model):
        """Field name -> Field object for the fields the user may read on this model."""
        if model._name in self._fields_cache:
            return self._fields_cache[model._name]
        hidden = self.policy.hidden(model._name)
        result = {}
        for name, field in model._fields.items():
            if field.type in EXCLUDED_FIELD_TYPES or name in hidden:
                continue
            if (field.compute or field.related) and self.depends_on_hidden(model, name):
                # computed from a hidden field, here or on a linked model
                # (e.g. complete_name from name, or res.users.name from the partner name)
                continue
            if not field_accessible(model, field):
                continue
            if field.relational and not self.model_allowed(field.comodel_name):
                continue
            result[name] = field
        self._fields_cache[model._name] = result
        return result

    def scope(self, model):
        """Records the user's groups give access to, as a domain."""
        return self.policy.domain(model._name)

    def depends_on_hidden(self, model, field_name, _depth=0, _seen=None):
        """True if the field is hidden or computed from a hidden field, following
        relations into other models (e.g. a related field on a linked model)."""
        if not self._any_hidden:
            return False
        key = (model._name, field_name)
        if key in self._hidden_cache:
            return self._hidden_cache[key]
        seen = set() if _seen is None else _seen
        if key in seen or _depth > 6:
            return False
        seen.add(key)
        result = field_name in self.policy.hidden(model._name)
        field = model._fields.get(field_name)
        if not result and field is not None and (field.compute or field.related):
            for path in _dependency_paths(model, field):
                current = model
                for segment in path.split('.'):
                    if segment != field_name or current is not model:
                        if self.depends_on_hidden(current, segment, _depth + 1, seen):
                            result = True
                            break
                    sub = current._fields.get(segment)
                    if sub is None or not sub.relational:
                        break
                    current = self.env[sub.comodel_name]
                if result:
                    break
        if _seen is None or result:
            self._hidden_cache[key] = result
        return result

    def name_reveals_hidden(self, model):
        """True if the display name of this model is built from a hidden field."""
        names = ['display_name'] + ([model._rec_name] if model._rec_name else [])
        return any(self.depends_on_hidden(model, n) for n in names)

    def name_search_reveals_hidden(self, model):
        names = model._rec_names_search or [model._rec_name or 'display_name']
        return self.name_reveals_hidden(model) or any(self.depends_on_hidden(model, n) for n in names)

    def order_reveals_hidden(self, model):
        return any(self.depends_on_hidden(model, n) for n in _order_fields(model))

    def field(self, model, name):
        fields_ = self.allowed_fields(model)
        if not isinstance(name, str) or name not in fields_:
            raise ToolError('Field %r does not exist on %s or you have no access to it.' % (name, model._name))
        return fields_[name]

    # ------------------------------------------------------------------
    # Input validation
    # ------------------------------------------------------------------
    def check_path(self, model, path):
        """Check a dotted field path such as partner_id.country_id.code."""
        if not isinstance(path, str) or not path:
            raise ToolError('Invalid field name in domain: %r' % (path,))
        current = model
        parts = path.split('.')
        for index, name in enumerate(parts):
            if name == 'id':
                field = current._fields['id']
            else:
                field = self.field(current, name)
            if index < len(parts) - 1:
                if not field.relational:
                    raise ToolError('Field %r on %s is not a relation.' % (name, current._name))
                current = self.env[field.comodel_name]
        return current, field

    def check_domain(self, model, domain):
        if domain in (None, False):
            return []
        if not isinstance(domain, list):
            raise ToolError('domain must be a list, e.g. [["name", "ilike", "acme"]].')
        if len(domain) > 50:
            raise ToolError('domain is too long (max 50 items).')
        clean = []
        for item in domain:
            if item in ('&', '|', '!'):
                clean.append(item)
                continue
            if not isinstance(item, (list, tuple)) or len(item) != 3:
                raise ToolError('Each domain condition must be [field, operator, value].')
            path, operator, value = item
            if not isinstance(operator, str) or operator.lower() not in DOMAIN_OPERATORS:
                raise ToolError('Unsupported domain operator %r.' % (operator,))
            operator = operator.lower()
            if isinstance(path, str) and '.' in path:
                # partner_id.phone = x  ->  partner_id any [phone = x, <scope of partners>]
                # so a linked record outside the user's data scope never matches
                # (otherwise its values could be guessed one filter at a time).
                head, rest = path.split('.', 1)
                head_field = self.field(model, head)
                if not head_field.relational:
                    raise ToolError('Field %r on %s is not a relation.' % (head, model._name))
                if operator in NEGATIVE_OPERATORS:
                    raise ToolError('Operator %r cannot be used through a relation (%r); use "!" with %r instead.'
                                    % (operator, path, POSITIVE_OF[operator]))
                clean.append((head, 'any', self.sub_domain(self.env[head_field.comodel_name], [[rest, operator, value]])))
                continue
            comodel, field = self.check_path(model, path)
            if field.relational and operator not in ('any', 'not any') and _uses_name_search(operator, value):
                target = self.env[field.comodel_name]
                if self.name_search_reveals_hidden(target):
                    raise ToolError('Filter %r by name is not allowed; filter by ID instead.' % path)
            if operator in ('any', 'not any'):
                if not field.relational:
                    raise ToolError('Operator %r needs a relational field.' % operator)
                value = self.sub_domain(self.env[field.comodel_name], value)
            else:
                check_value(value)
                self.check_value_type(model, field, operator, value, path)
            clean.append((path, operator, value))
        return clean

    def sub_domain(self, comodel, domain):
        """A domain on a linked model, limited to the user's data scope there."""
        return expression.AND([self.check_domain(comodel, domain), self.scope(comodel)])

    def check_value_type(self, model, field, operator, value, path):
        """Refuse values that do not fit the field, instead of a database error."""
        if operator in ('child_of', 'parent_of'):
            target = self.env[field.comodel_name] if field.relational else model
            if not target._parent_name or target._parent_name not in target._fields:
                raise ToolError('Operator %r needs a model with a parent (%s has none).' % (operator, target._name))
            if not _all_values(value, lambda v: isinstance(v, int) and not isinstance(v, bool)):
                raise ToolError('Operator %r needs record IDs.' % operator)
            return
        if operator not in TYPED_OPERATORS:
            return
        if field.name == 'id' or field.type == 'integer' or (field.relational and not _uses_name_search(operator, value)):
            ok = _all_values(value, lambda v: v is None or v is False or (isinstance(v, int) and not isinstance(v, bool)))
        elif field.type in ('float', 'monetary'):
            ok = _all_values(value, lambda v: v is None or v is False or (isinstance(v, (int, float)) and not isinstance(v, bool)))
        elif field.type == 'boolean':
            ok = _all_values(value, lambda v: v is None or isinstance(v, bool))
        elif field.type in ('date', 'datetime'):
            ok = _all_values(value, lambda v: v is None or v is False or _parses_as_date(v, field.type))
        else:
            ok = True
        if not ok:
            raise ToolError('Value %r does not fit field %r (%s).' % (value, path, field.type))

    def _name_hidden_behind(self, field):
        return field.type == 'many2one' and self.order_reveals_hidden(self.env[field.comodel_name])

    def can_sort(self, model, field):
        if field.name == 'id':
            return True
        return bool(field.store) and field.type not in UNSORTABLE_TYPES and not self._name_hidden_behind(field)

    def can_group(self, model, field):
        return bool(field.store) and field.type not in UNGROUPABLE_TYPES and field.name != 'id' \
            and not self._name_hidden_behind(field)

    def check_order(self, model, order):
        if not order:
            return None
        if not isinstance(order, str) or len(order) > 200:
            raise ToolError('order must be a string such as "date_order desc, id".')
        parts = []
        for chunk in order.split(','):
            match = ORDER_RE.match(chunk)
            if not match:
                raise ToolError('Invalid order %r.' % chunk.strip())
            name = match.group(1)
            if '.' in name:
                raise ToolError('Sorting on related fields is not supported: %r.' % name)
            field = model._fields['id'] if name == 'id' else self.field(model, name)
            if not self.can_sort(model, field):
                raise ToolError('Field %r cannot be used for sorting.' % name)
            parts.append(' '.join(p for p in (name, match.group(2), match.group(3) and 'nulls ' + match.group(3)) if p))
        return ', '.join(parts)

    def default_order(self, model):
        """Odoo's default order of a model, unless it sorts on a hidden field."""
        return 'id' if self.order_reveals_hidden(model) else None

    def check_fields(self, model, names, default):
        if names in (None, False, []):
            # Never return an empty list: Odoo's read([]) means "all fields".
            return [n for n in default if n in self.allowed_fields(model)] or ['id']
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ToolError('fields must be a list of field names.')
        for name in names:
            if name != 'id':
                self.field(model, name)
        return [n for n in dict.fromkeys(names) if n != 'id'] or ['id']

    def limit(self, value):
        if value is None or value is False:   # 0 is not "no limit": it is refused below
            return self.max_records
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ToolError('limit must be a positive integer.')
        return min(value, self.max_records)


NEGATIVE_OPERATORS = {'!=', 'not in', 'not like', 'not ilike', 'not any'}
POSITIVE_OF = {'!=': '=', 'not in': 'in', 'not like': 'like', 'not ilike': 'ilike', 'not any': 'any'}
TYPED_OPERATORS = {'=', '!=', '<', '>', '<=', '>=', '=?', 'in', 'not in'}
MAX_OFFSET = 10 ** 9


def _all_values(value, test):
    values = value if isinstance(value, list) else [value]
    return all(test(v) for v in values)


def _parses_as_date(value, field_type):
    if not isinstance(value, str):
        return False
    try:
        if field_type == 'date':
            odoo_fields.Date.to_date(value)
        else:
            odoo_fields.Datetime.to_datetime(value)
    except (ValueError, TypeError):
        return False
    return True


def check_value(value, depth=0):
    """Domain values must be plain JSON values."""
    if depth > 2:
        raise ToolError('Domain value is nested too deeply.')
    if value is None or isinstance(value, (bool, int, float, str)):
        return
    if isinstance(value, list) and len(value) <= 1000:
        for item in value:
            check_value(item, depth + 1)
        return
    raise ToolError('Unsupported domain value %r.' % (value,))


def to_json(value):
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, Markup):
        return str(value)
    if isinstance(value, tuple):
        return [to_json(v) for v in value]
    if isinstance(value, list):
        return [to_json(v) for v in value]
    if isinstance(value, dict):
        return {str(k): to_json(v) for k, v in value.items()}
    if isinstance(value, bytes):
        return None
    return value


def clean_record(ctx, model, values):
    """Turn values read with ``load=None`` into JSON.

    Many2one values become [id, name]. Like Odoo's own forms, the name is
    read as superuser, but only when the linked model's name is not built
    from a field hidden for this user; otherwise it is [id, null].
    """
    out = {}
    for name, value in values.items():
        field = model._fields.get(name)
        if field is not None and field.type == 'many2one':
            value = linked_value(ctx, field.comodel_name, value)
        elif field is not None and field.type in ('one2many', 'many2many') and isinstance(value, list):
            if len(value) > X2MANY_ID_LIMIT:
                value = value[:X2MANY_ID_LIMIT] + ['... %s more' % (len(value) - X2MANY_ID_LIMIT)]
        out[name] = to_json(value)
    return out


def linked_value(ctx, comodel_name, value):
    if isinstance(value, (tuple, list)):
        value = value[0] if value else False
    if not value:
        return False
    comodel = ctx.env[comodel_name]
    if ctx.name_reveals_hidden(comodel):
        return [value, None]
    try:
        return [value, comodel.browse(value).sudo().display_name]
    except MissingError:
        return [value, None]


# ----------------------------------------------------------------------
# What a model's name, name search and default order are built from
# ----------------------------------------------------------------------
NAME_OPERATORS = {'like', 'not like', 'ilike', 'not ilike', '=like', '=ilike'}


def _uses_name_search(operator, value):
    if operator in NAME_OPERATORS:
        return True
    values = value if isinstance(value, list) else [value]
    return any(isinstance(v, str) for v in values)


def _dependency_paths(model, field):
    paths = set()
    if field.related:
        paths.add(field.related)
    for dep in model.pool.field_depends.get(field, ()):
        paths.add(dep)
    return paths


def _order_fields(model):
    """Fields named in the default order of a model."""
    names = set()
    for chunk in (model._order or '').split(','):
        part = chunk.strip().split(' ')[0]
        if part:
            names.add(part.split('.')[0])
    return names


# ----------------------------------------------------------------------
# Tools
# ----------------------------------------------------------------------
READ_ANNOTATIONS = {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True,
                    'openWorldHint': False}

TOOLS = [
    {
        'name': 'list_models',
        'title': 'List models',
        'description': 'List the Odoo models (record types) you can read, such as res.partner '
                       '(contacts) or sale.order (quotations and sales orders). Use it first to '
                       'find the technical model name.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'search': {'type': 'string', 'description': 'Optional text to filter on model name or description.'},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'list_fields',
        'title': 'List fields',
        'description': 'List the fields of one model that you can read: name, label, type, '
                       'related model and whether it can be used to sort or group.',
        'inputSchema': {
            'type': 'object',
            'properties': {'model': {'type': 'string', 'description': 'Technical model name, e.g. sale.order.'}},
            'required': ['model'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'search_records',
        'title': 'Search records',
        'description': 'Find records with an Odoo domain filter, sorting and a record limit. '
                       'Returns the requested fields (id and display_name by default). '
                       'Example domain: [["state", "=", "sale"], ["amount_total", ">", 1000]].',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'model': {'type': 'string'},
                'domain': {'type': 'array', 'description': 'Odoo domain, a list of [field, operator, value] and "&", "|", "!".', 'items': {}},
                'fields': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Field names to return.'},
                'order': {'type': 'string', 'description': 'e.g. "date_order desc, id".'},
                'limit': {'type': 'integer', 'minimum': 1},
                'offset': {'type': 'integer', 'minimum': 0},
            },
            'required': ['model'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'read_record',
        'title': 'Read record',
        'description': 'Return the fields of one record by its ID (all readable fields by default).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'model': {'type': 'string'},
                'id': {'type': 'integer', 'minimum': 1},
                'fields': {'type': 'array', 'items': {'type': 'string'}},
            },
            'required': ['model', 'id'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'count_records',
        'title': 'Count and summarise',
        'description': 'Count records and compute totals, optionally grouped, e.g. sales by month: '
                       'model "sale.order", groupby ["date_order:month"], aggregates ["amount_total:sum"]. '
                       'Aggregate functions: sum, avg, min, max, count, count_distinct. '
                       'Date granularity: day, week, month, quarter, year.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'model': {'type': 'string'},
                'domain': {'type': 'array', 'items': {}},
                'groupby': {'type': 'array', 'items': {'type': 'string'}},
                'aggregates': {'type': 'array', 'items': {'type': 'string'}},
                'limit': {'type': 'integer', 'minimum': 1, 'description': 'Maximum number of groups.'},
            },
            'required': ['model'],
            'additionalProperties': False,
        },
    },
]
for _tool in TOOLS:
    _tool['annotations'] = dict(READ_ANNOTATIONS)

from .changes import CHANGE_HANDLERS, CHANGE_TOOLS  # noqa: E402  (changes imports ToolError from here)

TOOLS = TOOLS + CHANGE_TOOLS
TOOL_NAMES = {tool['name'] for tool in TOOLS}


def list_tools(ctx):
    """Tools allowed by the user's groups; the others do not exist for this user."""
    return [dict(tool) for tool in TOOLS if tool['name'] in ctx.policy.tools]


def call_tool(ctx, name, arguments):
    if name not in TOOL_NAMES or name not in ctx.policy.tools:
        raise ToolError('Unknown tool %r.' % (name,))
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ToolError('Tool arguments must be an object.')
    schema = next(t for t in TOOLS if t['name'] == name)['inputSchema']
    unknown = set(arguments) - set(schema['properties'])
    if unknown:
        raise ToolError('Unknown argument(s): %s.' % ', '.join(sorted(unknown)))
    missing = [arg for arg in schema.get('required', []) if arg not in arguments]
    if missing:
        raise ToolError('Missing argument(s): %s.' % ', '.join(missing))
    handler = HANDLERS[name]
    try:
        return handler(ctx, **arguments)
    except (AccessError, MissingError) as e:
        raise ToolError('Access refused: %s' % e.args[0] if e.args else 'Access refused.') from e
    except (UserError, ValidationError, ValueError) as e:
        raise ToolError(str(e.args[0] if e.args else e)) from e


def _list_models(ctx, search=None):
    if search is not None and not isinstance(search, str):
        raise ToolError('search must be a string.')
    IrModel = ctx.env['ir.model'].sudo()  # model descriptions only; access is checked per model below
    domain = [('transient', '=', False)]
    if search:
        domain += ['|', ('model', 'ilike', search), ('name', 'ilike', search)]
    models = []
    for record in IrModel.search(domain, order='model'):
        if ctx.model_allowed(record.model):
            models.append({'model': record.model, 'name': record.name})
    return {'count': len(models), 'models': models}


def _list_fields(ctx, model):
    Model = ctx.get_model(model)
    described = Model.fields_get(attributes=['string', 'type', 'relation', 'required', 'selection', 'help'])
    result = []
    for name, field in sorted(ctx.allowed_fields(Model).items()):
        info = described.get(name)
        if info is None:
            continue
        item = {
            'name': name,
            'label': info.get('string'),
            'type': info.get('type'),
            'sortable': ctx.can_sort(Model, field),
            'groupable': ctx.can_group(Model, field),
        }
        if info.get('relation'):
            item['relation'] = info['relation']
        if info.get('required'):
            item['required'] = True
        if info.get('selection') and isinstance(info['selection'], list):
            item['selection'] = [[str(k), str(v)] for k, v in info['selection']]
        result.append(item)
    return {'model': model, 'fields': result}


def _search_records(ctx, model, domain=None, fields=None, order=None, limit=None, offset=0):
    Model = ctx.get_model(model)
    domain = expression.AND([ctx.check_domain(Model, domain), ctx.scope(Model)])
    order = ctx.check_order(Model, order) or ctx.default_order(Model)
    names = ctx.check_fields(Model, fields, ['display_name'])
    limit = ctx.limit(limit)
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0 or offset > MAX_OFFSET:
        raise ToolError('offset must be zero or a positive integer (at most %s).' % MAX_OFFSET)
    records = Model.search(domain, order=order, limit=limit, offset=offset)
    total = Model.search_count(domain)
    rows = [clean_record(ctx, Model, values) for values in records.read(names, load=None)]
    ctx.record_ids = records.ids
    return fit_result({'model': model, 'total': total, 'offset': offset, 'limit': limit,
                       'count': len(rows), 'records': rows}, 'records')


def _read_record(ctx, model, id, fields=None):  # noqa: A002 - "id" is the public argument name
    Model = ctx.get_model(model)
    if not isinstance(id, int) or isinstance(id, bool) or id < 1:
        raise ToolError('id must be a positive integer.')
    default = [n for n, f in ctx.allowed_fields(Model).items()
               if n not in ('id',) and not (f.type == 'html' and not f.store)]
    names = ctx.check_fields(Model, fields, default)
    # search() applies record rules and the group scope: a record the user
    # cannot see is "not found", whether it exists or not.
    record = Model.search(expression.AND([[('id', '=', id)], ctx.scope(Model)]), limit=1) \
        if id <= MAX_RECORD_ID else Model.browse()
    if not record:
        raise ToolError('Record %s/%s does not exist or you have no access to it.' % (model, id))
    ctx.record_ids = record.ids
    if fields:
        values = record.read(names, load=None)[0]
    else:
        values = _read_skipping_refused(record, names)
    return fit_result({'model': model, 'record': clean_record(ctx, Model, values)}, None)


def _read_skipping_refused(record, names):
    """Default read: some computed fields depend on data the user cannot read.
    Skip those fields (Odoo refuses them) instead of failing the whole record."""
    try:
        return record.read(names, load=None)[0]
    except AccessError:
        pass
    values = {'id': record.id}
    for name in names:
        try:
            values.update(record.read([name], load=None)[0])
        except AccessError:
            continue
    return values


def _count_records(ctx, model, domain=None, groupby=None, aggregates=None, limit=None):
    Model = ctx.get_model(model)
    domain = expression.AND([ctx.check_domain(Model, domain), ctx.scope(Model)])
    groupby = groupby or []
    aggregates = aggregates or []
    if not isinstance(groupby, list) or len(groupby) > 3 or not all(isinstance(g, str) for g in groupby):
        raise ToolError('groupby must be a list of at most 3 field names.')
    if not isinstance(aggregates, list) or len(aggregates) > 10 or not all(isinstance(a, str) for a in aggregates):
        raise ToolError('aggregates must be a list such as ["amount_total:sum"].')
    specs = []
    for spec in groupby:
        name, _sep, granularity = spec.partition(':')
        field = ctx.field(Model, name)
        if not ctx.can_group(Model, field):
            raise ToolError('Field %r cannot be used to group.' % name)
        if granularity and (granularity not in GROUPBY_GRANULARITIES or field.type not in ('date', 'datetime')):
            raise ToolError('Invalid group-by %r.' % spec)
        if field.type in ('date', 'datetime') and not granularity:
            spec = name + ':month'   # Odoo needs a granularity for dates; month is the usual one
        specs.append(spec)
    groupby = specs
    for spec in aggregates:
        name, _sep, function = spec.partition(':')
        if function not in AGGREGATE_FUNCTIONS:
            raise ToolError('Invalid aggregate %r; use field:function, e.g. amount_total:sum.' % spec)
        field = ctx.field(Model, name)
        if not field.store or field.type not in AGGREGATE_TYPES.get(function, ()):
            raise ToolError('Field %r (%s) cannot be aggregated with %s.' % (name, field.type, function))
    limit = ctx.limit(limit)
    if not groupby:
        values = Model._read_group(domain, [], ['__count'] + aggregates)[0]
        summary = {'count': values[0]}
        summary.update({spec: to_json(v) for spec, v in zip(aggregates, values[1:])})
        return {'model': model, 'summary': summary}
    groups = _formatted_read_group(Model, domain, groupby, ['__count'] + aggregates, limit=limit)
    rows = []
    for group in groups:
        row = {}
        for spec in groupby:
            field = Model._fields[spec.partition(':')[0]]
            value = group.get(spec)
            if field.type == 'many2one':
                value = linked_value(ctx, field.comodel_name, value)
            row[spec] = to_json(value)
        row['count'] = group.get('__count')
        row.update({spec: to_json(group.get(spec)) for spec in aggregates})
        rows.append(row)
    return fit_result({'model': model, 'groupby': groupby, 'count': len(rows), 'groups': rows}, 'groups')


def _formatted_read_group(Model, domain, groupby, aggregates, limit=None):
    """Odoo 17 stand-in for Odoo 19's ``formatted_read_group`` (web module).

    Same rows as in Odoo 19: one dict per group, keyed by the group-by and
    aggregate specs. A many2one value is ``(id, display_name)``; a date or
    datetime grouped by day/week/month/quarter/year is ``(period start, label)``.
    """
    groupby = tuple(groupby)
    aggregates = tuple(aggregates)
    rows = Model._read_group(domain, groupby, aggregates, limit=limit, order=', '.join(groupby) or None)
    formatters = [_groupby_formatter(Model, spec) for spec in groupby]
    result = []
    for row in rows:
        group = {spec: formatter(value) for spec, formatter, value in zip(groupby, formatters, row)}
        group.update(zip(aggregates, row[len(groupby):]))
        result.append(group)
    return result


def _groupby_formatter(Model, groupby_spec):
    """Formatter of one group-by value, as Odoo 19's ``_web_read_group_groupby_formatter``."""
    field_name, _sep, granularity = groupby_spec.partition(':')
    field = Model._fields[field_name]
    if field.type in ('many2one', 'many2many') or field_name == 'id':
        return lambda value: (value.id, value.sudo().display_name) if value else False
    if field.type in ('date', 'datetime') and granularity in READ_GROUP_TIME_GRANULARITY:
        env = Model.env
        locale = get_lang(env).code
        fmt = DEFAULT_SERVER_DATETIME_FORMAT if field.type == 'datetime' else DEFAULT_SERVER_DATE_FORMAT

        def formatter_time_granularity(value):
            if not value:
                return value
            range_start = value
            if field.type == 'datetime':
                tzinfo = None
                if env.context.get('tz') in pytz.all_timezones_set:
                    tzinfo = pytz.timezone(env.context['tz'])
                    range_start = tzinfo.localize(range_start).astimezone(pytz.utc)
                label = babel.dates.format_datetime(range_start, format=READ_GROUP_DISPLAY_FORMAT[granularity],
                                                    tzinfo=tzinfo, locale=locale)
            else:
                label = babel.dates.format_date(value, format=READ_GROUP_DISPLAY_FORMAT[granularity],
                                                locale=locale)
            return range_start.strftime(fmt), label

        return formatter_time_granularity
    return lambda value: value


def fit_result(result, list_key):
    """Keep the result under MAX_RESULT_CHARS (AI apps cut off large results)."""
    text = json.dumps(result, default=str)
    if len(text) <= MAX_RESULT_CHARS:
        return result
    if list_key and result.get(list_key):
        items = result[list_key]
        while items and len(json.dumps(result, default=str)) > MAX_RESULT_CHARS:
            items = items[:max(len(items) // 2, 0)] if len(items) > 1 else []
            result[list_key] = items
        result['count'] = len(items)
        result['truncated'] = True
        result['note'] = 'Result was too large and was cut; ask for fewer fields or a smaller limit.'
        return result
    raise ToolError('The result is too large; ask for fewer fields.')


HANDLERS = {
    **CHANGE_HANDLERS,
    'list_models': _list_models,
    'list_fields': _list_fields,
    'search_records': _search_records,
    'read_record': _read_record,
    'count_records': _count_records,
}
