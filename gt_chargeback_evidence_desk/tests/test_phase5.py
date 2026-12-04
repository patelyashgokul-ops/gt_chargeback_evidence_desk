"""Actual ORM integration checks; synthetic fixtures and existing business actions."""
import csv
import io
from datetime import datetime
from datetime import timedelta
from unittest.mock import patch

from odoo import fields, Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged, HttpCase
from odoo.tests.common import ChromeBrowser
from .common import NOW, MODULE
from .test_phase4 import TestPhase4, TestPhase4Http
from .test_evidence import document
from ..models.analytics import safe_text
from ..models import dashboard as dashboard_module


@tagged('post_install', '-at_install', 'chargeback_phase5', '-chargeback_phase4')
class TestPhase5(TestPhase4):
    def dashboard(self, filters=None, user=None):
        return self.as_user('gt.chargeback.dashboard', user).get_dashboard_data(filters)

    def cards(self, data):
        return {c['key']: c for c in data['cards']}

    def process(self, case):
        case.with_user(self.manager_a)._process_reminders(fields.Datetime.now())
        case.invalidate_recordset()

    def wizard5(self, **values):
        return self.as_user('gt.chargeback.analytics.wizard', self.manager_a).create(dict(company_id=self.company_a.id, **values))

    def test_empty(self):
        d = self.dashboard()
        self.assertEqual(self.cards(d)['total']['count'], 0)
        self.assertEqual(d['financial'], [])
        self.assertEqual(d['activity'], [])

    def test_verified_deadline_queries_do_not_grow_per_case(self):
        def counts():
            self.env.invalidate_all()
            before=self.env.cr.sql_log_count
            self.dashboard()
            dashboard_queries=self.env.cr.sql_log_count-before
            self.env.invalidate_all()
            cases=self.as_user('gt.chargeback.case').search([])
            before=self.env.cr.sql_log_count
            cases.read(['deadline_status'])
            return dashboard_queries,self.env.cr.sql_log_count-before
        for i in range(10):
            self.new_case(external_dispute_id='QUERY-%s'%i,response_deadline=fields.Datetime.now()+timedelta(hours=24),deadline_verified=True,deadline_source='Synthetic notice')
        small=counts()
        for i in range(10,50):
            self.new_case(external_dispute_id='QUERY-%s'%i,response_deadline=fields.Datetime.now()+timedelta(hours=24),deadline_verified=True,deadline_source='Synthetic notice')
        large=counts()
        self.assertLessEqual(large[0],small[0]+10,'Dashboard repeats policy queries per case')
        self.assertLessEqual(large[1],small[1]+5,'Deadline list repeats policy queries per case')

    def test_batched_deadlines_keep_company_thresholds_separate(self):
        policies=self.env['gt.chargeback.policy']
        policies.search([('company_id','=',self.company_a.id)]).due_soon_hours=72
        policies.search([('company_id','=',self.company_b.id)]).due_soon_hours=12
        deadline=fields.Datetime.now()+timedelta(hours=24)
        a=self.new_case(response_deadline=deadline,deadline_verified=True,deadline_source='Synthetic A notice')
        b=self.as_user('gt.chargeback.case',self.agent_b).create({'company_id':self.company_b.id,'provider_id':self.provider_b.id,'reason_id':self.reason_b.id,'currency_id':self.usd.id,'disputed_amount':100,'external_dispute_id':'THRESHOLD-B','response_deadline':deadline,'deadline_verified':True,'deadline_source':'Synthetic B notice'})
        user=self.make_user('cb_release_thresholds','manager',self.company_a)
        user.write({'company_ids':[Command.link(self.company_b.id)]})
        cases=self.as_user('gt.chargeback.case',user).browse([a.id,b.id])
        self.assertEqual(cases.mapped('deadline_status'),['due_soon','upcoming'])
        self.assertEqual(self.cards(self.dashboard(user=user))['due_soon']['count'],1)

    def test_management_usd_amounts_keep_two_decimal_places(self):
        self.new_case(disputed_amount=850)
        wizard=self.wizard5()
        html,_=self.env['ir.actions.report'].with_user(self.manager_a).with_context(allowed_company_ids=self.company_a.ids)._render_qweb_html(MODULE+'.action_management_pdf',wizard.ids)
        self.assertIn(b'850.00',html)

    def test_card_drilldown_reconciles(self):
        c = self.prepared(complete=False, response_deadline=self.future(-1))
        d = self.dashboard()
        for card in d['cards']:
            with self.subTest(card=card['key']):
                records = self.as_user('gt.chargeback.case').search(card['action']['domain'])
                self.assertEqual(len(records), card['count'])
        self.assertEqual(self.cards(d)['overdue']['count'], 1)
        self.assertEqual(self.cards(d)['missing']['count'], 1)
        self.assertEqual(d['attention'][0]['id'], c.id)

    def test_review_correction_dashboard_workflow_unit_package(self):
        review=self.requested();c=review.case_id.with_user(self.agent_a)
        self.assertEqual(self.cards(self.dashboard())['review']['count'],1)
        review.action_start();review.line_ids._decide('rejected','Synthetic unreadable document')
        old=review.line_ids.evidence_id
        review._finish('changes_requested','Synthetic correction','Upload a legible replacement')
        cards=self.cards(self.dashboard())
        self.assertEqual(cards['changes']['count'],1)
        self.assertEqual(cards['missing']['count'],1)
        self.assertEqual(cards['rejected']['count'],1)
        self.as_user('gt.chargeback.evidence')._upload(c,{'category':'other','title':'Legible replacement','source_description':'Synthetic replacement',
            'evidence_date':fields.Date.today()},document(color='replaced'),'replacement.pdf',previous=old)
        c.action_request_review();renewed=c.current_review_id.with_user(self.reviewer_a)
        renewed.action_start();renewed.line_ids._decide('accepted');renewed._approve()
        self.assertEqual(self.cards(self.dashboard())['approved']['count'],1)
        p=self.pack(c)
        self.assertEqual(self.cards(self.dashboard())['ready']['count'],1)
        self.submit(c,p)
        self.assertEqual(self.cards(self.dashboard())['submitted']['count'],1)
        self.as_user('gt.chargeback.outcome',self.manager_a)._record(c.with_user(self.manager_a),{
            'outcome_type':'won','decision_at':NOW,'source':'Synthetic provider','explanation':'Synthetic confirmed external result'},True)
        cards=self.cards(self.dashboard())
        self.assertEqual(cards['open']['count'],0)
        self.assertEqual(cards['closed']['count'],1)
        self.assertEqual(cards['settlement']['count'],1)
        self.assertEqual(review.status,'changes_requested')
        self.assertFalse(old.active)

    def test_old_urgent_not_hidden(self):
        c = self.prepared(received_at=NOW-timedelta(days=60), response_deadline=self.future(-1))
        d = self.dashboard({'date_from': NOW.date().isoformat()})
        self.assertEqual(self.cards(d)['total']['count'], 0)
        self.assertEqual(self.cards(d)['overdue']['count'], 1)
        self.assertEqual(d['attention'][0]['id'], c.id)

    def test_isolation(self):
        c = self.new_case()
        self.as_user('gt.chargeback.case', self.agent_b).create({'company_id': self.company_b.id, 'provider_id': self.provider_b.id, 'reason_id': self.reason_b.id, 'disputed_amount': 100, 'currency_id': self.usd.id, 'external_dispute_id': 'OTHER'})
        for filters in ({'company_id': self.company_b.id}, {'provider_id': self.provider_b.id}, {'reason_id': self.reason_b.id}, {'user_id': self.agent_b.id}):
            with self.subTest(filters=filters), self.assertRaises(AccessError):
                self.dashboard(filters)
        self.assertEqual(self.cards(self.dashboard())['total']['count'], 1)
        self.assertTrue(all(e['case_id']==c.id for e in self.dashboard()['activity']))

    def test_dates_and_user(self):
        self.new_case()
        for filters in ({'provider_id': self.provider_a.id}, {'user_id': self.agent_a.id}, {'reason_id': self.reason_a.id},
                        {'date_from': '2026-12-03', 'date_to': '2026-12-03'}):
            self.assertEqual(self.cards(self.dashboard(filters))['total']['count'], 1)
        self.assertEqual(self.cards(self.dashboard({'date_to': '2026-12-02'}))['total']['count'], 0)

    def test_invalid_dates(self):
        for filters in ({'date_from': 'bad'}, {'date_from': '2026-12-04', 'date_to': '2026-12-03'}, {'date_to': [1]}, {'date_from': '9999-99-99'}):
            with self.subTest(filters=filters), self.assertRaises(ValidationError):
                self.dashboard(filters)

    def test_unsafe_filters(self):
        for filters in ({'domain': []}, {'model': 'res.users'}, {'provider_id': [1]}, {'company_id': '1'}, {'reason_id': True}):
            with self.subTest(filters=filters), self.assertRaises(ValidationError):
                self.dashboard(filters)

    def test_no_role(self):
        for user in (self.outsider, self.portal, self.env.ref('base.public_user')):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.dashboard(user=user)

    def test_authorized_roles(self):
        self.new_case()
        for user in (self.agent_a,self.reviewer_a,self.manager_a):
            self.assertEqual(self.cards(self.dashboard(user=user))['total']['count'],1)

    def test_outcome_ratios_do_not_count_partial_as_full_win(self):
        for index,outcome in enumerate(('won','lost','accepted','partially_won','withdrawn')):
            c=self.prepared(external_dispute_id='RATIO-%s'%index)
            self.as_user('gt.chargeback.outcome',self.manager_a)._record(c.with_user(self.manager_a),{
                'outcome_type':outcome,'decision_at':NOW,'source':'Synthetic provider','explanation':'Synthetic confirmed closure'},True)
        d=self.dashboard()
        self.assertEqual(d['full_win_rate'],25)
        self.assertEqual(self.cards(d)['partially_won']['count'],1)
        self.assertEqual(self.cards(d)['withdrawn']['count'],1)

    def test_internal_reminders_make_no_external_or_financial_actions(self):
        c=self.prepared(response_deadline=self.future(2))
        models=('account.move','account.payment','payment.transaction')
        before={m:[(r.id,r.write_date) for r in self.env[m].search([])] for m in models}
        with patch('requests.sessions.Session.request',side_effect=AssertionError('Reminder made an external network request')):
            self.process(c)
        self.assertEqual(c.state,'collecting')
        self.assertFalse(c.submission_ids or c.outcome_ids or c.financial_event_ids)
        self.assertEqual(before,{m:[(r.id,r.write_date) for r in self.env[m].search([])] for m in models})

    def test_deadline_buckets(self):
        service = self.as_user('gt.chargeback.dashboard')
        for hours, expected in [(-1, 'overdue'), (0, '24h'), (24, '24h'), (24.001, '72h'), (72, '72h'), (72.001, '7d'), (168, '7d'), (169, 'later')]:
            c = self.new_case(response_deadline=self.future(hours), deadline_verified=True, deadline_source='Synthetic', external_dispute_id=str(hours))
            self.assertEqual(service._attention(c, NOW), expected)
        self.assertEqual(self.cards(self.dashboard())['overdue']['count'], 1)
        self.assertEqual(self.cards(self.dashboard())['due_soon']['count'], 3)

    def test_unknown_and_unverified(self):
        self.new_case()
        self.new_case(external_dispute_id='UNVERIFIED', response_deadline=self.future(-2))
        d = self.dashboard()
        self.assertEqual(self.cards(d)['unknown']['count'], 2)
        self.assertEqual(self.cards(d)['overdue']['count'], 0)

    def test_cancelled_closed_submitted_excluded(self):
        c = self.new_case(response_deadline=self.future(-2))
        for state in ('submitted', 'closed', 'cancelled'):
            c._workflow_write({'state': state})
            self.assertFalse(self.dashboard()['attention'])
            self.assertEqual(c.deadline_status, 'completed')
            self.assertNotIn(c, self.as_user('gt.chargeback.case').search([('deadline_status', '=', 'overdue')]))

    def test_approved_exception_not_missing(self):
        c = self.prepared(complete=False, response_deadline=self.future(2))
        exception = self.exception(c)
        exception.with_user(self.manager_a)._decide('approved', 'Verified mandatory exception')
        # Applicable exception decisions are bound to their review fingerprint.
        c.action_request_review()
        self.assertFalse(self.as_user('gt.chargeback.dashboard')._missing(c))
        self.process(c)
        self.assertFalse(c.reminder_ids.filtered(lambda r:r.kind=='missing'))

    def test_lightweight_package(self):
        c = self.approved()
        self.assertEqual(self.cards(self.dashboard())['no_package']['count'], 1)
        p = self.pack(c)
        with patch.object(type(p), '_verify_package_integrity', side_effect=AssertionError('Dashboard must not hash binary files')):
            self.assertEqual(self.cards(self.dashboard())['ready']['count'], 1)
        c.with_user(self.manager_a)._reopen_approval('Synthetic material correction', True)
        self.assertEqual(self.cards(self.dashboard())['ready']['count'], 0)

    def test_activity_safe(self):
        c = self.prepared()
        c._event('evidence_metadata', reason='SECRET-REVIEWER-NOTE')
        d = self.dashboard()
        self.assertNotIn('SECRET-REVIEWER-NOTE', str(d))
        self.assertLessEqual(len(d['activity']), 15)

    def test_refresh_readonly(self):
        c = self.prepared()
        before = (c.write_date, c.timeline_ids.ids, c.checklist_ids.ids)
        self.dashboard(); self.dashboard()
        self.assertEqual(before, (c.write_date, c.timeline_ids.ids, c.checklist_ids.ids))

    def test_closed_refresh_does_not_write_stored_projections(self):
        c=self.prepared()
        self.as_user('gt.chargeback.outcome',self.manager_a)._record(c.with_user(self.manager_a),{
            'outcome_type':'won','decision_at':NOW,'source':'Synthetic provider','explanation':'Synthetic externally closed'},True)
        self.env.flush_all();self.env.invalidate_all()
        before=(c.write_date,c.write_uid.id,c.timeline_ids.ids)
        self.dashboard();self.env.flush_all();c.invalidate_recordset()
        self.assertEqual(before,(c.write_date,c.write_uid.id,c.timeline_ids.ids))

    def test_partial_recovery(self):
        c = self.prepared()
        for kind, amount in [('principal_debit', 850), ('principal_return', 500), ('fee_charge', 15)]:
            self.event(c, kind, amount, kind).with_user(self.manager_a)._verify()
        g = self.dashboard()['financial'][0]
        values = {v['key']: v for v in g['values']}
        self.assertEqual(values['net_cash_impact']['amount'], 365)
        self.assertEqual(values['final_realized_loss']['amount'], None)
        self.assertAlmostEqual(g['recovery_rate'], 58.82352941176471)

    def test_won_does_not_fabricate_recovery(self):
        c = self.prepared()
        self.as_user('gt.chargeback.outcome', self.manager_a)._record(c.with_user(self.manager_a), {
            'outcome_type': 'won', 'decision_at': NOW, 'source': 'Synthetic provider', 'explanation': 'Synthetic closed before response'}, True)
        g = self.dashboard()['financial'][0]
        self.assertIsNone(next(v['amount'] for v in g['values'] if v['key'] == 'principal_returned'))
        self.assertIsNone(g['recovery_rate'])
        self.assertEqual(self.cards(self.dashboard())['settlement']['count'], 1)

    def test_unverified_excluded(self):
        c = self.prepared()
        self.event(c, 'principal_debit', 850, 'UNVERIFIED')
        self.assertIsNone(next(v['amount'] for v in self.dashboard()['financial'][0]['values'] if v['key'] == 'principal_debited'))

    def test_reversal_and_correction(self):
        c = self.prepared()
        e = self.event(c, 'principal_debit', 850, 'DEBIT')
        e.with_user(self.manager_a)._verify()
        e.with_user(self.manager_a)._reverse('Synthetic correction')
        self.assertIsNone(next(v['amount'] for v in self.dashboard()['financial'][0]['values'] if v['key'] == 'principal_debited'))

    def test_weighted_not_average(self):
        for index, (debit, returned) in enumerate(((100, 50), (1000, 900))):
            c = self.prepared(external_dispute_id='WEIGHT-%s' % index, disputed_amount=debit)
            self.event(c, 'principal_debit', debit, 'DEBIT-%s' % index).with_user(self.manager_a)._verify()
            self.event(c, 'principal_return', returned, 'RETURN-%s' % index).with_user(self.manager_a)._verify()
        self.assertAlmostEqual(self.dashboard()['financial'][0]['recovery_rate'], 950/1100*100)

    def test_currency_groups(self):
        self.new_case()
        self.new_case(external_dispute_id='EUR', currency_id=self.eur.id)
        groups = self.dashboard()['financial']
        self.assertEqual({g['currency'] for g in groups}, {'USD', 'EUR'})
        self.assertTrue(all(g['values'][0]['amount'] == 850 for g in groups))
        for field in self.env['gt.chargeback.case']._fields.values():
            if field.type=='monetary' and field.store:self.assertFalse(field.aggregator)

    def test_three_decimal_currency_is_not_truncated(self):
        currency=self.env['res.currency'].create({'name':'XCB','symbol':'X','rounding':0.001,'active':True})
        self.new_case(currency_id=currency.id,disputed_amount=850.123)
        group=self.dashboard()['financial'][0]
        self.assertEqual(group['decimals'],3)
        self.assertEqual(group['values'][0]['amount'],850.123)
        w=self.wizard5()
        html,_=self.env['ir.actions.report'].with_user(self.manager_a).with_context(allowed_company_ids=self.company_a.ids)._render_qweb_html(MODULE+'.action_management_pdf',w.ids)
        self.assertIn(b'850.123',html)

    def test_thresholds(self):
        for index, (hours, threshold) in enumerate(((168, '168'), (72, '72'), (24, '24'), (4, '4'), (0, '4'), (-1, 'overdue'))):
            c = self.prepared(external_dispute_id='THRESHOLD-%s' % index, response_deadline=self.future(hours))
            self.process(c)
            r = c.reminder_ids.filtered(lambda r: r.kind == 'deadline')
            self.assertEqual(r.threshold, threshold)

    def test_deadline_verification(self):
        for index, values in enumerate(({'response_deadline': False}, {'deadline_verified': False})):
            c = self.prepared(external_dispute_id='UNKNOWN-%s' % index, **values)
            self.process(c)
            self.assertEqual(c.reminder_ids.kind, 'verification')

    def test_catchup_dedup(self):
        c = self.prepared(response_deadline=self.future(2))
        self.process(c); self.process(c)
        self.assertEqual(c.reminder_ids.filtered(lambda r: r.kind == 'deadline').mapped('threshold'), ['4'])
        self.assertEqual(len(c.reminder_ids.filtered(lambda r: r.kind == 'deadline').activity_id), 1)

    def test_assignment(self):
        c = self.prepared(response_deadline=self.future(2))
        self.process(c)
        self.assertEqual(c.reminder_ids.user_id, self.agent_a)

    def test_reviewer_assignment(self):
        r = self.requested(response_deadline=self.future(2))
        self.process(r.case_id)
        self.assertEqual(r.case_id.reminder_ids.user_id, self.reviewer_a)

    def test_escalation_manager(self):
        self.policy.write({'escalation_user_id': self.manager_a.id})
        c = self.prepared(response_deadline=self.future(-1))
        self.process(c)
        self.assertEqual(c.reminder_ids.filtered(lambda r: r.kind == 'deadline').user_id, self.manager_a)

    def test_no_arbitrary_admin_fallback(self):
        c = self.prepared(response_deadline=self.future(2))
        self.agent_a.active = False
        self.process(c)
        self.assertEqual(c.reminder_ids.filtered(lambda r: r.kind == 'deadline').status, 'unassigned')

    def test_invalid_settings(self):
        for values in ({'reminder_hours': '24,24'}, {'reminder_hours': '-1'}, {'escalation_interval': 1},
                       {'financial_interval_days': 0}, {'escalation_user_id': self.agent_b.id}, {'escalation_user_id': self.agent_a.id}):
            with self.subTest(values=values), self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.policy.write(values)

    def test_deadline_revisions(self):
        c = self.prepared(response_deadline=self.future(2))
        self.process(c)
        original = c.reminder_ids
        c.write({'response_deadline': self.future(100), 'deadline_verified': True, 'deadline_revision_reason': 'Provider extension'})
        self.assertEqual(original.status, 'superseded')
        self.process(c)
        c.write({'response_deadline': self.future(-1), 'deadline_verified': True, 'deadline_revision_reason': 'Provider correction'})
        self.process(c)
        self.assertEqual(len(c.reminder_ids.filtered(lambda r: r.kind == 'deadline')), 3)
        self.assertEqual(len(set(c.reminder_ids.mapped('revision'))), 3)

    def test_obsolete_stopped(self):
        c = self.prepared(response_deadline=self.future(2))
        self.process(c)
        for state in ('submitted', 'closed', 'cancelled'):
            c._workflow_write({'state': state})
            self.process(c)
            self.assertFalse(c.reminder_ids.filtered(lambda r: r.status == 'active' and r.kind != 'financial').activity_id.filtered('active'))

    def test_missing_dedup(self):
        c = self.prepared(complete=False, response_deadline=self.future(2))
        self.process(c); self.process(c)
        r = c.reminder_ids.filtered(lambda r: r.kind == 'missing')
        self.assertEqual(len(r), 1)
        self.assertEqual(r.status, 'active')

    def test_manual_activity_not_submission(self):
        c = self.prepared(response_deadline=self.future(2))
        self.process(c)
        c.reminder_ids.activity_id.action_feedback()
        self.process(c)
        self.assertFalse(c.submission_ids)
        self.assertEqual(c.state, 'collecting')
        self.assertFalse(c.reminder_ids.activity_id.filtered('active'))

    def test_unrelated_activity_preserved(self):
        c = self.prepared(response_deadline=self.future(2))
        todo = c.activity_schedule('mail.mail_activity_data_todo', user_id=self.agent_a.id, summary='Unrelated')
        self.process(c)
        c._workflow_write({'state': 'cancelled'})
        self.assertTrue(todo.exists())

    def test_failure_rollback_retry(self):
        c = self.prepared(response_deadline=self.future(2))
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            with patch.object(type(c), 'activity_schedule', side_effect=ValidationError('Synthetic failure')):
                self.process(c)
        self.assertFalse(c.reminder_ids)
        self.process(c)
        self.assertTrue(c.reminder_ids.activity_id)

    def test_disabled(self):
        self.policy.reminders_enabled = False
        c = self.prepared(response_deadline=self.future(2))
        self.process(c)
        self.assertFalse(c.reminder_ids)

    def test_recurrence(self):
        self.assertFalse(self.policy.recurring_escalation)
        self.policy.recurring_escalation = True
        c = self.prepared(response_deadline=self.future(-1))
        self.process(c)
        with patch.object(fields.Datetime, 'now', return_value=NOW+timedelta(hours=24)):
            self.process(c); self.process(c)
        self.assertEqual(len(c.reminder_ids.filtered(lambda r: r.kind == 'deadline')), 2)
        self.assertEqual(len(c.reminder_ids.filtered(lambda r: r.kind == 'deadline').activity_id.filtered('active')), 1)

    def test_cron_authorization(self):
        with self.assertRaises(AccessError):
            self.as_user('gt.chargeback.case')._cron_chargeback_reminders()

    def test_additional_response_remains_eligible(self):
        c = self.approved(); p = self.pack(c)
        self.submit(c, p)
        c.with_user(self.manager_a)._authorize_amendment('Synthetic provider additional request', True)
        self.process(c)
        self.assertNotEqual(c.state, 'submitted')
        self.assertTrue(c.reminder_ids.filtered(lambda r: r.kind == 'deadline'))

    def test_financial_followup_after_closure(self):
        c = self.prepared()
        self.as_user('gt.chargeback.outcome', self.manager_a)._record(c.with_user(self.manager_a), {
            'outcome_type': 'won', 'decision_at': NOW, 'source': 'Synthetic provider', 'explanation': 'Synthetic external decision'}, True)
        c.with_user(self.manager_a).write({'financial_followup_date': NOW.date()})
        self.process(c); self.process(c)
        kind = self.env.ref(MODULE + '.activity_financial')
        self.assertEqual(len(c.activity_ids.filtered(lambda a: a.activity_type_id == kind)), 1)
        c.with_user(self.manager_a)._confirm_settlement(True, True, 'Provider confirms no movements and no fee; verified zero')
        self.process(c)
        self.assertFalse(c.activity_ids.filtered(lambda a: a.activity_type_id == kind))

    def test_submitted_followup_deduplicates(self):
        c = self.approved(); p = self.pack(c)
        self.submit(c, p)
        with patch.object(fields.Datetime, 'now', return_value=NOW+timedelta(days=8)):
            self.process(c); self.process(c)
        records = c.reminder_ids.filtered(lambda r: r.kind == 'outcome')
        self.assertEqual(len(records), 1)
        self.assertEqual(records.status, 'active')
        self.assertTrue(records.activity_id.exists())

    def test_company_currency_verified_totals(self):
        c = self.prepared()
        for kind, amount in [('principal_debit', 850), ('principal_return', 500), ('fee_charge', 15)]:
            self.event(c, kind, amount, kind).with_user(self.manager_a)._verify()
        g = self.dashboard()['company_financial'][0]
        self.assertEqual(g['currency'], 'USD')
        self.assertEqual({v['key']: v['amount'] for v in g['values']}, {'principal_debited': 850, 'principal_returned': 500, 'net_fees': 15})

    def test_historical_submission_deadline(self):
        c = self.approved(); p = self.pack(c)
        self.submit(c, p)
        deadline = c.submission_ids.deadline
        c.with_user(self.manager_a)._authorize_amendment('Synthetic further evidence request', True)
        c.write({'response_deadline': self.future(300), 'deadline_revision_reason': 'Provider additional window', 'deadline_verified': True})
        w = self.wizard5(export_kind='deadline'); w.action_csv()
        self.assertIn(str(deadline), w.export_file.content.decode('utf-8-sig'))
        self.assertEqual(c.submission_ids.deadline, deadline)

    def test_a_history_cannot_be_forged(self):
        c = self.prepared(response_deadline=self.future(2)); self.process(c)
        r = c.reminder_ids
        with self.assertRaises(AccessError): r.with_user(self.manager_a).write({'status': 'resolved'})
        with self.assertRaises(AccessError): r.with_user(self.manager_a).unlink()
        with self.assertRaises(AccessError): c.write({'reminder_checked_at': NOW})
        with self.assertRaises(AccessError): r.with_user(self.agent_b).read(['kind'])

    def test_cron_executes(self):
        c = self.prepared(response_deadline=self.future(2))
        self.as_user('gt.chargeback.case', self.manager_a)._cron_chargeback_reminders()
        self.assertTrue(c.reminder_ids)

    def test_scheduled_batches_report_actual_remaining_work(self):
        for index in range(101):self.new_case(external_dispute_id='CRON-BATCH-%s'%index)
        service=self.as_user('gt.chargeback.case',self.manager_a).with_context(cron_id=self.env.ref(MODULE+'.cron_chargeback_reminders').id)
        with patch.object(type(self.env['ir.cron']),'_commit_progress',return_value=60) as progress:
            service._cron_chargeback_reminders()
            service._cron_chargeback_reminders()
        self.assertEqual([(c.args[0],c.kwargs['remaining']) for c in progress.call_args_list],[(100,1),(1,0)])
        self.assertEqual(len(self.as_user('gt.chargeback.reminder',self.manager_a).search([]).case_id),101)

    def test_resolved_closed_cases_are_not_polled(self):
        c=self.prepared()
        self.as_user('gt.chargeback.outcome',self.manager_a)._record(c.with_user(self.manager_a),{
            'outcome_type':'won','decision_at':NOW,'source':'Synthetic provider','explanation':'Synthetic closure'},True)
        c.with_user(self.manager_a)._confirm_settlement(True,True,'Synthetic provider verifies no movements and no fee')
        before=(c.reminder_checked_at,c.write_date)
        self.assertEqual(self.as_user('gt.chargeback.case',self.manager_a)._cron_chargeback_reminders(),0)
        self.assertEqual(before,(c.reminder_checked_at,c.write_date))

    def test_csv_security(self):
        for text in ('=HYPERLINK("evil")', '+CMD', '-CMD', '@SUM(A1)', '\t=evil', '  =evil', '\r=evil'):
            self.assertTrue(safe_text(text).startswith("'"))
        c = self.prepared()
        self.provider_a.name = '=SUM(A1)'
        w = self.wizard5()
        result = w.action_csv()
        self.assertIn('download=true', result['url'])
        rows = list(csv.reader(io.StringIO(w.export_file.content.decode('utf-8-sig'))))
        self.assertTrue(rows[1][1].startswith("'="))
        self.assertEqual(float(rows[1][6]), 850)
        self.assertNotIn(c.response_draft, str(rows))

    def test_report_permissions(self):
        with self.assertRaises(AccessError):
            self.as_user('gt.chargeback.analytics.wizard').create({})
        w = self.wizard5(provider_id=self.provider_b.id)
        with self.assertRaises(AccessError):
            w.action_csv()
        with self.assertRaises(AccessError):
            self.as_user('report.gt_chargeback_evidence_desk.management_summary')._get_report_values([w.id])

    def test_qweb_html(self):
        self.prepared()
        w = self.wizard5()
        report = self.env['ir.actions.report'].with_user(self.manager_a).with_context(allowed_company_ids=self.company_a.ids)
        html, _ = report._render_qweb_html(MODULE + '.action_management_pdf', w.ids)
        self.assertIn(b'Chargeback Management Summary', html)
        self.assertIn(b'USD', html)

    def test_direct_report_revalidates_scope(self):
        w = self.wizard5()
        with self.assertRaises(AccessError):
            w.with_user(self.agent_b).with_context(allowed_company_ids=self.company_b.ids).read(['export_file'])
        self.manager_a.company_ids = self.company_a | self.company_b
        with self.assertRaises(AccessError):
            self.as_user('report.gt_chargeback_evidence_desk.management_summary', self.manager_a).with_context(
                allowed_company_ids=self.company_b.ids)._get_report_values(w.ids)

    def test_financial_csv_reconciles(self):
        c = self.prepared()
        for kind, amount in [('principal_debit', 850), ('principal_return', 500), ('fee_charge', 15)]:
            self.event(c, kind, amount, kind).with_user(self.manager_a)._verify()
        w = self.wizard5(export_kind='financial'); w.action_csv()
        rows = list(csv.reader(io.StringIO(w.export_file.content.decode('utf-8-sig'))))
        self.assertEqual(float(rows[1][8]), 365)
        self.assertEqual(rows[1][9], '')

    def test_calendar_dates_follow_user_timezone_and_dst(self):
        self.new_case(received_at=datetime(2026, 3, 8, 4, 30), external_dispute_id='PRE-DST-LOCAL-YESTERDAY')
        expected = self.new_case(received_at=datetime(2026, 3, 8, 8, 30), external_dispute_id='POST-DST-LOCAL-TODAY')
        service = self.as_user('gt.chargeback.dashboard').with_context(tz='America/New_York')
        data = service.get_dashboard_data({'date_from':'2026-03-08','date_to':'2026-03-08'})
        card = self.cards(data)['total']
        self.assertEqual(card['count'], 1)
        self.assertEqual(self.as_user('gt.chargeback.case').search(card['action']['domain']), expected)

    def test_live_search_queues_match_dashboard(self):
        c = self.prepared(complete=False)
        self.assertEqual(self.cards(self.dashboard())['missing']['count'], len(self.as_user('gt.chargeback.case').search([('dashboard_missing','=',True)])))
        self.assertFalse(c.dashboard_ready)
        self.assertTrue(c.dashboard_missing)
        self.assertNotIn(c, self.as_user('gt.chargeback.case').search([('dashboard_missing','=',False)]))

    def test_due_today_uses_local_calendar(self):
        service=self.as_user('gt.chargeback.case').with_context(tz='Asia/Kolkata')
        today=self.new_case(response_deadline=NOW+timedelta(hours=1),deadline_verified=True,deadline_source='Synthetic provider')
        tomorrow=self.new_case(external_dispute_id='LOCAL-TOMORROW',response_deadline=NOW+timedelta(hours=8),deadline_verified=True,deadline_source='Synthetic provider')
        self.assertIn(today,service.search([('due_today','=',True)]))
        self.assertNotIn(tomorrow,service.search([('due_today','=',True)]))

    def test_outcome_and_settlement_grouping(self):
        c=self.prepared()
        self.new_case(external_dispute_id='OPEN-GROUP')
        self.as_user('gt.chargeback.outcome',self.manager_a)._record(c.with_user(self.manager_a),{
            'outcome_type':'won','decision_at':NOW,'source':'Synthetic provider','explanation':'Synthetic externally closed'},True)
        service=self.as_user('gt.chargeback.case')
        self.assertEqual(dict(service._read_group([],['final_outcome'],['__count'])),{False:1,'won':1})
        self.assertEqual(dict(service._read_group([],['settlement_status'],['__count'])),{'unknown':1,'pending':1})
        self.assertEqual(len(service.search([('final_outcome','=',False)])),1)
        self.assertEqual(len(service.search([('final_outcome','!=','won')])),1)

    def test_financial_event_drilldowns_reconcile(self):
        c = self.prepared()
        for kind,amount in [('principal_debit',850),('principal_increase',10),('principal_return',500),('fee_charge',15)]:
            self.event(c,kind,amount,kind).with_user(self.manager_a)._verify()
        g=self.dashboard()['financial'][0]
        v=next(v for v in g['values'] if v['key']=='principal_debited')
        events=self.as_user('gt.chargeback.financial.event').search(v['event_action']['domain'])
        self.assertEqual(sum(events.mapped('dispute_amount')), v['amount'])
        self.assertEqual(v['amount'],860)

    def test_zero_and_unknown_denominators(self):
        c=self.prepared()
        self.assertIsNone(self.dashboard()['financial'][0]['recovery_rate'])
        c.with_user(self.manager_a)._confirm_settlement(True,True,'Synthetic provider confirms no debits, returns or fees')
        g=self.dashboard()['financial'][0]
        self.assertIsNone(g['recovery_rate'])
        self.assertEqual(next(v['amount'] for v in g['values'] if v['key']=='final_realized_loss'),0)

    def test_native_pending_event_not_missing_conversion(self):
        c=self.prepared();self.event(c,'principal_debit',850,'NATIVE-PENDING')
        cards=self.cards(self.dashboard())
        self.assertEqual(cards['verification']['count'],1)
        self.assertEqual(cards['conversion']['count'],0)
        self.as_user('gt.chargeback.financial.event')._propose(c,{'event_type':'principal_return','amount':100,'currency_id':self.eur.id,
            'event_date':fields.Date.today(),'external_reference':'FOREIGN-PENDING','explanation':'Synthetic unverified foreign movement'})
        self.assertEqual(self.cards(self.dashboard())['conversion']['count'],1)

    def test_chart_counts_and_case_grain(self):
        c=self.prepared()
        self.as_user('gt.chargeback.evidence')._upload(c,{'category':'other','title':'Second synthetic document','source_description':'Synthetic source',
            'evidence_date':fields.Date.today()},document(color='blue'),'second.pdf')
        d=self.dashboard()
        self.assertEqual(self.cards(d)['total']['count'],1)
        for key in ('providers','reasons','outcomes'):
            self.assertEqual(sum(r['count'] for r in d['charts'][key]),1)
        self.assertEqual(d['financial'][0]['values'][0]['amount'],850)

    def test_failed_case_does_not_stop_batch_and_can_retry(self):
        first=self.prepared(external_dispute_id='FAIL-FIRST',response_deadline=self.future(2))
        second=self.prepared(external_dispute_id='CONTINUE-SECOND',response_deadline=self.future(2))
        original=type(first)._process_reminders
        def process(record,now):
            if record.id==first.id:raise ValidationError('Synthetic isolated failure')
            return original(record,now)
        with patch.object(type(first),'_process_reminders',process):
            self.as_user('gt.chargeback.case',self.manager_a)._cron_chargeback_reminders()
        self.assertFalse(first.reminder_ids)
        self.assertTrue(second.reminder_ids)
        self.as_user('gt.chargeback.case',self.manager_a)._cron_chargeback_reminders()
        self.assertTrue(first.reminder_ids)

    def test_reason_label_snapshot_survives_template_rename(self):
        c=self.prepared();original=c._report_reason()
        self.reason_a.name='Renamed reason template'
        self.assertEqual(c._report_reason(),original)
        self.assertEqual(self.dashboard()['charts']['reasons'][0]['label'],original)
        with self.assertRaises(AccessError):c.write({'report_reason_name':'Forged classification'})

    def test_provider_reason_outcome_csv_count_grain(self):
        self.prepared()
        self.prepared(external_dispute_id='SECOND-CURRENCY',currency_id=self.eur.id)
        for kind in ('provider','reason','outcome'):
            w=self.wizard5(export_kind=kind);w.action_csv()
            rows=list(csv.reader(io.StringIO(w.export_file.content.decode('utf-8-sig'))))
            self.assertEqual(sum(int(r[2]) for r in rows[1:]),2)
            self.assertEqual({r[1] for r in rows[1:]},{'USD','EUR'})

    def test_reminder_recipient_reassignment_preserves_history(self):
        c=self.prepared(response_deadline=self.future(2));self.process(c)
        original=c.reminder_ids.filtered(lambda r:r.kind=='deadline')
        self.policy.escalation_user_id=self.manager_a
        self.agent_a.active=False
        self.process(c)
        self.assertEqual(original.user_id,self.manager_a)
        self.assertEqual([h['user_id'] for h in original.recipient_history],[self.agent_a.id,self.manager_a.id])
        self.assertEqual(len(original.activity_id.filtered('active')),1)

    def test_disabled_financial_automation_on_closure(self):
        self.policy.reminders_enabled=False
        c=self.prepared()
        self.as_user('gt.chargeback.outcome',self.manager_a)._record(c.with_user(self.manager_a),{
            'outcome_type':'won','decision_at':NOW,'source':'Synthetic provider','explanation':'Synthetic closure without response'},True)
        self.assertFalse(c.activity_ids.filtered(lambda a:a.activity_type_id==self.env.ref(MODULE+'.activity_financial')))

    def test_over_limit_rejected_without_truncated_statistics(self):
        self.new_case();self.new_case(external_dispute_id='SECOND')
        with patch.object(dashboard_module,'LIMIT',1),self.assertRaises(ValidationError):
            self.dashboard()

    def test_multiple_obligations_not_multiple_cases(self):
        c=self.approved();p=self.pack(c);self.submit(c,p)
        c.with_user(self.manager_a)._authorize_amendment('Synthetic provider request for more material',True)
        c.action_request_review();r=c.current_review_id.with_user(self.reviewer_a)
        r.action_start();r.line_ids._decide('accepted');r._approve()
        p2=self.pack(c)
        self.submit(c,p2,submission_type='additional',provider_permits_additional=True,confirmation_reference='SYNTHETIC-SECOND-RECEIPT')
        d=self.dashboard()
        self.assertEqual(self.cards(d)['total']['count'],1)
        self.assertEqual(d['analysis']['provider'][0]['on_time_submissions'],2)
        w=self.wizard5(export_kind='deadline');w.action_csv()
        rows=list(csv.reader(io.StringIO(w.export_file.content.decode('utf-8-sig'))))
        self.assertEqual(len(rows),3)


# Inherit fixture/business helpers without executing earlier tests twice.
for _name in dir(TestPhase4):
    if _name.startswith('test_') and _name not in TestPhase5.__dict__:
        setattr(TestPhase5, _name, None)


@tagged('post_install', '-at_install', 'chargeback_phase5_ui', '-chargeback_phase5')
class TestDashboardUi(TestPhase5, HttpCase):
    test_cursor_lock_timeout = 60

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager_a.write({'password': 'test-password'})

    def test_dashboard_browser(self):
        customer=self.env['res.partner'].create({'name':'Synthetic Éléonore customer with a deliberately long fictional name '*4})
        self.prepared(response_deadline=self.future(-1),partner_id=customer.id)
        action = self.env.ref(MODULE + '.action_dashboard')
        original = ChromeBrowser._wait_code_ok

        def capture(browser, *args, **kwargs):
            result = original(browser, *args, **kwargs)
            browser.take_screenshot(prefix='dashboard_verified_').result(timeout=20)
            browser._websocket_request('Emulation.setDeviceMetricsOverride', params={'width': 900, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
            browser._websocket_request('Runtime.evaluate', params={'expression': "document.body.style.zoom='1.25'"})
            check = browser._websocket_request('Runtime.evaluate', params={'expression': "document.querySelector('.gt_cb_dashboard').scrollWidth <= document.querySelector('.gt_cb_dashboard').clientWidth"})
            self.assertTrue(check['result']['value'])
            browser.take_screenshot(prefix='dashboard_narrow_zoom_').result(timeout=20)
            return result

        with patch.object(ChromeBrowser, '_wait_code_ok', capture):
            self.browser_js('/odoo/action-%s' % action.id, """
            (async()=>{
                const wait=async f=>{for(let i=0;i<500;i++){if(f())return;await new Promise(r=>setTimeout(r,100));}throw Error('Dashboard timeout');};
                await wait(()=>document.querySelector('.gt_cb_dashboard .gt_kpi'));
                if(document.querySelector('.gt_cb_dashboard [role="alert"]'))throw Error('Dashboard error');
                if(!document.querySelector('.gt_table button'))throw Error('No deadline case link');
                if(!document.querySelector('.gt_financial').textContent.includes('USD'))throw Error('Currency missing');
                document.querySelector('.gt_cb_dashboard .gt_actions button').click();
                await wait(()=>!document.querySelector('.gt_loading'));
                const preset=document.querySelector('.gt_filters select:not([name])');
                preset.value='month';preset.dispatchEvent(new Event('change',{bubbles:true}));
                await wait(()=>!document.querySelector('.gt_loading'));
                if(!document.querySelector('.gt_kpi strong'))throw Error('Filter lost KPIs');
                let input=document.querySelector('input[name="date_to"]');input.value='';input.dispatchEvent(new Event('change',{bubbles:true}));
                await wait(()=>!document.querySelector('.gt_loading'));
                input=document.querySelector('input[name="date_from"]');input.value='2030-01-01';input.dispatchEvent(new Event('change',{bubbles:true}));
                await wait(()=>document.querySelector('.gt_cb_dashboard .alert-info') && document.querySelector('.gt_kpi strong')?.textContent.trim()==='0');
                input=document.querySelector('input[name="date_to"]');input.value='2020-01-01';input.dispatchEvent(new Event('change',{bubbles:true}));
                await wait(()=>document.querySelector('.gt_cb_dashboard .alert-danger'));
                if(document.querySelector('.gt_cb_dashboard .alert-danger').textContent.includes('Traceback'))throw Error('Unsafe error details');
                [...document.querySelectorAll('.gt_cb_dashboard .alert-danger button')].find(b=>b.textContent.includes('Reset')).click();
                await wait(()=>document.querySelector('.gt_table button'));
                [...document.querySelectorAll('.gt_quick button')].find(b=>b.textContent.includes('Analysis')).click();
                await wait(()=>document.querySelector('.o_graph_renderer'));
                history.back();await wait(()=>document.querySelector('.gt_table button'));
                document.querySelector('.gt_table button').click();
                await wait(()=>document.querySelector('.o_form_view'));
                history.back();
                await wait(()=>document.querySelector('.gt_kpi'));
                console.log('test successful');
            })().catch(console.error);
        """, login='cb_manager_a', timeout=150)

for _name in dir(TestPhase5):
    if _name.startswith('test_') and _name not in TestDashboardUi.__dict__:
        setattr(TestDashboardUi, _name, None)


@tagged('post_install', '-at_install', 'chargeback_phase5_http', '-chargeback_phase4_http')
class TestManagementHttp(TestPhase4Http):
    test_p37_p38_p39_p40_actual_downloads = None

    def test_management_and_csv_direct_routes(self):
        self.new_case()
        wizard=self.as_user('gt.chargeback.analytics.wizard',self.manager_a).create({'company_id':self.company_a.id})
        csv_url=wizard.action_csv()['url']
        pdf_url='/report/pdf/gt_chargeback_evidence_desk.management_summary/%s?context=%%7B%%22force_report_rendering%%22%%3Atrue%%7D'%wizard.id
        self.authenticate('cb_manager_a','test-password')
        permitted=self.url_open(csv_url)
        self.assertEqual(permitted.status_code,200)
        self.assertEqual(permitted.content,wizard.export_file.content)
        # Cold wkhtmltopdf/font initialization on Windows can exceed the
        # generic 12-second HTTP helper limit. Still require a real PDF/200.
        response=self.url_open(pdf_url, timeout=120)
        self.assertEqual(response.status_code,200)
        self.assertTrue(response.content.startswith(b'%PDF'))
        for login in ('cb_agent_a','cb_agent_b','cb_unauthorized','p4_portal',None):
            self.authenticate(login,'test-password' if login else None)
            for url in (csv_url,pdf_url):
                response=self.url_open(url)
                self.assertNotEqual(response.content,permitted.content)
                self.assertFalse(response.content.startswith(b'%PDF'))
                self.assertLess(response.status_code,500)
