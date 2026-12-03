import ast
import json
from pathlib import Path

from psycopg2 import IntegrityError
from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged

from .common import ChargebackCase, MODULE, NOW


@tagged('post_install', '-at_install', 'chargeback_security')
class TestFoundation(ChargebackCase):
    def test_t01_install(self):
        module = self.env['ir.module.module'].search([('name', '=', MODULE)])
        self.assertEqual(module.state, 'installed')

    def test_t02_manifest(self):
        manifest = ast.literal_eval((Path(__file__).parents[1] / '__manifest__.py').read_text())
        self.assertEqual(manifest['depends'], ['mail', 'sale_stock', 'account_payment'])
        self.assertEqual(manifest['license'], 'OPL-1')
        self.assertEqual(manifest['version'], '20.0.5.0.0')

    def test_t03_provider(self):
        rec = self.as_user('gt.chargeback.provider', self.manager_a).create({
            'name': 'Second account', 'merchant_reference': 'SECOND', 'provider_type': 'stripe', 'company_id': self.company_a.id})
        self.assertEqual(rec.company_id, self.company_a)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            rec.write({'portal_url': 'http://example.com'})

    def test_t04_provider_security(self):
        with self.assertRaises(AccessError):
            self.as_user('gt.chargeback.provider').create({'name': 'Forbidden', 'merchant_reference': 'X'})
        self.assertIn(self.provider_a, self.as_user('gt.chargeback.provider').search([]))

    def test_t05_company_sequences(self):
        case = self.new_case()
        self.assertRegex(case.name, r'^CB/\d{4}/\d{5}$')
        other = self.as_user('gt.chargeback.case', self.agent_b).create({'provider_id': self.provider_b.id,
            'company_id': self.company_b.id, 'disputed_amount': 1, 'currency_id': self.usd.id})
        self.assertTrue(other.name)
        sequences = self.env['ir.sequence'].search([('code', '=', 'gt.chargeback.case'), ('company_id', 'in', (self.company_a | self.company_b).ids)])
        self.assertEqual(len(sequences), 2)

    def test_t06_valid_case(self):
        case = self.new_case(original_amount_verified=True, original_amount=850, original_currency_id=self.usd.id)
        self.assertEqual(case.state, 'draft')
        self.assertEqual(case.provider_id, self.provider_a)
        self.assertEqual(case.timeline_ids.event_type, 'created')

    def test_t07_duplicates(self):
        case = self.new_case(external_dispute_id=' DSP-DEMO-001 ')
        self.assertEqual(case.external_dispute_id, ' DSP-DEMO-001 ')
        self.assertEqual(case.normalized_dispute_id, 'DSP-DEMO-001')
        with self.assertRaises((ValidationError, IntegrityError)), self.cr.savepoint():
            self.new_case()
        self.new_case(external_dispute_id='dsp-demo-001')

    def test_t08_same_transaction(self):
        self.new_case()
        self.new_case(external_dispute_id='DSP-DEMO-002')
        self.assertEqual(self.as_user('gt.chargeback.case').search_count([('transaction_reference', '=', 'TX-DEMO-001')]), 2)

    def test_t09_missing_id(self):
        case = self.new_case(external_dispute_id='  ')
        with self.assertRaises(ValidationError):
            case.action_start_collection()
        self.assertEqual(case.state, 'draft')

    def test_t10_nonpositive(self):
        for amount in (0, -1, 0.001):
            with self.assertRaises((ValidationError, IntegrityError)), self.cr.savepoint():
                self.new_case(disputed_amount=amount)

    def test_t11_excess_amount(self):
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.new_case(original_amount_verified=True, original_amount=849, original_currency_id=self.usd.id)
        case = self.new_case(original_amount_verified=True, original_amount=1, original_currency_id=self.eur.id)
        self.assertEqual(case.original_currency_id, self.eur)

    def test_t12_unknown_amount(self):
        case = self.new_case()
        self.assertFalse(case.original_amount_verified)
        self.assertFalse(case.original_currency_id)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            case.write({'original_amount': 850})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            case.write({'original_amount_verified': True, 'original_amount': 0, 'original_currency_id': self.usd.id})

    def test_t13_rounding_conversion(self):
        case = self.new_case(disputed_amount=850.004, original_amount_verified=True, original_amount=850, original_currency_id=self.usd.id)
        self.assertEqual(case.conversion_status, 'unavailable')
        case.write({'conversion_date': NOW.date()})
        self.assertEqual(case.conversion_status, 'available')
        self.assertEqual(case.company_amount, 850)
        case.write({'currency_id': self.eur.id, 'conversion_date': '1900-01-01'})
        self.assertEqual(case.conversion_status, 'unavailable')
        for currency, rate in ((self.usd, 1), (self.eur, 0.8)):
            self.env['res.currency.rate'].create({'currency_id': currency.id, 'company_id': self.company_a.id, 'name': '2026-12-01', 'rate': rate})
        case.write({'conversion_date': NOW.date()})
        self.assertEqual(case.conversion_status, 'available')
        self.assertEqual(case.company_amount, self.eur._convert(case.disputed_amount, self.usd, self.company_a, NOW.date()))

    def test_t14_missing_deadline(self):
        case = self.new_case(deadline_verified=True)
        self.assertFalse(case.deadline_verified)
        self.assertEqual(case.deadline_status, 'unknown')
        self.assertFalse(case.overdue)
        self.assertIn(case, self.as_user('gt.chargeback.case').search([('deadline_status', '=', 'unknown')]))

    def test_t15_future_deadline(self):
        case = self.new_case(response_deadline=self.future(), deadline_verified=True, deadline_source='Synthetic provider notice')
        self.assertEqual(case.deadline_status, 'upcoming')
        self.assertEqual(case.remaining_hours, 72)
        self.assertIn(case, self.as_user('gt.chargeback.case').search([('deadline_status', '=', 'upcoming')]))

    def test_t16_overdue(self):
        case = self.new_case(response_deadline=self.future(-1), deadline_verified=True, deadline_source='Synthetic provider notice')
        self.assertEqual(case.deadline_status, 'overdue')
        self.assertTrue(case.overdue)
        self.assertEqual(case.state, 'draft')
        self.assertIn(case, self.as_user('gt.chargeback.case').search([('overdue', '=', True)]))

    def test_t17_deadline_boundaries(self):
        case = self.new_case(response_deadline=NOW, deadline_verified=True, deadline_source='Synthetic provider notice')
        self.assertEqual(case.deadline_status, 'due_soon')
        self.assertEqual(case._deadline_values(self.future(-48))[0], 'due_soon')
        self.assertEqual(case._deadline_values(self.future(-49))[0], 'upcoming')
        case.write({'response_deadline': self.future(48), 'deadline_verified': True, 'deadline_revision_reason': 'Boundary test'})
        self.assertEqual(case.deadline_status, 'due_soon')
        self.assertIn(case, self.as_user('gt.chargeback.case').search([('deadline_status', '=', 'due_soon')]))
        self.assertNotIn(case, self.as_user('gt.chargeback.case').search([('deadline_status', '!=', 'due_soon')]))

    def test_t18_revision_audit(self):
        case = self.new_case(response_deadline=self.future(), deadline_verified=True, deadline_source='Synthetic provider notice')
        with self.assertRaises(ValidationError):
            case.write({'response_deadline': self.future(96)})
        case.write({'response_deadline': self.future(96), 'deadline_revision_reason': 'Provider extended response window'})
        event = case.timeline_ids.filtered(lambda e: e.event_type == 'deadline_revised')
        self.assertEqual(event.reason, 'Provider extended response window')
        self.assertEqual(event.acting_user_id, self.agent_a)
        self.assertEqual(json.loads(event.previous_value)['deadline'], fields.Datetime.to_string(self.future()))
        self.assertFalse(case.deadline_verified)

    def test_t19_collection(self):
        case = self.new_case()
        case.action_start_collection()
        self.assertEqual(case.state, 'collecting')
        self.assertEqual(case.timeline_ids.filtered(lambda e: e.event_type == 'collection').new_value, 'collecting')

    def test_t20_invalid_transition(self):
        case = self.new_case()
        case.action_start_collection()
        with self.assertRaises(ValidationError):
            case.action_start_collection()
        with self.assertRaises(AccessError):
            case.action_cancel()

    def test_t21_state_bypass(self):
        case = self.new_case()
        for state in ('approved', 'closed', 'collecting', 'cancelled'):
            with self.assertRaises(AccessError):
                case.with_context(allow_state_write=True).write({'state': state})
        with self.assertRaises(AccessError):
            self.new_case(state='approved')
        with self.assertRaises(AccessError):
            case.with_user(self.manager_a).write({'state': 'collecting'})

    def test_t22_configuration(self):
        for model, record in [('gt.chargeback.provider', self.provider_a), ('gt.chargeback.reason', self.reason_a), ('gt.chargeback.requirement', self.requirement_a)]:
            with self.assertRaises(AccessError):
                self.as_user(model).browse(record.id).write({'name': 'Changed'})
        with self.assertRaises(AccessError):
            self.as_user('gt.chargeback.reason', self.reviewer_a).browse(self.reason_a.id).write({'name': 'Changed'})

    def test_t23_unauthorized(self):
        case = self.new_case()
        for model in ('case', 'provider', 'reason', 'requirement', 'timeline', 'policy'):
            with self.assertRaises(AccessError):
                self.as_user('gt.chargeback.' + model, self.outsider).search([])
        with self.assertRaises(AccessError):
            case.with_user(self.outsider).action_start_collection()
        with self.assertRaises(AccessError), self.cr.savepoint():
            self.outsider.with_user(self.outsider).write({'group_ids': [(4, self.env.ref(MODULE + '.group_manager').id)]})

    def test_t24_company_access(self):
        case = self.new_case()
        foreign = self.as_user('gt.chargeback.case', self.agent_b).browse(case.id)
        self.assertFalse(self.as_user('gt.chargeback.case', self.agent_b).search([('id', '=', case.id)]))
        self.assertFalse(self.as_user('gt.chargeback.case', self.agent_b).name_search(case.name))
        with self.assertRaises(AccessError):
            foreign.read(['name'])
        with self.assertRaises(AccessError):
            foreign.write({'notes': 'Forbidden'})
        with self.assertRaises(AccessError):
            foreign.action_start_collection()
        with self.assertRaises(AccessError):
            self.as_user('gt.chargeback.case').with_context(allowed_company_ids=[self.company_b.id]).search([])

    def test_t25_foreign_provider(self):
        with self.assertRaises((AccessError, UserError)), self.cr.savepoint():
            self.new_case(provider_id=self.provider_b.id)

    def test_t26_foreign_reason(self):
        with self.assertRaises((AccessError, UserError)), self.cr.savepoint():
            self.new_case(reason_id=self.reason_b.id)

    def test_t27_foreign_requirement(self):
        with self.assertRaises((AccessError, UserError)), self.cr.savepoint():
            self.as_user('gt.chargeback.requirement', self.manager_a).create({'name': 'Forbidden', 'code': 'foreign',
                'company_id': self.company_a.id, 'reason_id': self.reason_b.id, 'category': 'order'})

    def test_t28_assignment(self):
        case = self.new_case()
        with self.assertRaises(AccessError):
            case.write({'user_id': self.reviewer_a.id})
        manager_case = case.with_user(self.manager_a)
        for user in (self.outsider, self.agent_b):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                manager_case.write({'user_id': user.id})
        manager_case.write({'user_id': self.reviewer_a.id})
        self.assertEqual(case.user_id, self.reviewer_a)
        self.assertEqual(case.timeline_ids.filtered(lambda e: e.event_type == 'assignment').acting_user_id, self.manager_a)

    def test_t29_audit_write(self):
        event = self.new_case().timeline_ids
        with self.assertRaises(AccessError):
            event.with_user(self.manager_a).write({'reason': 'Forged'})

    def test_t30_audit_delete(self):
        with self.assertRaises(AccessError):
            self.new_case().timeline_ids.with_user(self.manager_a).unlink()

    def test_t31_audit_forgery(self):
        case = self.new_case()
        with self.assertRaises(AccessError):
            self.as_user('gt.chargeback.timeline', self.manager_a).with_context(allow_audit=True).create({
                'case_id': case.id, 'company_id': self.company_a.id, 'event_type': 'created',
                'event_datetime': NOW, 'acting_user_id': self.manager_a.id, 'description': 'Forged'})
        with self.assertRaises(AccessError):
            case.write({'timeline_ids': [(0, 0, {'event_type': 'created'})]})

    def test_t32_case_delete(self):
        case = self.new_case()
        for user in (self.agent_a, self.manager_a):
            with self.assertRaises(AccessError):
                case.with_user(user).unlink()

    def test_t33_chatter_activity_attachment(self):
        case = self.new_case()
        message = case.message_post(body='Synthetic internal evidence discussion', message_type='comment', subtype_xmlid='mail.mt_note')
        activity = self.as_user('mail.activity').create({'res_model_id': self.env['ir.model']._get_id('gt.chargeback.case'),
            'res_id': case.id, 'activity_type_id': self.env.ref('mail.mail_activity_data_todo').id, 'user_id': self.agent_a.id})
        attachment = self.as_user('ir.attachment').create({'name': 'synthetic.txt', 'raw': b'Synthetic test', 'res_model': case._name, 'res_id': case.id})
        for user in (self.agent_b, self.outsider):
            with self.assertRaises(AccessError):
                case.with_user(user).message_post(body='Forbidden')
            for record, fields in ((message, ['body']), (activity, ['summary']), (attachment, ['raw'])):
                with self.assertRaises(AccessError):
                    record.with_user(user).with_context(allowed_company_ids=user.company_ids.ids).read(fields)
            with self.assertRaises(AccessError):
                case.message_subscribe(partner_ids=user.partner_id.ids)
            with self.assertRaises(AccessError):
                case.message_post(body='Forbidden recipient', partner_ids=user.partner_id.ids)

    def test_t34_rollback(self):
        case = self.new_case()
        count = len(case.timeline_ids)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            case.write({'response_decision': 'contest', 'disputed_amount': -2})
        case.invalidate_recordset()
        self.assertEqual(case.response_decision, 'undecided')
        self.assertEqual(len(case.timeline_ids), count)
        invalid = self.new_case(external_dispute_id=False)
        with self.assertRaises(ValidationError):
            (case | invalid).action_start_collection()
        self.assertEqual(case.state, 'draft')

    def test_t35_seed_idempotency(self):
        counts = [self.env[m].with_context(active_test=False).search_count([('company_id', '=', self.company_a.id)]) for m in
                  ('gt.chargeback.reason', 'gt.chargeback.requirement', 'gt.chargeback.policy')]
        self.reason_a.write({'name': 'Customized internal label', 'active': False})
        self.company_a._seed_chargeback_configuration()
        self.company_a._seed_chargeback_configuration()
        self.assertEqual(counts, [self.env[m].with_context(active_test=False).search_count([('company_id', '=', self.company_a.id)]) for m in
                                 ('gt.chargeback.reason', 'gt.chargeback.requirement', 'gt.chargeback.policy')])
        self.assertEqual(self.reason_a.name, 'Customized internal label')
        self.assertFalse(self.reason_a.active)

    def test_t36_upgrade_contract(self):
        # Real upgrade/data-preservation validation is run separately by lifecycle.py.
        self.assertEqual(len(self.reason_a), 1)
        self.assertTrue(self.env.ref(MODULE + '.view_case_form'))

    def test_t37_provider_archive(self):
        case = self.new_case()
        with self.assertRaises(AccessError):
            self.provider_a.with_user(self.manager_a).unlink()
        self.provider_a.with_user(self.manager_a).write({'active': False})
        self.assertEqual(case.provider_id, self.provider_a)
        with self.assertRaises(ValidationError):
            case.action_start_collection()

    def test_t38_views_menus(self):
        case_model = self.as_user('gt.chargeback.case')
        for kind in ('list', 'form', 'search'):
            result = case_model.get_view(self.env.ref(MODULE + '.view_case_' + kind).id, kind)
            self.assertTrue(result['arch'])
        self.assertEqual(self.env.ref(MODULE + '.menu_config').group_ids, self.env.ref(MODULE + '.group_manager'))
        for key in ('cases', 'my_cases', 'due_soon', 'overdue'):
            self.assertEqual(self.env.ref(MODULE + '.action_' + key).res_model, 'gt.chargeback.case')

    def test_t39_manager_cancellation(self):
        case = self.new_case().with_user(self.manager_a)
        with self.assertRaises(ValidationError):
            case.action_cancel()
        case.write({'cancellation_reason': 'Synthetic duplicate notice withdrawn'})
        case.action_cancel()
        self.assertEqual(case.state, 'cancelled')
        self.assertEqual(case.timeline_ids.filtered(lambda e: e.event_type == 'cancelled').reason, case.cancellation_reason)
        with self.assertRaises(AccessError):
            case.write({'notes': 'Post-cancellation edit'})

    def test_t40_decision_event(self):
        case = self.new_case()
        case.write({'response_decision': 'contest'})
        self.assertEqual(case.timeline_ids.filtered(lambda e: e.event_type == 'decision').new_value, 'contest')

    def test_t41_currency_datetime_policy(self):
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.new_case(transaction_at=self.future())
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_a.id)])
        with self.assertRaises(ValidationError), self.cr.savepoint():
            policy.write({'due_soon_hours': 0})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.new_case(response_deadline=self.future(), deadline_verified=True)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.new_case(source_timezone='Invalid/Timezone')

    def test_t42_direct_mail_recipient_bypass(self):
        case = self.new_case()
        message = case.message_post(body='Internal')
        with self.assertRaises(AccessError), self.cr.savepoint():
            message.write({'partner_ids': [(4, self.outsider.partner_id.id)]})
        with self.assertRaises(AccessError), self.cr.savepoint():
            message.write({'partner_cc_ids': [(4, self.agent_b.partner_id.id)]})
        with self.assertRaises(AccessError), self.cr.savepoint():
            message.write({'chargeback_case_id': False})

    def test_t43_private_attachments(self):
        case = self.new_case()
        attachment = self.as_user('ir.attachment').create({'name': 'private.txt', 'raw': b'Synthetic', 'res_model': case._name, 'res_id': case.id})
        for vals in ({'public': True}, {'access_token': 'forged-token'}, {'chargeback_case_id': False}):
            with self.assertRaises(AccessError), self.cr.savepoint():
                attachment.write(vals)

    def test_t44_activity_assignee(self):
        case = self.new_case()
        for user in (self.outsider, self.agent_b):
            with self.assertRaises(AccessError), self.cr.savepoint():
                self.as_user('mail.activity').create({'res_model_id': self.env['ir.model']._get_id(case._name),
                    'res_id': case.id, 'user_id': user.id, 'activity_type_id': self.env.ref('mail.mail_activity_data_todo').id})

    def test_t45_all_configuration_company_boundaries(self):
        case = self.new_case()
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_a.id)])
        for record in (self.provider_a, self.reason_a, self.requirement_a, policy, case.timeline_ids):
            model = self.as_user(record._name, self.agent_b)
            self.assertFalse(model.search([('id', 'in', record.ids)]))
            self.assertFalse(set(record.ids) & {rid for rid, name in model.name_search(record.display_name)})
            with self.assertRaises(AccessError):
                model.browse(record.ids).read(['company_id'])

    def test_t46_context_cannot_select_reserved_state(self):
        model = self.as_user('gt.chargeback.case').with_context(default_state='approved', default_name='FORGED')
        case = model.create({'provider_id': self.provider_a.id, 'company_id': self.company_a.id, 'disputed_amount': 1})
        self.assertEqual(case.state, 'draft')
        self.assertNotEqual(case.name, 'FORGED')

    def test_t47_inactive_currency(self):
        self.eur.active = False
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.new_case(currency_id=self.eur.id)

    def test_t48_configuration_ownership_immutable(self):
        for rec in (self.provider_a, self.reason_a, self.requirement_a):
            with self.assertRaises(ValidationError):
                rec.write({'company_id': self.company_b.id})

    def test_t49_custom_warning_policy(self):
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_a.id)])
        policy.due_soon_hours = 96
        case = self.new_case(response_deadline=self.future(72), deadline_verified=True, deadline_source='Synthetic provider notice')
        self.assertEqual(case.deadline_status, 'due_soon')
        self.assertIn(case, self.as_user('gt.chargeback.case').search([('deadline_status', 'in', ['due_soon'])]))
        self.assertNotIn(case, self.as_user('gt.chargeback.case').search([('deadline_status', 'not in', ['due_soon'])]))

    def test_t50_review_role_collection(self):
        case = self.new_case().with_user(self.reviewer_a)
        case.action_start_collection()
        self.assertEqual(case.state, 'collecting')
        with self.assertRaises(AccessError):
            case.action_cancel()

    def test_t51_deadline_metadata_history(self):
        case = self.new_case(response_deadline=self.future(), deadline_source='Initial notice')
        with self.assertRaises(ValidationError):
            case.write({'deadline_source': 'Revised notice'})
        case.write({'deadline_source': 'Revised notice', 'source_timezone': 'Asia/Kolkata',
                    'deadline_verified': True, 'deadline_revision_reason': 'Source checked by agent'})
        event = case.timeline_ids.filtered(lambda e: e.event_type == 'deadline_revised')
        self.assertEqual(json.loads(event.previous_value)['source'], 'Initial notice')
        self.assertEqual(json.loads(event.new_value)['timezone'], 'Asia/Kolkata')
        self.assertTrue(json.loads(event.new_value)['verified'])
        case.write({'response_deadline': False, 'deadline_revision_reason': 'Provider withdrew date'})
        self.assertFalse(case.deadline_verified)
        self.assertEqual(case.deadline_status, 'unknown')

    def test_t52_archive_cancelled_history(self):
        case = self.new_case().with_user(self.manager_a)
        case.write({'cancellation_reason': 'Synthetic withdrawal'})
        case.action_cancel()
        count = len(case.timeline_ids)
        case.write({'active': False})
        self.assertEqual(len(case.timeline_ids), count)
        self.assertEqual(case.state, 'cancelled')

    def test_t53_manager_default_assignment(self):
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_a.id)])
        policy.default_user_id = self.reviewer_a
        case = self.new_case()
        self.assertEqual(case.user_id, self.agent_a)
        managed = self.as_user('gt.chargeback.case', self.manager_a).create({'company_id': self.company_a.id,
            'provider_id': self.provider_a.id, 'disputed_amount': 1})
        self.assertEqual(managed.user_id, self.reviewer_a)
