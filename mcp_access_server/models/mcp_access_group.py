import logging

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.osv import expression

from ..server.policy import ModelRule, Policy

_logger = logging.getLogger(__name__)

# Who "owns" a record, for the "Own records" scope (summary 5.4). A path that
# ends on res.users. Models without an owner (products, stock on hand) are
# shared and not filtered by this scope.
DEFAULT_OWNER_PATHS = {
    'res.partner': 'user_id',
    'sale.order': 'user_id',
    'sale.order.line': 'salesman_id',
    'account.move': 'invoice_user_id',
    'account.move.line': 'move_id.invoice_user_id',
    'purchase.order': 'user_id',
    'purchase.order.line': 'order_id.user_id',
    'stock.picking': 'user_id',
    'stock.move': 'picking_id.user_id',
    'crm.lead': 'user_id',
}

READ_TOOLS = ('list_models', 'list_fields', 'search_records', 'read_record', 'count_records')

PRICE_FIELDS = {
    'product.template': ['list_price', 'standard_price'],
    'product.product': ['list_price', 'lst_price', 'standard_price', 'price_extra'],
    'stock.quant': ['value'],
    'stock.move': ['price_unit', 'value'],
}

# The five example groups of the summary (section 5.3). Only models that are
# installed are added. Members are never added automatically.
# Models on which an example group may create records (summary table 5.3).
EXAMPLE_CREATE = {
    'sales': ('res.partner', 'sale.order', 'sale.order.line'),
    'accounts': ('account.move', 'account.move.line'),
    'purchase': ('purchase.order', 'purchase.order.line'),
}

EXAMPLE_GROUPS = [
    ('sales', 'Sales Team', 'own', {
        'res.partner': [], 'sale.order': [], 'sale.order.line': [], 'product.template': [],
        'product.product': [], 'stock.quant': []}),
    ('accounts', 'Accounts', 'own', {
        'res.partner': [], 'account.move': [], 'account.move.line': [], 'account.payment': []}),
    ('warehouse', 'Warehouse', 'own', {
        'product.template': PRICE_FIELDS['product.template'],
        'product.product': PRICE_FIELDS['product.product'],
        'stock.quant': PRICE_FIELDS['stock.quant'],
        'stock.picking': [], 'stock.move': PRICE_FIELDS['stock.move']}),
    ('purchase', 'Purchase', 'own', {
        'res.partner': [], 'purchase.order': [], 'purchase.order.line': [],
        'product.template': [], 'product.product': []}),
    ('management', 'Management', 'all', {
        'res.partner': [], 'sale.order': [], 'sale.order.line': [], 'account.move': [],
        'account.payment': [], 'product.template': [], 'product.product': [], 'stock.quant': [],
        'stock.picking': [], 'purchase.order': [], 'purchase.order.line': []}),
]


class McpTool(models.Model):
    _name = 'mcp.tool'
    _description = 'MCP Tool'
    _order = 'sequence, id'

    name = fields.Char(required=True, readonly=True, help='Technical tool name as the AI app sees it.')
    title = fields.Char(required=True, translate=True)
    kind = fields.Selection([('read', 'Read'), ('change', 'Change')], required=True, default='read')
    sequence = fields.Integer(default=10)

    _sql_constraints = [('name_unique', 'UNIQUE (name)', 'Tool names must be unique.')]

    @api.depends('title', 'name')
    def _compute_display_name(self):
        for tool in self:
            tool.display_name = tool.title or tool.name


class McpModelConfig(models.Model):
    """Per-model settings shared by all groups: how a record belongs to a user."""
    _name = 'mcp.model.config'
    _description = 'MCP Model Settings'
    _order = 'model'
    _rec_name = 'model_id'

    model_id = fields.Many2one('ir.model', required=True, ondelete='cascade', index=True)
    model = fields.Char(related='model_id.model', store=True, index=True, string='Technical name')
    owner_path = fields.Char(
        'Owner field',
        help='Field (or path, e.g. order_id.user_id) that points to the user who owns the record, '
             'used by the "Own records" scope. Leave empty for shared data such as products: '
             'then "Own records" does not filter this model.')

    _sql_constraints = [('model_unique', 'UNIQUE (model_id)', 'One setting per model.')]

    @api.constrains('owner_path', 'model_id')
    def _check_owner_path(self):
        for config in self:
            if config.owner_path:
                comodel = self._resolve_path(config.model, config.owner_path)
                if comodel != 'res.users':
                    raise ValidationError(_('The owner field of %(model)s must lead to a user (res.users).',
                                            model=config.model))

    def _resolve_path(self, model_name, path):
        current = self.env[model_name]
        for name in path.split('.'):
            field = current._fields.get(name)
            if field is None or not field.relational:
                raise ValidationError(_('%(path)s is not a valid relation path on %(model)s.',
                                        path=path, model=model_name))
            current = self.env[field.comodel_name]
        return current._name

    @api.model
    def _get_or_create(self, model_name):
        config = self.sudo().search([('model', '=', model_name)], limit=1)
        if not config:
            ir_model = self.env['ir.model']._get(model_name)
            vals = {'model_id': ir_model.id}
            vals.update(self._default_values(model_name))
            config = self.sudo().create(vals)
        return config

    @api.model
    def _default_values(self, model_name):
        path = DEFAULT_OWNER_PATHS.get(model_name)
        if path:
            try:
                if self._resolve_path(model_name, path) == 'res.users':
                    return {'owner_path': path}
            except ValidationError:
                pass
        return {}


class McpAccessGroup(models.Model):
    _name = 'mcp.access.group'
    _description = 'MCP Access Group'
    _order = 'sequence, name'

    name = fields.Char(required=True, translate=True)
    active = fields.Boolean(default=True)
    sequence = fields.Integer(default=10)
    example_key = fields.Char(readonly=True, copy=False)
    # Models this example group has already been given once (one per line). A model the
    # administrator removed is never added again, so the action never widens a group.
    example_seen_models = fields.Text(readonly=True, copy=False)
    user_ids = fields.Many2many('res.users', 'mcp_access_group_user_rel', 'group_id', 'user_id',
                                string='Members', domain=[('share', '=', False)],
                                help='Users added by hand. Departments can add more members (Employees add-on).')
    data_scope = fields.Selection([('own', 'Own records'), ('all', 'All records')],
                                  required=True, default='own',
                                  help='Own records: only records whose owner is the user (see Model Settings). '
                                       'All records: everything the user may see in Odoo.')
    company_id = fields.Many2one('res.company', string='Only for company',
                                 help='If set, the group gives access only to records of this company.')
    model_line_ids = fields.One2many('mcp.access.group.model', 'group_id', string='Models', copy=True)
    tool_ids = fields.Many2many('mcp.tool', string='Allowed tools',
                                default=lambda self: self.env['mcp.tool'].search([('kind', '=', 'read')]))
    approval_required = fields.Boolean(
        'Manager approval', help='Changes by members wait for a manager to approve them, instead of '
                                 'the user confirming them. If a user is in several groups, the strictest '
                                 'rule applies.')
    approver_ids = fields.Many2many('res.users', 'mcp_access_group_approver_rel', 'group_id', 'user_id',
                                    string='Approvers', domain=[('share', '=', False)],
                                    help='Who approves changes. Empty: the MCP administrators.')
    app_ids = fields.Many2many('mcp.oauth.app', string='Allowed AI apps',
                               help='AI apps signed in with OAuth that may use this group. Empty: all approved '
                                    'apps.')
    member_count = fields.Integer(compute='_compute_counts', string='No. of members')
    model_count = fields.Integer(compute='_compute_counts', string='No. of models')
    tool_count = fields.Integer(compute='_compute_counts', string='No. of tools')

    @api.depends('user_ids', 'model_line_ids', 'tool_ids')
    def _compute_counts(self):
        for group in self:
            group.member_count = len(group._all_members())
            group.model_count = len(group.model_line_ids)
            group.tool_count = len(group.tool_ids)

    # ------------------------------------------------------------------
    # Members (the Employees add-on extends this with department members)
    # ------------------------------------------------------------------
    def _all_members(self):
        return self.user_ids

    @api.model
    def _groups_of_user(self, user):
        """Active groups the user belongs to, by hand (and by department in the add-on)."""
        return self.sudo().with_context(active_test=True).search([('user_ids', 'in', user.ids)])

    # ------------------------------------------------------------------
    # Keep the technical "MCP / User" Odoo group in step (menus)
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        groups = super().create(vals_list)
        self._sync_menu_access(groups._all_members())
        return groups

    def write(self, vals):
        before = self._all_members()
        result = super().write(vals)
        if {'user_ids', 'active'} & set(vals):
            self._sync_menu_access(before | self._all_members())
        return result

    def unlink(self):
        members = self._all_members()
        result = super().unlink()
        self._sync_menu_access(members)
        return result

    @api.model
    def _sync_menu_access(self, users):
        """Add users with at least one group to MCP / User, remove the others."""
        group = self.env.ref('mcp_access_server.group_mcp_user')
        add, remove = self.env['res.users'], self.env['res.users']
        for user in users.sudo().filtered(lambda u: not u.share):
            has_group = bool(self._groups_of_user(user))
            # Odoo 18 stores implied groups in groups_id too: a user who gets MCP / User
            # through another group (MCP / Administrator) must keep it.
            in_group = group in user.groups_id
            implied = group in (user.groups_id - group).trans_implied_ids
            if has_group and not in_group:
                add |= user
            elif not has_group and in_group and not implied:
                remove |= user
        if add:
            group.sudo().write({'users': [(4, uid) for uid in add.ids]})
        if remove:
            group.sudo().write({'users': [(3, uid) for uid in remove.ids]})

    # ------------------------------------------------------------------
    # Effective access
    # ------------------------------------------------------------------
    @api.model
    def _applicable_groups(self, user, app=None):
        groups = self._groups_of_user(user)
        groups = groups.filtered(lambda g: not g.company_id or g.company_id in user.company_ids)
        if app:
            groups = groups.filtered(lambda g: not g.app_ids or app in g.app_ids)
        return groups

    @api.model
    def _build_policy(self, user, app=None):
        """Build the Policy of a user (module settings read with sudo; data is never read here)."""
        groups = self._applicable_groups(user, app)
        models_ = {}
        tools = set()
        for group in groups:
            tools.update(group.tool_ids.mapped('name'))
            for line in group.model_line_ids:
                model_name = line.model
                if model_name not in self.env:
                    continue
                rule = models_.setdefault(model_name, ModelRule())
                rule.hidden.update(line.hidden_field_ids.mapped('name'))
                rule.domains.append(group._record_domain(model_name, user))
                rule.operations.update(line._operations())
                if group.approval_required:
                    rule.needs_approval = True
                    rule.approver_ids.update(group._approvers().ids)
        return Policy(groups.ids, models_, tools)

    def _record_domain(self, model_name, user):
        """Records of model_name this group gives access to (on top of Odoo rights)."""
        self.ensure_one()
        domain = self._scope_domain(model_name, user)
        Model = self.env[model_name]
        if self.company_id and 'company_id' in Model._fields and Model._fields['company_id'].store:
            domain = expression.AND([domain, [('company_id', 'in', [self.company_id.id, False])]])
        return domain

    def _scope_domain(self, model_name, user):
        self.ensure_one()
        if self.data_scope == 'all':
            return expression.TRUE_DOMAIN
        if self.data_scope == 'own':
            config = self.env['mcp.model.config'].sudo().search([('model', '=', model_name)], limit=1)
            if config.owner_path:
                return [(config.owner_path, '=', user.id)]
            return expression.TRUE_DOMAIN  # shared data (no owner)
        return expression.FALSE_DOMAIN  # unknown scope: nothing

    def _approvers(self):
        self.ensure_one()
        if self.approver_ids:
            return self.approver_ids
        return self.env.ref('mcp_access_server.group_mcp_admin').sudo().users.filtered(
            lambda u: not u.share and u.id != 1)

    def action_add_app_models(self):
        """Open the dialog that adds the models of one app to this group."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'res_model': 'mcp.add.app.models',
            'name': _('Add models of an app'), 'views': [(False, 'form')], 'target': 'new',
            'context': {'default_group_id': self.id},
        }

    @api.model
    def _user_has_access(self, user, app=None):
        return bool(self._applicable_groups(user, app))

    # ------------------------------------------------------------------
    # Example groups
    # ------------------------------------------------------------------
    @api.model
    def _create_example_groups(self):
        """Create the five example groups (or add newly installed models to them)."""
        read_tools = self.env['mcp.tool'].search([('name', 'in', READ_TOOLS)])
        create_tool = self.env['mcp.tool'].search([('name', '=', 'create_record')])
        for sequence, (key, name, scope, model_map) in enumerate(EXAMPLE_GROUPS):
            group = self.with_context(active_test=False).search([('example_key', '=', key)], limit=1)
            if not group:
                tools = read_tools | (create_tool if key in EXAMPLE_CREATE else create_tool.browse())
                group = self.create({'name': name, 'example_key': key, 'data_scope': scope,
                                     'sequence': (sequence + 1) * 10, 'tool_ids': [(6, 0, tools.ids)],
                                     'example_seen_models': '#'})
            elif group.example_seen_models is False:
                # Group from before this field existed (only test databases of this
                # version): start from the models it has now.
                group.example_seen_models = '\n'.join(['#'] + sorted(set(group.model_line_ids.mapped('model'))))
            seen = set((group.example_seen_models or '').split())
            existing = set(group.model_line_ids.mapped('model'))
            for model_name, hidden in model_map.items():
                if model_name in existing or model_name in seen or model_name not in self.env:
                    continue
                Model = self.env[model_name]
                hidden_fields = self.env['ir.model.fields'].sudo().search([
                    ('model', '=', model_name), ('name', 'in', [f for f in hidden if f in Model._fields])])
                self.env['mcp.access.group.model'].create({
                    'group_id': group.id,
                    'model_id': self.env['ir.model'].sudo()._get(model_name).id,
                    'hidden_field_ids': [(6, 0, hidden_fields.ids)],
                    'perm_create': model_name in EXAMPLE_CREATE.get(key, ()),
                })
            seen |= existing | {m for m in model_map if m in self.env}
            group.example_seen_models = '\n'.join(['#'] + sorted(seen - {'#'}))
        return True

    def action_create_example_groups(self):
        self._create_example_groups()
        # _for_xml_id: MCP admins are not Settings admins and may not read ir.actions records.
        return self.env['ir.actions.actions']._for_xml_id('mcp_access_server.action_mcp_access_group')


class McpAccessGroupModel(models.Model):
    _name = 'mcp.access.group.model'
    _description = 'MCP Access Group Model'
    _order = 'group_id, model'

    group_id = fields.Many2one('mcp.access.group', required=True, ondelete='cascade', index=True)
    model_id = fields.Many2one('ir.model', required=True, ondelete='cascade',
                               domain=[('transient', '=', False)])
    model = fields.Char(related='model_id.model', store=True, index=True, string='Technical name')
    hidden_field_ids = fields.Many2many(
        'ir.model.fields', string='Hidden fields',
        domain="[('model_id', '=', model_id)]",
        help='These fields are never returned, searched, sorted or grouped on for this group.')
    # Listing a model is what gives read access: shown as an always-ticked column, never a switch.
    perm_read = fields.Boolean('Read', compute='_compute_perm_read',
                               help='Every model in the list can be read (within the hidden fields and the data '
                                    'scope). To stop reading a model, remove it from the list.')
    perm_create = fields.Boolean('Create')
    perm_update = fields.Boolean('Update')
    perm_note = fields.Boolean('Post note')
    owner_path = fields.Char(related='config_id.owner_path', string='Owner field')
    config_id = fields.Many2one('mcp.model.config', compute='_compute_config_id', search='_search_config_id')

    _sql_constraints = [('group_model_unique', 'UNIQUE (group_id, model_id)', 'A model is listed once per group.')]

    @api.depends('model_id')
    def _compute_config_id(self):
        for line in self:
            line.config_id = self.env['mcp.model.config'].sudo().search(
                [('model_id', '=', line.model_id.id)], limit=1) if line.model_id else False

    @api.depends('model_id')   # so a new line shows it ticked before saving
    def _compute_perm_read(self):
        self.perm_read = True

    def _search_config_id(self, operator, value):
        # Odoo 18 passes the operator as given ('=', '!=', 'in', 'not in'); Odoo 19
        # normalised it to 'in' / 'not in' before calling this method.
        if operator in ('=', '!='):
            operator = 'in' if operator == '=' else 'not in'
            value = [value]
        if operator not in ('in', 'not in'):
            raise NotImplementedError(f'Operator {operator!r} is not supported on config_id.')
        values = value if isinstance(value, (list, tuple, set)) else [value]
        ids = [v.id if isinstance(v, models.BaseModel) else v for v in values]
        configs = self.env['mcp.model.config'].sudo().browse([v for v in ids if v])
        return [('model_id', operator, configs.model_id.ids)]

    def _operations(self):
        self.ensure_one()
        return {op for op, allowed in (('create', self.perm_create), ('update', self.perm_update),
                                       ('note', self.perm_note)) if allowed}

    @api.constrains('perm_note', 'model_id')
    def _check_note(self):
        for line in self:
            if line.perm_note and line.model and 'message_post' not in dir(self.env[line.model]):
                raise ValidationError(_('Notes can only be posted on models with a chatter (%(model)s has none).',
                                        model=line.model))

    @api.constrains('hidden_field_ids', 'model_id')
    def _check_hidden_fields(self):
        # Odoo 19 runs constraints as superuser; Odoo 18 runs them as the current user,
        # who may lack Access Rights on ir.model.fields.
        for line in self.sudo():
            if line.hidden_field_ids.filtered(lambda f: f.model_id != line.model_id):
                raise ValidationError(_('Hidden fields must belong to the model of the line.'))
            if line.hidden_field_ids.filtered(lambda f: f.name in ('id', 'display_name')):
                raise ValidationError(_('id and display_name cannot be hidden.'))

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        for line in lines:
            self.env['mcp.model.config']._get_or_create(line.model)
        return lines
