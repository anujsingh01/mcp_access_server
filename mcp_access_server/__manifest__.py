{
    'name': 'Odoo MCP Server – AI Agent Connector',
    'version': '17.0.1.0.0',
    'category': 'Productivity',
    'summary': 'Connect your Odoo ERP with AI agents through Model Context Protocol (MCP).',
    'description': """
Odoo MCP Server – AI Agent Connector

Connect your Odoo ERP with AI agents through Model Context Protocol (MCP).

MCP address, OAuth sign-in with administrator approval of each AI app,
read tools, request log,
request limits per user per minute, MCP Access Groups (models, hidden
fields, tools, AI apps and data scope per group), and changes held as
pending until the user confirms them or a manager approves them.

Activation: right after installation an administrator verifies a mobile number
with an OTP (Go4WhatsUp service: name, email and mobile are sent to it). Until
then the MCP server refuses every request.
""",
    'author': 'Inwizards Software Technology Pvt Ltd',
    'license': 'OPL-1',
    'images': ['static/description/mcp_flow.gif', 'static/description/banner.png'],
    'depends': ['base_setup', 'web', 'mail'],
    'external_dependencies': {'python': ['requests']},
     'live_test_url': 'https://pos.onlineemenu.com/web/login?db=pos_emenu2&du=test8',
    'data': [
        'security/mcp_security.xml',
        'security/ir.model.access.csv',
        'data/mcp_data.xml',
        'data/mcp_tool_data.xml',
        'views/mcp_access_group_views.xml',
        'views/mcp_pending_change_views.xml',
        'views/mcp_oauth_views.xml',
        'views/mcp_request_log_views.xml',
        'views/res_config_settings_views.xml',
        'views/oauth_templates.xml',
        'wizard/mcp_add_app_models_views.xml',
        'views/mcp_registration_views.xml',
        'views/menus.xml',
    ],
    'post_init_hook': '_post_init_create_example_groups',
    'installable': True,
    'application': True,
}
