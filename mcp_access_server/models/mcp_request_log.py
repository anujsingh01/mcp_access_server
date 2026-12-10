import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class McpRequestLog(models.Model):
    """One entry per MCP request, including refused requests.

    Entries cannot be edited or deleted through the ORM, not even with sudo.
    Only the retention cron removes old entries, with a direct SQL delete.
    """
    _name = 'mcp.request.log'
    _description = 'MCP Request Log'
    _order = 'id desc'
    _rec_name = 'create_date'

    user_id = fields.Many2one('res.users', readonly=True, index=True, ondelete='set null')
    app_name = fields.Char('AI app', readonly=True)
    auth_method = fields.Selection([('api_key', 'API key'), ('oauth', 'OAuth'), ('chat', 'Odoo chat'), ('none', 'None')],
                                   readonly=True)
    ip_address = fields.Char(readonly=True)
    http_status = fields.Integer(readonly=True)
    protocol_version = fields.Char(readonly=True)
    rpc_method = fields.Char('MCP method', readonly=True)
    tool_name = fields.Char('Tool', readonly=True, index=True)
    model_name = fields.Char('Model', readonly=True)
    record_ids = fields.Char('Records', readonly=True)
    record_count = fields.Integer(readonly=True)
    arguments = fields.Text(readonly=True)
    result = fields.Selection([('ok', 'Done'), ('refused', 'Refused'), ('error', 'Error')],
                              readonly=True, index=True)
    reason = fields.Text(readonly=True)
    duration_ms = fields.Integer('Duration (ms)', readonly=True)

    def write(self, vals):
        raise UserError(_('MCP log entries cannot be edited.'))

    def unlink(self):
        raise UserError(_('MCP log entries cannot be deleted. They are removed '
                          'automatically after the retention period.'))

    @api.model
    def _gc_logs(self):
        months = self.env['mcp.config'].get_settings()['log_retention_months'] or 12
        limit = fields.Datetime.now() - timedelta(days=30 * months)
        self.env.cr.execute('DELETE FROM mcp_request_log WHERE create_date < %s', [limit])
        if self.env.cr.rowcount:
            _logger.info('MCP: removed %s log entries older than %s months', self.env.cr.rowcount, months)
