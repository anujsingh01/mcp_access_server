from odoo.tests import tagged

from ..server.tools import ToolContext
from .common import McpHttpCase


@tagged('post_install', '-at_install', 'mcp_access')
class TestTools(McpHttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Partner = cls.env['res.partner']
        cls.partners = Partner.create([{'name': 'MCP Partner %02d' % i, 'city': 'Indore' if i % 2 else 'Pune',
                                        'color': i} for i in range(8)])
        # A partner in a company the MCP user does not belong to.
        cls.other_company = cls.env['res.company'].create({'name': 'MCP Other Company'})
        cls.foreign_partner = Partner.create({'name': 'MCP Foreign Partner', 'company_id': cls.other_company.id})

    def setUp(self):
        super().setUp()
        self.key = self.make_key(self.mcp_user)

    def _tool(self, name, **arguments):
        return self.call_tool(self.key, name, arguments)

    def _restricted_field(self):
        """Find (model, field) the MCP user may read the model of, but not the field."""
        env = self.env(user=self.mcp_user)
        ctx = ToolContext(env, 10, self.env['mcp.access.group']._build_policy(self.mcp_user))
        for model_name in ('res.partner', 'res.users', 'res.company', 'res.currency', 'res.country'):
            Model = env[model_name]
            if not ctx.model_allowed(model_name):
                continue
            for name, field in Model._fields.items():
                if field.groups and field.type not in ('binary',) and not Model.user_has_groups(field.groups):
                    return model_name, name
        self.skipTest('no restricted field found in this database')

    # ------------------------------------------------------------------
    def test_list_models_only_readable(self):
        data = self._tool('list_models')['structuredContent']
        names = {m['model'] for m in data['models']}
        self.assertIn('res.partner', names)
        self.assertFalse({n for n in names if n.startswith(('ir.', 'mcp.', 'res.users.'))})
        env = self.env(user=self.mcp_user)
        for name in names:
            self.assertTrue(env[name].check_access_rights('read', raise_exception=False), name)
        # A model the user cannot read in Odoo is never listed.
        hidden = next((m for m in self.env['ir.model'].search([('transient', '=', False)]).mapped('model')
                       if not m.startswith(('ir.', 'mcp.', 'base.', 'bus.'))
                       and m in env.registry and not env.registry[m]._abstract
                       and not env[m].check_access_rights('read', raise_exception=False)), None)
        if hidden:
            self.assertNotIn(hidden, names)
            result = self._tool('search_records', model=hidden)
            self.assertTrue(result['isError'])

    def test_search_with_limit_cap(self):
        result = self._tool('search_records', model='res.partner',
                            domain=[['name', 'ilike', 'MCP Partner']], fields=['name', 'city'],
                            order='name desc', limit=50)
        self.assertFalse(result['isError'])
        data = result['structuredContent']
        self.assertEqual(data['limit'], 5)  # max_records setting
        self.assertEqual(data['count'], 5)
        self.assertEqual(data['total'], 8)
        self.assertEqual(data['records'][0]['name'], 'MCP Partner 07')
        log = self.last_log()
        self.assertEqual((log.tool_name, log.model_name, log.record_count), ('search_records', 'res.partner', 5))

    def test_read_record_and_record_rules(self):
        partner = self.partners[0]
        data = self._tool('read_record', model='res.partner', id=partner.id, fields=['name', 'city'])
        self.assertEqual(data['structuredContent']['record']['name'], partner.name)
        # Security test: asking by ID for a record outside the user's Odoo rights fails.
        result = self._tool('read_record', model='res.partner', id=self.foreign_partner.id)
        self.assertTrue(result['isError'])
        self.assertIn('does not exist or you have no access', result['content'][0]['text'])
        data = self._tool('search_records', model='res.partner',
                          domain=[['id', '=', self.foreign_partner.id]])['structuredContent']
        self.assertEqual(data['total'], 0)

    def test_restricted_field_unreachable(self):
        """A field the user cannot read in Odoo cannot be read, filtered, sorted or grouped on."""
        model, field = self._restricted_field()
        attempts = [
            ('search_records', {'model': model, 'fields': [field]}),
            ('search_records', {'model': model, 'domain': [[field, '!=', False]]}),
            ('search_records', {'model': model, 'domain': [['create_uid.' + field, '!=', False]]}
             if model == 'res.users' else {'model': model, 'domain': ['!', [field, '=', False]]}),
            ('search_records', {'model': model, 'order': field}),
            ('count_records', {'model': model, 'groupby': [field]}),
            ('count_records', {'model': model, 'aggregates': [field + ':count']}),
            ('read_record', {'model': model, 'id': 1, 'fields': [field]}),
        ]
        for tool, arguments in attempts:
            result = self.call_tool(self.key, tool, arguments)
            self.assertTrue(result['isError'], (tool, arguments))
        # Default read does not return it either.
        record = self.env[model].with_user(self.mcp_user).search([], limit=1)
        result = self._tool('read_record', model=model, id=record.id)
        self.assertFalse(result['isError'], result['content'][0]['text'])
        data = result['structuredContent']['record']
        self.assertNotIn(field, data)

    def test_count_and_summarise(self):
        data = self._tool('count_records', model='res.partner', domain=[['name', 'ilike', 'MCP Partner']],
                          groupby=['city'], aggregates=['color:sum'])['structuredContent']
        counts = {g['city']: g['count'] for g in data['groups']}
        self.assertEqual(counts, {'Indore': 4, 'Pune': 4})
        sums = {g['city']: g['color:sum'] for g in data['groups']}
        self.assertEqual(sums, {'Indore': 1 + 3 + 5 + 7, 'Pune': 0 + 2 + 4 + 6})
        data = self._tool('count_records', model='res.partner',
                          domain=[['name', 'ilike', 'MCP Partner']])['structuredContent']
        self.assertEqual(data['summary']['count'], 8)

    def test_invalid_input_is_tool_error(self):
        for arguments in (
            {'model': 'res.partner', 'domain': 'name = 1'},
            {'model': 'res.partner', 'domain': [['name', 'raw sql', 'x']]},
            {'model': 'res.partner', 'domain': [['name', '=', {'x': 1}]]},
            {'model': 'res.partner', 'order': 'name; drop table res_partner'},
            {'model': 'res.partner', 'limit': -1},
            {'model': 'res.partner', 'unknown': 1},
            {'model': 'ir.config_parameter'},
            {'model': 'mcp.oauth.token'},
            {'model': 'no.such.model'},
        ):
            result = self.call_tool(self.key, 'search_records', arguments)
            self.assertTrue(result['isError'], arguments)

    def test_list_fields(self):
        data = self._tool('list_fields', model='res.partner')['structuredContent']
        by_name = {f['name']: f for f in data['fields']}
        self.assertEqual(by_name['name']['type'], 'char')
        self.assertTrue(by_name['name']['sortable'])
        self.assertEqual(by_name['country_id']['relation'], 'res.country')
        self.assertNotIn('image_1920', by_name)  # binary fields are not offered
