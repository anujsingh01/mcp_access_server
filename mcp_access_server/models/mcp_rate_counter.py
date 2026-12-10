from odoo import api, fields, models


class McpRateCounter(models.Model):
    """Request counter per user (or IP) per minute.

    Stored in PostgreSQL and incremented with a single atomic upsert, so the
    limit holds across several Odoo workers without Redis or shared memory.
    """
    _name = 'mcp.rate.counter'
    _description = 'MCP Request Counter'
    _log_access = False

    bucket_key = fields.Char(required=True)
    window_start = fields.Datetime(required=True)
    count = fields.Integer(required=True, default=0)

    _bucket_window_unique = models.Constraint('UNIQUE (bucket_key, window_start)',
                                              'One counter per key and minute.')

    @api.model
    def _hit(self, bucket_key):
        """Count one request in the current minute and return the new total."""
        self.env.cr.execute("""
            INSERT INTO mcp_rate_counter (bucket_key, window_start, count)
            VALUES (%s, date_trunc('minute', now() at time zone 'utc'), 1)
            ON CONFLICT (bucket_key, window_start)
            DO UPDATE SET count = mcp_rate_counter.count + 1
            RETURNING count
        """, [bucket_key])
        return self.env.cr.fetchone()[0]

    @api.model
    def _gc(self):
        self.env.cr.execute("""
            DELETE FROM mcp_rate_counter
            WHERE window_start < (now() at time zone 'utc') - interval '1 hour'
        """)
