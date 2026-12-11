"""The effective MCP access of one user, built from their MCP Access Groups.

Rules (summary section 5.5 and the approved decisions):
* A user in no group has no MCP access.
* Access adds up: a model is allowed if any group allows it; the tools are
  the union of the groups' tools.
* Data scope: each group gives a domain per model; the domains are OR-ed, so
  the widest scope wins.
* Hidden fields: a field is hidden if ANY group that allows the model hides it.
* Changes: an operation (create, update, post note) is allowed on a model if
  any group allows it. Manager approval is the strictest rule: it is needed
  if any of the user's groups that list the model requires it.
* Everything here only narrows: the tools still run as the user, so Odoo
  access rights and record rules apply on top.
"""
from odoo.osv import expression


class ModelRule:
    __slots__ = ('hidden', 'domains', 'operations', 'needs_approval', 'approver_ids')

    def __init__(self):
        self.hidden = set()
        self.domains = []
        self.operations = set()      # subset of {'create', 'update', 'note'}
        self.needs_approval = False
        self.approver_ids = set()

    def domain(self):
        if not self.domains:
            return expression.FALSE_DOMAIN
        return expression.OR(self.domains)


class Policy:

    def __init__(self, group_ids=(), models=None, tools=()):
        self.group_ids = list(group_ids)
        self.models = models or {}     # model name -> ModelRule
        self.tools = set(tools)

    @property
    def has_access(self):
        return bool(self.group_ids)

    def allows_model(self, model_name):
        return model_name in self.models

    def hidden(self, model_name):
        rule = self.models.get(model_name)
        return rule.hidden if rule else set()

    def domain(self, model_name):
        rule = self.models.get(model_name)
        return rule.domain() if rule else expression.FALSE_DOMAIN

    def allows(self, model_name, operation):
        rule = self.models.get(model_name)
        return bool(rule) and operation in rule.operations

    def needs_approval(self, model_name):
        rule = self.models.get(model_name)
        return bool(rule) and rule.needs_approval
