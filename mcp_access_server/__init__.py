from . import models
from . import controllers
from . import wizard


def _post_init_create_example_groups(env):
    env['mcp.access.group']._create_example_groups()
