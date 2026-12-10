from odoo import api, fields, models
from odoo.tools import config


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    mcp_enabled = fields.Boolean('Enable MCP Server')
    mcp_oauth_enabled = fields.Boolean('Sign in with Odoo (OAuth)')
    mcp_max_records = fields.Integer('Max records per request')
    mcp_rate_limit_per_minute = fields.Integer('Requests per minute per user')
    mcp_log_retention_months = fields.Integer('Keep logs (months)')
    mcp_pending_expiry_hours = fields.Integer('Pending changes expire after (hours)')
    mcp_server_url = fields.Char('Server address', compute='_compute_mcp_server_url')
    mcp_proxy_mode_off = fields.Boolean(compute='_compute_mcp_server_url')

    _MCP_KEYS = ('enabled', 'oauth_enabled', 'max_records', 'pending_expiry_hours',
                 'rate_limit_per_minute', 'log_retention_months')

    @api.depends('mcp_enabled')
    def _compute_mcp_server_url(self):
        base = self.env['ir.config_parameter'].sudo().get_param('web.base.url', '')
        for record in self:
            record.mcp_server_url = base.rstrip('/') + '/mcp-access'
            # Behind a proxy or tunnel without proxy_mode, Odoo announces
            # http:// addresses and Claude and ChatGPT stop after sign-in.
            record.mcp_proxy_mode_off = not config['proxy_mode']

    @api.model
    def get_values(self):
        res = super().get_values()
        settings = self.env['mcp.config'].get_settings()
        res.update({'mcp_' + key: settings[key] for key in self._MCP_KEYS})
        return res

    def set_values(self):
        if self.mcp_enabled:
            self.env['mcp.registration']._ensure_registered()
        super().set_values()
        config = self.env['mcp.config']
        for key in self._MCP_KEYS:
            value = self['mcp_' + key]
            if isinstance(value, int) and not isinstance(value, bool):
                value = max(value, 1)
            config.set_setting(key, value)
