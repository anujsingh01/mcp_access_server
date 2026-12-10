from odoo.exceptions import AccessError
from odoo.tests import Form, new_test_user, tagged

from .common import McpHttpCase


@tagged('post_install', '-at_install', 'mcp_access')
class TestAddAppModels(McpHttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Editing a group's model list needs Odoo's own right to read models (Access Rights).
        cls.group_admin = new_test_user(
            cls.env, login='mcp_group_admin',
            groups='base.group_user,base.group_erp_manager,mcp_access_server.group_mcp_admin')

    def _app(self, name):
        app = self.env['ir.module.module'].search([('name', '=', name), ('state', '=', 'installed')])
        if not app:
            self.skipTest('%s is not installed' % name)
        return app

    def _offered(self, form):
        return self.env['ir.model'].browse([record.id for record in form.model_ids])

    def _wizard(self, group, app, user=None):
        action = group.with_user(user or self.group_admin).action_add_app_models()
        Wizard = self.env['mcp.add.app.models'].with_user(user or self.group_admin).with_context(action['context'])
        form = Form(Wizard)
        form.app_id = app
        return form

    def test_sales_adds_only_sales_models(self):
        group = self.make_group('Sales via app', 'own', ['res.partner'])
        form = self._wizard(group, self._app('sale'))
        offered = set(self._offered(form).mapped('model'))
        self.assertIn('sale.order', offered)
        self.assertIn('sale.order.line', offered)
        # Sales extends invoices and contacts: those must not come with it.
        self.assertFalse(offered & {'account.move', 'account.move.line', 'res.partner', 'res.users'})
        self.assertTrue(all(m.startswith('sale.') for m in offered))
        form.save().action_add()
        self.assertIn('sale.order', group.model_line_ids.mapped('model'))
        self.assertIn('res.partner', group.model_line_ids.mapped('model'))   # kept

    def test_new_lines_give_read_only(self):
        group = self.make_group('Sales via app 2', 'own', [])
        form = self._wizard(group, self._app('sale'))
        form.save().action_add()
        line = group.model_line_ids.filtered(lambda l: l.model == 'sale.order')
        self.assertEqual((line.perm_create, line.perm_update, line.perm_note), (False, False, False))

    def test_admin_can_untick_models(self):
        group = self.make_group('Sales via app 3', 'own', [])
        form = self._wizard(group, self._app('sale'))
        keep = self._offered(form).filtered(lambda m: m.model == 'sale.order')
        form.model_ids.clear()
        form.model_ids.add(keep)
        form.save().action_add()
        self.assertEqual(group.model_line_ids.mapped('model'), ['sale.order'])

    def test_models_already_listed_are_not_offered_again(self):
        group = self.make_group('Sales via app 4', 'own', ['sale.order'] if 'sale.order' in self.env else [])
        form = self._wizard(group, self._app('sale'))
        self.assertNotIn('sale.order', self._offered(form).mapped('model'))
        self.assertEqual(form.already_count, 1)

    def test_accounting_never_offers_technical_models(self):
        group = self.make_group('Accounts via app', 'own', [])
        form = self._wizard(group, self._app('account'))
        offered = self._offered(form).mapped('model')
        self.assertIn('account.move', offered)
        self.assertFalse([m for m in offered if m.endswith(('.report', '.mixin'))])

    def test_discuss_and_this_module_are_not_offered(self):
        apps = self.env['mcp.add.app.models'].new({}).available_app_ids.mapped('name')
        self.assertNotIn('mail', apps)
        self.assertNotIn('mcp_access_server', apps)

    def test_only_mcp_admins(self):
        group = self.make_group('Sales via app 5', 'own', [])
        with self.assertRaises(AccessError):
            self.env['mcp.add.app.models'].with_user(self.mcp_user).create({'group_id': group.id})

    def test_module_that_is_not_an_application_is_offered(self):
        """Connectors and custom modules (e.g. an Amazon connector, not flagged as an
        application) are offered with the models they define, whatever their names."""
        module = self._app('sales_team')          # not an application; defines crm.team
        self.assertFalse(module.application)
        group = self.make_group('Connector models', 'own', [])
        wizard = self.env['mcp.add.app.models'].with_user(self.group_admin).new({'group_id': group.id})
        self.assertIn(module, wizard.available_app_ids._origin)
        offered = self.env['mcp.add.app.models']._app_models(module).mapped('model')
        self.assertIn('crm.team', offered)
        # Only models the module defines itself, not ones it extends.
        self.assertNotIn('res.users', offered)
        self.assertNotIn('res.partner', offered)

    def test_technical_modules_are_not_offered(self):
        wizard = self.env['mcp.add.app.models'].with_user(self.group_admin).new({})
        names = set(wizard.available_app_ids.mapped('name'))
        self.assertFalse(names & {'base', 'web', 'mail', 'bus', 'mcp_access_server', 'mcp_access_server_hr'})
