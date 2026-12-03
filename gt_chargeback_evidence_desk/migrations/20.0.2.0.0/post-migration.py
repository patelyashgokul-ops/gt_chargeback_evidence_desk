"""Initialize eligible Phase 1 cases without replacing any historical values."""
from odoo import api, SUPERUSER_ID


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    cases = env['gt.chargeback.case'].with_context(active_test=False).search([
        ('state', '=', 'collecting'), ('checklist_revision', '=', 0)])
    for case in cases:
        case.with_company(case.company_id).action_initialize_checklist()
