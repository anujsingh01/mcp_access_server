"""Every MCP tool and every one of its arguments.

Each tool is called over HTTP like an AI app would. Every call checks the
output shape: HTTP 200, a JSON-RPC ``result`` (never a 500 or a traceback),
``structuredContent`` equal to the JSON in ``content`` text, and ``isError``
on bad input. The change tools must only ever store an ``mcp.pending.change``.
"""
import inspect
import json

from odoo.tests import new_test_user, tagged

from ..server import tools as mcp_tools
from .common import McpHttpCase

READ_TOOLS = ['list_models', 'list_fields', 'search_records', 'read_record', 'count_records']
CHANGE_TOOLS = ['create_record', 'update_record', 'post_note']
ALL_TOOLS = READ_TOOLS + CHANGE_TOOLS
MANAGER = 'base.group_user,base.group_partner_manager'
JSON_TYPES = {'object', 'array', 'string', 'integer', 'number', 'boolean', 'null'}
SCHEMA_KEYWORDS = {'type', 'properties', 'required', 'additionalProperties', 'items', 'minimum',
                   'maximum', 'description', 'enum', 'default', 'minItems', 'maxItems', 'title'}


@tagged('post_install', '-at_install', 'mcp_access')
class TestToolParameters(McpHttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.be = env.ref('base.be')
        cls.fr = env.ref('base.fr')
        cls.india = env.ref('base.in')
        mk = lambda login: new_test_user(env, login=login, groups=MANAGER)  # noqa: E731
        cls.writer = mk('tp_writer')
        cls.hider = mk('tp_hider')
        cls.scoped = mk('tp_scoped')
        cls.noperm = mk('tp_noperm')
        cls.notools = mk('tp_notools')
        cls.listonly = mk('tp_listonly')

        # Writer: all records, all tools; ref/comment/function hidden on contacts.
        cls.group_a = cls.make_group(
            'TP all', 'all', ['res.partner', 'res.country', 'res.users', 'res.partner.category'],
            users=cls.writer, hidden={'res.partner': ['ref', 'comment', 'function']}, tools=ALL_TOOLS)
        cls._perms(cls.group_a, 'res.partner', create=True, update=True, note=True)
        cls._perms(cls.group_a, 'res.partner.category', create=True, update=True)
        # Hider: country names and contact e-mails hidden.
        cls.group_b = cls.make_group(
            'TP hider', 'all', ['res.partner', 'res.country', 'res.users'], users=cls.hider,
            hidden={'res.partner': ['email'], 'res.country': ['name']}, tools=READ_TOOLS)
        # Scoped: own contacts only.
        cls.group_c = cls.make_group('TP own', 'own', ['res.partner'], users=cls.scoped, tools=ALL_TOOLS)
        cls._perms(cls.group_c, 'res.partner', create=True, update=True, note=True)
        # No change permission ticked, but all tools.
        cls.group_d = cls.make_group('TP no perm', 'all', ['res.partner', 'res.partner.category'],
                                     users=cls.noperm, tools=ALL_TOOLS)
        # All permissions ticked, but only the read tools.
        cls.group_e = cls.make_group('TP no tools', 'all', ['res.partner'], users=cls.notools, tools=READ_TOOLS)
        cls._perms(cls.group_e, 'res.partner', create=True, update=True, note=True)
        cls.group_f = cls.make_group('TP list only', 'all', ['res.partner'], users=cls.listonly,
                                     tools=['list_models'])

        Partner = env['res.partner']
        cls.category = env['res.partner.category'].create({'name': 'TP Category'})
        cls.parent = Partner.create({'name': 'TPP Parent', 'city': 'Delhi', 'color': 9,
                                     'country_id': cls.india.id, 'ref': 'SECRET-P', 'phone': '000'})
        cls.tpx = Partner.browse()
        for i in range(6):
            cls.tpx |= Partner.create({
                'name': 'TPX %d' % i, 'city': 'Indore' if i % 2 else 'Pune', 'color': i,
                'country_id': (cls.fr if i % 2 else cls.be).id, 'ref': 'SECRET-%d' % i,
                'function': 'Job %d' % i, 'email': 'tpx%d@secret.example' % i,
                'parent_id': cls.parent.id if i in (1, 2) else False,
                # 'other' addresses keep their own address (a 'contact' copies the parent's)
                'type': 'other' if i in (1, 2) else 'contact',
            })
        # Creation dates in two months, for date granularity.
        env.cr.execute("UPDATE res_partner SET create_date = %s WHERE id IN %s",
                       ('2026-01-15 10:00:00', tuple(cls.tpx[:3].ids)))
        env.cr.execute("UPDATE res_partner SET create_date = %s WHERE id IN %s",
                       ('2026-03-10 10:00:00', tuple(cls.tpx[3:].ids)))
        env.invalidate_all()
        cls.big = Partner.create({'name': 'ZZB Big', 'child_ids': [(0, 0, {'name': 'ZZK %02d' % i})
                                                                   for i in range(55)]})
        # Scope data: one own contact whose parent belongs to somebody else.
        cls.s_other = Partner.create({'name': 'TPS Other', 'phone': '222', 'user_id': cls.writer.id})
        cls.s_mine = Partner.create({'name': 'TPS Mine', 'phone': '111', 'user_id': cls.scoped.id,
                                     'parent_id': cls.s_other.id})

    @classmethod
    def _perms(cls, group, model, create=False, update=False, note=False):
        group.model_line_ids.filtered(lambda l: l.model == model).write(
            {'perm_create': create, 'perm_update': update, 'perm_note': note})

    def setUp(self):
        super().setUp()
        self._tokens = {}

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _token(self, user):
        if user.id not in self._tokens:
            self._tokens[user.id] = self.make_key(user)
        return self._tokens[user.id]

    def _check_shape(self, response):
        """HTTP 200, a JSON-RPC result, text and structured content that agree."""
        self.assertEqual(response.status_code, 200, response.text[:3000])
        self.assertNotIn('Traceback', response.text)
        body = response.json()
        self.assertIn('result', body, body)
        result = body['result']
        self.assertIsInstance(result.get('isError'), bool, result)
        self.assertEqual(len(result['content']), 1)
        self.assertEqual(result['content'][0]['type'], 'text')
        text = result['content'][0]['text']
        self.assertIsInstance(text, str)
        if result['isError']:
            self.assertNotIn('structuredContent', result)
            self.assertTrue(text.strip())
            for leak in ('Traceback', 'psycopg', 'File "/'):
                self.assertNotIn(leak, text)
        else:
            self.assertIsInstance(result['structuredContent'], dict)
            self.assertEqual(json.loads(text), result['structuredContent'])
        return result

    def _call(self, user, name, arguments):
        response = self.rpc('tools/call', {'name': name, 'arguments': arguments}, token=self._token(user))
        return self._check_shape(response)

    def _ok(self, user, name, **arguments):
        result = self._call(user, name, arguments)
        self.assertFalse(result['isError'], (name, arguments, result['content'][0]['text']))
        return result['structuredContent']

    def _err(self, user, name, arguments, contains=None):
        result = self._call(user, name, arguments)
        self.assertTrue(result['isError'], (name, arguments, result.get('structuredContent')))
        text = result['content'][0]['text']
        if contains:
            self.assertIn(contains, text, (name, arguments))
        return text

    def _ids(self, user, model, domain, base=None):
        base = [['name', '=like', 'TPX%']] if base is None else base
        ids, offset = set(), 0
        while True:
            data = self._ok(user, 'search_records', model=model, domain=base + domain, fields=['id'],
                            order='id', offset=offset)
            ids.update(r['id'] for r in data['records'])
            offset += data['count']
            if not data['count'] or offset >= data['total']:
                break
        self.assertEqual(len(ids), data['total'])
        return ids

    def _tpx(self, *indexes):
        return {self.tpx[i].id for i in indexes}

    def _tools_list(self, user, modern=False):
        token = self._token(user)
        response = self.modern('tools/list', token=token) if modern else self.rpc('tools/list', token=token)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['result']['tools']

    def _business_state(self):
        env = self.env
        env.invalidate_all()
        return (
            env['res.partner'].with_context(active_test=False).search_count([]),
            env['res.partner.category'].search_count([]),
            env['res.users'].with_context(active_test=False).search_count([]),
            env['mail.message'].search_count([('model', '!=', 'mcp.pending.change')]),
            tuple(env['res.partner'].with_context(active_test=False).search(
                [('name', '=like', 'TP%')], order='id').mapped(
                lambda p: (p.name, p.phone, p.city, p.color, p.country_id.id, p.category_id.ids,
                           p.is_company, p.parent_id.id, p.ref, p.active))),
        )

    def _changes(self):
        return self.env['mcp.pending.change'].sudo().search([])

    def _change_of(self, data):
        for key in ('pending_change', 'state', 'link', 'expires', 'message'):
            self.assertIn(key, data)
        change = self.env['mcp.pending.change'].sudo().search([('name', '=', data['pending_change'])])
        self.assertEqual(len(change), 1)
        self.assertIn('Nothing has been changed yet', data['message'])
        self.assertEqual(data['state'], change.state)
        return change

    # ------------------------------------------------------------------
    # tools/list: schemas, annotations, what the group allows
    # ------------------------------------------------------------------
    def _check_schema(self, schema, where):
        self.assertIsInstance(schema, dict, where)
        self.assertFalse(set(schema) - SCHEMA_KEYWORDS, where)
        if 'type' in schema:
            self.assertIn(schema['type'], JSON_TYPES, where)
        if 'description' in schema:
            self.assertIsInstance(schema['description'], str, where)
        if 'minimum' in schema:
            self.assertIn(schema.get('type'), ('integer', 'number'), where)
            self.assertIsInstance(schema['minimum'], (int, float), where)
        if 'items' in schema:
            self.assertEqual(schema.get('type'), 'array', where)
            self._check_schema(schema['items'], where + '.items')
        if schema.get('type') == 'array':
            self.assertIn('items', schema, where)
        if schema.get('type') == 'object':
            props = schema.get('properties', {})
            self.assertIsInstance(props, dict, where)
            for name, sub in props.items():
                self._check_schema(sub, '%s.%s' % (where, name))
            required = schema.get('required', [])
            self.assertIsInstance(required, list, where)
            self.assertEqual(len(required), len(set(required)), where)
            self.assertFalse(set(required) - set(props), where)
            if 'additionalProperties' in schema:
                self.assertIsInstance(schema['additionalProperties'], (bool, dict), where)

    def test_tools_list_schemas_match_handlers(self):
        tools_ = self._tools_list(self.writer)
        self.assertEqual([t['name'] for t in tools_], [t['name'] for t in mcp_tools.TOOLS])
        self.assertEqual({t['name'] for t in tools_}, set(ALL_TOOLS))
        # The tool records of the data file are the tools of the server.
        self.assertEqual(set(self.env['mcp.tool'].search([]).mapped('name')), set(ALL_TOOLS))
        kinds = {t.name: t.kind for t in self.env['mcp.tool'].search([])}
        for tool in tools_:
            name = tool['name']
            with self.subTest(tool=name):
                self.assertTrue(tool.get('title'))
                self.assertTrue(tool.get('description'))
                schema = tool['inputSchema']
                json.dumps(schema)
                self.assertEqual(schema['type'], 'object')
                self.assertIs(schema['additionalProperties'], False)
                self._check_schema(schema, name)
                # The schema says exactly what the handler accepts.
                params = inspect.signature(mcp_tools.HANDLERS[name]).parameters
                args = [p for p in params if p != 'ctx']
                self.assertEqual(set(schema['properties']), set(args))
                required = {p for p in args if params[p].default is inspect.Parameter.empty}
                self.assertEqual(set(schema.get('required', [])), required)
                # Annotations
                ann = tool['annotations']
                read = kinds[name] == 'read'
                self.assertEqual(read, name in READ_TOOLS)
                self.assertEqual(ann, {'readOnlyHint': read, 'destructiveHint': False,
                                       'idempotentHint': read, 'openWorldHint': False})
        # Modern era: the same tools and schemas.
        modern = self._tools_list(self.writer, modern=True)
        self.assertEqual(modern, tools_)

    def test_tools_list_follows_group_tools(self):
        self.assertEqual([t['name'] for t in self._tools_list(self.hider)], READ_TOOLS)
        self.assertEqual([t['name'] for t in self._tools_list(self.notools)], READ_TOOLS)
        self.assertEqual([t['name'] for t in self._tools_list(self.listonly)], ['list_models'])
        before = self._business_state()
        changes = len(self._changes())
        refused = [
            (self.listonly, 'search_records', {'model': 'res.partner'}),
            (self.listonly, 'read_record', {'model': 'res.partner', 'id': self.tpx[0].id}),
            (self.listonly, 'count_records', {'model': 'res.partner'}),
            (self.listonly, 'list_fields', {'model': 'res.partner'}),
            (self.notools, 'create_record', {'model': 'res.partner', 'values': {'name': 'TPN x'}}),
            (self.notools, 'update_record', {'model': 'res.partner', 'id': self.tpx[0].id,
                                             'values': {'phone': '9'}}),
            (self.notools, 'post_note', {'model': 'res.partner', 'id': self.tpx[0].id, 'body': 'x'}),
            (self.writer, 'delete_record', {'model': 'res.partner', 'id': self.tpx[0].id}),
            (self.writer, 'execute_kw', {}),
        ]
        for user, name, arguments in refused:
            with self.subTest(user=user.login, tool=name):
                response = self.rpc('tools/call', {'name': name, 'arguments': arguments}, token=self._token(user))
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertNotIn('result', body)
                self.assertEqual(body['error']['code'], -32602)
                self.assertIn('Unknown tool', body['error']['message'])
                self.assertEqual(self.last_log().result, 'refused')
        self.assertEqual(len(self._changes()), changes)
        self.assertEqual(self._business_state(), before)

    def test_arguments_object_checks(self):
        token = self._token(self.writer)
        # arguments missing or null: like {}.
        for params in ({'name': 'list_models'}, {'name': 'list_models', 'arguments': None}):
            result = self._check_shape(self.rpc('tools/call', params, token=token))
            self.assertFalse(result['isError'])
        result = self._check_shape(self.rpc('tools/call', {'name': 'list_fields'}, token=token))
        self.assertTrue(result['isError'])
        self.assertIn('Missing argument(s): model', result['content'][0]['text'])
        for bad in ([], ['res.partner'], 'res.partner', 5, True):
            with self.subTest(arguments=bad):
                result = self._check_shape(self.rpc('tools/call', {'name': 'list_models', 'arguments': bad},
                                                    token=token))
                self.assertTrue(result['isError'])
                self.assertIn('must be an object', result['content'][0]['text'])
        # Tool name not a string: a protocol error, not a crash.
        for name in (None, 5, ['list_models']):
            body = self.rpc('tools/call', {'name': name, 'arguments': {}}, token=token).json()
            self.assertEqual(body['error']['code'], -32602)

    def test_missing_and_unknown_arguments_every_tool(self):
        tools_ = {t['name']: t['inputSchema'] for t in self._tools_list(self.writer)}
        valid = {
            'list_models': {},
            'list_fields': {'model': 'res.partner'},
            'search_records': {'model': 'res.partner'},
            'read_record': {'model': 'res.partner', 'id': self.tpx[0].id},
            'count_records': {'model': 'res.partner'},
            'create_record': {'model': 'res.partner', 'values': {'name': 'TPN args'}},
            'update_record': {'model': 'res.partner', 'id': self.tpx[0].id, 'values': {'phone': '1'}},
            'post_note': {'model': 'res.partner', 'id': self.tpx[0].id, 'body': 'hi'},
        }
        before = len(self._changes())
        for name, schema in tools_.items():
            for arg in schema.get('required', []):
                with self.subTest(tool=name, missing=arg):
                    arguments = dict(valid[name])
                    arguments.pop(arg)
                    self._err(self.writer, name, arguments, 'Missing argument(s): %s' % arg)
            with self.subTest(tool=name, unknown=True):
                self._err(self.writer, name, dict(valid[name], sudo=True), 'Unknown argument(s): sudo')
                self._err(self.writer, name, dict(valid[name], context={'active_test': False}),
                          'Unknown argument(s): context')
        self.assertEqual(len(self._changes()), before)
        # Every declared property is accepted (no "unknown argument").
        full = {
            'list_models': {'search': 'partner'},
            'search_records': {'model': 'res.partner', 'domain': [], 'fields': ['name'], 'order': 'id',
                               'limit': 1, 'offset': 0},
            'read_record': {'model': 'res.partner', 'id': self.tpx[0].id, 'fields': ['name']},
            'count_records': {'model': 'res.partner', 'domain': [], 'groupby': ['city'],
                              'aggregates': ['color:sum'], 'limit': 2},
        }
        for name, arguments in full.items():
            with self.subTest(tool=name, full=True):
                self.assertEqual(set(arguments), set(tools_[name]['properties']))
                self._ok(self.writer, name, **arguments)

    def test_model_argument_wrong_values_every_tool(self):
        extra = {'read_record': {'id': 1}, 'create_record': {'values': {'name': 'x'}},
                 'update_record': {'id': 1, 'values': {'name': 'x'}}, 'post_note': {'id': 1, 'body': 'x'}}
        before = len(self._changes())
        for name in ALL_TOOLS[1:]:
            for model in (5, None, ['res.partner'], {'model': 'res.partner'}, '', 'res.partner ',
                          'RES.PARTNER', 'no.such.model', 'res.bank', 'res.partner.industry',
                          'ir.config_parameter', 'ir.model', 'mcp.pending.change', 'mcp.oauth.token',
                          'res.users.apikeys', 'res.config.settings', 'base.partner.merge.automatic.wizard'):
                with self.subTest(tool=name, model=model):
                    self._err(self.writer, name, dict(extra.get(name, {}), model=model),
                              'does not exist or you have no access')
        self.assertEqual(len(self._changes()), before)

    # ------------------------------------------------------------------
    # list_models
    # ------------------------------------------------------------------
    def test_list_models_search_argument(self):
        data = self._ok(self.writer, 'list_models')
        names = [m['model'] for m in data['models']]
        self.assertEqual(data['count'], len(names))
        self.assertEqual(names, sorted(names))
        self.assertEqual(set(names), {'res.partner', 'res.country', 'res.users', 'res.partner.category'})
        for item in data['models']:
            self.assertEqual(set(item), {'model', 'name'})
        self.assertEqual(self._ok(self.writer, 'list_models', search=None), data)
        self.assertEqual(self._ok(self.writer, 'list_models', search=''), data)
        found = self._ok(self.writer, 'list_models', search='country')
        self.assertEqual([m['model'] for m in found['models']], ['res.country'])
        # Searches the description as well (res.partner is "Contact").
        found = self._ok(self.writer, 'list_models', search='Contact')
        self.assertIn('res.partner', [m['model'] for m in found['models']])
        found = self._ok(self.writer, 'list_models', search='PARTNER.CAT')
        self.assertEqual([m['model'] for m in found['models']], ['res.partner.category'])
        # Models outside the group are never listed, whatever the search.
        for search in ('bank', 'ir.', 'mcp', 'config'):
            self.assertEqual(self._ok(self.writer, 'list_models', search=search)['count'], 0, search)
        self.assertEqual(self._ok(self.writer, 'list_models', search='zzz no match'), {'count': 0, 'models': []})
        for bad in (5, True, ['res'], {'a': 1}):
            self._err(self.writer, 'list_models', {'search': bad}, 'search must be a string')

    # ------------------------------------------------------------------
    # list_fields
    # ------------------------------------------------------------------
    def test_list_fields_output(self):
        data = self._ok(self.writer, 'list_fields', model='res.partner')
        self.assertEqual(data['model'], 'res.partner')
        by_name = {f['name']: f for f in data['fields']}
        self.assertEqual([f['name'] for f in data['fields']], sorted(by_name))
        for item in data['fields']:
            self.assertTrue({'name', 'label', 'type', 'sortable', 'groupable'} <= set(item))
        # Hidden fields and fields to models outside the group are not offered.
        for name in ('ref', 'comment', 'function', 'industry_id', 'state_id', 'bank_ids', 'message_ids',
                     'image_1920', 'avatar_128'):
            self.assertNotIn(name, by_name)
        self.assertEqual(by_name['category_id']['relation'], 'res.partner.category')
        self.assertEqual(by_name['parent_id']['relation'], 'res.partner')
        self.assertEqual((by_name['name']['sortable'], by_name['name']['groupable']), (True, True))
        self.assertFalse(by_name['child_ids']['groupable'])
        self.assertEqual((by_name['display_name']['sortable'], by_name['display_name']['groupable']),
                         (False, False))
        self.assertTrue(by_name['id']['sortable'])
        self.assertIn(['contact', 'Contact'], by_name['type']['selection'])
        country = {f['name']: f for f in self._ok(self.writer, 'list_fields', model='res.country')['fields']}
        self.assertTrue(country['name'].get('required'))
        # res.users inherits the contact fields: the hidden ones are hidden there too.
        users = {f['name'] for f in self._ok(self.writer, 'list_fields', model='res.users')['fields']}
        self.assertIn('login', users)
        self.assertFalse({'ref', 'comment', 'function'} & users)

    def test_list_fields_computed_from_hidden(self):
        partner = {f['name'] for f in self._ok(self.hider, 'list_fields', model='res.partner')['fields']}
        self.assertNotIn('email', partner)
        self.assertNotIn('email_formatted', partner)
        self.assertNotIn('display_name', partner)   # built from the e-mail
        if 'email_normalized' in self.env['res.partner']._fields:
            self.assertNotIn('email_normalized', partner)
        self.assertIn('name', partner)
        users = {f['name'] for f in self._ok(self.hider, 'list_fields', model='res.users')['fields']}
        self.assertNotIn('email', users)
        country = {f['name'] for f in self._ok(self.hider, 'list_fields', model='res.country')['fields']}
        self.assertNotIn('name', country)
        self.assertNotIn('display_name', country)
        self.assertIn('code', country)

    def test_list_fields_flags_match_tools(self):
        """A field listed as sortable / groupable can be sorted / grouped on, and the others cannot."""
        for user, model in ((self.writer, 'res.partner'), (self.writer, 'res.country'),
                            (self.hider, 'res.partner')):
            for field in self._ok(user, 'list_fields', model=model)['fields']:
                name = field['name']
                with self.subTest(user=user.login, model=model, field=name, flag='sortable'):
                    result = self._call(user, 'search_records',
                                        {'model': model, 'order': name, 'fields': ['id'], 'limit': 1})
                    self.assertEqual(not result['isError'], field['sortable'], result['content'][0]['text'][:200])
                with self.subTest(user=user.login, model=model, field=name, flag='groupable'):
                    result = self._call(user, 'count_records', {'model': model, 'groupby': [name], 'limit': 1})
                    self.assertEqual(not result['isError'], field['groupable'], result['content'][0]['text'][:200])

    # ------------------------------------------------------------------
    # search_records: limit, offset, order, fields
    # ------------------------------------------------------------------
    def test_search_defaults_and_output(self):
        data = self._ok(self.writer, 'search_records', model='res.partner',
                        domain=[['name', '=like', 'TPX%']])
        self.assertEqual(set(data), {'model', 'total', 'offset', 'limit', 'count', 'records'})
        self.assertEqual((data['model'], data['total'], data['offset'], data['limit'], data['count']),
                         ('res.partner', 6, 0, 5, 5))
        for record in data['records']:
            self.assertEqual(set(record), {'id', 'display_name'})
        # Default order is Odoo's own (complete_name: children are named after their parent).
        self.assertEqual([r['display_name'] for r in data['records']],
                         ['TPP Parent, TPX 1', 'TPP Parent, TPX 2', 'TPX 0', 'TPX 3', 'TPX 4'])
        # No domain at all: everything the user may see.
        everything = self._ok(self.writer, 'search_records', model='res.partner')
        visible = self.env['res.partner'].with_user(self.writer).search_count([])
        self.assertEqual(everything['total'], visible)
        for domain in (None, []):
            self.assertEqual(self._ok(self.writer, 'search_records', model='res.partner', domain=domain)['total'],
                             visible)

    def test_search_limit(self):
        base = {'model': 'res.partner', 'domain': [['name', '=like', 'TPX%']], 'fields': ['id']}
        for limit, expected in ((1, 1), (3, 3), (5, 5), (6, 5), (1000, 5), (10 ** 20, 5), (None, 5)):
            with self.subTest(limit=limit):
                data = self._ok(self.writer, 'search_records', **dict(base, limit=limit))
                self.assertEqual((data['limit'], data['count'], data['total']), (expected, expected, 6))
        for limit in (0, -1, -100, '3', 2.5, True, False, [3], {'n': 1}):
            with self.subTest(limit=limit):
                if limit is False:
                    # false means "no limit given", like null
                    self.assertEqual(self._ok(self.writer, 'search_records', **dict(base, limit=limit))['limit'], 5)
                    continue
                self._err(self.writer, 'search_records', dict(base, limit=limit), 'limit must be a positive integer')

    def test_search_offset(self):
        base = {'model': 'res.partner', 'domain': [['name', '=like', 'TPX%']], 'fields': ['name'], 'order': 'id'}
        all_ids = self.tpx.sorted('id').ids
        for offset, expected in ((0, all_ids[:5]), (1, all_ids[1:6]), (4, all_ids[4:]), (6, []), (100, []),
                                 (10 ** 6, [])):
            with self.subTest(offset=offset):
                data = self._ok(self.writer, 'search_records', **dict(base, offset=offset))
                self.assertEqual([r['id'] for r in data['records']], expected)
                self.assertEqual((data['offset'], data['total'], data['count']), (offset, 6, len(expected)))
        for offset in (-1, '1', 1.5, True, None, [1]):
            with self.subTest(offset=offset):
                self._err(self.writer, 'search_records', dict(base, offset=offset), 'offset must be zero or')

    def test_search_offset_beyond_bigint(self):
        """A huge offset is a tool error, not a database error."""
        result = self._call(self.writer, 'search_records',
                            {'model': 'res.partner', 'fields': ['id'], 'offset': 10 ** 20})
        if not result['isError']:
            self.assertEqual(result['structuredContent']['records'], [])

    def test_search_order(self):
        base = {'model': 'res.partner', 'domain': [['name', '=like', 'TPX%']], 'fields': ['name', 'city', 'color'],
                'limit': 5}

        def names(order):
            data = self._ok(self.writer, 'search_records', **dict(base, order=order))
            return [r['name'] for r in data['records']]

        self.assertEqual(names('name'), ['TPX 0', 'TPX 1', 'TPX 2', 'TPX 3', 'TPX 4'])
        self.assertEqual(names('name asc'), ['TPX 0', 'TPX 1', 'TPX 2', 'TPX 3', 'TPX 4'])
        self.assertEqual(names('name desc'), ['TPX 5', 'TPX 4', 'TPX 3', 'TPX 2', 'TPX 1'])
        self.assertEqual(names('name DESC'), names('name desc'))
        self.assertEqual(names('color desc'), ['TPX 5', 'TPX 4', 'TPX 3', 'TPX 2', 'TPX 1'])
        # Multiple fields: Indore (1,3,5) before Pune (0,2,4), each by color descending.
        self.assertEqual(names('city asc, color desc'), ['TPX 5', 'TPX 3', 'TPX 1', 'TPX 4', 'TPX 2'])
        self.assertEqual(names(' city , color '), ['TPX 1', 'TPX 3', 'TPX 5', 'TPX 0', 'TPX 2'])
        self.assertEqual(names('id desc'), ['TPX 5', 'TPX 4', 'TPX 3', 'TPX 2', 'TPX 1'])
        self.assertEqual(names('parent_id desc nulls last, id')[:2], ['TPX 1', 'TPX 2'])
        self.assertEqual(names('parent_id asc nulls first, id')[:4], ['TPX 0', 'TPX 3', 'TPX 4', 'TPX 5'])
        self.assertEqual(names('country_id, id')[:3], ['TPX 0', 'TPX 2', 'TPX 4'])  # Belgium first
        self.assertEqual(names(''), names(None))
        for order, message in (
            ('name sideways', 'Invalid order'),
            ('name; drop table res_partner', 'Invalid order'),
            ('name desc desc', 'Invalid order'),
            ('name,', 'Invalid order'),
            ('(name)', 'Invalid order'),
            ('name nulls', 'Invalid order'),
            ('parent_id.name', 'Sorting on related fields is not supported'),
            ('display_name', 'cannot be used for sorting'),
            ('contact_address', 'cannot be used for sorting'),
            ('no_such_field', 'does not exist'),
            ('NAME', 'does not exist'),
            ('ref', 'does not exist'),
            ('function desc', 'does not exist'),
            ('name, ref', 'does not exist'),
            ('industry_id', 'does not exist'),
            ('x' * 201, 'order must be a string'),
            (5, 'order must be a string'),
            (['name'], 'order must be a string'),
        ):
            with self.subTest(order=order):
                self._err(self.writer, 'search_records', dict(base, order=order), message)

    def test_search_fields(self):
        base = {'model': 'res.partner', 'domain': [['id', '=', self.tpx[1].id]]}

        def record(fields_):
            return self._ok(self.writer, 'search_records', **dict(base, fields=fields_))['records'][0]

        self.assertEqual(record(['name', 'city']), {'id': self.tpx[1].id, 'name': 'TPX 1', 'city': 'Indore'})
        self.assertEqual(record(['id']), {'id': self.tpx[1].id})
        self.assertEqual(record(['id', 'id']), {'id': self.tpx[1].id})
        self.assertEqual(record(['name', 'name']), {'id': self.tpx[1].id, 'name': 'TPX 1'})
        self.assertEqual(set(record([])), {'id', 'display_name'})
        self.assertEqual(set(record(None)), {'id', 'display_name'})
        values = record(['parent_id', 'country_id', 'child_ids', 'category_id', 'is_company', 'color', 'create_date'])
        self.assertEqual(values['parent_id'], [self.parent.id, 'TPP Parent'])
        self.assertEqual(values['country_id'], [self.fr.id, self.fr.display_name])
        self.assertEqual((values['child_ids'], values['category_id']), ([], []))
        self.assertEqual((values['is_company'], values['color']), (False, 1))
        self.assertTrue(values['create_date'].startswith('2026-01-15'))
        parent = self._ok(self.writer, 'search_records', model='res.partner',
                          domain=[['id', '=', self.parent.id]], fields=['child_ids'])['records'][0]
        self.assertEqual(sorted(parent['child_ids']), sorted(self.tpx[1:3].ids))
        for fields_, message in (
            (['ref'], 'does not exist'),
            (['name', 'comment'], 'does not exist'),
            (['function'], 'does not exist'),
            (['no_such_field'], 'does not exist'),
            (['parent_id.name'], 'does not exist'),
            (['industry_id'], 'does not exist'),
            (['image_1920'], 'does not exist'),
            ('name', 'fields must be a list'),
            ([1], 'fields must be a list'),
            ([None], 'fields must be a list'),
            ([['name']], 'fields must be a list'),
            ({'name': True}, 'fields must be a list'),
        ):
            with self.subTest(fields=fields_):
                text = self._err(self.writer, 'search_records', dict(base, fields=fields_), message)
                self.assertNotIn('SECRET', text)

    def test_search_result_too_large_is_cut(self):
        self.env['mcp.config'].set_setting('max_records', 50)
        self.env['res.partner'].create([{'name': 'TPL %d' % i, 'street': 'x' * 30000} for i in range(5)])
        data = self._ok(self.writer, 'search_records', model='res.partner', domain=[['name', '=like', 'TPL%']],
                        fields=['street'])
        self.assertTrue(data['truncated'])
        self.assertLess(data['count'], 5)
        self.assertEqual(data['count'], len(data['records']))
        self.assertEqual(data['total'], 5)
        self.assertIn('too large', data['note'])

    # ------------------------------------------------------------------
    # search_records: domains
    # ------------------------------------------------------------------
    def test_domain_every_operator(self):
        p, t = self.parent, self.tpx
        cases = [
            ([['color', '=', 2]], (2,)),
            ([['color', '!=', 2]], (0, 1, 3, 4, 5)),
            ([['color', '<', 2]], (0, 1)),
            ([['color', '>', 3]], (4, 5)),
            ([['color', '<=', 1]], (0, 1)),
            ([['color', '>=', 4]], (4, 5)),
            ([['color', '=?', 3]], (3,)),
            ([['color', '=?', False]], (0, 1, 2, 3, 4, 5)),
            ([['color', 'in', [1, 2]]], (1, 2)),
            ([['color', 'not in', [1, 2]]], (0, 3, 4, 5)),
            ([['color', 'in', []]], ()),
            ([['city', 'like', 'ndo']], (1, 3, 5)),
            ([['city', 'not like', 'ndo']], (0, 2, 4)),
            ([['city', 'ilike', 'INDO']], (1, 3, 5)),
            ([['city', 'not ilike', 'INDO']], (0, 2, 4)),
            ([['city', '=like', 'Pu%']], (0, 2, 4)),
            ([['city', '=ilike', 'pu%']], (0, 2, 4)),
            ([['city', 'ILIKE', 'indo']], (1, 3, 5)),
            ([['city', 'Not In', ['Pune']]], (1, 3, 5)),
            ([['id', 'child_of', p.id]], (1, 2)),
            ([['id', 'child_of', [p.id, t[4].id]]], (1, 2, 4)),
            ([['id', 'parent_of', t[1].id]], (1,)),
            ([['parent_id', 'child_of', p.id]], (1, 2)),
            ([['parent_id', 'any', [['city', '=', 'Delhi']]]], (1, 2)),
            ([['parent_id', 'not any', [['city', '=', 'Delhi']]]], (0, 3, 4, 5)),
            ([['parent_id', 'ANY', [['color', '=', 9]]]], (1, 2)),
            ([['country_id', 'any', [['code', 'in', ['BE']]]]], (0, 2, 4)),
            ([['parent_id', '=', False]], (0, 3, 4, 5)),
            ([['parent_id', '=', None]], (0, 3, 4, 5)),
            ([['parent_id', '!=', False]], (1, 2)),
            ([['parent_id', '=', p.id]], (1, 2)),
            ([['country_id', 'in', [self.be.id]]], (0, 2, 4)),
            ([['country_id', 'ilike', 'Belg']], (0, 2, 4)),
            ([['country_id', 'not ilike', 'Belg']], (1, 3, 5)),
            ([['is_company', '=', False]], (0, 1, 2, 3, 4, 5)),
            # Odoo 17 does not match NULL floats with '>= 0' (Odoo 18 treats NULL as 0)
            ([['partner_latitude', '>=', 0.0]], ()),
            ([['create_date', '<', '2026-02-01']], (0, 1, 2)),
            ([['create_date', '>=', '2026-02-01 00:00:00']], (3, 4, 5)),
            # Dotted paths through relations
            ([['country_id.code', '=', 'BE']], (0, 2, 4)),
            ([['parent_id.city', '=', 'Delhi']], (1, 2)),
            ([['parent_id.country_id.code', '=', 'IN']], (1, 2)),
            ([['parent_id.id', '=', p.id]], (1, 2)),
            ([['category_id.name', '=', 'nothing']], ()),
            # Nesting with &, |, !
            (['|', ['city', '=', 'Indore'], ['color', '=', 0]], (0, 1, 3, 5)),
            (['!', ['city', '=', 'Indore']], (0, 2, 4)),
            (['&', ['city', '=', 'Indore'], ['color', '>', 1]], (3, 5)),
            ([['city', '=', 'Indore'], ['color', '>', 1]], (3, 5)),
            (['|', '&', ['city', '=', 'Indore'], ['color', '>', 3], ['color', '=', 0]], (0, 5)),
            (['!', '|', ['color', '=', 0], ['color', '=', 1]], (2, 3, 4, 5)),
            (['&', '!', ['city', '=', 'Pune'], '|', ['color', '=', 1], ['color', '=', 5]], (1, 5)),
            (['!', '!', ['color', '=', 2]], (2,)),
            (['|', ['parent_id', 'any', ['|', ['color', '=', 9], ['city', '=', 'x']]],
              ['country_id.code', '=', 'FR']], (1, 2, 3, 5)),
        ]
        for domain, expected in cases:
            with self.subTest(domain=domain):
                self.assertEqual(self._ids(self.writer, 'res.partner', domain), self._tpx(*expected))
        # count_records takes the same domains.
        data = self._ok(self.writer, 'count_records', model='res.partner',
                        domain=['|', ['name', '=like', 'TPX%'], ['name', '=', 'TPP Parent'],
                                ['parent_id.city', '=', 'Delhi']])
        self.assertEqual(data['summary']['count'], 2)

    def test_domain_invalid(self):
        base = {'model': 'res.partner'}
        for domain, message in (
            ('name = 1', 'domain must be a list'),
            ({'name': 'x'}, 'domain must be a list'),
            (5, 'domain must be a list'),
            (['name', '=', 'x'], 'must be [field, operator, value]'),
            ([['name', '=']], 'must be [field, operator, value]'),
            ([['name', '=', 'x', 'y']], 'must be [field, operator, value]'),
            ([[]], 'must be [field, operator, value]'),
            ([None], 'must be [field, operator, value]'),
            (['AND'], 'must be [field, operator, value]'),
            ([['name', 'raw', 'x']], 'Unsupported domain operator'),
            ([['name', '=>', 'x']], 'Unsupported domain operator'),
            ([['name', 'between', [1, 2]]], 'Unsupported domain operator'),
            ([['name', 'not', 'x']], 'Unsupported domain operator'),
            ([['name', 5, 'x']], 'Unsupported domain operator'),
            ([['name', None, 'x']], 'Unsupported domain operator'),
            ([[5, '=', 'x']], 'Invalid field name'),
            ([['', '=', 'x']], 'Invalid field name'),
            ([[None, '=', 'x']], 'Invalid field name'),
            ([['no_such', '=', 'x']], 'does not exist'),
            ([['name.foo', '=', 'x']], 'is not a relation'),
            ([['parent_id..name', '=', 'x']], 'does not exist'),
            ([['industry_id', '=', 1]], 'does not exist'),
            ([['industry_id.name', '=', 'x']], 'does not exist'),
            ([['state_id.code', '=', 'x']], 'does not exist'),
            ([['message_ids.body', 'ilike', 'x']], 'does not exist'),
            ([['category_id.parent_id.no_such', '=', 1]], 'does not exist'),
            ([['city', 'any', [['name', '=', 'x']]]], 'needs a relational field'),
            ([['parent_id', 'any', 'name']], 'domain must be a list'),
            ([['parent_id', 'any', [['no_such', '=', 1]]]], 'does not exist'),
            ([['name', '=', {'x': 1}]], 'Unsupported domain value'),
            ([['name', 'in', [[[['deep']]]]]], 'nested too deeply'),
            ([['color', 'in', list(range(1001))]], 'Unsupported domain value'),
            ([['color', '=', 1]] * 51, 'domain is too long'),
        ):
            with self.subTest(domain=str(domain)[:80]):
                self._err(self.writer, 'search_records', dict(base, domain=domain), message)
                self._err(self.writer, 'count_records', dict(base, domain=domain))

    def test_domain_malformed_prefix_is_tool_error(self):
        """Operators with missing operands are a tool error, never a crash."""
        for domain in (['|', ['city', '=', 'Indore']], ['&'], ['!'], ['|'], ['!', '!'],
                       [['city', '=', 'Indore'], '|'], ['|', '|', ['color', '=', 1], ['color', '=', 2]]):
            with self.subTest(domain=domain):
                self._err(self.writer, 'search_records', {'model': 'res.partner', 'domain': domain})

    def test_domain_value_type_mismatch_never_crashes(self):
        """A value of the wrong type for the field gives a tool result, never a database error (500)."""
        for domain in ([['color', '=', 'abc']], [['color', '>', 'x']], [['create_date', '>', 'not a date']],
                       [['id', '=', 'abc']], [['partner_latitude', '<', 'north']], [['is_company', '=', 'maybe']]):
            with self.subTest(domain=domain):
                self._call(self.writer, 'search_records', {'model': 'res.partner', 'domain': domain, 'fields': ['id']})
                self._call(self.writer, 'count_records', {'model': 'res.partner', 'domain': domain})
        # child_of / parent_of on a model without a parent field
        for domain in ([['id', 'parent_of', self.be.id]], [['id', 'child_of', self.be.id]]):
            with self.subTest(model='res.country', domain=domain):
                self._call(self.writer, 'search_records', {'model': 'res.country', 'domain': domain, 'fields': ['id']})

    # ------------------------------------------------------------------
    # Hidden fields: domain, order, fields, group-by, aggregates
    # ------------------------------------------------------------------
    def test_hidden_fields_unreachable_in_domains(self):
        cases = [
            ('res.partner', [['ref', '=', 'SECRET-1']]),
            ('res.partner', [['ref', '!=', False]]),
            ('res.partner', ['!', ['ref', '=', 'SECRET-1']]),
            ('res.partner', ['|', ['city', '=', 'x'], ['ref', 'ilike', 'SECRET']]),
            ('res.partner', ['&', ['city', '=', 'x'], '!', ['function', '=', 'Job 1']]),
            ('res.partner', [['comment', 'ilike', 'x']]),
            ('res.partner', [['REF', '=', 'x']]),
            ('res.partner', [['parent_id.ref', '=', 'SECRET-P']]),
            ('res.partner', [['child_ids.ref', '=', 'SECRET-1']]),
            ('res.partner', [['parent_id.parent_id.function', '=', 'x']]),
            ('res.partner', [['commercial_partner_id.ref', '=', 'x']]),
            ('res.partner', [['user_ids.ref', '=', 'x']]),
            ('res.partner', [['parent_id', 'any', [['ref', '=', 'SECRET-P']]]]),
            ('res.partner', [['child_ids', 'not any', [['function', '=', 'Job 1']]]]),
            ('res.partner', [['parent_id', 'any', [['child_ids', 'any', [['ref', 'like', 'S']]]]]]),
            # By name: the contact name search includes the hidden reference.
            ('res.partner', [['parent_id', 'ilike', 'SECRET-P']]),
            ('res.partner', [['parent_id', '=', 'SECRET-P']]),
            ('res.partner', [['parent_id', 'in', ['SECRET-P']]]),
            ('res.partner', [['parent_id', 'child_of', 'SECRET-P']]),
            ('res.partner', [['parent_id', '=?', 'SECRET-P']]),
            ('res.partner', [['child_ids', 'like', 'SECRET']]),
            ('res.partner', [['parent_id', 'not ilike', 'x']]),
            ('res.users', [['ref', '=', 'x']]),
            ('res.users', [['function', '=', 'x']]),
            ('res.users', [['partner_id.ref', '=', 'x']]),
            ('res.users', [['partner_id', 'ilike', 'SECRET']]),
        ]
        for model, domain in cases:
            with self.subTest(model=model, domain=domain):
                text = self._err(self.writer, 'search_records', {'model': model, 'domain': domain})
                self.assertNotIn('SECRET-', text.replace(str(domain), ''))
                self._err(self.writer, 'count_records', {'model': model, 'domain': domain})
        # Filtering a relation by ID stays possible.
        self.assertEqual(self._ids(self.writer, 'res.partner', [['parent_id', '=', self.parent.id]]),
                         self._tpx(1, 2))

    def test_hidden_name_and_email_unreachable(self):
        cases = [
            ('res.partner', [['email', '=', 'tpx1@secret.example']]),
            ('res.partner', [['email_formatted', 'ilike', 'secret']]),
            ('res.partner', [['display_name', 'ilike', 'TPX']]),
            ('res.partner', [['parent_id.email', 'ilike', 'secret']]),
            ('res.partner', [['country_id.name', '=', 'Belgium']]),
            ('res.partner', [['country_id.display_name', 'ilike', 'Belg']]),
            ('res.partner', [['country_id', 'ilike', 'Belg']]),
            ('res.partner', [['country_id', '=', 'Belgium']]),
            ('res.partner', [['country_id', 'in', ['Belgium']]]),
            ('res.partner', [['country_id', 'not in', ['Belgium']]]),
            ('res.partner', [['country_id', '=like', 'B%']]),
            ('res.partner', [['country_id', 'any', [['name', '=', 'Belgium']]]]),
            ('res.partner', [['parent_id', 'ilike', 'TPP']]),       # contact name search uses e-mail
            ('res.country', [['name', '=', 'Belgium']]),
            ('res.country', [['display_name', 'ilike', 'Belg']]),
            ('res.users', [['email', 'ilike', 'secret']]),
            ('res.users', [['partner_id.email', 'ilike', 'secret']]),
        ]
        if 'email_normalized' in self.env['res.partner']._fields:
            cases.append(('res.partner', [['email_normalized', '=', 'tpx1@secret.example']]))
        for model, domain in cases:
            with self.subTest(model=model, domain=domain):
                self._err(self.hider, 'search_records', {'model': model, 'domain': domain})
        # By ID or code stays possible.
        self.assertEqual(self._ids(self.hider, 'res.partner', [['country_id', '=', self.be.id]]), self._tpx(0, 2, 4))
        self.assertEqual(self._ids(self.hider, 'res.partner', [['country_id.code', '=', 'BE']]), self._tpx(0, 2, 4))

    def test_hidden_name_not_reachable_through_id_operators(self):
        """[id, child_of/in, "name"] on a model whose name is hidden must not filter by that name."""
        for operator, value in (('child_of', 'Belgium'), ('in', ['Belgium']), ('=', 'Belgium'),
                                ('parent_of', 'Belgium'), ('ilike', 'Belg'), ('=ilike', 'Belgium')):
            with self.subTest(operator=operator):
                result = self._call(self.hider, 'search_records', {
                    'model': 'res.country', 'domain': [['id', operator, value]], 'fields': ['code']})
                if result['isError']:
                    continue
                codes = {r['code'] for r in result['structuredContent']['records']}
                self.assertNotIn('BE', codes, 'country found by its hidden name with id %s' % operator)

    def test_hidden_fields_unreachable_in_order_fields_group_aggregates(self):
        attempts = [
            (self.writer, 'search_records', {'model': 'res.partner', 'order': 'ref'}),
            (self.writer, 'search_records', {'model': 'res.partner', 'order': 'name, function desc'}),
            (self.writer, 'search_records', {'model': 'res.partner', 'order': 'ref nulls last'}),
            (self.writer, 'search_records', {'model': 'res.partner', 'fields': ['ref']}),
            (self.writer, 'search_records', {'model': 'res.users', 'fields': ['login', 'ref']}),
            (self.writer, 'read_record', {'model': 'res.partner', 'id': self.tpx[0].id, 'fields': ['ref']}),
            (self.writer, 'read_record', {'model': 'res.users', 'id': self.writer.id, 'fields': ['function']}),
            (self.writer, 'count_records', {'model': 'res.partner', 'groupby': ['ref']}),
            (self.writer, 'count_records', {'model': 'res.partner', 'groupby': ['city', 'function']}),
            (self.writer, 'count_records', {'model': 'res.partner', 'aggregates': ['ref:count']}),
            (self.writer, 'count_records', {'model': 'res.partner', 'aggregates': ['function:count_distinct']}),
            (self.writer, 'count_records', {'model': 'res.partner', 'aggregates': ['ref:min']}),
            (self.writer, 'count_records', {'model': 'res.users', 'groupby': ['ref']}),
            (self.hider, 'search_records', {'model': 'res.partner', 'order': 'country_id'}),
            (self.hider, 'search_records', {'model': 'res.partner', 'order': 'email'}),
            (self.hider, 'search_records', {'model': 'res.country', 'order': 'name'}),
            (self.hider, 'search_records', {'model': 'res.partner', 'fields': ['display_name']}),
            (self.hider, 'search_records', {'model': 'res.partner', 'fields': ['email_formatted']}),
            (self.hider, 'count_records', {'model': 'res.partner', 'groupby': ['country_id']}),
            (self.hider, 'count_records', {'model': 'res.partner', 'groupby': ['email']}),
            (self.hider, 'count_records', {'model': 'res.country', 'groupby': ['name']}),
            (self.hider, 'count_records', {'model': 'res.country', 'aggregates': ['name:count_distinct']}),
            (self.hider, 'count_records', {'model': 'res.users', 'aggregates': ['email:count']}),
        ]
        for user, tool, arguments in attempts:
            with self.subTest(user=user.login, tool=tool, arguments=arguments):
                text = self._err(user, tool, arguments)
                self.assertNotIn('SECRET', text)
                self.assertNotIn('secret.example', text)

    def test_hidden_names_not_shown_in_results(self):
        # Default fields fall back to the id when the display name is hidden.
        data = self._ok(self.hider, 'search_records', model='res.country', domain=[['code', '=', 'BE']])
        self.assertEqual(data['records'], [{'id': self.be.id}])
        # Default order of a model sorted on a hidden field: by id.
        data = self._ok(self.hider, 'search_records', model='res.country', fields=['code'])
        ids = [r['id'] for r in data['records']]
        self.assertEqual(ids, sorted(ids))
        # Linked records whose name is hidden: [id, null].
        record = self._ok(self.hider, 'search_records', model='res.partner', domain=[['id', '=', self.tpx[1].id]],
                          fields=['country_id', 'parent_id'])['records'][0]
        self.assertEqual(record['country_id'], [self.fr.id, None])
        self.assertEqual(record['parent_id'], [self.parent.id, None])
        record = self._ok(self.hider, 'read_record', model='res.partner', id=self.tpx[1].id)['record']
        self.assertFalse({'email', 'email_formatted', 'display_name', 'email_normalized'} & set(record))
        self.assertEqual(record['country_id'], [self.fr.id, None])
        self.assertNotIn('secret.example', json.dumps(record))
        user = self._ok(self.hider, 'read_record', model='res.users', id=self.writer.id)['record']
        self.assertNotIn('email', user)
        self.assertNotIn('secret.example', json.dumps(user))
        # Group by a link whose name is hidden: the name is not shown either.
        data = self._ok(self.hider, 'count_records', model='res.partner', domain=[['name', '=like', 'TPX%']],
                        groupby=['parent_id'])
        values = [g['parent_id'] for g in data['groups']]
        self.assertIn([self.parent.id, None], values)
        self.assertNotIn('TPP Parent', json.dumps(data))
        # Writer: hidden reference never in a default read, here or through res.users.
        record = self._ok(self.writer, 'read_record', model='res.partner', id=self.tpx[1].id)['record']
        self.assertFalse({'ref', 'comment', 'function'} & set(record))
        self.assertNotIn('SECRET', json.dumps(record))
        self.assertEqual(record['display_name'], 'TPP Parent, TPX 1')

    # ------------------------------------------------------------------
    # Data scope through every argument
    # ------------------------------------------------------------------
    def test_scope_on_every_read_tool(self):
        other = self.s_other.id
        self.assertEqual(self._ids(self.scoped, 'res.partner', [], base=[]), {self.s_mine.id})
        self.assertEqual(self._ids(self.scoped, 'res.partner', [['id', '=', other]], base=[]), set())
        self.assertEqual(self._ids(self.scoped, 'res.partner', [['id', 'child_of', other]], base=[]),
                         {self.s_mine.id})
        self._err(self.scoped, 'read_record', {'model': 'res.partner', 'id': other},
                  'does not exist or you have no access')
        self.assertEqual(self._ok(self.scoped, 'count_records', model='res.partner',
                                  domain=[['id', '=', other]])['summary']['count'], 0)
        data = self._ok(self.scoped, 'count_records', model='res.partner', groupby=['city'])
        self.assertEqual(sum(g['count'] for g in data['groups']), 1)
        data = self._ok(self.scoped, 'search_records', model='res.partner', offset=0, order='id desc', limit=5)
        self.assertEqual(data['total'], 1)

    def test_scope_not_bypassed_through_dotted_path(self):
        """Filtering through a relation must not reveal fields of a record outside the data scope.

        TPS Mine (own) has TPS Other (not own, phone 222) as parent. If the filter on
        parent_id.phone matches, the user learns the phone of a contact they cannot read.
        """
        probes = [
            ('search_records', [['parent_id.phone', '=', '222']], [['parent_id.phone', '=', '999']]),
            ('search_records', [['parent_id', 'any', [['phone', '=like', '2%']]]],
             [['parent_id', 'any', [['phone', '=like', '9%']]]]),
            ('count_records', [['parent_id.phone', '=', '222']], [['parent_id.phone', '=', '999']]),
        ]
        for tool, right, wrong in probes:
            with self.subTest(tool=tool, domain=right):
                hit = self._ok(self.scoped, tool, model='res.partner', domain=right)
                miss = self._ok(self.scoped, tool, model='res.partner', domain=wrong)
                key = 'total' if tool == 'search_records' else 'summary'
                self.assertEqual(hit[key], miss[key],
                                 'the phone of an out-of-scope contact can be guessed with a filter')

    # ------------------------------------------------------------------
    # read_record
    # ------------------------------------------------------------------
    def test_read_record_arguments(self):
        partner = self.tpx[1]
        data = self._ok(self.writer, 'read_record', model='res.partner', id=partner.id)
        self.assertEqual(set(data), {'model', 'record'})
        record = data['record']
        self.assertEqual((record['id'], record['name'], record['city']), (partner.id, 'TPX 1', 'Indore'))
        self.assertNotIn('image_1920', record)
        allowed = {f['name'] for f in self._ok(self.writer, 'list_fields', model='res.partner')['fields']}
        self.assertTrue(set(record) <= allowed | {'id'}, set(record) - allowed)
        for fields_ in (None, []):
            self.assertEqual(self._ok(self.writer, 'read_record', model='res.partner', id=partner.id,
                                      fields=fields_)['record'].keys(), record.keys())
        self.assertEqual(self._ok(self.writer, 'read_record', model='res.partner', id=partner.id,
                                  fields=['name', 'parent_id'])['record'],
                         {'id': partner.id, 'name': 'TPX 1', 'parent_id': [self.parent.id, 'TPP Parent']})
        self.assertEqual(self._ok(self.writer, 'read_record', model='res.partner', id=partner.id,
                                  fields=['id'])['record'], {'id': partner.id})
        # Many ids: cut after 50.
        children = self._ok(self.writer, 'read_record', model='res.partner', id=self.big.id,
                            fields=['child_ids'])['record']['child_ids']
        self.assertEqual(len(children), 51)
        self.assertEqual(children[-1], '... 5 more')
        missing = self.env['res.partner'].search([], order='id desc', limit=1).id + 1000
        for id_, message in ((0, 'id must be a positive integer'), (-1, 'id must be a positive integer'),
                             ('1', 'id must be a positive integer'), (1.5, 'id must be a positive integer'),
                             (True, 'id must be a positive integer'), (None, 'id must be a positive integer'),
                             ([partner.id], 'id must be a positive integer'),
                             (missing, 'does not exist or you have no access'),
                             (10 ** 20, 'does not exist or you have no access')):
            with self.subTest(id=id_):
                self._err(self.writer, 'read_record', {'model': 'res.partner', 'id': id_}, message)
        for fields_ in (['ref'], ['no_such'], ['parent_id.name'], 'name', [5], ['industry_id']):
            with self.subTest(fields=fields_):
                self._err(self.writer, 'read_record', {'model': 'res.partner', 'id': partner.id, 'fields': fields_})
        # A record id of another model the user may read is not found on this model.
        self._err(self.writer, 'read_record', {'model': 'res.partner.category', 'id': missing})

    def test_read_record_users_default_read(self):
        """Default read of res.users skips fields Odoo refuses, without failing."""
        record = self._ok(self.writer, 'read_record', model='res.users', id=self.writer.id)['record']
        self.assertEqual(record['login'], 'tp_writer')
        self.assertFalse({'ref', 'comment', 'function'} & set(record))
        self.assertFalse(record.get('password'))
        self.assertNotIn('pbkdf2', json.dumps(record))

    # ------------------------------------------------------------------
    # count_records
    # ------------------------------------------------------------------
    def test_count_summary_and_aggregates(self):
        base = {'model': 'res.partner', 'domain': [['name', '=like', 'TPX%']]}
        data = self._ok(self.writer, 'count_records', **base)
        self.assertEqual(data, {'model': 'res.partner', 'summary': {'count': 6}})
        aggregates = ['color:sum', 'color:avg', 'color:min', 'color:max', 'color:count', 'color:count_distinct',
                      'id:count', 'city:count_distinct', 'country_id:count_distinct', 'partner_latitude:sum']
        data = self._ok(self.writer, 'count_records', aggregates=aggregates, **base)
        summary = data['summary']
        self.assertEqual(summary['count'], 6)
        self.assertEqual(summary['color:sum'], 15)
        self.assertAlmostEqual(summary['color:avg'], 2.5)
        self.assertEqual((summary['color:min'], summary['color:max']), (0, 5))
        self.assertEqual((summary['color:count'], summary['color:count_distinct'], summary['id:count']), (6, 6, 6))
        self.assertEqual((summary['city:count_distinct'], summary['country_id:count_distinct']), (2, 2))
        self.assertEqual(set(summary), {'count'} | set(aggregates))
        # Nothing found
        data = self._ok(self.writer, 'count_records', model='res.partner', domain=[['id', '=', 0]],
                        aggregates=['color:sum'])
        self.assertEqual(data['summary']['count'], 0)
        for aggregates_, message in (
            (['color'], 'Invalid aggregate'),
            (['color:median'], 'Invalid aggregate'),
            (['color:SUM'], 'Invalid aggregate'),
            ([':sum'], 'does not exist'),
            (['no_such:sum'], 'does not exist'),
            (['display_name:count'], 'cannot be aggregated'),
            (['contact_address:count'], 'cannot be aggregated'),
            (['parent_id.color:sum'], 'does not exist'),
            ('color:sum', 'aggregates must be a list'),
            ([5], 'aggregates must be a list'),
            (['color:sum'] * 11, 'aggregates must be a list'),
        ):
            with self.subTest(aggregates=aggregates_):
                self._err(self.writer, 'count_records', dict(base, aggregates=aggregates_), message)

    def test_count_aggregate_of_wrong_type_is_tool_error(self):
        """sum/avg of a text, boolean or date field is a tool error, never a database error (500)."""
        for spec in ('name:sum', 'city:avg', 'is_company:sum', 'create_date:avg', 'country_id:sum'):
            with self.subTest(aggregate=spec):
                self._call(self.writer, 'count_records', {'model': 'res.partner', 'aggregates': [spec]})
                # the next call must still work (no broken transaction)
                self._ok(self.writer, 'count_records', model='res.partner')

    def test_count_groupby(self):
        base = {'model': 'res.partner', 'domain': [['name', '=like', 'TPX%']]}
        data = self._ok(self.writer, 'count_records', groupby=['city'], aggregates=['color:sum', 'color:max'], **base)
        self.assertEqual(set(data), {'model', 'groupby', 'count', 'groups'})
        self.assertEqual((data['groupby'], data['count']), (['city'], 2))
        rows = {g['city']: g for g in data['groups']}
        self.assertEqual(rows['Indore'], {'city': 'Indore', 'count': 3, 'color:sum': 9, 'color:max': 5})
        self.assertEqual(rows['Pune'], {'city': 'Pune', 'count': 3, 'color:sum': 6, 'color:max': 4})
        # many2one: [id, name]
        data = self._ok(self.writer, 'count_records', groupby=['country_id'], **base)
        self.assertEqual({tuple(g['country_id']): g['count'] for g in data['groups']},
                         {(self.be.id, self.be.display_name): 3, (self.fr.id, self.fr.display_name): 3})
        data = self._ok(self.writer, 'count_records', groupby=['parent_id'], **base)
        self.assertEqual({(tuple(g['parent_id']) if g['parent_id'] else False): g['count'] for g in data['groups']},
                         {(self.parent.id, 'TPP Parent'): 2, False: 4})
        # two and three levels
        data = self._ok(self.writer, 'count_records', groupby=['city', 'country_id'], **base)
        self.assertEqual(sum(g['count'] for g in data['groups']), 6)
        for group in data['groups']:
            self.assertTrue({'city', 'country_id', 'count'} <= set(group))
        data = self._ok(self.writer, 'count_records', groupby=['city', 'country_id', 'is_company'], **base)
        self.assertEqual(sum(g['count'] for g in data['groups']), 6)
        # limit = number of groups
        data = self._ok(self.writer, 'count_records', groupby=['color'], limit=2, **base)
        self.assertEqual(data['count'], 2)
        data = self._ok(self.writer, 'count_records', groupby=['color'], limit=100, **base)
        self.assertEqual(data['count'], 5)   # max_records
        for limit in (0, -1, '2', True, 1.5):
            with self.subTest(limit=limit):
                self._err(self.writer, 'count_records', dict(base, groupby=['color'], limit=limit), 'limit must be')
        for groupby, message in (
            (['city', 'color', 'country_id', 'is_company'], 'groupby must be a list of at most 3'),
            ('city', 'groupby must be a list'),
            ([5], 'groupby must be a list'),
            ([['city']], 'groupby must be a list'),
            (['no_such'], 'does not exist'),
            (['parent_id.city'], 'does not exist'),
            (['child_ids'], 'cannot be used to group'),
            (['category_id'], 'cannot be used to group'),
            (['display_name'], 'cannot be used to group'),
            (['contact_address'], 'cannot be used to group'),
            (['industry_id'], 'does not exist'),
            (['city:month'], 'Invalid group-by'),
            (['color:year'], 'Invalid group-by'),
            (['create_date:hour'], 'Invalid group-by'),
            (['create_date:minute'], 'Invalid group-by'),
            (['create_date:MONTH'], 'Invalid group-by'),
            (['create_date:month:day'], 'Invalid group-by'),
        ):
            with self.subTest(groupby=groupby):
                self._err(self.writer, 'count_records', dict(base, groupby=groupby), message)

    def test_count_groupby_date_granularity(self):
        base = {'model': 'res.partner', 'domain': [['name', '=like', 'TPX%']]}
        expected = {'day': 2, 'week': 2, 'month': 2, 'quarter': 1, 'year': 1}
        for granularity, groups in expected.items():
            with self.subTest(granularity=granularity):
                spec = 'create_date:' + granularity
                data = self._ok(self.writer, 'count_records', groupby=[spec], aggregates=['color:sum'], **base)
                self.assertEqual(data['count'], groups)
                self.assertEqual(sum(g['count'] for g in data['groups']), 6)
                self.assertEqual(sum(g['color:sum'] for g in data['groups']), 15)
                for group in data['groups']:
                    self.assertTrue(group[spec], group)
        data = self._ok(self.writer, 'count_records', groupby=['create_date:month', 'city'], **base)
        self.assertEqual(data['count'], 4)
        self.assertEqual(sorted(g['count'] for g in data['groups']), [1, 1, 2, 2])

    def test_count_groupby_empty_granularity(self):
        """"create_date:" (empty granularity) is a tool error or a default grouping, never a crash."""
        self._call(self.writer, 'count_records', {'model': 'res.partner', 'groupby': ['create_date:']})
        self._ok(self.writer, 'count_records', model='res.partner')

    # ------------------------------------------------------------------
    # Change tools: only a pending change, for every argument variant
    # ------------------------------------------------------------------
    def _assert_pending_only(self, user, tool, arguments, operation, res_id=0):
        before = self._business_state()
        changes = self._changes()
        data = self._ok(user, tool, **arguments)
        change = self._change_of(data)
        self.assertNotIn(change, changes)
        self.assertEqual(len(self._changes() - changes), 1)
        self.assertEqual((change.operation, change.model, change.res_id, change.user_id, change.state),
                         (operation, arguments['model'], res_id, user, 'pending'))
        self.assertEqual(self._business_state(), before, 'business data was written by %s' % tool)
        log = self.last_log()
        self.assertEqual((log.tool_name, log.result), (tool, 'ok'))
        self.assertIn('nothing written yet', log.reason)
        return change

    def _assert_refused(self, user, tool, arguments, contains=None):
        before = self._business_state()
        changes = len(self._changes())
        text = self._err(user, tool, arguments, contains)
        self.assertEqual(len(self._changes()), changes, 'a pending change was stored for a refused request')
        self.assertEqual(self._business_state(), before)
        self.assertEqual(self.last_log().result, 'refused')
        return text

    def test_create_record_valid_variants(self):
        variants = [
            ('res.partner', {'name': 'TPN char'}),
            ('res.partner', {'name': 'TPN types', 'is_company': True, 'color': 3, 'partner_latitude': 12.5,
                             'type': 'contact', 'city': None, 'street': 'Main 1', 'website': 'https://x.example'}),
            ('res.partner', {'name': 'TPN int as float', 'partner_latitude': 3, 'is_company': False}),
            ('res.partner', {'name': 'TPN m2o', 'country_id': self.be.id, 'parent_id': self.parent.id}),
            ('res.partner', {'name': 'TPN m2o empty', 'country_id': None, 'parent_id': False}),
            ('res.partner', {'name': 'TPN m2m', 'category_id': [self.category.id]}),
            ('res.partner', {'name': 'TPN m2m empty', 'category_id': []}),
            ('res.partner', {'name': 'TPN lines', 'child_ids': [
                {'name': 'TPN kid 1', 'city': 'A'},
                {'name': 'TPN kid 2', 'country_id': self.fr.id, 'category_id': [self.category.id]}]}),
            ('res.partner', {'name': 'TPN no lines', 'child_ids': []}),
            ('res.partner', {'name': 'x' * 10000}),
            ('res.partner.category', {'name': 'TPN Category', 'parent_id': self.category.id, 'color': 2}),
        ]
        for model, values in variants:
            with self.subTest(model=model, values=str(values)[:60]):
                change = self._assert_pending_only(self.writer, 'create_record', {'model': model, 'values': values},
                                                   'create')
                self.assertEqual(json.loads(change.values_json), values)
                self.assertEqual(json.loads(change.old_values_json), {})
        self.assertFalse(self.env['res.partner'].with_context(active_test=False).search([('name', '=like', 'TPN%')]))

    def test_create_record_refused_variants(self):
        P = 'res.partner'
        many = {'name': 'TPN'}
        many.update({'street%d' % i: 'x' for i in range(50)})
        cases = [
            # values itself
            (P, {}, 'non-empty object'),
            (P, [], 'non-empty object'),
            (P, [['name', 'x']], 'non-empty object'),
            (P, 'name=x', 'non-empty object'),
            (P, None, 'non-empty object'),
            (P, 5, 'non-empty object'),
            (P, many, 'Too many fields'),
            # unknown, hidden and blocked fields
            (P, {'name': 'TPN', 'no_such': 1}, 'does not exist'),
            (P, {'name': 'TPN', 'ref': 'X'}, 'does not exist'),
            (P, {'name': 'TPN', 'function': 'X'}, 'does not exist'),
            (P, {'name': 'TPN', 'comment': '<p>x</p>'}, 'does not exist'),
            (P, {'name': 'TPN', 'id': 5}, 'cannot be changed through MCP'),
            (P, {'name': 'TPN', 'active': False}, 'cannot be changed through MCP'),
            (P, {'name': 'TPN', 'company_id': self.env.company.id}, None),
            (P, {'name': 'TPN', 'display_name': 'x'}, 'cannot be changed through MCP'),
            (P, {'name': 'TPN', 'create_date': '2026-01-01 00:00:00'}, 'cannot be changed through MCP'),
            (P, {'name': 'TPN', 'write_uid': self.writer.id}, 'cannot be changed through MCP'),
            # readonly / computed
            (P, {'name': 'TPN', 'commercial_partner_id': self.parent.id}, 'read-only'),
            (P, {'name': 'TPN', 'complete_name': 'x'}, 'read-only'),
            (P, {'name': 'TPN', 'contact_address': 'x'}, 'read-only'),
            (P, {'name': 'TPN', 'parent_name': 'x'}, 'read-only'),
            # fields of models not in the group
            (P, {'name': 'TPN', 'industry_id': 1}, 'does not exist'),
            (P, {'name': 'TPN', 'state_id': 1}, 'does not exist'),
            (P, {'name': 'TPN', 'bank_ids': [{'acc_number': '1'}]}, 'does not exist'),
            (P, {'name': 'TPN', 'message_ids': []}, 'does not exist'),
            # wrong types
            (P, {'name': 5}, 'needs a text'),
            (P, {'name': ['x']}, 'needs a text'),
            (P, {'name': 'x' * 10001}, 'needs a text'),
            (P, {'name': 'TPN', 'is_company': 'yes'}, 'needs true or false'),
            (P, {'name': 'TPN', 'is_company': 1}, 'needs true or false'),
            (P, {'name': 'TPN', 'color': '3'}, 'needs a whole number'),
            (P, {'name': 'TPN', 'color': True}, 'needs a whole number'),
            (P, {'name': 'TPN', 'color': 1.5}, 'needs a whole number'),
            (P, {'name': 'TPN', 'partner_latitude': 'north'}, 'needs a number'),
            (P, {'name': 'TPN', 'partner_latitude': True}, 'needs a number'),
            (P, {'name': 'TPN', 'type': 'bogus'}, 'must be one of'),
            (P, {'name': 'TPN', 'type': 1}, 'must be one of'),
            (P, {'name': 'TPN', 'country_id': 'Belgium'}, 'needs the ID'),
            (P, {'name': 'TPN', 'country_id': True}, 'needs the ID'),
            (P, {'name': 'TPN', 'country_id': [self.be.id]}, 'needs the ID'),
            (P, {'name': 'TPN', 'country_id': [self.be.id, 'Belgium']}, 'needs the ID'),
            (P, {'name': 'TPN', 'country_id': 0}, 'do not exist'),
            (P, {'name': 'TPN', 'country_id': 999999999}, 'do not exist'),
            (P, {'name': 'TPN', 'parent_id': -1}, 'do not exist'),
            # many2many: only a list of IDs, no ORM commands
            (P, {'name': 'TPN', 'category_id': self.category.id}, 'needs a list of IDs'),
            (P, {'name': 'TPN', 'category_id': [[6, 0, [self.category.id]]]}, 'needs a list of IDs'),
            (P, {'name': 'TPN', 'category_id': [[4, self.category.id]]}, 'needs a list of IDs'),
            (P, {'name': 'TPN', 'category_id': [[5]]}, 'needs a list of IDs'),
            (P, {'name': 'TPN', 'category_id': [True]}, 'needs a list of IDs'),
            (P, {'name': 'TPN', 'category_id': ['TP Category']}, 'needs a list of IDs'),
            (P, {'name': 'TPN', 'category_id': [999999999]}, 'do not exist'),
            (P, {'name': 'TPN', 'category_id': None}, 'Use a list'),
            # one2many: only new lines as objects, checked against the line model
            (P, {'name': 'TPN', 'child_ids': None}, 'Use a list'),
            (P, {'name': 'TPN', 'child_ids': [[0, 0, {'name': 'k'}]]}, 'needs a list of new lines'),
            (P, {'name': 'TPN', 'child_ids': [[4, self.tpx[0].id]]}, 'needs a list of new lines'),
            (P, {'name': 'TPN', 'child_ids': [[6, 0, [self.tpx[0].id]]]}, 'needs a list of new lines'),
            (P, {'name': 'TPN', 'child_ids': [self.tpx[0].id]}, 'needs a list of new lines'),
            (P, {'name': 'TPN', 'child_ids': {'name': 'k'}}, 'needs a list of new lines'),
            (P, {'name': 'TPN', 'child_ids': [{'name': 'k'}] * 101}, 'needs a list of new lines'),
            (P, {'name': 'TPN', 'child_ids': [{}]}, 'non-empty object'),
            (P, {'name': 'TPN', 'child_ids': [{'name': 'k', 'parent_id': self.tpx[0].id}]}, 'Do not set'),
            (P, {'name': 'TPN', 'child_ids': [{'name': 'k', 'ref': 'X'}]}, 'does not exist'),
            (P, {'name': 'TPN', 'child_ids': [{'name': 'k', 'commercial_partner_id': 1}]}, 'read-only'),
            (P, {'name': 'TPN', 'child_ids': [{'name': 'k', 'active': False}]}, 'cannot be changed'),
            (P, {'name': 'TPN', 'child_ids': [{'name': 'k', 'color': 'x'}]}, 'needs a whole number'),
            (P, {'name': 'TPN', 'child_ids': [{'name': 'k', 'child_ids': [{'name': 'gk'}]}]}, 'Nested lines'),
            (P, {'name': 'TPN', 'user_ids': [{'name': 'TPN user', 'login': 'tpn_user'}]},
             'does not allow creating res.users lines'),
            # models and permissions
            ('res.country', {'name': 'Nowhere', 'code': 'QQ'}, 'does not allow creating'),
            ('res.users', {'name': 'TPN', 'login': 'tpn'}, 'does not allow creating'),
            ('res.partner.industry', {'name': 'TPN'}, 'does not exist or you have no access'),
            ('res.bank', {'name': 'TPN'}, 'does not exist or you have no access'),
            ('mcp.pending.change', {'model': 'res.partner'}, 'does not exist or you have no access'),
            ('ir.config_parameter', {'key': 'x', 'value': 'y'}, 'does not exist or you have no access'),
            # required field set to null
            ('res.partner.category', {'name': None}, 'is required'),
            ('res.partner.category', {'name': False}, 'is required'),
        ]
        for model, values, message in cases:
            with self.subTest(model=model, values=str(values)[:80]):
                self._assert_refused(self.writer, 'create_record', {'model': model, 'values': values}, message)

    def test_update_record_variants(self):
        target = self.tpx[0]
        valid = [
            {'phone': '555'},
            {'city': None},
            {'country_id': self.fr.id},
            {'parent_id': self.parent.id},
            {'category_id': [self.category.id]},
            {'category_id': []},
            {'is_company': True, 'color': 7, 'type': 'invoice'},
            {'name': 'TPX 0 renamed'},
        ]
        for values in valid:
            with self.subTest(values=values):
                change = self._assert_pending_only(self.writer, 'update_record',
                                                   {'model': 'res.partner', 'id': target.id, 'values': values},
                                                   'update', res_id=target.id)
                self.assertEqual(json.loads(change.values_json), values)
                old = json.loads(change.old_values_json)
                self.assertEqual(set(old) - {'id'}, set(values))
        change = self._assert_pending_only(self.writer, 'update_record',
                                           {'model': 'res.partner', 'id': target.id,
                                            'values': {'city': 'X', 'country_id': self.fr.id}},
                                           'update', res_id=target.id)
        old = json.loads(change.old_values_json)
        old.pop('id', None)
        self.assertEqual(old, {'city': 'Pune', 'country_id': [self.be.id, self.be.display_name]})
        # Hidden fields never appear in the stored old values.
        self.assertNotIn('SECRET', change.old_values_json)
        self._assert_pending_only(self.writer, 'update_record',
                                  {'model': 'res.partner.category', 'id': self.category.id,
                                   'values': {'name': 'TP Category 2'}}, 'update', res_id=self.category.id)

        missing = self.env['res.partner'].search([], order='id desc', limit=1).id + 1000
        refused = [
            ({'id': 0}, 'id must be a positive integer'),
            ({'id': -1}, 'id must be a positive integer'),
            ({'id': str(target.id)}, 'id must be a positive integer'),
            ({'id': True}, 'id must be a positive integer'),
            ({'id': 1.5}, 'id must be a positive integer'),
            ({'id': None}, 'id must be a positive integer'),
            ({'id': [target.id]}, 'id must be a positive integer'),
            ({'id': missing}, 'does not exist or you have no access'),
            ({'values': {}}, 'non-empty object'),
            ({'values': None}, 'non-empty object'),
            ({'values': [['phone', '1']]}, 'non-empty object'),
            ({'values': {'child_ids': [{'name': 'k'}]}}, 'Lines cannot be changed'),
            ({'values': {'child_ids': []}}, 'Lines cannot be changed'),
            ({'values': {'ref': 'X'}}, 'does not exist'),
            ({'values': {'function': 'X'}}, 'does not exist'),
            ({'values': {'phone': '1', 'comment': 'x'}}, 'does not exist'),
            ({'values': {'active': False}}, 'cannot be changed through MCP'),
            ({'values': {'company_id': False}}, None),
            ({'values': {'id': 5}}, 'cannot be changed through MCP'),
            ({'values': {'display_name': 'x'}}, 'cannot be changed through MCP'),
            ({'values': {'commercial_partner_id': self.parent.id}}, 'read-only'),
            ({'values': {'complete_name': 'x'}}, 'read-only'),
            ({'values': {'industry_id': 1}}, 'does not exist'),
            ({'values': {'no_such': 1}}, 'does not exist'),
            ({'values': {'phone': 5}}, 'needs a text'),
            ({'values': {'color': 'x'}}, 'needs a whole number'),
            ({'values': {'country_id': 'Belgium'}}, 'needs the ID'),
            ({'values': {'category_id': [[6, 0, []]]}}, 'needs a list of IDs'),
            ({'values': {'category_id': [999999999]}}, 'do not exist'),
            ({'values': {'type': 'bogus'}}, 'must be one of'),
        ]
        for patch, message in refused:
            with self.subTest(patch=str(patch)[:80]):
                arguments = dict({'model': 'res.partner', 'id': target.id, 'values': {'phone': '1'}}, **patch)
                self._assert_refused(self.writer, 'update_record', arguments, message)
        for model, message in (('res.country', 'does not allow updating'), ('res.users', 'does not allow updating'),
                               ('res.bank', 'does not exist or you have no access')):
            with self.subTest(model=model):
                self._assert_refused(self.writer, 'update_record',
                                     {'model': model, 'id': 1, 'values': {'name': 'x'}}, message)

    def test_post_note_variants(self):
        target = self.tpx[2]
        for body in ('Call back tomorrow.', '<b>bold</b> <script>alert(1)</script>', 'x' * 10000, '  padded  ',
                     'multi\nline'):
            with self.subTest(body=body[:30]):
                change = self._assert_pending_only(self.writer, 'post_note',
                                                   {'model': 'res.partner', 'id': target.id, 'body': body},
                                                   'note', res_id=target.id)
                self.assertEqual(json.loads(change.values_json), {'body': body})
        missing = self.env['res.partner'].search([], order='id desc', limit=1).id + 1000
        refused = [
            ({'body': ''}, 'body must be a text'),
            ({'body': '   \n '}, 'body must be a text'),
            ({'body': None}, 'body must be a text'),
            ({'body': 5}, 'body must be a text'),
            ({'body': ['x']}, 'body must be a text'),
            ({'body': {'text': 'x'}}, 'body must be a text'),
            ({'body': 'x' * 10001}, 'body must be a text'),
            ({'id': 0}, 'id must be a positive integer'),
            ({'id': '1'}, 'id must be a positive integer'),
            ({'id': True}, 'id must be a positive integer'),
            ({'id': missing}, 'does not exist or you have no access'),
            ({'model': 'res.country', 'id': self.be.id}, 'does not allow posting notes'),
            ({'model': 'res.partner.category', 'id': self.category.id}, 'does not allow posting notes'),
            ({'model': 'res.users', 'id': self.writer.id}, 'does not allow posting notes'),
            ({'model': 'res.bank'}, 'does not exist or you have no access'),
            ({'model': 'mcp.pending.change'}, 'does not exist or you have no access'),
        ]
        for patch, message in refused:
            with self.subTest(patch=str(patch)[:80]):
                arguments = dict({'model': 'res.partner', 'id': target.id, 'body': 'hello'}, **patch)
                self._assert_refused(self.writer, 'post_note', arguments, message)

    def test_change_permissions_unticked(self):
        target = self.tpx[3]
        cases = [
            ('create_record', {'model': 'res.partner', 'values': {'name': 'TPN'}}, 'does not allow creating'),
            ('update_record', {'model': 'res.partner', 'id': target.id, 'values': {'phone': '1'}},
             'does not allow updating'),
            ('post_note', {'model': 'res.partner', 'id': target.id, 'body': 'x'}, 'does not allow posting notes'),
            ('create_record', {'model': 'res.partner.category', 'values': {'name': 'TPN'}},
             'does not allow creating'),
            ('update_record', {'model': 'res.partner.category', 'id': self.category.id,
                               'values': {'name': 'x'}}, 'does not allow updating'),
        ]
        for tool, arguments, message in cases:
            with self.subTest(tool=tool, model=arguments['model']):
                self._assert_refused(self.noperm, tool, arguments, message)
        # Only one of the three ticked: the other two stay refused.
        line = self.group_d.model_line_ids.filtered(lambda l: l.model == 'res.partner')
        for ticked in ('perm_create', 'perm_update', 'perm_note'):
            line.write({'perm_create': False, 'perm_update': False, 'perm_note': False, ticked: True})
            for tool, arguments, message in cases[:3]:
                allowed = {'create_record': 'perm_create', 'update_record': 'perm_update',
                           'post_note': 'perm_note'}[tool] == ticked
                with self.subTest(ticked=ticked, tool=tool):
                    if allowed:
                        operation = {'create_record': 'create', 'update_record': 'update', 'post_note': 'note'}[tool]
                        self._assert_pending_only(self.noperm, tool, arguments, operation,
                                                  res_id=arguments.get('id', 0))
                    else:
                        self._assert_refused(self.noperm, tool, arguments, message)

    def test_change_tools_respect_scope(self):
        other = self.s_other.id
        for tool, arguments in (
            ('update_record', {'model': 'res.partner', 'id': other, 'values': {'phone': '1'}}),
            ('post_note', {'model': 'res.partner', 'id': other, 'body': 'x'}),
            ('update_record', {'model': 'res.partner', 'id': self.s_mine.id, 'values': {'parent_id': self.tpx[0].id}}),
            ('create_record', {'model': 'res.partner', 'values': {'name': 'TPN', 'parent_id': other}}),
        ):
            with self.subTest(tool=tool, arguments=arguments):
                self._assert_refused(self.scoped, tool, arguments)
        self._assert_pending_only(self.scoped, 'update_record',
                                  {'model': 'res.partner', 'id': self.s_mine.id, 'values': {'phone': '1'}},
                                  'update', res_id=self.s_mine.id)

    def test_modern_call_same_result(self):
        arguments = {'model': 'res.partner', 'domain': [['name', '=like', 'TPX%']], 'fields': ['name'],
                     'order': 'id'}
        legacy = self._ok(self.writer, 'search_records', **arguments)
        response = self.modern('tools/call', {'name': 'search_records', 'arguments': arguments},
                               token=self._token(self.writer), name='search_records')
        result = self._check_shape(response)
        self.assertEqual(response.json()['result']['resultType'], 'complete')
        self.assertEqual(result['structuredContent'], legacy)
        response = self.modern('tools/call', {'name': 'search_records', 'arguments': {'model': 5}},
                               token=self._token(self.writer), name='search_records')
        self.assertTrue(self._check_shape(response)['isError'])
