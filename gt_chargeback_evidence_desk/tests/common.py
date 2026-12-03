from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests.common import TransactionCase, new_test_user


MODULE = 'gt_chargeback_evidence_desk'
NOW = datetime(2026, 12, 3, 12, 0, 0)


class ChargebackCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.usd = cls.env.ref('base.USD')
        cls.eur = cls.env.ref('base.EUR')
        (cls.usd | cls.eur).write({'active': True})
        cls.company_a = cls.env['res.company'].create({'name': 'Chargeback Fixture Company A', 'currency_id': cls.usd.id})
        cls.company_b = cls.env['res.company'].create({'name': 'Chargeback Company B', 'currency_id': cls.usd.id})
        cls.agent_a = cls.make_user('cb_agent_a', 'agent', cls.company_a)
        cls.reviewer_a = cls.make_user('cb_reviewer_a', 'reviewer', cls.company_a)
        cls.manager_a = cls.make_user('cb_manager_a', 'manager', cls.company_a)
        cls.agent_b = cls.make_user('cb_agent_b', 'agent', cls.company_b)
        cls.outsider = new_test_user(cls.env, login='cb_unauthorized', company_id=cls.company_a.id)
        cls.provider_a = cls.env['gt.chargeback.provider'].create({'name': 'Stripe Demo Account', 'company_id': cls.company_a.id,
            'provider_type': 'stripe', 'merchant_reference': 'MERCHANT-A'})
        cls.provider_b = cls.env['gt.chargeback.provider'].create({'name': 'Stripe Company B', 'company_id': cls.company_b.id,
            'provider_type': 'stripe', 'merchant_reference': 'MERCHANT-B'})
        cls.reason_a = cls.env['gt.chargeback.reason'].search([('company_id', '=', cls.company_a.id), ('code', '=', 'not_received')])
        cls.reason_b = cls.env['gt.chargeback.reason'].search([('company_id', '=', cls.company_b.id), ('code', '=', 'not_received')])
        cls.requirement_a = cls.env['gt.chargeback.requirement'].search([('reason_id', '=', cls.reason_a.id)])

    @classmethod
    def make_user(cls, login, role, company):
        return new_test_user(cls.env, login=login, groups=f'base.group_user,{MODULE}.group_{role}', company_id=company.id)

    def setUp(self):
        super().setUp()
        self.clock = patch.object(fields.Datetime, 'now', return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def as_user(self, model, user=None):
        user = user or self.agent_a
        return self.env[model].with_user(user).with_context(allowed_company_ids=user.company_ids.ids,
            mail_create_nosubscribe=True, mail_notrack=True, tracking_disable=True)

    def new_case(self, **extra):
        vals = dict(provider_id=self.provider_a.id, company_id=self.company_a.id, reason_id=self.reason_a.id,
                    currency_id=self.usd.id, external_dispute_id='DSP-DEMO-001', transaction_reference='TX-DEMO-001',
                    disputed_amount=850, received_at=NOW)
        vals.update(extra)
        return self.as_user('gt.chargeback.case').create(vals)

    def future(self, hours=72):
        return NOW + timedelta(hours=hours)
