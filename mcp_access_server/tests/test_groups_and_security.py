"""Access groups and their UI, Model Settings, the "Add app models" wizard,
example groups, the pending-change workflow and its UI, and access rights.

No HTTP here: the change tools are called directly with a ToolContext, as the
MCP endpoint does, so the pending changes are real ones.
"""
import re
from datetime import timedelta

from psycopg2 import IntegrityError

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.osv import expression
from odoo.tests import Form, TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from ..models.mcp_access_group import DEFAULT_OWNER_PATHS, READ_TOOLS
from ..models.mcp_pending_change import _show
from ..server import changes as change_tools
from ..server.tools import ToolContext, ToolError

CHANGE_TOOLS = ('create_record', 'update_record', 'post_note')

# ir.model.access.csv as intended: role -> operations ('r', 'w', 'c', 'u' = unlink).
# Roles add up: mcp_user has what internal has, admin what mcp_user has.
ACL = {
    'mcp.oauth.app': {'admin': 'rwcu'},
    'mcp.oauth.app.request': {'admin': 'r'},
    'mcp.oauth.client': {'admin': 'ru'},
    'mcp.oauth.code': {'admin': 'r'},
    'mcp.oauth.token': {'mcp_user': 'r', 'admin': 'r'},
    'mcp.request.log': {'admin': 'r'},
    'mcp.rate.counter': {'admin': 'r'},
    'mcp.tool': {'admin': 'r'},
    'mcp.model.config': {'admin': 'rwcu'},
    'mcp.access.group': {'admin': 'rwcu'},
    'mcp.access.group.model': {'admin': 'rwcu'},
    'mcp.pending.change': {'internal': 'r'},
    'mcp.add.app.models': {'admin': 'rwc'},
    'mcp.registration': {'admin': 'rwc'},
}
ROLE_IMPLIES = {
    'internal': ('internal',),
    'mcp_user': ('internal', 'mcp_user'),
    'admin': ('internal', 'mcp_user', 'admin'),
    'system': ('internal',),      # Settings administrators are not MCP administrators by themselves
}
OPERATIONS = {'r': 'read', 'w': 'write', 'c': 'create', 'u': 'unlink'}


@tagged('post_install', '-at_install', 'mcp_access')
class TestGroupsAndSecurity(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['mcp.config'].set_setting('enabled', True)
        cls.env['mcp.config'].set_setting('pending_expiry_hours', 24)
        partner_groups = 'base.group_user,base.group_partner_manager'
        cls.requester = new_test_user(cls.env, login='gs_requester', groups=partner_groups)
        cls.asker = new_test_user(cls.env, login='gs_asker', groups=partner_groups)
        cls.approver = new_test_user(cls.env, login='gs_approver', groups=partner_groups)
        cls.other = new_test_user(cls.env, login='gs_other', groups='base.group_user')
        cls.member = new_test_user(cls.env, login='gs_member',
                                   groups='base.group_user,mcp_access_server.group_mcp_user')
        # A full MCP administrator: also has Odoo's Access Rights, needed to pick models in the form.
        cls.admin = new_test_user(cls.env, login='gs_admin',
                                  groups='base.group_user,base.group_erp_manager,'
                                         'base.group_partner_manager,mcp_access_server.group_mcp_admin')
        cls.pure_admin = new_test_user(cls.env, login='gs_pure_admin',
                                       groups='base.group_user,mcp_access_server.group_mcp_admin')
        cls.sysadmin = new_test_user(cls.env, login='gs_sysadmin', groups='base.group_user,base.group_system')
        cls.portal = new_test_user(cls.env, login='gs_portal', groups='base.group_portal')

        cls.mcp_user_group = cls.env.ref('mcp_access_server.group_mcp_user')
        cls.mcp_admin_group = cls.env.ref('mcp_access_server.group_mcp_admin')
        cls.Groups = cls.env['mcp.access.group']
        cls.Change = cls.env['mcp.pending.change']
        cls.all_tools = cls.env['mcp.tool'].search([('name', 'in', READ_TOOLS + CHANGE_TOOLS)])

        cls.editors = cls.make_group('GS Editors', 'all', ['res.partner', 'res.country'], users=cls.requester,
                                     tool_ids=[(6, 0, cls.all_tools.ids)])
        cls.editors.model_line_ids.filtered(lambda l: l.model == 'res.partner').write(
            {'perm_create': True, 'perm_update': True, 'perm_note': True})
        cls.approvals = cls.make_group('GS Approvals', 'all', ['res.partner'], users=cls.asker,
                                       tool_ids=[(6, 0, cls.all_tools.ids)], approval_required=True,
                                       approver_ids=[(6, 0, cls.approver.ids)])
        cls.approvals.model_line_ids.write({'perm_create': True, 'perm_update': True, 'perm_note': True})

        Partner = cls.env['res.partner']
        cls.req_partner = Partner.create({'name': 'GS Requester Ltd', 'phone': '100', 'user_id': cls.requester.id})
        cls.ask_partner = Partner.create({'name': 'GS Asker Ltd', 'phone': '200', 'user_id': cls.asker.id})

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @classmethod
    def make_group(cls, name, scope, models, users=None, hidden=None, **vals):
        hidden = hidden or {}
        lines = []
        for model in models:
            field_ids = cls.env['ir.model.fields'].search(
                [('model', '=', model), ('name', 'in', hidden.get(model, []))]).ids
            lines.append((0, 0, {'model_id': cls.env['ir.model']._get(model).id,
                                 'hidden_field_ids': [(6, 0, field_ids)]}))
        values = {'name': name, 'data_scope': scope, 'model_line_ids': lines,
                  'user_ids': [(6, 0, users.ids if users else [])]}
        values.update(vals)
        return cls.env['mcp.access.group'].create(values)

    def _ask(self, user, tool, **arguments):
        """Call a change tool as user, like the MCP endpoint; return the pending change and the tool result."""
        policy = self.Groups.sudo()._build_policy(user)
        ctx = ToolContext(self.env(user=user, su=False), 100, policy)
        ctx.app_name = 'GS test app'
        data = change_tools.CHANGE_HANDLERS[tool](ctx, **arguments)
        change = self.Change.sudo().search([('name', '=', data['pending_change'])])
        self.assertEqual(len(change), 1)
        return change.sudo(False).with_user(self.env.user), data

    def _update(self, user, partner, **values):
        return self._ask(user, 'update_record', model='res.partner', id=partner.id, values=values)[0]

    def _expire(self, change):
        change._set({'expires_at': fields.Datetime.now() - timedelta(minutes=1)})
        change.invalidate_recordset()

    def _last_log(self):
        return self.env['mcp.request.log'].sudo().search([], limit=1, order='id desc')

    def _has_menu_group(self, user):
        return self.mcp_user_group in user.groups_id

    def _line(self, group, model):
        return group.model_line_ids.filtered(lambda l: l.model == model)

    def _model(self, name):
        return self.env['ir.model']._get(name)

    def _need(self, *models):
        missing = [m for m in models if m not in self.env]
        if missing:
            self.skipTest('%s not installed' % ', '.join(missing))

    # ==================================================================
    # Access group: fields, defaults, computes
    # ==================================================================
    def test_group_defaults(self):
        group = self.Groups.create({'name': 'GS Defaults'})
        self.assertEqual(group.data_scope, 'own')
        self.assertTrue(group.active)
        self.assertEqual(group.sequence, 10)
        self.assertFalse(group.example_key)
        self.assertFalse(group.approval_required)
        self.assertFalse(group.approver_ids | group.user_ids)
        self.assertFalse(group.app_ids)
        self.assertFalse(group.company_id)
        self.assertEqual(sorted(group.tool_ids.mapped('name')), sorted(READ_TOOLS))
        self.assertEqual(set(group.tool_ids.mapped('kind')), {'read'})
        self.assertEqual(self.Groups.default_get(['data_scope'])['data_scope'], 'own')

    def test_group_counts(self):
        group = self.make_group('GS Counts', 'own', ['res.partner', 'res.country', 'res.currency'],
                                users=self.other | self.approver)
        self.assertEqual((group.member_count, group.model_count, group.tool_count), (2, 3, len(READ_TOOLS)))
        group.write({'user_ids': [(3, self.other.id)],
                     'tool_ids': [(4, self.env.ref('mcp_access_server.tool_post_note').id)]})
        group.model_line_ids.filtered(lambda l: l.model == 'res.currency').unlink()
        self.assertEqual((group.member_count, group.model_count, group.tool_count), (1, 2, len(READ_TOOLS) + 1))

    def test_tool_display_name(self):
        tool = self.env.ref('mcp_access_server.tool_create_record')
        self.assertEqual(tool.display_name, tool.title)
        self.assertEqual(tool.kind, 'change')

    def test_read_always_ticked(self):
        group = self.make_group('GS Read', 'all', ['res.partner'])
        line = group.model_line_ids
        self.assertTrue(line.perm_read)
        line.write({'perm_create': True, 'perm_update': True, 'perm_note': True})
        self.assertTrue(line.perm_read)
        new_line = self.env['mcp.access.group.model'].new({'model_id': self._model('res.country').id})
        self.assertTrue(new_line.perm_read)   # shown ticked before saving
        self.assertFalse(self.env['mcp.access.group.model']._fields['perm_read'].store)

    def test_perm_combinations(self):
        group = self.make_group('GS Perms', 'all', ['res.partner'], users=self.other)
        line = group.model_line_ids
        for create in (False, True):
            for update in (False, True):
                for note in (False, True):
                    with self.subTest(create=create, update=update, note=note):
                        line.write({'perm_create': create, 'perm_update': update, 'perm_note': note})
                        expected = {op for op, on in (('create', create), ('update', update), ('note', note)) if on}
                        self.assertEqual(line._operations(), expected)
                        policy = self.Groups._build_policy(self.other)
                        self.assertTrue(policy.allows_model('res.partner'))
                        for op in ('create', 'update', 'note'):
                            self.assertEqual(policy.allows('res.partner', op), op in expected)

    def test_post_note_needs_chatter(self):
        group = self.make_group('GS Note', 'all', ['res.partner', 'res.country'])
        self._line(group, 'res.partner').perm_note = True   # res.partner has a chatter
        with self.assertRaises(ValidationError):
            self._line(group, 'res.country').perm_note = True
        with self.assertRaises(ValidationError):
            self.env['mcp.access.group.model'].create({'group_id': group.id, 'perm_note': True,
                                                       'model_id': self._model('res.currency').id})
        # Changing the model of a line that posts notes to one without chatter is refused too.
        with self.assertRaises(ValidationError):
            self._line(group, 'res.partner').model_id = self._model('res.bank')

    def test_hidden_fields_constraints(self):
        group = self.make_group('GS Hidden', 'all', ['res.partner'])
        line = group.model_line_ids
        line.hidden_field_ids = [(4, self.env['ir.model.fields']._get('res.partner', 'email').id)]
        with self.assertRaises(ValidationError):
            line.hidden_field_ids = [(4, self.env['ir.model.fields']._get('res.country', 'code').id)]
        with self.assertRaises(ValidationError):
            line.hidden_field_ids = [(4, self.env['ir.model.fields']._get('res.partner', 'id').id)]
        display = self.env['ir.model.fields']._get('res.partner', 'display_name')
        if display:
            with self.assertRaises(ValidationError):
                line.hidden_field_ids = [(4, display.id)]
        self.assertEqual(line.hidden_field_ids.mapped('name'), ['email'])

    def test_duplicate_model_line_refused(self):
        group = self.make_group('GS Dup', 'all', ['res.partner'])
        with self.assertRaises(IntegrityError), mute_logger('odoo.sql_db'):
            self.env['mcp.access.group.model'].create({'group_id': group.id,
                                                       'model_id': self._model('res.partner').id})
            self.env.flush_all()

    def test_same_model_in_two_groups_allowed(self):
        a = self.make_group('GS Same A', 'all', ['res.partner'])
        b = self.make_group('GS Same B', 'own', ['res.partner'])
        self.assertEqual(a.model_line_ids.model, b.model_line_ids.model)

    def test_model_line_owner_and_config(self):
        group = self.make_group('GS Owner', 'own', ['res.partner', 'res.country'])
        partner_line = self._line(group, 'res.partner')
        config = self.env['mcp.model.config'].search([('model', '=', 'res.partner')])
        self.assertEqual(partner_line.config_id, config)
        self.assertEqual(partner_line.owner_path, 'user_id')
        self.assertFalse(self._line(group, 'res.country').owner_path)   # shared data
        found = self.env['mcp.access.group.model'].search([('group_id', '=', group.id),
                                                           ('config_id', 'in', config.ids)])
        self.assertEqual(found, partner_line)
        found = self.env['mcp.access.group.model'].search([('group_id', '=', group.id),
                                                           ('config_id', 'not in', config.ids)])
        self.assertEqual(found, self._line(group, 'res.country'))

    def test_transient_models_not_offered_on_lines(self):
        domain = self.env['mcp.access.group.model']._fields['model_id'].domain
        self.assertIn(('transient', '=', False), domain)

    # ------------------------------------------------------------------
    # Membership keeps the technical MCP / User group in step
    # ------------------------------------------------------------------
    def test_user_added_and_removed(self):
        user = new_test_user(self.env, login='gs_sync', groups='base.group_user')
        group = self.make_group('GS Sync', 'all', ['res.partner'])
        self.assertFalse(self._has_menu_group(user))
        group.user_ids = [(4, user.id)]
        self.assertTrue(self._has_menu_group(user))
        self.assertTrue(user.has_group('mcp_access_server.group_mcp_user'))
        group.user_ids = [(3, user.id)]
        self.assertFalse(self._has_menu_group(user))
        self.assertFalse(user.has_group('mcp_access_server.group_mcp_user'))

    def test_user_in_two_groups_keeps_menus(self):
        user = new_test_user(self.env, login='gs_two', groups='base.group_user')
        a = self.make_group('GS Two A', 'all', ['res.partner'], users=user)
        b = self.make_group('GS Two B', 'all', ['res.country'], users=user)
        a.user_ids = [(3, user.id)]
        self.assertTrue(self._has_menu_group(user))
        self.assertTrue(self.Groups._user_has_access(user))
        b.unlink()
        self.assertFalse(self._has_menu_group(user))
        self.assertFalse(self.Groups._user_has_access(user))

    def test_create_with_members_gives_menus(self):
        user = new_test_user(self.env, login='gs_create', groups='base.group_user')
        self.make_group('GS Create', 'all', ['res.partner'], users=user)
        self.assertTrue(self._has_menu_group(user))

    def test_archive_and_restore_group(self):
        user = new_test_user(self.env, login='gs_archive', groups='base.group_user')
        group = self.make_group('GS Archive', 'all', ['res.partner'], users=user)
        group.active = False
        self.assertFalse(self._has_menu_group(user))
        self.assertFalse(self.Groups._user_has_access(user))
        self.assertNotIn(group, self.Groups._groups_of_user(user))
        self.assertFalse(self.Groups._build_policy(user).allows_model('res.partner'))
        self.assertTrue(group.exists() and group.model_line_ids)   # kept, only archived
        group.active = True
        self.assertTrue(self._has_menu_group(user))
        self.assertTrue(self.Groups._build_policy(user).allows_model('res.partner'))

    def test_delete_group(self):
        user = new_test_user(self.env, login='gs_delete', groups='base.group_user')
        group = self.make_group('GS Delete', 'all', ['res.partner'], users=user)
        lines = group.model_line_ids
        group.unlink()
        self.assertFalse(lines.exists())
        self.assertFalse(self._has_menu_group(user))
        self.assertFalse(self.Groups._user_has_access(user))

    def test_delete_model_line(self):
        group = self.make_group('GS Del line', 'all', ['res.partner', 'res.country'], users=self.other)
        self._line(group, 'res.country').unlink()
        policy = self.Groups._build_policy(self.other)
        self.assertTrue(policy.allows_model('res.partner'))
        self.assertFalse(policy.allows_model('res.country'))
        self.assertTrue(self._has_menu_group(self.other))   # still a member
        # The model setting stays: it is shared by all groups.
        self.assertTrue(self.env['mcp.model.config'].search([('model', '=', 'res.country')]))

    def test_admin_member_keeps_implied_menus(self):
        group = self.make_group('GS Admin member', 'all', ['res.partner'], users=self.pure_admin)
        group.user_ids = [(3, self.pure_admin.id)]
        self.assertTrue(self.pure_admin.has_group('mcp_access_server.group_mcp_user'))   # implied by admin

    def test_portal_user_never_gets_internal_menus(self):
        """Security: a portal user put in a group must not become an internal user."""
        group = self.make_group('GS Portal', 'all', ['res.partner'])
        group.user_ids = [(4, self.portal.id)]
        self.assertFalse(self.portal.has_group('mcp_access_server.group_mcp_user'))
        self.assertFalse(self.portal.has_group('base.group_user'))
        self.assertIn(('share', '=', False), self.Groups._fields['user_ids'].domain)
        self.assertIn(('share', '=', False), self.Groups._fields['approver_ids'].domain)

    # ------------------------------------------------------------------
    # Data scope, company limit, AI apps
    # ------------------------------------------------------------------
    def test_scope_domains(self):
        own = self.make_group('GS Own', 'own', ['res.partner', 'res.country'])
        everything = self.make_group('GS All', 'all', ['res.partner'])
        self.assertEqual(own._scope_domain('res.partner', self.other), [('user_id', '=', self.other.id)])
        self.assertEqual(own._scope_domain('res.country', self.other), expression.TRUE_DOMAIN)
        self.assertEqual(everything._scope_domain('res.partner', self.other), expression.TRUE_DOMAIN)
        # The owner field comes from Model Settings.
        config = self.env['mcp.model.config'].search([('model', '=', 'res.partner')])
        config.owner_path = 'parent_id.user_id'
        self.assertEqual(own._scope_domain('res.partner', self.other),
                         [('parent_id.user_id', '=', self.other.id)])
        config.owner_path = False
        self.assertEqual(own._scope_domain('res.partner', self.other), expression.TRUE_DOMAIN)

    def test_company_limit(self):
        company_b = self.env['res.company'].create({'name': 'GS Company B'})
        user = new_test_user(self.env, login='gs_company', groups='base.group_user')
        group = self.make_group('GS Company', 'all', ['res.partner', 'res.country'], users=user,
                                company_id=company_b.id)
        self.assertNotIn(company_b, user.company_ids)
        self.assertFalse(self.Groups._applicable_groups(user))
        self.assertFalse(self.Groups._user_has_access(user))
        self.assertFalse(self.Groups._build_policy(user).has_access)
        user.company_ids = [(4, company_b.id)]
        self.assertEqual(self.Groups._applicable_groups(user), group)
        self.assertEqual(group._record_domain('res.partner', user),
                         [('company_id', 'in', [company_b.id, False])])
        self.assertEqual(group._record_domain('res.country', user), expression.TRUE_DOMAIN)   # no company field
        group.company_id = False
        self.assertEqual(group._record_domain('res.partner', user), expression.TRUE_DOMAIN)

    def test_allowed_ai_apps(self):
        App = self.env['mcp.oauth.app']
        app_x = App.create({'name': 'GS X', 'match_type': 'redirect', 'match_value': 'https://gsx.example',
                            'state': 'approved'})
        app_y = App.create({'name': 'GS Y', 'match_type': 'redirect', 'match_value': 'https://gsy.example',
                            'state': 'approved'})
        user = new_test_user(self.env, login='gs_apps', groups='base.group_user')
        limited = self.make_group('GS X only', 'all', ['res.partner'], users=user, app_ids=[(6, 0, app_x.ids)])
        self.assertEqual(self.Groups._applicable_groups(user, app_x), limited)
        self.assertFalse(self.Groups._applicable_groups(user, app_y))
        self.assertFalse(self.Groups._build_policy(user, app_y).allows_model('res.partner'))
        free = self.make_group('GS Any app', 'all', ['res.country'], users=user)
        self.assertEqual(self.Groups._applicable_groups(user, app_y), free)
        policy = self.Groups._build_policy(user, app_y)
        self.assertEqual((policy.allows_model('res.partner'), policy.allows_model('res.country')), (False, True))
        self.assertEqual(self.Groups._applicable_groups(user, app_x), limited | free)

    def test_access_adds_up_tools_and_operations(self):
        user = new_test_user(self.env, login='gs_union', groups='base.group_user')
        a = self.make_group('GS Union A', 'all', ['res.partner'], users=user,
                            tool_ids=[(6, 0, self.env.ref('mcp_access_server.tool_list_models').ids)])
        self.make_group('GS Union B', 'own', ['res.partner'], users=user, hidden={'res.partner': ['email']},
                        tool_ids=[(6, 0, self.env.ref('mcp_access_server.tool_create_record').ids)])
        a.model_line_ids.perm_update = True
        policy = self.Groups._build_policy(user)
        self.assertEqual(policy.tools, {'list_models', 'create_record'})
        self.assertTrue(policy.allows('res.partner', 'update'))
        self.assertFalse(policy.allows('res.partner', 'create'))
        self.assertEqual(policy.hidden('res.partner'), {'email'})
        self.assertEqual(len(policy.models['res.partner'].domains), 2)

    # ------------------------------------------------------------------
    # Approval and approvers
    # ------------------------------------------------------------------
    def test_approval_with_approvers(self):
        policy = self.Groups._build_policy(self.asker)
        self.assertTrue(policy.needs_approval('res.partner'))
        self.assertEqual(policy.models['res.partner'].approver_ids, set(self.approver.ids))
        self.assertEqual(self.approvals._approvers(), self.approver)

    def test_approvers_without_approval_do_nothing(self):
        user = new_test_user(self.env, login='gs_noappr', groups='base.group_user')
        self.make_group('GS Not required', 'all', ['res.partner'], users=user,
                        approver_ids=[(6, 0, self.approver.ids)])
        self.assertFalse(self.Groups._build_policy(user).needs_approval('res.partner'))

    def test_default_approvers_are_mcp_admins(self):
        group = self.make_group('GS Default approvers', 'all', ['res.partner'], approval_required=True)
        approvers = group._approvers()
        self.assertIn(self.admin, approvers)
        self.assertIn(self.pure_admin, approvers)
        self.assertIn(self.env.ref('base.user_admin'), approvers)
        self.assertNotIn(self.env.ref('base.user_root'), approvers)
        self.assertNotIn(self.sysadmin, approvers)
        self.assertNotIn(self.approver, approvers)
        self.assertFalse(approvers.filtered('share'))
        self.pure_admin.active = False
        self.assertNotIn(self.pure_admin, group._approvers())   # archived users approve nothing

    def test_strictest_approval_and_approver_union(self):
        user = new_test_user(self.env, login='gs_strict', groups='base.group_user')
        self.make_group('GS Free', 'all', ['res.partner', 'res.country'], users=user)
        self.make_group('GS Strict', 'all', ['res.partner'], users=user, approval_required=True,
                        approver_ids=[(6, 0, self.approver.ids)])
        policy = self.Groups._build_policy(user)
        self.assertTrue(policy.needs_approval('res.partner'))
        self.assertFalse(policy.needs_approval('res.country'))   # only groups listing the model count
        self.assertEqual(policy.models['res.partner'].approver_ids, set(self.approver.ids))

    # ------------------------------------------------------------------
    # Duplicate, buttons
    # ------------------------------------------------------------------
    def test_duplicate_group(self):
        app = self.env['mcp.oauth.app'].create({'name': 'GS Copy app', 'match_type': 'redirect',
                                                'match_value': 'https://gscopy.example', 'state': 'approved'})
        original = self.make_group('GS Original', 'all', ['res.partner', 'res.country'], users=self.other,
                                   hidden={'res.partner': ['email']}, approval_required=True,
                                   approver_ids=[(6, 0, self.approver.ids)], app_ids=[(6, 0, app.ids)],
                                   example_key='gs_example')
        self._line(original, 'res.partner').perm_update = True
        copy = original.copy()
        self.assertNotEqual(copy, original)
        self.assertFalse(copy.example_key)
        self.assertEqual(copy.data_scope, 'all')
        self.assertEqual(sorted(copy.model_line_ids.mapped('model')), ['res.country', 'res.partner'])
        self.assertNotEqual(copy.model_line_ids, original.model_line_ids)
        self.assertEqual(self._line(copy, 'res.partner').hidden_field_ids.mapped('name'), ['email'])
        self.assertTrue(self._line(copy, 'res.partner').perm_update)
        self.assertEqual((copy.tool_ids, copy.app_ids, copy.approver_ids, copy.approval_required),
                         (original.tool_ids, original.app_ids, original.approver_ids, True))
        # The copy is independent of the original.
        self._line(copy, 'res.partner').write({'perm_create': True, 'hidden_field_ids': [(5, 0, 0)]})
        self.assertFalse(self._line(original, 'res.partner').perm_create)
        self.assertEqual(self._line(original, 'res.partner').hidden_field_ids.mapped('name'), ['email'])
        # Members of the copy keep the menus when the original is deleted.
        if copy.user_ids:
            original.unlink()
            self.assertTrue(self._has_menu_group(self.other))

    def test_action_add_app_models(self):
        group = self.make_group('GS Wizard action', 'all', [])
        action = group.action_add_app_models()
        self.assertEqual((action['res_model'], action['target'], action['type']),
                         ('mcp.add.app.models', 'new', 'ir.actions.act_window'))
        self.assertEqual(action['context'], {'default_group_id': group.id})

    # ==================================================================
    # Model Settings
    # ==================================================================
    def test_model_config_created_with_line(self):
        Config = self.env['mcp.model.config']
        Config.search([('model', '=', 'res.partner.bank')]).unlink()
        self.make_group('GS Bank', 'all', ['res.partner.bank'])
        config = Config.search([('model', '=', 'res.partner.bank')])
        self.assertEqual(len(config), 1)
        self.assertFalse(config.owner_path)
        self.assertEqual(config.display_name, config.model_id.display_name)
        # A second group does not create a second setting.
        self.make_group('GS Bank 2', 'all', ['res.partner.bank'])
        self.assertEqual(Config.search_count([('model', '=', 'res.partner.bank')]), 1)

    def test_model_config_keeps_admin_choice(self):
        Config = self.env['mcp.model.config']
        config = Config._get_or_create('res.partner')
        config.owner_path = 'parent_id.user_id'
        self.assertEqual(Config._get_or_create('res.partner'), config)
        self.make_group('GS Keep', 'own', ['res.partner'])
        self.assertEqual(config.owner_path, 'parent_id.user_id')

    def test_model_config_validation(self):
        config = self.env['mcp.model.config']._get_or_create('res.partner')
        for bad in ('no_such_field', 'name', 'country_id', 'user_id.no_such', 'user_id.login', 'parent_id..user_id'):
            with self.subTest(path=bad), self.assertRaises(ValidationError):
                config.owner_path = bad
        for good in ('user_id', 'parent_id.user_id', 'create_uid', False):
            with self.subTest(path=good):
                config.owner_path = good
                self.assertEqual(config.owner_path, good)

    def test_model_config_unique(self):
        config = self.env['mcp.model.config']._get_or_create('res.partner')
        with self.assertRaises(IntegrityError), mute_logger('odoo.sql_db'):
            self.env['mcp.model.config'].create({'model_id': config.model_id.id})
            self.env.flush_all()

    def test_model_config_defaults_base(self):
        Config = self.env['mcp.model.config']
        self.assertEqual(Config._default_values('res.partner'), {'owner_path': 'user_id'})
        self.assertEqual(Config._default_values('res.country'), {})

    def _check_defaults(self, models):
        self._need(*models)
        Config = self.env['mcp.model.config']
        for model in models:
            with self.subTest(model=model):
                # The departments add-on may add its own key (department_path): check ours.
                self.assertEqual(Config._default_values(model).get('owner_path'), DEFAULT_OWNER_PATHS[model])
                Config.search([('model', '=', model)]).unlink()
                self.assertEqual(Config._get_or_create(model).owner_path, DEFAULT_OWNER_PATHS[model])

    def test_model_config_defaults_sale(self):
        self._check_defaults(['sale.order', 'sale.order.line'])

    def test_model_config_defaults_purchase(self):
        self._check_defaults(['purchase.order', 'purchase.order.line'])

    def test_model_config_defaults_stock(self):
        self._check_defaults(['stock.picking', 'stock.move'])

    def test_model_config_defaults_account(self):
        self._check_defaults(['account.move', 'account.move.line'])

    def test_model_config_defaults_crm(self):
        self._check_defaults(['crm.lead'])

    def test_model_config_default_that_does_not_resolve_is_skipped(self):
        Config = self.env['mcp.model.config']
        DEFAULT_OWNER_PATHS['res.country'] = 'no_such_field'
        try:
            self.assertEqual(Config._default_values('res.country'), {})
        finally:
            del DEFAULT_OWNER_PATHS['res.country']

    # ==================================================================
    # Add app models wizard
    # ==================================================================
    def _module(self, name):
        module = self.env['ir.module.module'].search([('name', '=', name), ('state', '=', 'installed')])
        if not module:
            self.skipTest('%s not installed' % name)
        return module

    def _wizard(self, group, app=None):
        action = group.with_user(self.admin).action_add_app_models()
        form = Form(self.env['mcp.add.app.models'].with_user(self.admin).with_context(action['context']))
        if app:
            form.app_id = app
        return form

    def test_wizard_clearing_the_app(self):
        group = self.make_group('GS Wiz clear', 'all', ['sale.order'] if 'sale.order' in self.env else [])
        form = self._wizard(group, self._module('sale'))
        self.assertTrue(form.model_ids)
        form.app_id = self.env['ir.module.module']
        self.assertFalse(form.model_ids)
        self.assertEqual(form.already_count, 0)

    def test_wizard_app_without_models_warns(self):
        group = self.make_group('GS Wiz warn', 'all', [])
        wizard = self.env['mcp.add.app.models'].new({'group_id': group.id,
                                                     'app_id': self._module('base_setup').id})
        result = wizard._onchange_app_id()
        self.assertIn('warning', result)
        self.assertFalse(wizard.model_ids)
        self.assertEqual(wizard.already_count, 0)

    def test_wizard_nothing_new_refused(self):
        self._need('sale.order')
        group = self.make_group('GS Wiz none', 'all', ['sale.order'])
        wizard = self.env['mcp.add.app.models'].create({
            'group_id': group.id, 'app_id': self._module('sale').id,
            'model_ids': [(6, 0, self._model('sale.order').ids)]})
        with self.assertRaises(UserError):
            wizard.action_add()
        wizard.model_ids = False
        with self.assertRaises(UserError):
            wizard.action_add()
        self.assertEqual(group.model_line_ids.mapped('model'), ['sale.order'])

    def test_wizard_never_duplicates_a_line(self):
        self._need('sale.order', 'sale.order.line')
        group = self.make_group('GS Wiz dup', 'all', ['sale.order'])
        wizard = self.env['mcp.add.app.models'].create({
            'group_id': group.id, 'app_id': self._module('sale').id,
            'model_ids': [(6, 0, (self._model('sale.order') | self._model('sale.order.line')).ids)]})
        self.assertEqual(wizard.action_add(), {'type': 'ir.actions.act_window_close'})
        self.assertEqual(sorted(group.model_line_ids.mapped('model')), ['sale.order', 'sale.order.line'])

    def test_wizard_stock_and_purchase(self):
        for app, prefix, wanted, never in (
                ('stock', 'stock.', 'stock.picking', {'product.product', 'product.template', 'res.partner'}),
                ('purchase', 'purchase.', 'purchase.order', {'account.move', 'res.partner', 'stock.picking'})):
            with self.subTest(app=app):
                group = self.make_group('GS Wiz %s' % app, 'own', [])
                form = self._wizard(group, self._module(app))
                offered = set(self.env['ir.model'].browse([r.id for r in form.model_ids]).mapped('model'))
                self.assertIn(wanted, offered)
                self.assertTrue(all(m.startswith(prefix) for m in offered), offered)
                self.assertFalse(offered & never)
                self.assertFalse([m for m in offered if m.endswith(('.report', '.mixin'))])
                form.save().action_add()
                line = self._line(group, wanted)
                self.assertEqual((line.perm_create, line.perm_update, line.perm_note), (False, False, False))
                self.assertEqual(line.owner_path, DEFAULT_OWNER_PATHS.get(wanted) or False)

    def test_wizard_default_prefix(self):
        """An app missing from APP_PREFIXES offers the models named after it."""
        found = self.env['mcp.add.app.models']._app_models(self._module('product'))
        self.assertIn('product.template', found.mapped('model'))
        self.assertTrue(all(m.startswith('product.') for m in found.mapped('model')))
        self.assertFalse(found.filtered('transient'))

    def test_wizard_offers_only_installed_apps(self):
        apps = self.env['mcp.add.app.models'].new({}).available_app_ids
        if not apps:
            self.skipTest('no business app installed in this database')
        self.assertEqual(set(apps.mapped('state')), {'installed'})
        self.assertFalse({'base', 'web', 'mail', 'mcp_access_server'} & set(apps.mapped('name')))
        # Every module offered has models of its own to add (or is an Odoo app).
        Wizard = self.env['mcp.add.app.models']
        self.assertTrue(all(app.application or Wizard._app_models(app) for app in apps))

    # ==================================================================
    # Example groups
    # ==================================================================
    def _examples(self):
        return self.Groups.with_context(active_test=False).search([('example_key', '!=', False)])

    def _snapshot(self):
        return {g.example_key: (g.active, g.data_scope, tuple(sorted(g.tool_ids.ids)), tuple(sorted(
            (l.model, l.perm_create, l.perm_update, l.perm_note, tuple(sorted(l.hidden_field_ids.ids)))
            for l in g.model_line_ids))) for g in self._examples()}

    def test_example_groups_twice_no_duplicates(self):
        self.Groups._create_example_groups()
        before = self._snapshot()
        action = self.Groups.action_create_example_groups()
        self.assertEqual(action['res_model'], 'mcp.access.group')
        self.Groups.action_create_example_groups()
        examples = self._examples()
        self.assertEqual(sorted(examples.mapped('example_key')),
                         ['accounts', 'management', 'purchase', 'sales', 'warehouse'])
        self.assertEqual(self._snapshot(), before)
        self.assertFalse(examples.user_ids)

    def test_example_groups_server_action_admins_only(self):
        action = self.env.ref('mcp_access_server.action_mcp_create_example_groups')
        self.assertEqual(action.groups_id, self.mcp_admin_group)
        self.assertEqual(action.binding_model_id.model, 'mcp.access.group')

    def test_example_groups_never_widen_admin_choices(self):
        """Security: running "Create example groups" again keeps what an admin narrowed."""
        self.Groups._create_example_groups()
        sales = self._examples().filtered(lambda g: g.example_key == 'sales')
        warehouse = self._examples().filtered(lambda g: g.example_key == 'warehouse')
        management = self._examples().filtered(lambda g: g.example_key == 'management')
        sales.user_ids = [(4, self.other.id)]
        # The admin narrows the groups.
        sales.tool_ids = [(3, self.env.ref('mcp_access_server.tool_create_record').id)]
        sales.model_line_ids.write({'perm_create': False})
        removed = self._line(sales, 'res.partner')
        removed.unlink()
        management.data_scope = 'own'
        warehouse.active = False
        before = self._snapshot()
        self.Groups.action_create_example_groups()
        self.assertEqual(self._snapshot(), before)
        self.assertFalse(self._line(sales, 'res.partner'), 'a model the admin removed came back')
        self.assertFalse(self.Groups._build_policy(self.other).allows_model('res.partner'))
        self.assertFalse(warehouse.active)

    def test_deleted_example_group_is_created_again(self):
        self.Groups._create_example_groups()
        self._examples().filtered(lambda g: g.example_key == 'management').unlink()
        self.Groups.action_create_example_groups()
        management = self._examples().filtered(lambda g: g.example_key == 'management')
        self.assertEqual(len(management), 1)
        self.assertEqual(management.data_scope, 'all')
        self.assertFalse(management.user_ids)

    def test_example_warehouse_hides_prices(self):
        self._need('stock.quant', 'stock.move')
        self.Groups._create_example_groups()
        warehouse = self._examples().filtered(lambda g: g.example_key == 'warehouse')
        self.assertIn('list_price', self._line(warehouse, 'product.template').hidden_field_ids.mapped('name'))
        self.assertIn('standard_price', self._line(warehouse, 'product.product').hidden_field_ids.mapped('name'))
        self.assertIn('price_unit', self._line(warehouse, 'stock.move').hidden_field_ids.mapped('name'))

    # ==================================================================
    # Pending changes: creation, name, link, values
    # ==================================================================
    def test_change_name_link_and_fields(self):
        self.env['ir.config_parameter'].set_param('web.base.url', 'https://gs.example/')
        change, data = self._ask(self.requester, 'update_record', model='res.partner', id=self.req_partner.id,
                                 values={'phone': '101'})
        self.assertRegex(change.name, r'^MCP/\d{5}$')
        second = self._update(self.requester, self.req_partner, phone='102')
        self.assertEqual(int(second.name[4:]), int(change.name[4:]) + 1)
        link = 'https://gs.example/odoo/action-mcp_access_server.action_mcp_pending_change/%s' % change.id
        self.assertEqual(change._link(), link)
        self.assertEqual(data['link'], link)
        self.assertTrue(self.env.ref('mcp_access_server.action_mcp_pending_change'))
        self.assertEqual(data['state'], 'pending')
        self.assertIn('you to confirm it', data['message'])
        self.assertEqual((change.user_id, change.operation, change.model, change.res_id, change.app_name),
                         (self.requester, 'update', 'res.partner', self.req_partner.id, 'GS test app'))
        self.assertEqual(change.model_description, self._model('res.partner').name)
        self.assertEqual(change.state, 'pending')
        self.assertFalse(change.approval_required or change.approver_ids or change.decided_by_id)
        self.assertAlmostEqual(change.expires_at, fields.Datetime.now() + timedelta(hours=24),
                               delta=timedelta(minutes=5))
        self.assertEqual(self.Change.default_get(['name', 'state']), {'name': '/', 'state': 'pending'})
        self.assertEqual(self.req_partner.phone, '100')

    def test_change_expiry_setting(self):
        self.env['mcp.config'].set_setting('pending_expiry_hours', 3)
        change = self._update(self.requester, self.req_partner, phone='103')
        self.assertAlmostEqual(change.expires_at, fields.Datetime.now() + timedelta(hours=3),
                               delta=timedelta(minutes=5))

    def test_change_display_update(self):
        change = self._update(self.requester, self.req_partner, phone='104')
        diff = str(change.with_user(self.requester).diff_html)
        self.assertIn('Old value', diff)
        self.assertIn('New value', diff)
        self.assertIn('<td>100</td>', diff)
        self.assertIn('<td>104</td>', diff)
        self.assertIn(self.env['res.partner']._fields['phone'].string, diff)
        self.assertEqual(change.with_user(self.requester).record_name, 'GS Requester Ltd')
        change.with_user(self.requester).action_confirm()
        self.assertEqual(change.state, 'applied')
        diff = str(change.with_user(self.requester).diff_html)   # now from the applied values
        self.assertIn('<td>100</td>', diff)
        self.assertIn('<td>104</td>', diff)
        self.assertTrue(change.applied_old_json and change.applied_new_json)

    def test_change_display_create(self):
        change, data = self._ask(self.requester, 'create_record', model='res.partner',
                                 values={'name': 'GS New Co', 'country_id': self.env.ref('base.be').id})
        self.assertEqual(change.res_id, 0)
        self.assertFalse(change.record_name)
        diff = str(change.with_user(self.requester).diff_html)
        self.assertNotIn('Old value', diff)
        self.assertIn('GS New Co', diff)
        self.assertIn('Belgium', diff)

    def test_change_display_note_is_escaped(self):
        change, data = self._ask(self.requester, 'post_note', model='res.partner', id=self.req_partner.id,
                                 body='Call <script>alert(1)</script> back')
        diff = str(change.with_user(self.requester).diff_html)
        self.assertIn('Internal note', diff)
        self.assertIn('Call', diff)
        self.assertNotIn('<script>', diff)

    def test_change_value_formatting(self):
        Partner = self.env['res.partner']
        category = self.env['res.partner.category'].create({'name': 'GS Tag'})
        change = self._update(self.requester, self.req_partner, phone='105')
        self.assertEqual(change._format_value(Partner, 'category_id', [category.id]), 'GS Tag')
        self.assertEqual(change._format_value(Partner, 'country_id', self.env.ref('base.be').id), 'Belgium')
        self.assertEqual(change._format_value(Partner, 'country_id', 999999999), '#999999999')
        self.assertEqual(change._format_value(None, 'x', 'plain'), 'plain')
        self.assertEqual(change._safe_name('no.such.model', 5), '#5')
        self.assertEqual(_show([7, 'Seven']), 'Seven')
        self.assertEqual(_show([7, False]), '#7')
        self.assertEqual(_show(False), '')
        self.assertEqual(_show(None), '')
        self.assertEqual(_show('<b>'), '&lt;b&gt;')
        self.assertEqual(change._field_label(Partner, 'phone'), Partner._fields['phone'].string)
        self.assertEqual(change._field_label(Partner, 'gone_field'), 'gone_field')

    def test_record_name_hidden_without_access(self):
        """The change shows only names the viewer may read in Odoo."""
        company_c = self.env['res.company'].create({'name': 'GS Company C'})
        secret = self.env['res.partner'].create({'name': 'GS Secret', 'company_id': company_c.id})
        change = self._update(self.requester, self.req_partner, phone='106')
        self.assertEqual(change.with_user(self.requester)._safe_name('res.partner', secret.id), '#%s' % secret.id)
        self.assertEqual(change.with_user(self.requester)._format_value(
            self.env['res.partner'], 'parent_id', secret.id), '#%s' % secret.id)

    # ------------------------------------------------------------------
    # Transitions
    # ------------------------------------------------------------------
    def test_pending_to_applied(self):
        change = self._update(self.requester, self.req_partner, phone='107')
        change.with_user(self.requester).action_confirm()
        self.assertEqual((change.state, change.decided_by_id, self.req_partner.phone),
                         ('applied', self.requester, '107'))
        self.assertTrue(change.decided_date)
        self.assertEqual(self.req_partner.write_uid, self.requester)
        log = self._last_log()
        self.assertEqual((log.result, log.rpc_method, log.user_id), ('ok', 'change/update', self.requester))
        self.assertIn('confirmed', log.reason)
        self.assertIn(change.name, log.reason)
        for method in ('action_confirm', 'action_approve', 'action_reject'):
            with self.subTest(method=method), self.assertRaises(AccessError):
                getattr(change.with_user(self.requester), method)()

    def test_pending_to_failed(self):
        change = self._update(self.requester, self.req_partner, phone='108')
        self.editors.user_ids = [(3, self.requester.id)]
        self.assertTrue(change.with_user(self.requester).action_confirm() is True)
        self.assertEqual(change.state, 'failed')
        self.assertIn('no longer has MCP access', change.error)
        self.assertEqual(change.decided_by_id, self.requester)
        self.assertEqual(self.req_partner.phone, '100')
        self.assertEqual(self._last_log().result, 'error')
        with self.assertRaises(AccessError):
            change.with_user(self.requester).action_confirm()

    def test_failed_when_requester_archived(self):
        change = self._update(self.requester, self.req_partner, phone='109')
        self.requester.active = False
        change._apply(decided_by=self.env.user)
        self.assertEqual(change.state, 'failed')
        self.assertIn('no longer active', change.error)

    def test_pending_to_rejected(self):
        change = self._update(self.requester, self.req_partner, phone='110')
        change.with_user(self.requester).action_reject()
        self.assertEqual((change.state, change.decided_by_id, self.req_partner.phone),
                         ('rejected', self.requester, '100'))
        self.assertIn('rejected by', self._last_log().reason)
        with self.assertRaises(AccessError):
            change.with_user(self.requester).action_confirm()

    def test_pending_to_expired_by_cron(self):
        change = self._update(self.requester, self.req_partner, phone='111')
        fresh = self._update(self.requester, self.req_partner, phone='112')
        done = self._update(self.requester, self.req_partner, phone='113')
        done.with_user(self.requester).action_reject()
        self._expire(change)
        self._expire(done)
        self.Change._cron_expire()
        self.assertEqual((change.state, fresh.state, done.state), ('expired', 'pending', 'rejected'))
        self.assertFalse(change.decided_by_id)
        self.assertTrue(change.decided_date)
        self.assertEqual(self._last_log().result, 'refused')
        self.assertEqual(self.req_partner.phone, '100')
        cron = self.env.ref('mcp_access_server.ir_cron_mcp_expire_changes')
        self.assertEqual(cron.model_id.model, 'mcp.pending.change')
        self.assertIn('_cron_expire', cron.code)

    def test_expired_before_cron_cannot_be_used(self):
        change = self._update(self.requester, self.req_partner, phone='114')
        self._expire(change)
        as_requester = change.with_user(self.requester)
        self.assertEqual(change.state, 'pending')   # until the cron runs
        self.assertFalse(as_requester.can_confirm or as_requester.can_reject)
        for method in ('action_confirm', 'action_reject'):
            with self.subTest(method=method), self.assertRaises(AccessError):
                getattr(as_requester, method)()
        self.assertEqual(self.req_partner.phone, '100')

    def test_to_approve_to_applied(self):
        change, data = self._ask(self.asker, 'update_record', model='res.partner', id=self.ask_partner.id,
                                 values={'phone': '201'})
        self.assertEqual((change.state, change.approval_required, change.approver_ids),
                         ('to_approve', True, self.approver))
        self.assertIn('a manager to approve it', data['message'])
        change.with_user(self.approver).action_approve()
        self.assertEqual((change.state, change.decided_by_id, self.ask_partner.phone),
                         ('applied', self.approver, '201'))
        self.assertEqual(self.ask_partner.write_uid, self.asker)
        self.assertIn('approved', self._last_log().reason)

    def test_to_approve_to_rejected_by_approver_and_by_requester(self):
        change = self._update(self.asker, self.ask_partner, phone='202')
        change.with_user(self.approver).action_reject()
        self.assertEqual((change.state, change.decided_by_id), ('rejected', self.approver))
        withdrawn = self._update(self.asker, self.ask_partner, phone='203')
        withdrawn.with_user(self.asker).action_reject()
        self.assertEqual((withdrawn.state, withdrawn.decided_by_id), ('rejected', self.asker))
        self.assertEqual(self.ask_partner.phone, '200')

    def test_to_approve_to_failed_and_expired(self):
        failing = self._update(self.asker, self.ask_partner, phone='204')
        expiring = self._update(self.asker, self.ask_partner, phone='205')
        self.ask_partner.phone = '299'   # record changed after asking
        failing.with_user(self.approver).action_approve()
        self.assertEqual(failing.state, 'failed')
        self.assertIn('changed after', failing.error)
        self.assertFalse(failing.activity_ids)
        self._expire(expiring)
        with self.assertRaises(AccessError):
            expiring.with_user(self.approver).action_approve()
        self.Change._cron_expire()
        self.assertEqual(expiring.state, 'expired')
        self.assertFalse(expiring.activity_ids)
        self.assertEqual(self.ask_partner.phone, '299')

    def test_approval_needs_an_approver_other_than_the_requester(self):
        self.approvals.approver_ids = [(6, 0, (self.asker | self.approver).ids)]
        change = self._update(self.asker, self.ask_partner, phone='206')
        self.assertEqual(change.approver_ids, self.approver)
        self.approvals.approver_ids = [(6, 0, self.asker.ids)]
        before = self.Change.sudo().search_count([])
        with self.assertRaises(ToolError):
            self._update(self.asker, self.ask_partner, phone='207')
        self.assertEqual(self.Change.sudo().search_count([]), before)

    def test_policy_now_needs_approval_fails(self):
        change = self._update(self.requester, self.req_partner, phone='115')
        self.editors.approval_required = True
        change.with_user(self.requester).action_confirm()
        self.assertEqual(change.state, 'failed')
        self.assertIn('now needs a manager approval', change.error)

    def test_tool_removed_fails(self):
        change, data = self._ask(self.requester, 'post_note', model='res.partner', id=self.req_partner.id,
                                 body='GS note')
        self.editors.tool_ids = [(3, self.env.ref('mcp_access_server.tool_post_note').id)]
        change.with_user(self.requester).action_confirm()
        self.assertEqual(change.state, 'failed')
        self.assertIn('post_note', change.error)

    # ------------------------------------------------------------------
    # Buttons and permissions per user
    # ------------------------------------------------------------------
    def test_buttons_on_pending_change(self):
        change = self._update(self.requester, self.req_partner, phone='116')
        flags = lambda user: tuple(change.with_user(user)[f] for f in ('can_confirm', 'can_approve', 'can_reject'))
        self.assertEqual(flags(self.requester), (True, False, True))
        for user in (self.admin, self.pure_admin):
            with self.subTest(user=user.login):
                self.assertEqual(flags(user), (False, False, False))
        for user in (self.other, self.approver, self.admin, self.pure_admin, self.sysadmin):
            for method in ('action_confirm', 'action_approve', 'action_reject'):
                with self.subTest(user=user.login, method=method), self.assertRaises(AccessError):
                    getattr(change.with_user(user), method)()
        # Not even the superuser confirms in someone's place.
        with self.assertRaises(AccessError):
            change.sudo().action_confirm()
        with self.assertRaises(AccessError):
            change.with_user(self.requester).action_approve()
        self.assertEqual((change.state, self.req_partner.phone), ('pending', '100'))

    def test_buttons_on_change_to_approve(self):
        change = self._update(self.asker, self.ask_partner, phone='208')
        flags = lambda user: tuple(change.with_user(user)[f] for f in ('can_confirm', 'can_approve', 'can_reject'))
        self.assertEqual(flags(self.asker), (False, False, True))
        self.assertEqual(flags(self.approver), (False, True, True))
        self.assertEqual(flags(self.admin), (False, False, False))
        for user, method in ((self.asker, 'action_confirm'), (self.asker, 'action_approve'),
                             (self.approver, 'action_confirm'), (self.other, 'action_approve'),
                             (self.other, 'action_reject'), (self.admin, 'action_approve'),
                             (self.admin, 'action_reject'), (self.requester, 'action_approve')):
            with self.subTest(user=user.login, method=method), self.assertRaises(AccessError):
                getattr(change.with_user(user), method)()
        with self.assertRaises(AccessError):
            change.sudo().action_approve()
        self.assertEqual((change.state, self.ask_partner.phone), ('to_approve', '200'))
        change.with_user(self.approver).action_approve()
        self.assertEqual(change.state, 'applied')
        self.assertEqual(flags(self.approver), (False, False, False))

    def test_default_approver_admin_can_approve(self):
        self.approvals.approver_ids = [(5, 0, 0)]
        change = self._update(self.asker, self.ask_partner, phone='209')
        self.assertIn(self.admin, change.approver_ids)
        self.assertIn(self.pure_admin, change.approver_ids)
        self.assertTrue(change.with_user(self.pure_admin).can_approve)
        change.with_user(self.pure_admin).action_approve()
        self.assertEqual((change.state, self.ask_partner.phone), ('applied', '209'))

    def test_admin_requester_cannot_approve_own_change(self):
        self.approvals.write({'approver_ids': [(5, 0, 0)], 'user_ids': [(4, self.admin.id)]})
        partner = self.env['res.partner'].create({'name': 'GS Admin Ltd', 'phone': '300'})
        change = self._update(self.admin, partner, phone='301')
        self.assertNotIn(self.admin, change.approver_ids)
        with self.assertRaises(AccessError):
            change.with_user(self.admin).action_approve()

    def test_change_cannot_be_edited_created_or_deleted(self):
        change = self._update(self.requester, self.req_partner, phone='117')
        for user in (self.requester, self.admin):
            with self.subTest(user=user.login):
                with self.assertRaises(UserError):   # AccessError is a UserError too
                    change.with_user(user).write({'state': 'applied'})
                with self.assertRaises(UserError):
                    change.with_user(user).unlink()
                with self.assertRaises(AccessError):
                    self.Change.with_user(user).create({'user_id': user.id, 'operation': 'note',
                                                        'model': 'res.partner'})
        with self.assertRaises(UserError):
            change.sudo().write({'values_json': '{"phone": "000"}'})
        with self.assertRaises(UserError):
            change.sudo().unlink()
        self.assertEqual(change.state, 'pending')

    # ------------------------------------------------------------------
    # Activities and chatter
    # ------------------------------------------------------------------
    def _activities(self, change):
        return self.env['mail.activity'].sudo().search([('res_model', '=', 'mcp.pending.change'),
                                                        ('res_id', '=', change.id)])

    def test_activities_for_approvers(self):
        approver_2 = new_test_user(self.env, login='gs_approver2', groups='base.group_user')
        self.approvals.approver_ids = [(4, approver_2.id)]
        change = self._update(self.asker, self.ask_partner, phone='210')
        activities = self._activities(change)
        self.assertEqual(activities.user_id, self.approver | approver_2)
        self.assertEqual(set(activities.mapped('activity_type_id')), {self.env.ref('mail.mail_activity_data_todo')})
        self.assertTrue(all(change.name in a.summary for a in activities))
        self.assertEqual(activities[0].date_deadline, fields.Date.context_today(change))
        mine = self.env['mail.activity'].with_user(self.approver).search(
            [('res_model', '=', 'mcp.pending.change'), ('user_id', '=', self.approver.id)])
        self.assertIn(change.id, mine.mapped('res_id'))
        change.with_user(approver_2).action_approve()
        self.assertFalse(self._activities(change))

    def test_activities_removed_on_reject_and_expiry(self):
        rejected = self._update(self.asker, self.ask_partner, phone='211')
        expired = self._update(self.asker, self.ask_partner, phone='212')
        self.assertTrue(self._activities(rejected) and self._activities(expired))
        rejected.with_user(self.asker).action_reject()
        self.assertFalse(self._activities(rejected))
        self._expire(expired)
        self.Change._cron_expire()
        self.assertFalse(self._activities(expired))

    def test_no_activity_without_approval(self):
        change = self._update(self.requester, self.req_partner, phone='118')
        self.assertFalse(self._activities(change))

    def test_chatter_tracks_the_state(self):
        change = self._update(self.requester, self.req_partner, phone='119')
        self.assertFalse(change.message_ids)   # created without a log message
        change.with_user(self.requester).action_confirm()
        self.env.flush_all()
        self.env.cr.precommit.run()
        tracking = change.message_ids.tracking_value_ids.filtered(lambda t: t.field_id.name == 'state')
        self.assertEqual(len(tracking), 1)
        self.assertEqual(tracking.new_value_char, 'Applied')

    def test_chatter_posting(self):
        change = self._update(self.asker, self.ask_partner, phone='213')
        change.with_user(self.approver).message_post(body='Looks fine', message_type='comment')
        change.with_user(self.asker).message_post(body='Thanks', message_type='comment')
        self.assertEqual(change.state, 'to_approve')
        with self.assertRaises(AccessError):
            change.with_user(self.other).message_post(body='Hello', message_type='comment')

    # ------------------------------------------------------------------
    # Record rules
    # ------------------------------------------------------------------
    def test_record_rules(self):
        mine = self._update(self.requester, self.req_partner, phone='120')
        to_approve = self._update(self.asker, self.ask_partner, phone='214')
        both = mine | to_approve

        def visible(user):
            return self.Change.with_user(user).search([('id', 'in', both.ids)])

        self.assertEqual(visible(self.requester), mine)
        self.assertEqual(visible(self.asker), to_approve)
        self.assertEqual(visible(self.approver), to_approve)
        self.assertEqual(visible(self.admin), both)
        self.assertEqual(visible(self.pure_admin), both)
        self.assertFalse(visible(self.other))
        self.assertFalse(visible(self.sysadmin))   # Settings admins are not MCP admins
        self.assertFalse(visible(self.member))
        with self.assertRaises(AccessError):
            mine.with_user(self.other).read(['state'])
        with self.assertRaises(AccessError):
            to_approve.with_user(self.requester).read(['values_json'])
        mine.with_user(self.admin).read(['state', 'diff_html'])
        # Leaving the approvers does not keep the change visible.
        to_approve._set({'approver_ids': [(5, 0, 0)]})
        self.assertFalse(visible(self.approver))

    def test_portal_user_sees_no_change(self):
        self._update(self.requester, self.req_partner, phone='121')
        with self.assertRaises(AccessError):
            self.Change.with_user(self.portal).search([])

    # ==================================================================
    # Access rights (ir.model.access.csv and mcp_security.xml)
    # ==================================================================
    def test_acl_matrix(self):
        users = {'internal': self.other, 'mcp_user': self.member, 'admin': self.pure_admin,
                 'system': self.sysadmin}
        for model, grants in ACL.items():
            for role, user in users.items():
                allowed = set(''.join(grants.get(r, '') for r in ROLE_IMPLIES[role]))
                for letter, operation in OPERATIONS.items():
                    with self.subTest(model=model, role=role, operation=operation):
                        self.assertEqual(self.env[model].with_user(user).check_access_rights(operation, raise_exception=False), letter in allowed)

    def test_every_mcp_model_is_covered(self):
        # Models of this module only (the departments add-on has its own access file).
        models_ = {name for name, cls in self.env.registry.items()
                   if name.startswith('mcp.') and not cls._abstract and cls._original_module == 'mcp_access_server'}
        self.assertEqual(models_, set(ACL))

    def test_no_access_rule_for_other_groups(self):
        allowed = self.env.ref('base.group_user') | self.mcp_user_group | self.mcp_admin_group
        rules = self.env['ir.model.access'].search([('model_id.model', '=like', 'mcp.%')])
        self.assertTrue(rules)
        self.assertFalse(rules.filtered(lambda r: not r.group_id), 'a rule without group gives access to all')
        self.assertFalse(rules.filtered(lambda r: r.group_id not in allowed))

    def test_non_admins_cannot_read_groups_or_logs(self):
        for user in (self.other, self.member, self.sysadmin, self.requester):
            for model in ('mcp.access.group', 'mcp.access.group.model', 'mcp.model.config',
                          'mcp.request.log', 'mcp.oauth.app', 'mcp.tool'):
                with self.subTest(user=user.login, model=model), self.assertRaises(AccessError):
                    self.env[model].with_user(user).search([])
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.editors.with_user(user).write({'data_scope': 'all'})
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.editors.model_line_ids.with_user(user).write({'perm_create': True})

    def test_admin_manages_groups(self):
        group = self.Groups.with_user(self.pure_admin).create({'name': 'GS By admin', 'user_ids': [(4, self.other.id)]})
        self.assertTrue(self._has_menu_group(self.other))
        group.write({'data_scope': 'all'})
        group.unlink()
        self.assertFalse(self._has_menu_group(self.other))

    def test_security_groups(self):
        self.assertIn(self.env.ref('base.group_user'), self.mcp_user_group.implied_ids)
        self.assertIn(self.mcp_user_group, self.mcp_admin_group.implied_ids)
        self.assertIn(self.env.ref('base.user_admin'), self.mcp_admin_group.users)
        self.assertFalse(self.sysadmin.has_group('mcp_access_server.group_mcp_admin'))

    def test_menus_per_role(self):
        Menu = self.env['ir.ui.menu']
        ref = lambda xmlid: self.env.ref('mcp_access_server.%s' % xmlid).id
        admin_sections = [ref(x) for x in ('menu_mcp_admin', 'menu_mcp_connections', 'menu_mcp_activity')]
        for user, root, sections in ((self.other, False, False), (self.member, None, False),
                                     (self.pure_admin, True, True), (self.sysadmin, False, False)):
            visible = Menu.with_user(user)._visible_menu_ids()
            with self.subTest(user=user.login):
                if root is not None:
                    self.assertEqual(ref('menu_mcp_root') in visible, root)
                for menu in admin_sections:
                    self.assertEqual(menu in visible, sections)

    # ==================================================================
    # Views and forms
    # ==================================================================
    def test_views_load(self):
        for model, user in (('mcp.access.group', self.admin), ('mcp.model.config', self.admin),
                            ('mcp.pending.change', self.requester), ('mcp.pending.change', self.admin)):
            with self.subTest(model=model, user=user.login):
                views = self.env[model].with_user(user).get_views([(False, 'list'), (False, 'form'),
                                                                     (False, 'search')])
                self.assertTrue(views['views']['form']['arch'])

    def test_access_group_form(self):
        Partner = self._model('res.partner')
        email = self.env['ir.model.fields']._get('res.partner', 'email')
        form = Form(self.Groups.with_user(self.admin))
        form.name = 'GS Form group'
        self.assertEqual(form.data_scope, 'own')
        self.assertEqual(sorted(t.name for t in form.tool_ids), sorted(READ_TOOLS))
        with form.model_line_ids.new() as line:
            line.model_id = Partner
            self.assertTrue(line.perm_read)
            self.assertEqual(line.owner_path, 'user_id')
            line.hidden_field_ids.add(email)
            line.perm_update = True
            line.perm_note = True
        with form.model_line_ids.new() as line:
            line.model_id = self._model('res.country')
            self.assertFalse(line.owner_path)
        self.assertEqual(len(form.model_line_ids), 2)
        form.approval_required = True
        form.approver_ids.add(self.approver)
        form.user_ids.add(self.other)
        group = form.save()
        self.assertTrue(self._has_menu_group(self.other))
        line = self._line(group, 'res.partner')
        self.assertEqual((line.perm_create, line.perm_update, line.perm_note), (False, True, True))
        self.assertEqual(line.hidden_field_ids, email)
        self.assertEqual(group.approver_ids, self.approver)
        # Edit: remove the country line and archive.
        form = Form(group.with_user(self.admin))
        form.model_line_ids.remove(index=[l.model for l in group.model_line_ids].index('res.country'))
        form.data_scope = 'all'
        form.save()
        self.assertEqual(group.model_line_ids.mapped('model'), ['res.partner'])
        self.assertEqual(group.data_scope, 'all')

    def test_access_group_form_as_mcp_admin_without_access_rights(self):
        """An MCP administrator without Odoo's Access Rights can still edit a group's models."""
        form = Form(self.Groups.with_user(self.pure_admin))
        form.name = 'GS Pure admin form'
        with form.model_line_ids.new() as line:
            line.model_id = self._model('res.partner')
            line.hidden_field_ids.add(self.env['ir.model.fields']._get('res.partner', 'email'))
            line.perm_update = True
        group = form.save()
        self.assertEqual(group.sudo().model_line_ids.hidden_field_ids.mapped('name'), ['email'])
        Form(group.with_user(self.pure_admin))   # and reopen it

    def test_access_group_form_refuses_note_without_chatter(self):
        form = Form(self.Groups.with_user(self.admin))
        form.name = 'GS Form bad'
        with form.model_line_ids.new() as line:
            line.model_id = self._model('res.country')
            line.perm_note = True
        with self.assertRaises(ValidationError):
            form.save()

    def test_pending_change_form(self):
        change = self._update(self.asker, self.ask_partner, phone='215')
        for user, flags in ((self.approver, (False, True, True)), (self.asker, (False, False, True)),
                            (self.admin, (False, False, False))):
            with self.subTest(user=user.login):
                form = Form(change.with_user(user))
                self.assertEqual(form.state, 'to_approve')
                self.assertEqual((form.can_confirm, form.can_approve, form.can_reject), flags)
                self.assertIn('215', str(form.diff_html))
                self.assertEqual(form.user_id, self.asker)
        change.with_user(self.approver).action_approve()
        form = Form(change.with_user(self.asker))
        self.assertEqual(form.state, 'applied')
        self.assertEqual(form.decided_by_id, self.approver)
