from odoo import api, models

PARAM_PREFIX = 'mcp_access_server.'

# key: (type, default)
SETTINGS = {
    'enabled': (bool, False),
    'oauth_enabled': (bool, True),
    'max_records': (int, 100),
    'rate_limit_per_minute': (int, 60),
    'log_retention_months': (int, 12),
    'pending_expiry_hours': (int, 24),
}

# Fixed lifetimes (not settings in version 1).
CODE_LIFETIME_MINUTES = 10
ACCESS_TOKEN_LIFETIME_MINUTES = 60
REFRESH_TOKEN_LIFETIME_DAYS = 30


class McpConfig(models.AbstractModel):
    _name = 'mcp.config'
    _description = 'MCP Server settings reader'

    @api.model
    def get_settings(self):
        """Return all MCP settings as a dict, read with sudo (module settings only)."""
        icp = self.env['ir.config_parameter'].sudo()
        values = {}
        for key, (kind, default) in SETTINGS.items():
            raw = icp.get_param(PARAM_PREFIX + key)
            if raw in (None, False, ''):
                values[key] = default
            elif kind is str:
                values[key] = raw
            elif kind is bool:
                values[key] = raw in ('True', 'true', '1')
            else:
                try:
                    values[key] = max(int(raw), 0)
                except ValueError:
                    values[key] = default
        return values

    @api.model
    def set_setting(self, key, value):
        assert key in SETTINGS
        self.env['ir.config_parameter'].sudo().set_param(PARAM_PREFIX + key, str(value))
