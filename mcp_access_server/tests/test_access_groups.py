from odoo.tests import new_test_user, tagged

from .common import McpHttpCase


@tagged('post_install', '-at_install', 'mcp_access')
class TestAccessGroups(McpHttpCase):
    """Stage 2: groups narrow models, fields, tools, AI apps and records."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(cls.env, login='grp_user', password='grp_user_pw_123', groups='base.group_user')
        cls.colleague = new_test_user(cls.env, login='grp_colleague', groups='base.group_user')
        Partner = cls.env['res.partner']
        cls.own_partner = Partner.create({'name': 'Own Customer', 'email': 'own@example.com',
                                          'user_id': cls.user.id, 'city': 'Indore'})
        cls.other_partner = Partner.create({'name': 'Colleague Customer', 'email': 'other@example.com',
                                            'user_id': cls.colleague.id, 'city': 'Indore'})

    def setUp(self):
        super().setUp()
        self.key = None

    def _key(self):
        if not self.key:
            self.key = self.make_key(self.user)
        return self.key

    def _tool(self, name, **arguments):
        return self.call_tool(self._key(), name, arguments)

    def _ok(self, name, **arguments):
        result = self._tool(name, **arguments)
        self.assertFalse(result['isError'], result['content'][0]['text'])
        return result['structuredContent']

    def _refused(self, name, **arguments):
        result = self._tool(name, **arguments)
        self.assertTrue(result['isError'], (name, arguments))
        return result['content'][0]['text']

    # ------------------------------------------------------------------
    def test_membership_gives_menus_and_access(self):
        self.assertFalse(self.user.has_group('mcp_access_server.group_mcp_user'))
        group = self.make_group('Partners', 'all', ['res.partner'], users=self.user)
        self.assertTrue(self.user.has_group('mcp_access_server.group_mcp_user'))
        self.assertEqual(self.rpc('ping', token=self._key()).status_code, 200)
        group.active = False
        self.assertFalse(self.user.has_group('mcp_access_server.group_mcp_user'))
        self.assertEqual(self.rpc('ping', token=self.key).status_code, 403)
        self.assertEqual(self.last_log().reason, 'user is in no MCP access group')

    def test_only_group_models_and_tools(self):
        self.make_group('Partners', 'all', ['res.partner'], users=self.user,
                        tools=['list_models', 'search_records'])
        tools = [t['name'] for t in self.rpc('tools/list', token=self._key()).json()['result']['tools']]
        self.assertEqual(tools, ['list_models', 'search_records'])
        response = self.rpc('tools/call', {'name': 'read_record',
                                           'arguments': {'model': 'res.partner', 'id': self.own_partner.id}},
                            token=self.key)
        self.assertIn('error', response.json())
        self.assertEqual(self.last_log().result, 'refused')
        models = [m['model'] for m in self._ok('list_models')['models']]
        self.assertEqual(models, ['res.partner'])
        self._refused('search_records', model='res.country')
        # Relations to models outside the group do not exist either.
        self._refused('search_records', model='res.partner', fields=['country_id'])
        self._refused('search_records', model='res.partner', domain=[['country_id.code', '=', 'IN']])

    def test_hidden_field_unreachable(self):
        """Security test: a hidden field cannot be reached by read, search, filter, sort, group-by."""
        self.make_group('Partners', 'all', ['res.partner', 'res.users'], users=self.user,
                        hidden={'res.partner': ['email']})
        self._refused('search_records', model='res.partner', fields=['email'])
        self._refused('search_records', model='res.partner', domain=[['email', 'ilike', 'own']])
        self._refused('search_records', model='res.partner', order='email')
        self._refused('count_records', model='res.partner', groupby=['email'])
        self._refused('count_records', model='res.partner', aggregates=['email:count_distinct'])
        self._refused('read_record', model='res.partner', id=self.own_partner.id, fields=['email'])
        # Through a relation from another model.
        self._refused('search_records', model='res.users', domain=[['partner_id.email', 'ilike', 'own']])
        self._refused('search_records', model='res.users',
                      domain=[['partner_id', 'any', [['email', 'ilike', 'own']]]])
        record = self._ok('read_record', model='res.partner', id=self.own_partner.id)['record']
        self.assertNotIn('email', record)
        self.assertNotIn('email_formatted', record)  # computed from the hidden field
        fields_ = [f['name'] for f in self._ok('list_fields', model='res.partner')['fields']]
        self.assertNotIn('email', fields_)

    def test_hidden_field_not_leaked_through_linked_name(self):
        """Security test: ... or through the name of a linked record."""
        self.make_group('Users', 'all', ['res.partner', 'res.users'], users=self.user,
                        hidden={'res.partner': ['name']})
        record = self._ok('read_record', model='res.users', id=self.colleague.id,
                          fields=['partner_id'])['record']
        self.assertEqual(record['partner_id'], [self.colleague.partner_id.id, None])
        self._refused('search_records', model='res.users', domain=[['partner_id', 'ilike', 'Colleague']])
        self._refused('search_records', model='res.users', order='partner_id')
        self._refused('count_records', model='res.users', groupby=['partner_id'])
        # On the partner itself: no name, no name-based fields, and the default order is not by name.
        data = self._ok('search_records', model='res.partner', domain=[['city', '=', 'Indore']])
        self.assertEqual(data['records'], [{'id': r['id']} for r in data['records']])
        fields_ = [f['name'] for f in self._ok('list_fields', model='res.partner')['fields']]
        for name in ('name', 'display_name', 'complete_name'):
            self.assertNotIn(name, fields_)

    def test_linked_name_shown_when_not_hidden(self):
        self.make_group('Users', 'all', ['res.partner', 'res.users'], users=self.user)
        record = self._ok('read_record', model='res.users', id=self.colleague.id, fields=['partner_id'])['record']
        self.assertEqual(record['partner_id'], [self.colleague.partner_id.id, self.colleague.partner_id.display_name])

    def test_own_records_scope(self):
        """Security test: own-records scope cannot read another user's records by ID."""
        self.make_group('Own partners', 'own', ['res.partner'], users=self.user)
        data = self._ok('search_records', model='res.partner', domain=[['city', '=', 'Indore']], fields=['name'])
        self.assertEqual([r['name'] for r in data['records']], ['Own Customer'])
        text = self._refused('read_record', model='res.partner', id=self.other_partner.id)
        self.assertIn('does not exist or you have no access', text)
        summary = self._ok('count_records', model='res.partner', domain=[['city', '=', 'Indore']])['summary']
        self.assertEqual(summary['count'], 1)

    def test_shared_model_not_filtered_by_own_scope(self):
        """Models without an owner (here res.country) are shared."""
        self.make_group('Countries', 'own', ['res.country'], users=self.user)
        data = self._ok('count_records', model='res.country')['summary']
        self.assertEqual(data['count'], self.env['res.country'].search_count([]))

    def test_access_adds_up_and_strictest_hiding(self):
        self.make_group('Own partners', 'own', ['res.partner'], users=self.user, hidden={'res.partner': ['email']})
        self.make_group('All partners', 'all', ['res.partner', 'res.country'], users=self.user)
        data = self._ok('search_records', model='res.partner', domain=[['city', '=', 'Indore']], fields=['name'])
        self.assertEqual(data['total'], 2)  # wider scope wins
        self._refused('search_records', model='res.partner', fields=['email'])  # hidden by one group: hidden
        self._ok('search_records', model='res.country', limit=1)  # models add up

    def test_group_limited_to_company(self):
        company_b = self.env['res.company'].create({'name': 'MCP Company B'})
        self.user.sudo().write({'company_ids': [(4, company_b.id)]})
        partner_a = self.env['res.partner'].create({'name': 'Company A partner', 'city': 'Bhopal',
                                                    'company_id': self.env.company.id})
        partner_b = self.env['res.partner'].create({'name': 'Company B partner', 'city': 'Bhopal',
                                                    'company_id': company_b.id})
        self.make_group('B only', 'all', ['res.partner'], users=self.user, company_id=company_b.id)
        ids = [r['id'] for r in self._ok('search_records', model='res.partner',
                                         domain=[['city', '=', 'Bhopal']])['records']]
        self.assertEqual(ids, [partner_b.id])
        self.assertNotIn(partner_a.id, ids)

    def test_group_never_gives_more_than_odoo_across_companies(self):
        """Security test: with scope "all records", a user still sees only the companies Odoo allows."""
        company_d = self.env['res.company'].create({'name': 'MCP Company D'})
        partner_d = self.env['res.partner'].create({'name': 'Company D partner', 'city': 'Gwalior',
                                                    'company_id': company_d.id})
        self.make_group('Everything', 'all', ['res.partner'], users=self.user)
        self.assertNotIn(company_d, self.user.company_ids)
        data = self._ok('search_records', model='res.partner', domain=[['city', '=', 'Gwalior']])
        self.assertEqual(data['records'], [])
        self._refused('read_record', model='res.partner', id=partner_d.id)
        self.assertEqual(self._ok('count_records', model='res.partner',
                                  domain=[['city', '=', 'Gwalior']])['summary']['count'], 0)
        # Once Odoo lets the user into company D, the same group shows the record.
        self.user.sudo().write({'company_ids': [(4, company_d.id)]})
        ids = [r['id'] for r in self._ok('search_records', model='res.partner',
                                         domain=[['city', '=', 'Gwalior']])['records']]
        self.assertEqual(ids, [partner_d.id])

    def test_group_for_company_user_is_not_in_gives_nothing(self):
        company_c = self.env['res.company'].create({'name': 'MCP Company C'})
        self.make_group('C only', 'all', ['res.partner'], users=self.user, company_id=company_c.id)
        self.assertEqual(self.rpc('ping', token=self._key_without_check()).status_code, 403)

    def _key_without_check(self):
        # The user is in a group, but not in its company: issue the token directly.
        return self.make_key(self.user)

    def test_read_column_always_ticked(self):
        group = self.make_group('Readers', 'all', ['res.partner', 'res.country'])
        self.assertTrue(all(group.model_line_ids.mapped('perm_read')))
        self.assertEqual(group.model_line_ids[0]._operations(), set())   # Read is not a change operation

    def test_group_never_gives_more_than_odoo(self):
        """Security test: a group can never give more than the user's Odoo rights."""
        env = self.env(user=self.user)
        unreadable = next((m for m in self.env['ir.model'].search([('transient', '=', False)]).mapped('model')
                           if not m.startswith(('ir.', 'mcp.', 'base.', 'bus.', 'res.users.'))
                           and m in env.registry and not env.registry[m]._abstract
                           and not env[m].check_access_rights('read', raise_exception=False)), None)
        if not unreadable:
            self.skipTest('every model is readable here')
        self.make_group('Too much', 'all', ['res.partner', unreadable], users=self.user)
        models = [m['model'] for m in self._ok('list_models')['models']]
        self.assertEqual(models, ['res.partner'])
        self._refused('search_records', model=unreadable)

    def test_allowed_ai_apps(self):
        app_x = self.env['mcp.oauth.app'].create({'name': 'App X', 'match_type': 'redirect',
                                                  'match_value': 'https://x.example', 'state': 'approved'})
        app_y = self.env['mcp.oauth.app'].create({'name': 'App Y', 'match_type': 'redirect',
                                                  'match_value': 'https://y.example', 'state': 'approved'})
        self.make_group('X only', 'all', ['res.partner'], users=self.user, app_ids=[(6, 0, app_x.ids)])
        Groups = self.env['mcp.access.group']
        self.assertTrue(Groups._user_has_access(self.user, app_x))
        self.assertFalse(Groups._user_has_access(self.user, app_y))
        # Sign-in through App X is allowed.
        client_x = self.env['mcp.oauth.client'].create({'client_id': 'x-client', 'name': 'X', 'app_id': app_x.id,
                                                       'registration': 'dcr', 'redirect_uris': '[]'})
        token_x = self.env['mcp.oauth.token']._issue(client_x, self.user, self.base_url() + '/mcp-access', 'mcp')
        self.assertEqual(self.rpc('ping', token=token_x['access_token']).status_code, 200)
        # OAuth sign-in through App Y is refused.
        client_y = self.env['mcp.oauth.client'].create({'client_id': 'y-client', 'name': 'Y', 'app_id': app_y.id,
                                                       'registration': 'dcr', 'redirect_uris': '[]'})
        token = self.env['mcp.oauth.token']._issue(client_y, self.user, self.base_url() + '/mcp-access', 'mcp')
        response = self.rpc('ping', token=token['access_token'])
        self.assertEqual(response.status_code, 403)
        self.assertIn('App Y', self.last_log().reason)

    def test_example_groups_created_on_install(self):
        groups = self.env['mcp.access.group'].with_context(active_test=False).search(
            [('example_key', '!=', False)])
        self.assertEqual(sorted(groups.mapped('example_key')),
                         ['accounts', 'management', 'purchase', 'sales', 'warehouse'])
        for group in groups:
            self.assertFalse(group.user_ids)  # members are never added automatically
            for model in group.model_line_ids.mapped('model'):
                self.assertIn(model, self.env)
