"""Stage 2 "done when": users in each of the five example groups see only their
models, fields and records. Needs Sales, Invoicing, Inventory and Purchase;
skipped when they are not installed."""
from odoo.tests import new_test_user, tagged

from .common import McpHttpCase

APPS = ('sale.order', 'purchase.order', 'stock.picking', 'account.move')


@tagged('post_install', '-at_install', 'mcp_access')
class TestExampleGroups(McpHttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not all(model in cls.env for model in APPS):
            return
        cls.env['mcp.access.group']._create_example_groups()
        Group = cls.env['mcp.access.group']
        cls.groups = {g.example_key: g for g in Group.search([('example_key', '!=', False)])}

        def user(login, odoo_groups, example):
            u = new_test_user(cls.env, login=login, groups='base.group_user,' + odoo_groups)
            cls.groups[example].user_ids = [(4, u.id)]
            return u

        cls.sales_a = user('ex_sales_a', 'sales_team.group_sale_salesman_all_leads', 'sales')
        cls.sales_b = user('ex_sales_b', 'sales_team.group_sale_salesman_all_leads', 'sales')
        cls.accountant = user('ex_accounts', 'account.group_account_invoice', 'accounts')
        cls.storekeeper = user('ex_warehouse', 'stock.group_stock_user', 'warehouse')
        cls.buyer = user('ex_purchase', 'purchase.group_purchase_user', 'purchase')
        cls.manager = user('ex_manager', 'sales_team.group_sale_manager,account.group_account_manager,'
                                         'stock.group_stock_manager,purchase.group_purchase_manager', 'management')
        customer = cls.env['res.partner'].create({'name': 'Example Customer'})
        cls.order_a = cls.env['sale.order'].create({'partner_id': customer.id, 'user_id': cls.sales_a.id})
        cls.order_b = cls.env['sale.order'].create({'partner_id': customer.id, 'user_id': cls.sales_b.id})
        cls.rfq = cls.env['purchase.order'].create({'partner_id': customer.id, 'user_id': cls.buyer.id})
        cls.product = cls.env['product.product'].create({'name': 'Example Chair', 'list_price': 120,
                                                         'standard_price': 80, 'default_code': 'CH-1'})

    def setUp(self):
        super().setUp()
        if not all(model in self.env for model in APPS):
            self.skipTest('Sales, Invoicing, Inventory and Purchase are not installed')

    def _tool(self, user, name, **arguments):
        key = self.make_key(user)
        return self.call_tool(key, name, arguments)

    def _refused(self, user, name, **arguments):
        """Refused either as an unknown tool (JSON-RPC error) or by the tool (isError)."""
        body = self.rpc('tools/call', {'name': name, 'arguments': arguments}, token=self.make_key(user)).json()
        return 'error' in body or body['result']['isError']

    def _models(self, user):
        result = self._tool(user, 'list_models')['structuredContent']
        return {m['model'] for m in result['models']}

    def _expected_models(self, user, example):
        env = self.env(user=user)
        return {m for m in self.groups[example].model_line_ids.mapped('model') if env[m].check_access_rights('read', raise_exception=False)}

    # ------------------------------------------------------------------
    def test_each_group_sees_only_its_models(self):
        for example, user in (('sales', self.sales_a), ('accounts', self.accountant),
                              ('warehouse', self.storekeeper), ('purchase', self.buyer),
                              ('management', self.manager)):
            with self.subTest(group=example):
                models = self._models(user)
                self.assertEqual(models, self._expected_models(user, example))
                self.assertTrue(models)

    def test_sales_team(self):
        self.assertNotIn('account.move', self._models(self.sales_a))
        self.assertNotIn('purchase.order', self._models(self.sales_a))
        result = self._tool(self.sales_a, 'search_records', model='account.move')
        self.assertTrue(result['isError'])
        # Own records only: B's quotation does not exist for A, not even by ID.
        data = self._tool(self.sales_a, 'search_records', model='sale.order')['structuredContent']
        self.assertEqual([r['id'] for r in data['records']], [self.order_a.id])
        result = self._tool(self.sales_a, 'read_record', model='sale.order', id=self.order_b.id)
        self.assertTrue(result['isError'])

    def test_warehouse_cannot_see_prices(self):
        self.assertNotIn('sale.order', self._models(self.storekeeper))
        self.assertNotIn('account.move', self._models(self.storekeeper))
        for model, field in (('product.template', 'list_price'), ('product.template', 'standard_price'),
                             ('product.product', 'lst_price'), ('product.product', 'standard_price')):
            with self.subTest(field=field):
                for arguments in ({'fields': [field]}, {'domain': [[field, '>', 0]]}, {'order': field}):
                    result = self._tool(self.storekeeper, 'search_records', model=model, **arguments)
                    self.assertTrue(result['isError'], (model, arguments))
        record = self._tool(self.storekeeper, 'read_record', model='product.product',
                            id=self.product.id)['structuredContent']['record']
        for field in ('list_price', 'lst_price', 'standard_price'):
            self.assertNotIn(field, record)
        self.assertEqual(record['default_code'], 'CH-1')

    def test_purchase_and_accounts(self):
        data = self._tool(self.buyer, 'search_records', model='purchase.order')['structuredContent']
        self.assertEqual([r['id'] for r in data['records']], [self.rfq.id])
        self.assertNotIn('sale.order', self._models(self.buyer))
        self.assertIn('account.move', self._models(self.accountant))
        self.assertNotIn('sale.order', self._models(self.accountant))

    def test_management_sees_all_records(self):
        data = self._tool(self.manager, 'search_records', model='sale.order')['structuredContent']
        self.assertEqual({r['id'] for r in data['records']} & {self.order_a.id, self.order_b.id},
                         {self.order_a.id, self.order_b.id})
        tools = [t['name'] for t in self.rpc('tools/list', token=self.make_key(self.manager)).json()['result']['tools']]
        self.assertEqual(sorted(tools), sorted(['list_models', 'list_fields', 'search_records', 'read_record',
                                                'count_records']))

    def test_fresh_example_groups_can_propose_changes(self):
        """Groups created now (fresh install) get create_record where the summary's examples create."""
        self.env['mcp.access.group'].search([('example_key', '!=', False)]).write({'example_key': False})
        self.env['mcp.access.group']._create_example_groups()
        fresh = {g.example_key: g for g in self.env['mcp.access.group'].search([('example_key', '!=', False)])}
        for key in ('sales', 'accounts', 'purchase'):
            self.assertIn('create_record', fresh[key].tool_ids.mapped('name'))
            self.assertTrue(fresh[key].model_line_ids.filtered('perm_create'))
            self.assertFalse(fresh[key].approval_required)
        for key in ('warehouse', 'management'):
            self.assertNotIn('create_record', fresh[key].tool_ids.mapped('name'))
            self.assertFalse(fresh[key].model_line_ids.filtered('perm_create'))

    def test_sales_quotation_with_lines_is_pending(self):
        """Stage 3: a draft quotation with lines waits for the salesperson's confirmation."""
        # On a database upgraded from Stage 2 the example groups predate the change tools:
        # an upgrade never widens a group, so give the permission here as an admin would.
        sales = self.groups['sales']
        sales.tool_ids = [(4, self.env.ref('mcp_access_server.tool_create_record').id)]
        sales.model_line_ids.filtered(lambda l: l.model in ('res.partner', 'sale.order', 'sale.order.line')
                                      ).perm_create = True
        customer = self.env['res.partner'].create({'name': 'A Customer', 'user_id': self.sales_a.id})
        foreign = self.env['res.partner'].create({'name': 'B Customer', 'user_id': self.sales_b.id})
        orders_before = self.env['sale.order'].search_count([])
        values = {'partner_id': customer.id,
                  'order_line': [{'product_id': self.product.id, 'product_uom_qty': 3}]}
        result = self._tool(self.sales_a, 'create_record', model='sale.order', values=values)
        self.assertFalse(result['isError'], result)
        self.assertEqual(self.env['sale.order'].search_count([]), orders_before)
        change = self.env['mcp.pending.change'].sudo().search(
            [('name', '=', result['structuredContent']['pending_change'])])
        change.with_user(self.sales_a).action_confirm()
        self.assertEqual(change.state, 'applied', change.error)
        order = self.env['sale.order'].browse(change.res_id)
        self.assertEqual((order.partner_id, order.state, order.create_uid), (customer, 'draft', self.sales_a))
        self.assertEqual(order.order_line.product_id, self.product)
        self.assertEqual(order.order_line.product_uom_qty, 3)
        # A customer of another salesperson is out of scope; state cannot be set; accounts cannot create orders.
        for user, vals in ((self.sales_a, {'partner_id': foreign.id}),
                           (self.sales_a, {'partner_id': customer.id, 'state': 'sale'}),
                           (self.accountant, {'partner_id': customer.id})):
            with self.subTest(vals=vals):
                self.assertTrue(self._refused(user, 'create_record', model='sale.order', values=vals))
        self.assertTrue(self._refused(self.sales_a, 'update_record', model='sale.order', id=self.order_b.id,
                                      values={'note': 'x'}))
        self.assertEqual(self.env['sale.order'].search_count([]), orders_before + 1)
