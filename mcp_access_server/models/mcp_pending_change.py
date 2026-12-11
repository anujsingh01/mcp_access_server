import json
import logging
from datetime import timedelta

from markupsafe import Markup, escape

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, MissingError, UserError
from odoo.tools import plaintext2html

# tools first: it loads changes at its end (changes imports from tools).
from ..server.tools import ToolContext, ToolError
from ..server import changes as change_tools  # noqa: I001

_logger = logging.getLogger(__name__)

OPEN_STATES = ('pending', 'to_approve')


class McpPendingChange(models.Model):
    """A change asked for by an AI app, held until the user confirms it in Odoo
    or a manager approves it. Then it is checked again and applied as the user
    who asked. The record itself cannot be edited."""
    _name = 'mcp.pending.change'
    _description = 'MCP Pending Change'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'
    _mail_post_access = 'read'

    name = fields.Char(readonly=True, copy=False, default='/')
    user_id = fields.Many2one('res.users', 'Requested by', required=True, readonly=True, index=True)
    app_id = fields.Many2one('mcp.oauth.app', 'AI app (OAuth)', readonly=True)
    app_name = fields.Char('AI app', readonly=True)
    operation = fields.Selection([('create', 'Create record'), ('update', 'Update record'),
                                  ('note', 'Post note')], required=True, readonly=True)
    model = fields.Char('Technical name', required=True, readonly=True, index=True)
    model_description = fields.Char(compute='_compute_model_description', string='Model')
    res_id = fields.Integer('Record ID', readonly=True)
    record_name = fields.Char('Record', compute='_compute_record_name')
    values_json = fields.Text('Requested values', readonly=True)
    old_values_json = fields.Text('Values when asked', readonly=True)
    applied_old_json = fields.Text('Values before applying', readonly=True)
    applied_new_json = fields.Text('Values after applying', readonly=True)
    diff_html = fields.Html('Change', compute='_compute_diff_html', sanitize=True)
    state = fields.Selection([
        ('pending', 'Waiting for confirmation'),
        ('to_approve', 'Waiting for approval'),
        ('applied', 'Applied'),
        ('rejected', 'Rejected'),
        ('expired', 'Expired'),
        ('failed', 'Failed'),
    ], required=True, readonly=True, default='pending', index=True, tracking=True)
    approval_required = fields.Boolean(readonly=True)
    approver_ids = fields.Many2many('res.users', 'mcp_pending_change_approver_rel', 'change_id', 'user_id',
                                    string='Approvers', readonly=True)
    decided_by_id = fields.Many2one('res.users', 'Confirmed / decided by', readonly=True)
    decided_date = fields.Datetime(readonly=True)
    expires_at = fields.Datetime('Expires', readonly=True, index=True)
    error = fields.Text(readonly=True)
    can_confirm = fields.Boolean(compute='_compute_permissions')
    can_approve = fields.Boolean(compute='_compute_permissions')
    can_reject = fields.Boolean(compute='_compute_permissions')

    # ------------------------------------------------------------------
    @api.depends('model')
    def _compute_model_description(self):
        for change in self:
            model = self.env['ir.model'].sudo()._get(change.model) if change.model else False
            change.model_description = model.name if model else change.model

    @api.depends_context('uid')
    @api.depends('state', 'user_id', 'approver_ids', 'approval_required')
    def _compute_permissions(self):
        uid = self.env.uid
        for change in self:
            is_open = change.state in OPEN_STATES and not change._is_expired()
            change.can_confirm = is_open and change.state == 'pending' and change.user_id.id == uid
            change.can_approve = is_open and change.state == 'to_approve' and uid in change.approver_ids.ids \
                and change.user_id.id != uid
            change.can_reject = is_open and (change.user_id.id == uid or change.can_approve)

    @api.depends('values_json', 'old_values_json', 'applied_old_json', 'applied_new_json', 'operation')
    def _compute_diff_html(self):
        for change in self:
            new = _loads(change.applied_new_json) or _loads(change.values_json)
            old = _loads(change.applied_old_json) or _loads(change.old_values_json)
            if change.operation == 'note':
                change.diff_html = Markup('<p><b>%s</b></p>%s') % (_('Internal note'),
                                                                   plaintext2html(new.get('body', '')))
                continue
            Model = self.env.get(change.model)
            show_old = change.operation == 'update'
            rows = []
            for name, value in new.items():
                if name == 'id':
                    continue
                cells = [change._field_label(Model, name)]
                if show_old:
                    cells.append(change._format_value(Model, name, old.get(name)))
                cells.append(change._format_value(Model, name, value))
                rows.append(Markup('<tr>%s</tr>') % Markup('').join(Markup('<td>%s</td>') % c for c in cells))
            heads = [_('Field')] + ([_('Old value')] if show_old else []) + [_('New value')]
            change.diff_html = Markup('<table class="table table-sm"><thead><tr>%s</tr></thead><tbody>%s</tbody>'
                                      '</table>') % (Markup('').join(Markup('<th>%s</th>') % h for h in heads),
                                                     Markup('').join(rows))

    @api.depends('model', 'res_id')
    @api.depends_context('uid')
    def _compute_record_name(self):
        for change in self:
            change.record_name = change._safe_name(change.model, change.res_id) if change.res_id else False

    def _field_label(self, Model, name):
        if Model is not None and name in Model._fields:
            return Model._fields[name].get_description(self.env)['string']
        return name

    def _safe_name(self, model_name, record_id):
        """Name of a record as the person looking at the change may see it; '#id' otherwise."""
        if model_name not in self.env or not isinstance(record_id, int):
            return '#%s' % record_id
        record = self.env[model_name].browse(record_id)
        try:
            record.check_access_rights('read')
            record.check_access_rule('read')
            return record.display_name or '#%s' % record_id
        except (AccessError, MissingError):
            return '#%s' % record_id

    def _format_value(self, Model, name, value):
        """Readable text for a stored value: names instead of IDs, lines as 'field: value' lists."""
        field = Model._fields.get(name) if Model is not None else None
        if field is not None and field.type == 'many2one' and isinstance(value, int) and not isinstance(value, bool):
            return self._safe_name(field.comodel_name, value)
        if field is not None and field.type == 'many2many' and isinstance(value, list) \
                and all(isinstance(v, int) for v in value):
            return ', '.join(self._safe_name(field.comodel_name, v) for v in value)
        if field is not None and field.type == 'one2many' and isinstance(value, list) \
                and all(isinstance(v, dict) for v in value):
            Comodel = self.env.get(field.comodel_name)
            lines = [Markup('<li>%s</li>') % ', '.join(
                '%s: %s' % (self._field_label(Comodel, k), self._format_value(Comodel, k, v))
                for k, v in line.items()) for line in value]
            return Markup('<ul class="mb-0 ps-3">%s</ul>') % Markup('').join(lines)
        return _show(value)

    def _is_expired(self):
        self.ensure_one()
        return bool(self.expires_at and self.expires_at < fields.Datetime.now())

    def _link(self):
        base = self.env['ir.config_parameter'].sudo().get_param('web.base.url', '').rstrip('/')
        return '%s/odoo/action-mcp_access_server.action_mcp_pending_change/%s' % (base, self.id)

    # ------------------------------------------------------------------
    # Protection: only the methods below change a pending change
    # ------------------------------------------------------------------
    def write(self, vals):
        if not self.env.context.get('mcp_pending_internal'):
            tracking_only = set(vals) <= {'message_main_attachment_id'}
            if not tracking_only:
                raise UserError(_('Pending changes cannot be edited. Confirm, approve or reject them.'))
        return super().write(vals)

    def unlink(self):
        raise UserError(_('Pending changes cannot be deleted; they are kept as a record of what the AI asked.'))

    def _set(self, vals):
        return self.sudo().with_context(mcp_pending_internal=True, tracking_disable=False).write(vals)

    # ------------------------------------------------------------------
    # Creation (from the MCP tools, with sudo: module data)
    # ------------------------------------------------------------------
    @api.model
    def _create_from_tool(self, user, app, app_name, operation, model_name, res_id, values, old_values,
                          needs_approval):
        settings = self.env['mcp.config'].get_settings()
        approvers = self.env['res.users']
        if needs_approval:
            policy = self.env['mcp.access.group']._build_policy(user, app)
            approvers = self.env['res.users'].browse(sorted(policy.models[model_name].approver_ids)) - user
            if not approvers:
                raise ToolError('This change needs a manager approval, but no approver is set up. '
                                'Ask your administrator.')
        change = self.sudo().with_context(mail_create_nolog=True, tracking_disable=True).create({
            'name': self.env['ir.sequence'].sudo().next_by_code('mcp.pending.change') or '/',
            'user_id': user.id,
            'app_id': app.id if app else False,
            'app_name': app_name,
            'operation': operation,
            'model': model_name,
            'res_id': res_id or 0,
            'values_json': json.dumps(values, default=str),
            'old_values_json': json.dumps(old_values, default=str),
            'state': 'to_approve' if needs_approval else 'pending',
            'approval_required': needs_approval,
            'approver_ids': [(6, 0, approvers.ids)],
            'expires_at': fields.Datetime.now() + timedelta(hours=settings['pending_expiry_hours'] or 24),
        })
        if needs_approval:
            for approver in approvers:
                change.activity_schedule('mail.mail_activity_data_todo', user_id=approver.id,
                                         summary=_('Approve MCP change %s', change.name),
                                         date_deadline=fields.Date.context_today(change))
        return change

    # ------------------------------------------------------------------
    # Buttons
    # ------------------------------------------------------------------
    def action_confirm(self):
        for change in self:
            if not change.can_confirm:
                raise AccessError(_('Only %(user)s can confirm %(name)s, while it waits for confirmation.',
                                    user=change.user_id.name, name=change.name))
            change._apply(decided_by=self.env.user)
        return True

    def action_approve(self):
        for change in self:
            if not change.can_approve:
                raise AccessError(_('You cannot approve %s: only its approvers can, and not the person '
                                    'who asked for it.', change.name))
            change._apply(decided_by=self.env.user)
        return True

    def action_reject(self):
        for change in self:
            if not change.can_reject:
                raise AccessError(_('You cannot reject %s.', change.name))
            change._close('rejected', self.env.user)
            change._log('ok', 'change rejected by %s' % self.env.user.name)
        return True

    @api.model
    def _cron_expire(self):
        expired = self.sudo().search([('state', 'in', OPEN_STATES), ('expires_at', '<', fields.Datetime.now())])
        for change in expired:
            change._close('expired', False)
            change._log('refused', 'change expired before anyone acted')

    def _close(self, state, user):
        self._set({'state': state, 'decided_by_id': user.id if user else False,
                   'decided_date': fields.Datetime.now()})
        self.sudo().activity_ids.unlink()

    # ------------------------------------------------------------------
    # Applying: checked again, as the user who asked
    # ------------------------------------------------------------------
    def _apply(self, decided_by):
        self.ensure_one()
        if self._is_expired():
            self._close('expired', False)
            self._log('refused', 'change expired before anyone acted')
            raise UserError(_('%s has expired. Ask the AI app again.', self.name))
        requester = self.user_id
        try:
            with self.env.cr.savepoint():
                old, new, res_id = self._apply_as_user(requester)
        except (ToolError, UserError, AccessError, ValueError) as e:
            message = str(e.args[0] if e.args else e)
            self._set({'state': 'failed', 'error': message, 'decided_by_id': decided_by.id,
                       'decided_date': fields.Datetime.now()})
            self.sudo().activity_ids.unlink()
            self._log('error', 'change failed: %s' % message)
            return False
        self._set({'state': 'applied', 'res_id': res_id, 'decided_by_id': decided_by.id,
                   'decided_date': fields.Datetime.now(),
                   'applied_old_json': json.dumps(old, default=str),
                   'applied_new_json': json.dumps(new, default=str)})
        self.sudo().activity_ids.unlink()
        self._log('ok', 'change applied (%s by %s)' % (
            'approved' if self.approval_required else 'confirmed', decided_by.name),
            arguments={'old': old, 'new': new})
        return True

    def _apply_as_user(self, requester):
        """Check the change again with the user's current access, then apply it as that user."""
        if not requester.active:
            raise UserError(_('The user who asked for this change is no longer active.'))
        app = self.app_id
        Groups = self.env['mcp.access.group'].sudo()
        if not Groups._user_has_access(requester, app or None):
            raise UserError(_('%s no longer has MCP access.', requester.name))
        user_env = self.env(user=requester, su=False,
                            context=dict(requester.with_user(requester).context_get()))
        policy = Groups._build_policy(requester, app or None)
        settings = self.env['mcp.config'].get_settings()
        ctx = ToolContext(user_env, settings['max_records'], policy)
        tool_name = change_tools.OPERATION_TOOL[self.operation]
        if tool_name not in policy.tools:
            raise ToolError('Your MCP access no longer allows %s.' % tool_name)
        if policy.needs_approval(self.model) and not self.approval_required:
            raise ToolError('This change now needs a manager approval. Ask the AI app again.')
        Model = change_tools.check_operation(ctx, self.model, self.operation)
        values = _loads(self.values_json)

        if self.operation == 'create':
            vals = change_tools.validate_values(ctx, Model, values, 'create')
            record = Model.create(vals)
            plain = [n for n in values if Model._fields[n].type != 'one2many']
            return {}, change_tools.snapshot(ctx, record, plain) if plain else {'id': record.id}, record.id

        record = change_tools.find_record(ctx, Model, self.res_id)
        if self.operation == 'note':
            record.message_post(body=plaintext2html(values['body']), message_type='comment',
                                subtype_xmlid='mail.mt_note')
            return {}, {'body': values['body']}, record.id

        change_tools.check_record_access(record, 'update')
        vals = change_tools.validate_values(ctx, Model, values, 'update')
        old = change_tools.snapshot(ctx, record, list(values))
        if old != _loads(self.old_values_json):
            raise ToolError('The record was changed after the AI asked. Ask the AI app again.')
        record.write(vals)
        return old, change_tools.snapshot(ctx, record, list(values)), record.id

    def _log(self, result, reason, arguments=None):
        self.ensure_one()
        self.env['mcp.request.log'].sudo().create({
            'user_id': self.user_id.id,
            'app_name': self.app_name,
            'auth_method': 'none',
            'rpc_method': 'change/%s' % self.operation,
            'tool_name': change_tools.OPERATION_TOOL[self.operation],
            'model_name': self.model,
            'record_ids': str(self.res_id or ''),
            'record_count': 1 if self.res_id else 0,
            'arguments': json.dumps(arguments if arguments is not None else {'change': self.name},
                                    default=str, ensure_ascii=False)[:4000],
            'result': result,
            'reason': '%s: %s' % (self.name, reason),
        })


def _loads(text):
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return {}


def _show(value):
    if isinstance(value, list) and len(value) == 2 and isinstance(value[0], int):
        return escape(value[1] if value[1] else '#%s' % value[0])
    if isinstance(value, list):
        return escape(', '.join(json.dumps(v, default=str) for v in value))
    if value is False or value is None:
        return ''
    return escape(str(value))
