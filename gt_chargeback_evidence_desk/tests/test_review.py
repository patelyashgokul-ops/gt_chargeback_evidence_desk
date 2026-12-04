"""Phase 3 real ORM workflow and hostile-call regression tests."""
from unittest.mock import patch

from odoo import fields, Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged, HttpCase
from odoo.tests.common import new_test_user

from .common import ChargebackCase, MODULE
from .test_evidence import document, Phase2Case
from ..models.review import digest


@tagged('post_install', '-at_install', 'chargeback_phase3')
class TestReview(ChargebackCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.requirement_a.write({'category': 'other'})
        cls.policy = cls.env['gt.chargeback.policy'].search([('company_id', '=', cls.company_a.id)])
        cls.policy.write({'default_reviewer_id': cls.reviewer_a.id})
        cls.reviewer_b = cls.make_user('reviewer_b', 'reviewer', cls.company_b)
        cls.multi = new_test_user(cls.env, login='review_multi', groups='base.group_user,' + MODULE + '.group_reviewer',
            company_id=cls.company_b.id, company_ids=[Command.set((cls.company_a | cls.company_b).ids)])
        cls.portal = new_test_user(cls.env, login='review_portal', groups='base.group_portal', company_id=cls.company_a.id)

    def prepared(self, complete=True, **values):
        vals = {'response_deadline': self.future(), 'deadline_source': 'Synthetic provider notice',
                'deadline_verified': True, 'response_decision': 'contest', 'response_draft': 'DSP-DEMO-001: merchant factual account.'}
        vals.update(values)
        case = self.new_case(**vals)
        case.action_start_collection()
        if complete:
            evidence = self.as_user('gt.chargeback.evidence')._upload(case,
                {'category': 'other', 'title': 'Synthetic document', 'source_description': 'Synthetic merchant source',
                 'evidence_date': fields.Date.today()}, document(), 'synthetic.pdf')
            case.checklist_ids.write({'evidence_ids': [Command.link(evidence.id)]})
        return case

    def requested(self, **values):
        case = self.prepared(**values)
        case.action_request_review()
        return case.current_review_id.with_user(self.reviewer_a).with_context(allowed_company_ids=self.company_a.ids)

    def accepted(self, **values):
        review = self.requested(**values)
        review.action_start()
        for line in review.line_ids:
            line._decide('accepted')
        return review

    def approved(self):
        review = self.accepted()
        review._approve()
        return review.case_id.with_user(self.agent_a)

    def wizard(self, case, user=None, **values):
        vals = {'case_id': case.id, 'review_id': case.current_review_id.id}
        vals.update(values)
        return self.as_user('gt.chargeback.review.wizard', user).create(vals)

    def exception(self, case):
        self.wizard(case, action='exception_request', requirement_id=case.checklist_ids.id,
            reason='Original document genuinely unavailable', business_impact='Remaining risk of provider rejection').action_confirm()
        return case.exception_ids[:1]

    def test_t02_t06_t21_t22_request_idempotent(self):
        review = self.requested()
        self.assertEqual(review.status, 'pending')
        self.assertEqual(review.case_id.state, 'ready_for_review')
        self.assertEqual(review.line_ids.evidence_id, review.case_id.evidence_ids)
        self.assertEqual(review.line_ids.revision, 1)
        self.assertEqual(review.line_ids.checksum, review.line_ids.evidence_id.checksum)
        review.case_id.with_user(self.agent_a).action_request_review()
        self.assertEqual(len(review.case_id.review_ids), 1)

    def test_t03_uninitialized(self):
        case = self.prepared()
        case._workflow_write({'checklist_revision': 0})
        with self.assertRaises(ValidationError):
            case.action_request_review()

    def test_t04_missing(self):
        case = self.prepared(complete=False)
        with self.assertRaises(ValidationError):
            case.action_request_review()
        self.assertFalse(case.review_ids)

    def test_t05_t33_exception_bearing(self):
        case = self.prepared(complete=False)
        exception = self.exception(case)
        case.action_request_review()
        self.assertEqual(exception.review_id, case.current_review_id)
        self.assertEqual(exception.decision, 'pending')
        self.assertEqual(case.current_review_id.review_readiness, 0)

    def test_pending_exception_resubmission(self):
        case = self.prepared(complete=False)
        self.exception(case)
        case.action_request_review()
        old = case.current_review_id.with_user(self.reviewer_a)
        old.action_start()
        old._finish('changes_requested', 'Clarify exception request', 'Confirm source unavailability')
        case.action_request_review()
        self.assertEqual(case.current_review_id.version, 2)
        self.assertEqual(len(case.current_review_id.exception_ids), 1)
        self.assertEqual(case.current_review_id.exception_ids.decision, 'pending')
        self.assertEqual(old.exception_ids.decision, 'superseded')

    def test_deadline_status_grouping_is_live_and_company_scoped(self):
        first = self.prepared()
        second = self.prepared(external_dispute_id='GROUP-LATE', response_deadline=self.future(-1))
        first.action_request_review()
        second.action_request_review()
        cases = first | second
        rows = self.as_user('gt.chargeback.review', self.reviewer_a)._read_group(
            [('case_id', 'in', cases.ids)], ['deadline_status'], ['__count'])
        self.assertEqual(dict(rows), {'upcoming': 1, 'overdue': 1})
        hidden = self.as_user('gt.chargeback.review', self.agent_b)._read_group(
            [('case_id', 'in', cases.ids)], ['deadline_status'], ['__count'])
        self.assertEqual(hidden, [])
        with patch.object(fields.Datetime, 'now', return_value=self.future(100)):
            rows = self.as_user('gt.chargeback.review', self.reviewer_a)._read_group(
                [('case_id', 'in', cases.ids)], ['deadline_status'], ['__count'])
            self.assertEqual(dict(rows), {'overdue': 2})

    def test_material_fingerprint_ignores_client_active_filter(self):
        case = self.prepared()
        old = case.evidence_ids
        old.action_supersede()
        self.assertEqual(digest(case._review_material()), digest(case.with_context(active_test=False)._review_material()))

    def test_independent_reviewer_cannot_forge_manager_exception_audit(self):
        review = self.accepted()
        with self.assertRaises(AccessError):
            review._approve(self_reason='Falsely claimed manager self-review exception')
        self.assertEqual(review.status, 'in_review')
        self.assertFalse(review.case_id.approval_ids)
        review._approve(self_reason='   ')
        self.assertEqual(review.case_id.current_approval_id.payload['self_review'], '')
        self.assertFalse(review.case_id.timeline_ids.filtered(lambda e: e.event_type == 'self_review_exception'))

    def test_t08_t09_reviewer_eligibility(self):
        case = self.prepared()
        for user in (self.agent_a, self.agent_b, self.reviewer_b, self.portal, self.outsider):
            with self.assertRaises(ValidationError):
                case._validate_reviewer(user)
        case._validate_reviewer(self.reviewer_a)

    def test_t10_t11_reassignment(self):
        review = self.requested()
        with self.assertRaises(AccessError):
            review.case_id._reassign_reviewer(self.manager_a, 'Workload change')
        review.case_id.with_user(self.manager_a)._reassign_reviewer(self.manager_a, 'Workload change')
        self.assertEqual(review.reviewer_id, self.manager_a)
        self.assertEqual(review.case_id.timeline_ids[-1].event_type, 'reviewer_reassigned')
        self.assertEqual(len(review.case_id.activity_ids.filtered(lambda a: a.chargeback_review_id == review)), 1)

    def test_t12_t13_start_transitions(self):
        review = self.requested()
        review.action_start()
        with self.assertRaises(ValidationError):
            review.action_start()
        self.assertEqual(review.status, 'in_review')

    def test_t14_requester_self_review_rejected(self):
        self.policy.write({'default_reviewer_id': self.manager_a.id, 'allow_manager_self_review': True})
        case = self.prepared()
        case.with_user(self.manager_a).action_request_review()
        review = case.current_review_id.with_user(self.manager_a)
        review.action_start()
        review.line_ids._decide('accepted')
        with self.assertRaises(AccessError):
            review._approve()

    def test_t15_t17_contributor_self_review_disabled(self):
        case = self.prepared()
        case.with_user(self.manager_a).write({'reviewer_id': self.manager_a.id})
        case.with_user(self.manager_a).write({'response_draft': 'Manager factual contribution'})
        with self.assertRaises(ValidationError):
            case.action_request_review()

    def test_t16_t59_t63_t64_t65_independent_approval(self):
        case = self.approved()
        approval = case.current_approval_id
        self.assertEqual(case.state, 'approved')
        self.assertEqual(approval.payload['material']['response_draft'], case.response_draft)
        self.assertEqual(approval.fingerprint, digest(approval.payload))
        self.assertEqual(approval.manifest_ids.evidence_id, case.evidence_ids)
        self.assertTrue(case.approval_usability()['usable'])

    def test_t18_t19_manager_exception(self):
        self.policy.write({'default_reviewer_id': self.manager_a.id, 'allow_manager_self_review': True})
        case = self.prepared()
        case.with_user(self.manager_a).write({'response_draft': 'Manager contribution'})
        case.action_request_review()
        review = case.current_review_id.with_user(self.manager_a)
        review.action_start()
        review.line_ids._decide('accepted')
        with self.assertRaises(AccessError):
            review._approve()
        review._approve(self_reason='Only eligible reviewer in this small business; risk acknowledged')
        self.assertTrue(case.current_approval_id.payload['self_review'])

    def test_t20_t30_t94_agent_and_forged_identity(self):
        review = self.requested()
        with self.assertRaises(AccessError):
            review.with_user(self.agent_a).action_start()
        with self.assertRaises(AccessError):
            review.line_ids.with_user(self.agent_a).write({'decision': 'accepted', 'reviewed_by': self.reviewer_a.id})
        with self.assertRaises(AccessError):
            review.with_user(self.agent_a)._approve()

    def test_t23_t24_t25_evidence_decisions(self):
        review = self.requested()
        review.action_start()
        with self.assertRaises(ValidationError):
            review.line_ids._decide('rejected')
        review.line_ids._decide('rejected', 'Unreadable scan, page 1')
        self.assertEqual(review.line_ids.decision, 'rejected')
        review.line_ids._decide('clarification', 'Please identify the date')
        self.assertEqual(review.line_ids.decision, 'clarification')
        review.line_ids._decide('accepted', 'Readable revised assessment')
        self.assertEqual(review.line_ids.reviewed_by, self.reviewer_a)

    def test_t26_cross_case_line(self):
        review = self.requested()
        case = self.prepared(external_dispute_id='ANOTHER')
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.env['gt.chargeback.review.line']._insert_history({'review_id': review.id,
                'evidence_id': case.evidence_ids.id, 'revision': 1, 'category': 'other', 'title': 'Wrong case'})

    def test_t27_rejected_requirement_blocks(self):
        review = self.requested()
        review.action_start()
        review.line_ids._decide('rejected', 'Unreadable')
        with self.assertRaises(ValidationError):
            review._approve()
        self.assertEqual(review.review_readiness, 0)

    def test_t29_t108_integrity(self):
        review = self.requested()
        evidence = review.line_ids.evidence_id
        checksum = evidence.checksum
        evidence._verify_integrity()
        self.assertEqual(evidence.checksum, checksum)
        with patch.object(type(evidence), '_verify_integrity', side_effect=ValidationError('Mismatch')):
            review.action_start()
            with self.assertRaises(ValidationError):
                review.line_ids._decide('accepted')

    def test_t34_t35_t36_t37_t40_t62_exception_authority(self):
        case = self.prepared(complete=False)
        exception = self.exception(case)
        case.action_request_review()
        for user in (self.agent_a, self.reviewer_a):
            with self.assertRaises(AccessError):
                exception.with_user(user)._decide('approved', 'Risk acknowledged')
        with self.assertRaises(ValidationError):
            exception.with_user(self.manager_a)._decide('approved', '')
        exception.with_user(self.manager_a)._decide('approved', 'Evidence unavailable; provider may reject, risk accepted')
        review = case.current_review_id.with_user(self.reviewer_a)
        review.action_start()
        review._approve()
        self.assertTrue(case.checklist_ids.mandatory)
        self.assertEqual(len(case.current_approval_id.payload['exceptions']), 1)
        self.assertFalse(case.current_approval_id.manifest_ids)

    def test_t38_rejected_exception(self):
        case = self.prepared(complete=False)
        exception = self.exception(case)
        case.action_request_review()
        exception.with_user(self.manager_a)._decide('rejected', 'Obtain the actual document')
        review = case.current_review_id.with_user(self.reviewer_a)
        review.action_start()
        with self.assertRaises(ValidationError):
            review._approve()

    def test_t39_stale_exception(self):
        case = self.prepared(complete=False)
        exception = self.exception(case)
        case.write({'response_draft': 'Changed material response'})
        with self.assertRaises(ValidationError):
            exception.with_user(self.manager_a)._decide('approved', 'Risk accepted')
        with self.assertRaises(ValidationError):
            case.action_request_review()

    def test_t41_missing_contest_response(self):
        case = self.prepared(response_draft=False)
        with self.assertRaises(ValidationError):
            case.action_request_review()

    def test_t42_accept_explanation(self):
        case = self.prepared(response_decision='accept', response_draft=False)
        with self.assertRaises(ValidationError):
            case.action_request_review()
        case.write({'accept_explanation': 'Merchant elects to accept this dispute internally'})
        case.action_request_review()
        self.assertEqual(case.current_review_id.response_decision, 'accept')

    def test_t44_t45_financial_acknowledgement(self):
        review = self.accepted(original_amount_verified=True, original_amount=850, original_currency_id=self.eur.id)
        with self.assertRaises(ValidationError):
            review._approve()
        review._approve(warning_reason='Currency difference verified against provider notice')
        self.assertTrue(review.warning_acknowledgements['warnings'])

    def test_t46_blocking_financial(self):
        review = self.accepted()
        with patch.object(type(review.case_id), '_review_warnings', return_value=([], ['Blocking verified refund inconsistency'])):
            with self.assertRaises(ValidationError):
                review._approve()

    def test_t47_t48_unknown_deadline(self):
        review = self.accepted(response_deadline=False, deadline_verified=False)
        with self.assertRaises(AccessError):
            review._approve(deadline_reason='Unknown deadline')
        review.case_id.with_user(self.manager_a)._reassign_reviewer(self.manager_a, 'Manager must review deadline risk')
        review.with_user(self.manager_a)._approve(deadline_reason='Unknown deadline; provider acceptance remains unconfirmed')

    def test_t49_t50_overdue(self):
        review = self.accepted(response_deadline=self.future(-1))
        with self.assertRaises(AccessError):
            review._approve()
        self.assertEqual(review.case_id.state, 'ready_for_review')
        review.case_id.with_user(self.manager_a)._reassign_reviewer(self.manager_a, 'Late review assigned to manager')
        review.with_user(self.manager_a)._approve(deadline_reason='Late review only; provider may refuse late response')
        self.assertTrue(review.case_id.overdue)

    def test_t07_t51_t52_t53_t54_t55_t58_corrections(self):
        review = self.requested()
        review.action_start()
        review.line_ids._decide('rejected', 'Unreadable document')
        old = review.line_ids.evidence_id
        review._finish('changes_requested', 'Unreadable evidence', 'Upload a legible replacement')
        case = review.case_id.with_user(self.agent_a)
        self.assertEqual(case.state, 'collecting')
        self.assertTrue(case.activity_ids.filtered(lambda a: a.activity_type_id == self.env.ref(MODULE + '.activity_correction')))
        new = self.as_user('gt.chargeback.evidence')._upload(case, {'category': 'other', 'title': 'Legible replacement',
            'source_description': 'Synthetic replacement', 'evidence_date': fields.Date.today()}, document(color='replaced'), 'replacement.pdf', previous=old)
        case.action_request_review()
        self.assertEqual(case.current_review_id.version, 2)
        self.assertEqual(review.status, 'changes_requested')
        self.assertEqual(review.line_ids.decision, 'rejected')
        self.assertFalse(old.active)
        self.assertEqual(new.revision, 2)
        self.assertFalse(case.activity_ids.filtered(lambda a: a.activity_type_id == self.env.ref(MODULE + '.activity_correction')))

    def test_t56_t57_withdrawal(self):
        review = self.requested()
        review.with_user(self.agent_a)._finish('withdrawn', 'Collect one further document')
        self.assertEqual(review.status, 'withdrawn')
        self.assertEqual(review.case_id.state, 'collecting')
        review.case_id.with_user(self.agent_a).action_request_review()
        self.assertEqual(review.case_id.current_review_id.version, 2)
        with self.assertRaises(ValidationError):
            review._finish('withdrawn', 'Repeat')

    def test_t60_unresolved(self):
        review = self.requested()
        review.action_start()
        with self.assertRaises(ValidationError):
            review._approve()

    def test_t66_irrelevant_excluded(self):
        case = self.prepared()
        extra = self.as_user('gt.chargeback.evidence')._upload(case, {'category': 'other', 'title': 'Unrelated note',
            'source_description': 'Synthetic source', 'evidence_date': fields.Date.today()}, document(color='extra'), 'extra.pdf')
        case.action_request_review()
        review = case.current_review_id.with_user(self.reviewer_a)
        review.action_start()
        for line in review.line_ids:
            line._decide('irrelevant' if line.evidence_id == extra else 'accepted', 'Not relevant' if line.evidence_id == extra else '')
        review._approve()
        self.assertNotIn(extra.id, case.current_approval_id.manifest_ids.evidence_id.ids)

    def test_t67_t107_snapshot_failure_rollback(self):
        review = self.accepted()
        count = len(review.case_id.timeline_ids)
        with patch.object(type(self.env['gt.chargeback.approval.evidence']), '_insert_history', side_effect=ValidationError('Synthetic manifest failure')):
            with self.assertRaises(ValidationError):
                review._approve()
        self.assertEqual(review.status, 'in_review')
        self.assertFalse(review.case_id.approval_ids)
        self.assertEqual(len(review.case_id.timeline_ids), count)

    def test_t69_t70_stale_content(self):
        review = self.accepted()
        review.case_id._workflow_write({'response_draft': 'Simulated stale material'})
        with self.assertRaises(ValidationError):
            review._approve()

    def test_t71_t72_t73_t74_t75_t76_t77_immutable(self):
        case = self.approved()
        attempts = [lambda: case.write({'response_draft': 'Changed'}), lambda: case.write({'state': 'collecting'}),
            lambda: case.evidence_ids.write({'title': 'Changed'}), lambda: case.evidence_ids.unlink(),
            lambda: case.checklist_ids.write({'missing_explanation': 'Changed'}),
            lambda: case.current_approval_id.write({'payload': {}}), lambda: case.current_approval_id.unlink(),
            lambda: case.current_approval_id.manifest_ids.unlink()]
        for attempt in attempts:
            with self.assertRaises(AccessError):
                attempt()

    def test_t78_nonmaterial_activity(self):
        case = self.approved()
        before = case.current_approval_id.fingerprint
        case.activity_schedule('mail.mail_activity_data_todo', user_id=self.agent_a.id, summary='Internal follow-up')
        self.assertEqual(before, case.current_approval_id.fingerprint)
        self.assertTrue(case.approval_usability()['usable'])

    def test_t79_t80_t81_t82_t83_reopening(self):
        case = self.approved()
        old = case.current_approval_id
        fingerprint, payload = old.fingerprint, old.payload
        with self.assertRaises(AccessError):
            case._reopen_approval('Correction', True)
        case.with_user(self.manager_a)._reopen_approval('Correct merchant statement', True)
        self.assertEqual(old.status, 'invalidated')
        self.assertEqual(case.state, 'collecting')
        self.assertFalse(old.check_usability()['usable'])
        case.write({'response_draft': 'Corrected factual statement'})
        case.action_request_review()
        review = case.current_review_id.with_user(self.reviewer_a)
        review.action_start()
        review.line_ids._decide('accepted')
        review._approve()
        self.assertEqual(case.current_approval_id.version, 2)
        self.assertEqual(old.fingerprint, fingerprint)
        self.assertEqual(old.payload, payload)

    def test_t86_time_is_not_material(self):
        case = self.approved()
        fingerprint = case.current_approval_id.fingerprint
        with patch.object(fields.Datetime, 'now', return_value=self.future(200)):
            self.assertTrue(case.approval_usability()['usable'])
        self.assertEqual(case.current_approval_id.fingerprint, fingerprint)

    def test_t87_t88_t90_t92_history_access(self):
        case = self.approved()
        for user in (self.outsider, self.agent_b, self.portal):
            for record in (case.current_review_id, case.current_approval_id, case.current_review_id.line_ids, case.current_approval_id.manifest_ids):
                with self.assertRaises(AccessError):
                    record.with_user(user).with_context(allowed_company_ids=user.company_ids.ids).read()

    def test_t89_cross_company_exception(self):
        case = self.prepared(complete=False)
        exception = self.exception(case)
        with self.assertRaises(AccessError):
            exception.with_user(self.agent_b).with_context(allowed_company_ids=self.company_b.ids)._decide('approved', 'Risk accepted')

    def test_t91_t93_download(self):
        case = self.approved()
        for user in (self.agent_b, self.outsider, self.portal, self.env.ref('base.public_user')):
            with self.assertRaises(AccessError):
                case.evidence_ids.with_user(user).with_context(allowed_company_ids=user.company_ids.ids).action_download()

    def test_t95_context_forgery(self):
        case = self.prepared()
        with self.assertRaises(AccessError):
            case.with_context(review_bypass=True, approval=True).write({'state': 'approved'})
        for model in ('review', 'review.line', 'approval', 'approval.evidence', 'exception'):
            with self.assertRaises(AccessError):
                self.as_user('gt.chargeback.' + model).with_context(authorized=True).create({})

    def test_t96_t97_history_deletion(self):
        review = self.requested()
        with self.assertRaises(AccessError):
            review.unlink()
        with self.assertRaises(AccessError):
            review.case_id.timeline_ids.write({'reason': 'Rewrite'})

    def test_t98_multicompany_active_context(self):
        review = self.requested()
        case = review.case_id.with_user(self.multi).with_context(allowed_company_ids=[self.company_b.id, self.company_a.id])
        case._validate_reviewer(self.multi)
        with self.assertRaises(AccessError):
            case.with_context(allowed_company_ids=self.company_b.ids).read()

    def test_t99_t100_t101_t102_views(self):
        for model in ('gt.chargeback.case', 'gt.chargeback.review', 'gt.chargeback.exception', 'gt.chargeback.approval', 'gt.chargeback.policy'):
            result = self.as_user(model, self.manager_a).get_views([(False, 'list'), (False, 'form')])
            self.assertIn('views', result)
        case = self.prepared()
        self.assertEqual(case.action_review_decision()['res_model'], 'gt.chargeback.review.wizard')

    def test_real_wizard_evidence_and_approval(self):
        review = self.requested()
        review.action_start()
        self.wizard(review.case_id, self.reviewer_a, action='evidence', line_id=review.line_ids.id).action_confirm()
        self.wizard(review.case_id, self.reviewer_a, action='approve', reason='Factual response and evidence reviewed internally').action_confirm()
        self.assertEqual(review.status, 'approved')
        self.assertEqual(review.notes, 'Factual response and evidence reviewed internally')
        self.assertEqual(review.approval_id.payload['review_notes'], review.notes)

    def test_wizard_cross_case_reference(self):
        review = self.requested()
        other = self.prepared(external_dispute_id='OTHER')
        wizard = self.wizard(other, self.reviewer_a, action='evidence', review_id=review.id, line_id=review.line_ids.id)
        with self.assertRaises(ValidationError):
            wizard.action_confirm()


    def test_t28_t61_stale_evidence_revision_blocks(self):
        review = self.accepted()
        evidence = review.line_ids.evidence_id
        self.env.cr.execute('UPDATE gt_chargeback_evidence SET active = false WHERE id = %s', [evidence.id])
        evidence.invalidate_recordset()
        with self.assertRaises(ValidationError):
            review._approve()
        self.assertFalse(review._requirement_satisfied(review.case_id.checklist_ids))

    def test_actual_checksum_tampering(self):
        case = self.prepared()
        evidence = case.evidence_ids
        self.env.cr.execute('UPDATE gt_chargeback_evidence SET checksum = %s WHERE id = %s', ['0' * 64, evidence.id])
        evidence.invalidate_recordset()
        with self.assertRaises(ValidationError):
            evidence._verify_integrity()

    def test_policy_change_requires_new_review(self):
        review = self.accepted()
        self.policy.write({'allow_manager_self_review': True})
        with self.assertRaises(ValidationError):
            review._approve()

    def test_reassignment_requires_reason_after_start(self):
        review = self.requested()
        review.action_start()
        with self.assertRaises(ValidationError):
            review.case_id.with_user(self.manager_a)._reassign_reviewer(self.manager_a, '')

    def test_review_acceptance_is_separate_from_collection(self):
        review = self.requested()
        self.assertEqual(review.case_id.completeness, 100)
        self.assertEqual(review.case_id.checklist_ids.review_status, 'collected')
        review.action_start()
        review.line_ids._decide('accepted')
        self.assertEqual(review.case_id.checklist_ids.review_status, 'accepted')

    def test_approval_does_not_close_unrelated_activities(self):
        review = self.accepted()
        case = review.case_id
        activity = case.activity_schedule('mail.mail_activity_data_todo', user_id=self.agent_a.id, summary='Unrelated follow up')
        review._approve()
        self.assertTrue(activity.exists())

    def test_reopening_requires_confirmation_and_reason(self):
        case = self.approved().with_user(self.manager_a)
        for reason, confirmed in [('', True), ('Correction', False)]:
            with self.assertRaises(ValidationError):
                case._reopen_approval(reason, confirmed)
        with self.assertRaises(ValidationError):
            case.current_review_id._finish('withdrawn', 'Cannot withdraw approved review')


@tagged('post_install', '-at_install', 'chargeback_phase3')
class TestReviewShipments(Phase2Case):
    def test_t31_t32_two_shipment_pod_review(self):
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_a.id)])
        policy.write({'default_reviewer_id': self.reviewer_a.id})
        case = self.prepared_case(response_decision='contest', response_draft='DSP-DEMO-001 factual merchant response',
            response_deadline=self.future(), deadline_source='Synthetic provider deadline', deadline_verified=True)
        case.write({'picking_ids': [Command.set(self.pickings.ids)]})
        case.action_start_collection()
        one = self.upload(case, delivery=self.pickings[0])
        case.checklist_ids.write({'evidence_ids': [Command.link(one.id)]})
        with self.assertRaises(ValidationError):
            case.action_request_review()
        two = self.upload(case, data=document(color='second'), delivery=self.pickings[1])
        case.checklist_ids.write({'evidence_ids': [Command.link(two.id)]})
        # Standard source access is not elevated for reviewers.
        self.reviewer_a.write({'group_ids': [Command.link(self.env.ref('sales_team.group_sale_manager').id),
            Command.link(self.env.ref('stock.group_stock_user').id)]})
        case.action_request_review()
        review = case.current_review_id.with_user(self.reviewer_a)
        review.action_start()
        for line in review.line_ids:
            line._decide('accepted')
        self.assertTrue(review._requirement_satisfied(case.checklist_ids))
        self.assertEqual(set(review.line_ids.evidence_id.delivery_id.ids), set(self.pickings.ids))

    def test_t43_t84_t85_source_changes_preserve_snapshot(self):
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_a.id)])
        policy.write({'default_reviewer_id': self.reviewer_a.id})
        self.requirement_a.write({'category': 'order'})
        self.reviewer_a.write({'group_ids': [Command.link(self.env.ref('sales_team.group_sale_manager').id)]})
        case = self.prepared_case(response_decision='contest', response_draft='DSP-DEMO-001 factual response',
            response_deadline=self.future(), deadline_source='Synthetic deadline', deadline_verified=True)
        case.action_start_collection()
        evidence = self.collect(case)
        case.checklist_ids.write({'evidence_ids': [Command.link(evidence.id)]})
        case.action_request_review()
        review = case.current_review_id.with_user(self.reviewer_a)
        review.action_start()
        review.line_ids._decide('accepted')
        review._approve()
        approval = case.current_approval_id
        fingerprint, payload = approval.fingerprint, approval.payload
        self.order.order_line[:1].write({'price_unit': 510})
        self.assertEqual(approval.fingerprint, fingerprint)
        self.assertEqual(approval.payload, payload)
        result = approval.with_user(self.reviewer_a).check_usability()
        self.assertFalse(result['usable'])
        self.assertTrue(any(r.startswith('source_discrepancy:') for r in result['reasons']))
        case.with_user(self.reviewer_a).action_check_approval()
        self.assertTrue(case.known_source_discrepancy)


@tagged('post_install', '-at_install', 'chargeback_phase3_ui')
class TestReviewUi(ChargebackCase, HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.requirement_a.write({'category': 'other'})
        policy = cls.env['gt.chargeback.policy'].search([('company_id', '=', cls.company_a.id)])
        policy.write({'default_reviewer_id': cls.reviewer_a.id})
        (cls.reviewer_a | cls.manager_a).write({'password': 'test-password'})

    def _pending_case(self):
        case = TestReview.prepared(self)
        case.action_request_review()
        return case

    def test_browser_review_case_approval(self):
        case = self._pending_case()
        action = self.env.ref(MODULE + '.action_cases')
        self.browser_js('/odoo/action-%s/%s' % (action.id, case.id), """
            (async () => {
                const wait = async fn => {for(let i=0;i<300;i++){const v=fn();if(v)return v;await new Promise(r=>setTimeout(r,100));}throw Error('Review UI timeout: '+document.querySelector('[name="review_line_ids"]')?.outerHTML?.slice(0,3000));};
                await wait(()=>document.querySelector('.o_form_view'));
                for(const label of ['Evidence Review','Exceptions','Review History','Approval History']){
                    if(![...document.querySelectorAll('.o_notebook .nav-link')].some(t=>t.textContent.trim()===label))throw Error('Missing '+label);
                }
                document.querySelector('button[name="action_start_review"]').click();
                await wait(()=>!document.querySelector('button[name="action_start_review"]') && document.querySelector('button[name="action_approve_review"]'));
                [...document.querySelectorAll('.o_notebook .nav-link')].find(t=>t.textContent.trim()==='Evidence Review').click();
                const decide=await wait(()=>document.querySelector('[name="review_line_ids"] button[name="action_decide"]'));
                decide.click();
                await wait(()=>document.querySelector('.modal button[name="action_confirm"]'));
                document.querySelector('.modal button[name="action_confirm"]').click();
                await wait(()=>!document.querySelector('.modal'));
                document.querySelector('button[name="action_approve_review"]').click();
                await wait(()=>document.querySelector('.modal button[name="action_confirm"]'));
                document.querySelector('.modal button[name="action_confirm"]').click();
                await wait(()=>!document.querySelector('.modal'));
                await wait(()=>document.querySelector('[name="current_approval_id"] a'));
                if(document.querySelector('button[name="action_reopen_approved"]'))throw Error('Reviewer sees manager reopening');
                console.log('test successful');
            })().catch(console.error);
        """, login='cb_reviewer_a', timeout=120)

    def test_browser_review_queue(self):
        self._pending_case()
        action = self.env.ref(MODULE + '.action_my_reviews')
        self.browser_js('/odoo/action-%s' % action.id, """
            (async()=>{for(let i=0;i<300;i++){
                if(document.querySelector('.o_list_view .o_data_row')){
                    if(!document.querySelector('.o_searchview'))throw Error('Missing review search');
                    console.log('test successful');return;
                }await new Promise(r=>setTimeout(r,100));}throw Error('Review queue did not render');})().catch(console.error);
        """, login='cb_reviewer_a', timeout=120)

    def test_browser_approval_history(self):
        case = self._pending_case()
        review = case.current_review_id.with_user(self.reviewer_a)
        review.action_start()
        review.line_ids._decide('accepted')
        review._approve()
        action = self.env.ref(MODULE + '.action_approvals')
        self.browser_js('/odoo/action-%s/%s' % (action.id, case.current_approval_id.id), """
            (async()=>{for(let i=0;i<300;i++){
                if(document.querySelector('[name="fingerprint"]')){
                    if(document.querySelector('.o_form_button_save')||document.querySelector('.o_form_button_create'))throw Error('Historical snapshot is editable');
                    if(!document.body.textContent.includes('Immutable internal approval'))throw Error('Missing approval explanation');
                    console.log('test successful');return;
                }await new Promise(r=>setTimeout(r,100));}throw Error('Approval history did not render');})().catch(console.error);
        """, login='cb_reviewer_a', timeout=120)

    def test_browser_manager_settings(self):
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_a.id)])
        action = self.env.ref(MODULE + '.action_policy')
        self.browser_js('/odoo/action-%s/%s' % (action.id, policy.id), """
            (async()=>{for(let i=0;i<300;i++){
                if(document.querySelector('[name="default_reviewer_id"]')&&document.querySelector('[name="allow_manager_self_review"]')){
                    console.log('test successful');return;
                }await new Promise(r=>setTimeout(r,100));}throw Error('Manager review policy missing');})().catch(console.error);
        """, login='cb_manager_a', timeout=120)


@tagged('post_install', '-at_install', 'chargeback_phase3_http')
class TestReviewHttp(ChargebackCase, HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.requirement_a.write({'category': 'other'})
        cls.env['gt.chargeback.policy'].search([('company_id', '=', cls.company_a.id)]).write({'default_reviewer_id': cls.reviewer_a.id})
        (cls.agent_a | cls.agent_b | cls.reviewer_a | cls.outsider).write({'password': 'test-password'})
        cls.portal = new_test_user(cls.env, login='cb_review_portal', password='test-password',
            groups='base.group_portal', company_id=cls.company_a.id)

    def _case(self):
        case = TestReview.prepared(self)
        case.action_request_review()
        return case

    def _downloads(self, case):
        import hashlib
        evidence = case.evidence_ids
        url = '/web/content/%s?download=true' % evidence.attachment_id.id
        self.authenticate('cb_reviewer_a', 'test-password')
        response = self.url_open(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(hashlib.sha256(response.content).hexdigest(), evidence.checksum)
        for login in ('cb_unauthorized', 'cb_agent_b', 'cb_review_portal', None):
            self.authenticate(login, 'test-password' if login else None)
            for field in ('raw', 'db_datas'):
                self.assertIn(self.url_open('/web/content/ir.attachment/%s/%s?download=true' % (evidence.attachment_id.id, field)).status_code, (403, 404))
            self.assertIn(self.url_open(url).status_code, (403, 404))
        token = evidence.attachment_id._get_raw_access_token()
        self.assertIn(self.url_open(url + '&access_token=' + token).status_code, (403, 404))

    def test_t91_t92_t93_pending_review_http_downloads(self):
        self._downloads(self._case())

    def test_approved_revision_http_downloads(self):
        case = self._case()
        review = case.current_review_id.with_user(self.reviewer_a)
        review.action_start()
        review.line_ids._decide('accepted')
        review._approve()
        self._downloads(case)
