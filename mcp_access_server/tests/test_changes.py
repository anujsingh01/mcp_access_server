"""Stage 3 "done when": no test can change Odoo data without a confirmation or
an approval. The change tools only store a pending change; Confirm / Approve
checks it again and applies it as the user who asked."""
import json
from datetime import timedelta

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged

from .common import McpHttpCase

CHANGE_TOOLS = ['create_record', 'update_record', 'post_note']
READ_TOOLS = ['list_models', 'list_fields', 'search_records', 'read_record', 'count_records']


@tagged('post_install', '-at_install', 'mcp_access')
class TestChanges(McpHttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        groups = 'base.group_user,base.group_partner_manager'
        cls.writer = new_test_user(cls.env, login='ch_writer', groups=groups)
        cls.asker = new_test_user(cls.env, login='ch_asker', groups=groups)
        cls.approver = new_test_user(cls.env, login='ch_approver', groups=groups)
        cls.reader = new_test_user(cls.env, login='ch_reader', groups='base.group_user')
        cls.edit_group = cls.make_group(
            'Editors', 'own', ['res.partner', 'res.country'], users=cls.writer | cls.reader,
            hidden={'res.partner': ['ref']}, tools=READ_TOOLS + CHANGE_TOOLS)
        cls.partner_line = cls.edit_group.model_line_ids.filtered(lambda l: l.model == 'res.partner')
        cls.partner_line.write({'perm_create': True, 'perm_update': True, 'perm_note': True})
        cls.approval_group = cls.make_group(
            'Needs approval', 'own', ['res.partner'], users=cls.asker,
            tools=READ_TOOLS + CHANGE_TOOLS, approval_required=True, approver_ids=[(6, 0, cls.approver.ids)])
        cls.approval_group.model_line_ids.write({'perm_create': True, 'perm_update': True, 'perm_note': True})
        Partner = cls.env['res.partner']
        cls.mine = Partner.create({'name': 'Mine Ltd', 'phone': '111', 'user_id': cls.writer.id})
        cls.other = Partner.create({'name': 'Other Ltd', 'phone': '222', 'user_id': cls.approver.id})
        cls.askers = Partner.create({'name': 'Asker Ltd', 'phone': '333', 'user_id': cls.asker.id})

    def _tool(self, user, name, **arguments):
        return self.call_tool(self.make_key(user), name, arguments)

    def _change(self, result):
        self.assertFalse(result['isError'], result)
        data = result['structuredContent']
        change = self.env['mcp.pending.change'].sudo().search([('name', '=', data['pending_change'])])
        self.assertEqual(len(change), 1)
        self.assertIn('/odoo/action-mcp_access_server.action_mcp_pending_change/%s' % change.id, data['link'])
        self.assertIn('Nothing has been changed yet', data['message'])
        return change

    def _count_changes(self):
        return self.env['mcp.pending.change'].sudo().search_count([])

    # ------------------------------------------------------------------
    # Nothing is written by the tools
    # ------------------------------------------------------------------
    def test_create_waits_for_confirmation(self):
        change = self._change(self._tool(self.writer, 'create_record', model='res.partner',
                                         values={'name': 'AI Partner', 'phone': '999'}))
        Partner = self.env['res.partner'].with_context(active_test=False)
        self.assertFalse(Partner.search([('name', '=', 'AI Partner')]))
        self.assertEqual(change.state, 'pending')
        self.assertEqual(change.user_id, self.writer)
        self.assertIn('nothing written yet', self.last_log().reason)

        change.with_user(self.writer).action_confirm()
        self.assertEqual(change.state, 'applied')
        partner = Partner.search([('name', '=', 'AI Partner')])
        self.assertEqual(len(partner), 1)
        self.assertEqual(partner.create_uid, self.writer)
        self.assertEqual(partner.phone, '999')
        self.assertEqual(change.res_id, partner.id)
        log = self.last_log()
        self.assertEqual((log.rpc_method, log.result, log.user_id), ('change/create', 'ok', self.writer))
        self.assertEqual(json.loads(log.arguments)['new']['phone'], '999')
        # Applied once: a second confirm does nothing more.
        with self.assertRaises(AccessError):
            change.with_user(self.writer).action_confirm()

    def test_update_logs_old_and_new_values(self):
        change = self._change(self._tool(self.writer, 'update_record', model='res.partner', id=self.mine.id,
                                         values={'phone': '555'}))
        self.assertEqual(self.mine.phone, '111')
        self.assertEqual(json.loads(change.old_values_json)['phone'], '111')
        change.with_user(self.writer).action_confirm()
        self.assertEqual(change.state, 'applied')
        self.assertEqual(self.mine.phone, '555')
        self.assertEqual(self.mine.write_uid, self.writer)
        arguments = json.loads(self.last_log().arguments)
        self.assertEqual(arguments['old']['phone'], '111')
        self.assertEqual(arguments['new']['phone'], '555')
        self.assertIn('555', change.diff_html)

    def test_change_shows_names_not_ids(self):
        change = self._change(self._tool(self.writer, 'update_record', model='res.partner', id=self.mine.id,
                                         values={'country_id': self.env.ref('base.be').id}))
        diff = str(change.with_user(self.writer).diff_html)
        self.assertIn('Belgium', diff)
        self.assertNotIn('>%s<' % self.env.ref('base.be').id, diff)

    def test_note_is_posted_as_the_user(self):
        before = self.mine.message_ids
        change = self._change(self._tool(self.writer, 'post_note', model='res.partner', id=self.mine.id,
                                         body='Customer asked for a call <b>back</b>.'))
        self.assertEqual(change.with_user(self.writer).record_name, 'Mine Ltd')
        self.assertEqual(self.mine.message_ids, before)
        change.with_user(self.writer).action_confirm()
        note = self.mine.message_ids - before
        self.assertEqual(len(note), 1)
        self.assertEqual(note.author_id, self.writer.partner_id)
        self.assertEqual(note.subtype_id, self.env.ref('mail.mt_note'))
        self.assertIn('Customer asked for a call', note.body)
        self.assertNotIn('<b>', note.body)   # plain text: HTML is escaped

    def test_only_the_requester_confirms(self):
        change = self._change(self._tool(self.writer, 'update_record', model='res.partner', id=self.mine.id,
                                         values={'phone': '777'}))
        for user in (self.mcp_admin, self.approver):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                change.with_user(user).action_confirm()
        self.assertEqual(self.mine.phone, '111')
        # The record itself cannot be edited, not even with sudo.
        with self.assertRaises(UserError):
            change.sudo().write({'state': 'applied'})
        with self.assertRaises(UserError):
            change.sudo().unlink()
        with self.assertRaises(UserError):  # AccessError is a UserError too
            change.with_user(self.writer).write({'values_json': '{"phone": "000"}'})

    # ------------------------------------------------------------------
    # Approval
    # ------------------------------------------------------------------
    def test_approval_required(self):
        change = self._change(self._tool(self.asker, 'update_record', model='res.partner', id=self.askers.id,
                                         values={'phone': '444'}))
        self.assertEqual(change.state, 'to_approve')
        self.assertEqual(change.approver_ids, self.approver)
        self.assertEqual(change.activity_ids.user_id, self.approver)
        # The requester can neither confirm nor approve their own change.
        with self.assertRaises(AccessError):
            change.with_user(self.asker).action_confirm()
        with self.assertRaises(AccessError):
            change.with_user(self.asker).action_approve()
        with self.assertRaises(AccessError):
            change.with_user(self.writer).action_approve()
        self.assertEqual(self.askers.phone, '333')
        # The approver sees it and approves it; it is applied as the requester.
        self.assertIn(change, self.env['mcp.pending.change'].with_user(self.approver).search([]))
        change.with_user(self.approver).action_approve()
        self.assertEqual(change.state, 'applied')
        self.assertEqual(change.decided_by_id, self.approver)
        self.assertEqual(self.askers.phone, '444')
        self.assertEqual(self.askers.write_uid, self.asker)
        self.assertFalse(change.activity_ids)

    def test_strictest_approval_wins(self):
        self.approval_group.user_ids = [(4, self.writer.id)]
        change = self._change(self._tool(self.writer, 'update_record', model='res.partner', id=self.mine.id,
                                         values={'phone': '888'}))
        self.assertEqual(change.state, 'to_approve')
        with self.assertRaises(AccessError):
            change.with_user(self.writer).action_confirm()

    def test_default_approvers_are_mcp_admins(self):
        self.approval_group.approver_ids = [(5, 0, 0)]
        change = self._change(self._tool(self.asker, 'update_record', model='res.partner', id=self.askers.id,
                                         values={'phone': '444'}))
        self.assertIn(self.mcp_admin, change.approver_ids)
        self.assertNotIn(self.asker, change.approver_ids)

    def test_reject(self):
        change = self._change(self._tool(self.asker, 'update_record', model='res.partner', id=self.askers.id,
                                         values={'phone': '444'}))
        change.with_user(self.approver).action_reject()
        self.assertEqual(change.state, 'rejected')
        with self.assertRaises(AccessError):
            change.with_user(self.approver).action_approve()
        self.assertEqual(self.askers.phone, '333')
        # The requester may withdraw (reject) their own change too.
        own = self._change(self._tool(self.writer, 'update_record', model='res.partner', id=self.mine.id,
                                      values={'phone': '666'}))
        own.with_user(self.writer).action_reject()
        self.assertEqual((own.state, self.mine.phone), ('rejected', '111'))

    def test_expiry(self):
        self.env['mcp.config'].set_setting('pending_expiry_hours', 2)
        change = self._change(self._tool(self.writer, 'update_record', model='res.partner', id=self.mine.id,
                                         values={'phone': '123'}))
        self.assertAlmostEqual(change.expires_at, fields.Datetime.now() + timedelta(hours=2),
                               delta=timedelta(minutes=5))
        change._set({'expires_at': fields.Datetime.now() - timedelta(minutes=1)})
        change.invalidate_recordset()
        with self.assertRaises(AccessError):
            change.with_user(self.writer).action_confirm()
        self.env['mcp.pending.change']._cron_expire()
        self.assertEqual(change.state, 'expired')
        self.assertEqual(self.mine.phone, '111')
        self.assertEqual(self.last_log().result, 'refused')

    # ------------------------------------------------------------------
    # Refused requests create no pending change
    # ------------------------------------------------------------------
    def test_refused_requests(self):
        before = self._count_changes()
        cases = [
            ('hidden field', self.writer, 'update_record',
             {'model': 'res.partner', 'id': self.mine.id, 'values': {'ref': 'X'}}),
            ('hidden field on create', self.writer, 'create_record',
             {'model': 'res.partner', 'values': {'name': 'A', 'ref': 'X'}}),
            ('out of scope', self.writer, 'update_record',
             {'model': 'res.partner', 'id': self.other.id, 'values': {'phone': '1'}}),
            ('note out of scope', self.writer, 'post_note',
             {'model': 'res.partner', 'id': self.other.id, 'body': 'hi'}),
            ('state-like field', self.writer, 'update_record',
             {'model': 'res.partner', 'id': self.mine.id, 'values': {'active': False}}),
            ('company field', self.writer, 'update_record',
             {'model': 'res.partner', 'id': self.mine.id, 'values': {'company_id': False}}),
            ('no group permission', self.writer, 'create_record',
             {'model': 'res.country', 'values': {'name': 'Nowhere', 'code': 'QQ'}}),
            ('model not in group', self.writer, 'create_record',
             {'model': 'res.bank', 'values': {'name': 'Bank'}}),
            ('no Odoo create right', self.reader, 'create_record',
             {'model': 'res.partner', 'values': {'name': 'A'}}),
            ('link to a record out of scope', self.writer, 'update_record',
             {'model': 'res.partner', 'id': self.mine.id, 'values': {'parent_id': self.other.id}}),
            ('wrong type', self.writer, 'update_record',
             {'model': 'res.partner', 'id': self.mine.id, 'values': {'phone': 5}}),
            ('unknown field', self.writer, 'update_record',
             {'model': 'res.partner', 'id': self.mine.id, 'values': {'no_such_field': 1}}),
        ]
        for label, user, tool, arguments in cases:
            with self.subTest(case=label):
                result = self._tool(user, tool, **arguments)
                self.assertTrue(result['isError'], (label, result))
                self.assertEqual(self.last_log().result, 'refused')
        self.assertEqual(self._count_changes(), before)
        self.assertEqual((self.mine.phone, self.mine.ref, self.mine.active), ('111', False, True))

    def test_change_tools_hidden_without_the_tool(self):
        tools = [t['name'] for t in self.rpc('tools/list', token=self.make_key(self.mcp_user)).json()
                 ['result']['tools']]
        self.assertFalse(set(tools) & set(CHANGE_TOOLS))
        response = self.rpc('tools/call', {'name': 'create_record',
                                           'arguments': {'model': 'res.partner', 'values': {'name': 'A'}}},
                            token=self.make_key(self.mcp_user))
        self.assertIn('error', response.json())
        tools = [t['name'] for t in self.rpc('tools/list', token=self.make_key(self.writer)).json()
                 ['result']['tools']]
        self.assertTrue(set(CHANGE_TOOLS) <= set(tools))
        annotations = next(t for t in self.rpc('tools/list', token=self.make_key(self.writer)).json()
                           ['result']['tools'] if t['name'] == 'create_record')['annotations']
        self.assertFalse(annotations['readOnlyHint'])

    # ------------------------------------------------------------------
    # Checked again when applied
    # ------------------------------------------------------------------
    def test_policy_change_before_confirm_fails(self):
        change = self._change(self._tool(self.writer, 'update_record', model='res.partner', id=self.mine.id,
                                         values={'phone': '321'}))
        self.partner_line.perm_update = False
        change.with_user(self.writer).action_confirm()
        self.assertEqual(change.state, 'failed')
        self.assertIn('does not allow', change.error)
        self.assertEqual(self.mine.phone, '111')
        self.assertEqual(self.last_log().result, 'error')

    def test_field_hidden_after_asking_fails(self):
        change = self._change(self._tool(self.writer, 'update_record', model='res.partner', id=self.mine.id,
                                         values={'phone': '321'}))
        self.partner_line.hidden_field_ids = [(4, self.env['ir.model.fields']._get('res.partner', 'phone').id)]
        change.with_user(self.writer).action_confirm()
        self.assertEqual((change.state, self.mine.phone), ('failed', '111'))

    def test_removed_from_group_fails(self):
        change = self._change(self._tool(self.writer, 'create_record', model='res.partner',
                                         values={'name': 'Late Partner'}))
        self.edit_group.user_ids = [(3, self.writer.id)]
        change.with_user(self.writer).action_confirm()
        self.assertEqual(change.state, 'failed')
        self.assertFalse(self.env['res.partner'].search([('name', '=', 'Late Partner')]))

    def test_odoo_rights_removed_fails(self):
        change = self._change(self._tool(self.writer, 'update_record', model='res.partner', id=self.mine.id,
                                         values={'phone': '321'}))
        self.writer.group_ids = [(3, self.env.ref('base.group_partner_manager').id)]
        change.with_user(self.writer).action_confirm()
        self.assertEqual((change.state, self.mine.phone), ('failed', '111'))

    def test_record_changed_after_asking_fails(self):
        change = self._change(self._tool(self.writer, 'update_record', model='res.partner', id=self.mine.id,
                                         values={'phone': '321'}))
        self.mine.phone = '000'
        change.with_user(self.writer).action_confirm()
        self.assertEqual(change.state, 'failed')
        self.assertIn('changed after', change.error)
        self.assertEqual(self.mine.phone, '000')

    def test_record_moved_out_of_scope_fails(self):
        change = self._change(self._tool(self.writer, 'post_note', model='res.partner', id=self.mine.id,
                                         body='hello'))
        self.mine.user_id = self.approver
        change.with_user(self.writer).action_confirm()
        self.assertEqual(change.state, 'failed')
        self.assertFalse(self.mine.message_ids.filtered(lambda m: 'hello' in (m.body or '')))

    def test_create_with_lines_checks_line_model(self):
        """one2many lines need create permission on the line model too (res.partner child_ids)."""
        result = self._tool(self.writer, 'create_record', model='res.partner',
                            values={'name': 'Parent Co', 'child_ids': [{'name': 'Child'}]})
        # child_ids are res.partner, allowed for create in this group.
        change = self._change(result)
        self.assertFalse(self.env['res.partner'].search([('name', 'in', ('Parent Co', 'Child'))]))
        # The approver/requester reads names and lines, not raw IDs or JSON.
        diff = str(change.with_user(self.writer).diff_html)
        self.assertIn('<li>Name: Child</li>', diff)
        self.assertNotIn('{', diff)
        change.with_user(self.writer).action_confirm()
        parent = self.env['res.partner'].search([('name', '=', 'Parent Co')])
        self.assertEqual(parent.child_ids.mapped('name'), ['Child'])
        result = self._tool(self.writer, 'create_record', model='res.partner',
                            values={'name': 'Parent Co 2', 'child_ids': [{'name': 'C', 'parent_id': 1}]})
        self.assertTrue(result['isError'])
