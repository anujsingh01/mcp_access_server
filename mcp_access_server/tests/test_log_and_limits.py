from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import McpHttpCase


@tagged('post_install', '-at_install', 'mcp_access')
class TestLogAndLimits(McpHttpCase):

    def setUp(self):
        super().setUp()
        self.key = self.make_key(self.mcp_user)

    def test_log_cannot_be_edited_or_deleted(self):
        """Security test: a log entry cannot be edited or deleted from the screens or by a normal user."""
        self.rpc('ping', token=self.key)
        log = self.last_log()
        self.assertTrue(log)
        for env_user in (self.mcp_admin, self.env.user):
            with self.assertRaises(UserError):
                log.with_user(env_user).write({'result': 'ok', 'reason': 'changed'})
            with self.assertRaises(UserError):
                log.with_user(env_user).unlink()
        with self.assertRaises(UserError):
            log.sudo().write({'reason': 'changed'})
        with self.assertRaises(UserError):
            log.sudo().unlink()
        # Normal MCP users cannot even read the log.
        with self.assertRaises(AccessError):
            self.env['mcp.request.log'].with_user(self.mcp_user).search([]).read(['reason'])
        # Administrators can read it but not create entries by hand.
        self.assertTrue(self.env['mcp.request.log'].with_user(self.mcp_admin).search([('id', '=', log.id)]))
        with self.assertRaises(AccessError):
            self.env['mcp.request.log'].with_user(self.mcp_admin).create({'reason': 'fake'})

    def test_retention_cleanup(self):
        self.rpc('ping', token=self.key)
        log = self.last_log()
        self.env.cr.execute("UPDATE mcp_request_log SET create_date = now() - interval '400 days' WHERE id = %s",
                            [log.id])
        self.env['mcp.config'].set_setting('log_retention_months', 12)
        self.env['mcp.request.log']._gc_logs()
        self.assertFalse(self.env['mcp.request.log'].sudo().search([('id', '=', log.id)]))

    def test_request_limit_per_user(self):
        self.env['mcp.config'].set_setting('rate_limit_per_minute', 3)
        # Start from a clean counter for this user.
        self.env.cr.execute('DELETE FROM mcp_rate_counter')
        statuses = [self.rpc('ping', token=self.key).status_code for _i in range(4)]
        self.assertEqual(statuses[:3], [200, 200, 200])
        self.assertEqual(statuses[3], 429)
        log = self.last_log()
        self.assertEqual((log.result, log.reason), ('refused', 'request limit reached'))
        # Another user has their own counter.
        other_key = self.make_key(self.mcp_admin)
        self.assertEqual(self.rpc('ping', token=other_key).status_code, 200)

    def test_counter_is_one_atomic_row_per_minute(self):
        Counter = self.env['mcp.rate.counter']
        self.env.cr.execute('DELETE FROM mcp_rate_counter')
        values = [Counter._hit('user:test') for _i in range(5)]
        self.assertEqual(values, [1, 2, 3, 4, 5])
        self.env.cr.execute("SELECT count(*) FROM mcp_rate_counter WHERE bucket_key = 'user:test'")
        self.assertEqual(self.env.cr.fetchone()[0], 1)
