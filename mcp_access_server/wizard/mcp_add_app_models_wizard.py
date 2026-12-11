from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..server.tools import EXCLUDED_MODEL_PREFIXES, EXCLUDED_MODELS

# The technical-name prefixes of an app's own models. Only these are offered:
# an app also extends models of other apps (Sales adds fields to invoices,
# Inventory to contacts), and those must never come with it.
APP_PREFIXES = {
    'sale': ('sale.',),
    'sale_management': ('sale.',),
    'point_of_sale': ('pos.',),
    'account': ('account.',),
    'accountant': ('account.',),
    'stock': ('stock.',),
    'purchase': ('purchase.',),
    'crm': ('crm.',),
    'mrp': ('mrp.',),
    'project': ('project.',),
    'hr': ('hr.employee', 'hr.department', 'hr.job'),
    'hr_expense': ('hr.expense',),
    'hr_holidays': ('hr.leave',),
    'hr_recruitment': ('hr.applicant', 'hr.candidate', 'hr.recruitment'),
    'helpdesk': ('helpdesk.',),
    'fleet': ('fleet.',),
    'maintenance': ('maintenance.',),
    'repair': ('repair.',),
    'event': ('event.',),
    'website_sale': ('sale.',),
}


# Apps that are not business data: never offered.
SKIPPED_APPS = ('base', 'web', 'mail', 'website', 'spreadsheet_dashboard', 'knowledge',
                'mcp_access_server', 'mcp_access_server_hr')


TECHNICAL_CATEGORIES = ('Hidden', 'Technical', 'Technical Settings', 'Extra Tools', 'Theme', 'Localization')


def _is_technical_category(category):
    while category:
        if category.name in TECHNICAL_CATEGORIES:
            return True
        category = category.parent_id
    return False


class McpAddAppModels(models.TransientModel):
    _name = 'mcp.add.app.models'
    _description = 'Add the models of an app to an MCP access group'

    group_id = fields.Many2one('mcp.access.group', required=True, ondelete='cascade')
    # Every installed module with business models of its own: Odoo apps, and also
    # connectors and custom modules that are not flagged as an "application".
    available_app_ids = fields.Many2many('ir.module.module', compute='_compute_available_app_ids')
    app_id = fields.Many2one('ir.module.module', 'App', required=True,
                             domain="[('id', 'in', available_app_ids)]")
    model_ids = fields.Many2many('ir.model', 'mcp_add_app_models_ir_model_rel', 'wizard_id', 'model_id',
                                 string='Models to add')
    already_count = fields.Integer('Already in the group', readonly=True)

    @api.model
    def _usable_models(self):
        """Stored business models the AI may ever use. sudo: MCP administrators need
        not have Odoo's Access Rights to list models."""
        # Odoo 17 has no ir.model.abstract field: abstract models are filtered below.
        candidates = self.env['ir.model'].sudo().search([('transient', '=', False)])
        return candidates.filtered(lambda m: m.model in self.env
                                   and not self.env[m.model]._abstract
                                   and m.model not in EXCLUDED_MODELS
                                   and not m.model.startswith(EXCLUDED_MODEL_PREFIXES)
                                   and not m.model.endswith(('.report', '.mixin')))

    @api.model
    def _app_models(self, app):
        """The app's own models. Known Odoo apps by technical-name prefix; any other
        module by the models it defines itself (e.g. amazon.* of an Amazon connector)."""
        usable = self._usable_models()
        if app.name in APP_PREFIXES:
            return usable.filtered(lambda m: m.model.startswith(APP_PREFIXES[app.name]))
        prefix = app.name + '.'
        return usable.filtered(lambda m: self.env[m.model]._original_module == app.name
                               or m.model.startswith(prefix))

    @api.depends_context('uid')
    def _compute_available_app_ids(self):
        Module = self.env['ir.module.module'].sudo()
        apps = Module.search([('state', '=', 'installed'), ('application', '=', True),
                              ('name', 'not in', SKIPPED_APPS)])
        owners = {self.env[m.model]._original_module for m in self._usable_models()}
        technical = Module.search([('state', '=', 'installed'), ('name', 'in', list(owners)),
                                   ('name', 'not in', SKIPPED_APPS), ('application', '=', False)])
        # Odoo's own technical modules (hidden categories) stay out of the list.
        apps |= technical.filtered(lambda m: not _is_technical_category(m.category_id))
        for wizard in self:
            wizard.available_app_ids = apps

    @api.onchange('app_id')
    def _onchange_app_id(self):
        if not self.app_id:
            self.model_ids = False
            self.already_count = 0
            return
        found = self._app_models(self.app_id)
        listed = self.group_id.model_line_ids.model_id
        self.model_ids = found - listed
        self.already_count = len(found & listed)
        if not found:
            return {'warning': {'title': _('No models'), 'message': _(
                '%s has no models of its own that the AI can use.', self.app_id.shortdesc)}}

    def action_add(self):
        self.ensure_one()
        new = self.model_ids - self.group_id.model_line_ids.model_id
        if not new:
            raise UserError(_('Choose at least one model that is not in the group yet.'))
        self.group_id.write({'model_line_ids': [(0, 0, {'model_id': model.id}) for model in new]})
        return {'type': 'ir.actions.act_window_close'}
