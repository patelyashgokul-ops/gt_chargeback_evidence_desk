"""Phase 4 real ORM tests; PDF engine mocked only in tests explicitly named unit."""
import io
import zipfile
from datetime import timedelta
from unittest.mock import patch
from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from .test_review import TestReview
from .test_evidence import document
from ..models.pack import sha, safe_name, binary_bytes


@tagged('post_install', '-at_install', 'chargeback_phase4', '-chargeback_phase3')
class TestPhase4(TestReview):
    # Reuse fixtures and helpers, without inheriting the Phase 3 test methods.
    def pack(self, case=None):
        case = case or self.approved()
        with patch.object(type(self.env['ir.actions.report']), '_render_qweb_pdf', return_value=(document(), 'pdf')):
            return self.as_user('gt.chargeback.pack')._generate(case, True)

    def event(self, case, kind, amount, ref):
        return self.as_user('gt.chargeback.financial.event')._propose(case, {'event_type': kind,
            'amount': amount, 'currency_id': case.currency_id.id, 'event_date': fields.Date.today(),
            'external_reference': ref, 'explanation': 'Synthetic documented provider cash movement'})

    def submit(self, case, pack=None, **values):
        vals = {'submission_type': 'contest', 'package_id': pack.id if pack else False, 'actual_at': fields.Datetime.now(),
            'channel': 'provider', 'confirmation_reference': 'SYNTHETIC-RECEIPT', 'confirmation_source': 'declaration',
            'explanation': 'Synthetic external action performed manually'}
        vals.update(values)
        return self.as_user('gt.chargeback.submission')._record(case, vals, True)

    def test_p02_p15_p18_p21_p22_p29_p31_unit_package(self):
        c = self.approved()
        original = c.current_approval_id.payload
        p = self.pack(c)
        self.assertEqual(c.state, 'pack_ready')
        self.assertFalse(c.submission_ids)
        self.assertEqual(sha(p.pdf_id.raw), p.pdf_checksum)
        self.assertEqual(sha(p.zip_id.raw), p.zip_checksum)
        with zipfile.ZipFile(io.BytesIO(binary_bytes(p.zip_id.raw))) as z:
            self.assertEqual(len(z.namelist()), 3)
            self.assertFalse(any('manifest' in n.lower() for n in z.namelist()))
            path = next(n for n in z.namelist() if '/08_' in n)
            self.assertEqual(sha(z.read(path)), original['evidence'][0]['checksum'])
        self.assertNotIn('review_notes', p.external_payload)
        p.action_verify_integrity()
        self.assertEqual(p.action_download_pdf()['type'], 'ir.actions.act_url')
        self.assertEqual(c.state, 'pack_ready')
        self.assertEqual(self.pack(c), p)

    def test_p03_disclosure_and_approval(self):
        c = self.prepared(external_dispute_id='PENDING')
        with self.assertRaises(ValidationError):
            self.as_user('gt.chargeback.pack')._generate(c, True)
        c = self.approved()
        with self.assertRaises(ValidationError):
            self.as_user('gt.chargeback.pack')._generate(c, False)
        self.assertFalse(c.pack_ids)
        self.assertEqual(c.state, 'approved')

    def test_p23_p25_safe_names(self):
        self.assertNotIn('/', safe_name('../../a.pdf', 'application/pdf'))
        self.assertNotIn('\\', safe_name('C:\\a.pdf', 'application/pdf'))
        with self.assertRaises(ValidationError):
            safe_name('a.exe', 'application/octet-stream')

    def test_p33_p34_p35_p45_versioning(self):
        c = self.approved()
        p = self.pack(c)
        with self.assertRaises(AccessError):
            self.as_user('gt.chargeback.pack')._generate(c, True, 'Replace')
        c.with_user(self.manager_a)._reopen_approval('Material correction', True)
        self.assertEqual(p.status, 'invalidated')
        self.assertFalse(p.current)
        p.action_verify_integrity()
        self.assertEqual(c.state, 'collecting')

    def test_p36_p40_p41_access(self):
        p = self.pack()
        for user in (self.agent_b, self.portal):
            with self.assertRaises(AccessError):
                p.with_user(user).action_download_zip()
        for action in (lambda: p.write({'version': 2}), lambda: p.pdf_id.write({'public': True}),
                       lambda: p.zip_id.unlink(), lambda: p.copy()):
            with self.assertRaises(AccessError):
                action()

    def test_p42_unit_rollback(self):
        c = self.approved()
        with patch.object(type(self.env['ir.actions.report']), '_render_qweb_pdf', side_effect=ValidationError('Synthetic engine failure')):
            with self.assertRaises(ValidationError):
                self.as_user('gt.chargeback.pack')._generate(c, True)
        self.assertFalse(c.pack_ids)
        self.assertEqual(c.state, 'approved')

    def test_s01_s02_s03_s17_submission(self):
        p = self.pack()
        s = self.submit(p.case_id, p)
        self.assertEqual(s.compliance, 'before')
        self.assertEqual(p.case_id.state, 'submitted')
        self.assertEqual(s.package_id, p)
        with self.assertRaises(AccessError):
            s.write({'actual_at': fields.Datetime.now()})
        with self.assertRaises(ValidationError):
            self.submit(p.case_id, p)

    def test_s06_s14_submission_invalid(self):
        c = self.approved()
        with self.assertRaises(ValidationError):
            self.submit(c)
        p = self.pack(c)
        with self.assertRaises(ValidationError):
            self.submit(c, p, actual_at=fields.Datetime.now() + timedelta(hours=1))
        self.assertFalse(c.submission_ids)

    def test_s08_exact_deadline(self):
        p = self.pack()
        with patch.object(fields.Datetime, 'now', return_value=p.case_id.response_deadline):
            s = self.submit(p.case_id, p, actual_at=p.case_id.response_deadline)
        self.assertEqual(s.compliance, 'at')

    def test_o07_o10_o15_closed_pending(self):
        c = self.prepared()
        m = c.with_user(self.manager_a)
        outcome = self.as_user('gt.chargeback.outcome', self.manager_a)._record(m, {
            'explanation': 'Synthetic provider notice: closure without response', 'source': 'Synthetic provider notice',
            'outcome_type': 'won', 'decision_at': fields.Datetime.now()}, no_submission=True)
        self.assertEqual(c.state, 'closed')
        self.assertFalse(c.submission_ids)
        self.assertFalse(outcome.amounts_known)
        self.assertFalse(c.principal_return_known)
        self.assertFalse(c.recovery_available)
        self.assertEqual(c.settlement_status, 'pending')
        self.assertFalse(c.settlement_verified)

    def test_o06_o08_authorization(self):
        c = self.prepared()
        vals = {'explanation': 'Provider decision', 'source': 'Provider notice', 'outcome_type': 'lost', 'decision_at': fields.Datetime.now()}
        with self.assertRaises(AccessError):
            self.as_user('gt.chargeback.outcome')._record(c, vals, True)
        with self.assertRaises(ValidationError):
            self.as_user('gt.chargeback.outcome', self.manager_a)._record(c.with_user(self.manager_a), vals)

    def test_f08_f10_f12_f14_f27_f29_recovery(self):
        c = self.prepared(disputed_amount=850)
        d = self.event(c, 'principal_debit', 850, 'DEBIT-850')
        r = self.event(c, 'principal_return', 500, 'RETURN-500')
        fee = self.event(c, 'fee_charge', 15, 'FEE-15')
        self.assertFalse(c.principal_debit_known)
        with self.assertRaises(AccessError):
            d._verify()
        for e in d | r | fee:
            e.with_user(self.manager_a)._verify()
        self.assertEqual(c.net_principal_impact, 350)
        self.assertEqual(c.net_cash_impact, 365)
        self.assertAlmostEqual(c.recovery_percentage, 500 / 850 * 100)
        c.with_user(self.manager_a)._confirm_settlement(True, True, 'Provider principal and fee statement checked')
        self.assertEqual(c.final_realized_loss, 365)
        extra = self.event(c, 'principal_return', 350, 'RETURN-350')
        self.assertFalse(c.settlement_verified)
        refund = self.event(c, 'fee_refund', 15, 'FEE-REFUND')
        for e in extra | refund:
            e.with_user(self.manager_a)._verify()
        self.assertEqual(c.net_cash_impact, 0)
        self.assertEqual(c.recovery_percentage, 100)
        self.assertEqual(len(c.settlement_ids), 1)

    def test_f05_f06_f30_invalid_and_immutable(self):
        c = self.prepared()
        for amount in (-1, 0):
            with self.assertRaises(ValidationError):
                self.event(c, 'fee_charge', amount, 'INVALID')
        e = self.event(c, 'principal_debit', 100, 'A')
        e.with_user(self.manager_a)._verify()
        with self.assertRaises(AccessError):
            e.write({'amount': 2})
        e.with_user(self.manager_a)._reverse('Incorrect source amount; replacement required')
        self.assertEqual(e.amount, 100)
        self.assertEqual(e.status, 'reversed')
        self.assertFalse(c.principal_debit_known)

    def test_p08_real_qweb_pdf(self):
        c = self.approved()
        p = self.as_user('gt.chargeback.pack')._generate(c, True)
        self.assertTrue(binary_bytes(p.pdf_id.raw).startswith(b'%PDF-'))
        p.action_verify_integrity()

# Avoid duplicate execution of inherited Phase 3 tests; helper reuse stays intact.
for _name in list(TestReview.__dict__):
    if _name.startswith('test_') and _name not in TestPhase4.__dict__:
        setattr(TestPhase4, _name, None)

from odoo.tests import HttpCase
from .common import ChargebackCase, MODULE
from .test_review import TestReviewHttp


@tagged('post_install', '-at_install', 'chargeback_phase4_http')
class TestPhase4Http(ChargebackCase, HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.requirement_a.write({'category': 'other'})
        cls.env['gt.chargeback.policy'].search([('company_id', '=', cls.company_a.id)]).write({'default_reviewer_id': cls.reviewer_a.id})
        (cls.agent_a | cls.agent_b | cls.reviewer_a | cls.outsider | cls.manager_a).write({'password': 'test-password'})
        from odoo.tests.common import new_test_user
        cls.portal = new_test_user(cls.env, login='p4_portal', password='test-password', groups='base.group_portal', company_id=cls.company_a.id)

    def _pack(self):
        c = TestReview.prepared(self)
        c.action_request_review()
        review = c.current_review_id.with_user(self.reviewer_a)
        review.action_start()
        review.line_ids._decide('accepted')
        review._approve()
        return self.as_user('gt.chargeback.pack')._generate(c, True)

    def test_p37_p38_p39_p40_actual_downloads(self):
        p = self._pack()
        for attachment in p.pdf_id | p.zip_id:
            url = '/web/content/%s?download=true' % attachment.id
            self.authenticate('cb_agent_a', 'test-password')
            response = self.url_open(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(sha(response.content), sha(attachment.raw))
            for login in ('cb_unauthorized', 'cb_agent_b', 'p4_portal', None):
                self.authenticate(login, 'test-password' if login else None)
                self.assertIn(self.url_open(url).status_code, (403, 404))
                for field in ('raw', 'db_datas'):
                    self.assertIn(self.url_open('/web/content/ir.attachment/%s/%s?download=true' % (attachment.id, field)).status_code, (403, 404))
            token = attachment._get_raw_access_token()
            self.assertIn(self.url_open(url + '&access_token=' + token).status_code, (403, 404))
        self.authenticate('cb_agent_a', 'test-password')
        rendered = self.url_open('/report/pdf/gt_chargeback_evidence_desk.response_document/%s' % p.id)
        self.assertEqual(rendered.status_code, 200)
        self.assertEqual(sha(rendered.content), p.pdf_checksum)
        self.assertEqual(p.case_id.state, 'pack_ready')


@tagged('post_install', '-at_install', 'chargeback_phase4_ui')
class TestPhase4Ui(TestPhase4Http):
    test_p37_p38_p39_p40_actual_downloads = None

    def test_browser_package_and_disclosure(self):
        p = self._pack()
        action = self.env.ref(MODULE + '.action_cases')
        self.browser_js('/odoo/action-%s/%s' % (action.id, p.case_id.id), """
            (async()=>{
                const wait=async fn=>{for(let i=0;i<300;i++){const v=fn();if(v)return v;await new Promise(r=>setTimeout(r,100));}throw Error('Phase4 UI timeout');};
                await wait(()=>document.querySelector('button[name="action_generate_pack"]'));
                for(const label of ['Submission Packages','Submission History','Dispute Outcome','Financial Recovery','Financial Events','Settlement Follow-up']) {
                    if(![...document.querySelectorAll('.o_notebook .nav-link')].some(x=>x.textContent.trim()===label))throw Error('Missing '+label);
                }
                if(document.querySelector('button[name="action_settlement"]'))throw Error('Agent sees manager settlement action');
                document.querySelector('button[name="action_generate_pack"]').click();
                await wait(()=>document.querySelector('.modal [name="preview"]'));
                if(document.querySelector('.modal [name="operation"] select'))throw Error('Operation must remain fixed for this action');
                if(!document.querySelector('.modal [name="disclosure"]'))throw Error('Disclosure confirmation missing');
                if(!document.querySelector('.modal').textContent.includes('hidden metadata'))throw Error('Sensitive-document warning missing');
                console.log('test successful');
            })().catch(console.error);
        """, login='cb_agent_a', timeout=120)
# Further Phase 4 boundary scenarios use the same isolated fixtures.
def _p4_more_tests():
    def test_approval_stale_and_snapshot_integrity(self):
        c = self.approved()
        c.current_approval_id._update_history({'fingerprint': 'corrupt'})
        with self.assertRaises(ValidationError):
            self.pack(c)
        self.assertEqual(c.state, 'approved')
        self.assertFalse(c.pack_ids)

    def test_checksum_corruption_rejected(self):
        c = self.approved()
        att = c.evidence_ids.attachment_id
        self.env.cr.execute('UPDATE ir_attachment SET db_datas=%s,store_fname=NULL WHERE id=%s', [b'corrupted', att.id])
        att.invalidate_recordset()
        with self.assertRaises(ValidationError):
            self.pack(c)
        self.assertFalse(c.pack_ids)

    def test_unit_pdf_and_zip_size_rollback(self):
        c = self.approved()
        p = c._policy().with_user(self.manager_a)
        p.write({'pdf_limit_mb': 1, 'zip_limit_mb': 1})
        for data in (b'%PDF-' + b'x' * 1048576, b'not-pdf'):
            with patch.object(type(self.env['ir.actions.report']), '_render_qweb_pdf', return_value=(data, 'pdf')):
                with self.assertRaises(ValidationError):
                    self.as_user('gt.chargeback.pack')._generate(c, True)
        self.assertFalse(c.pack_ids)
        self.assertEqual(c.state, 'approved')

    def test_unit_replacement_requires_manager_and_preserves_bytes(self):
        c = self.approved()
        first = self.pack(c)
        old = binary_bytes(first.pdf_id.raw), binary_bytes(first.zip_id.raw), first.manifest
        with patch.object(type(self.env['ir.actions.report']), '_render_qweb_pdf', return_value=(document(), 'pdf')):
            second = self.as_user('gt.chargeback.pack', self.manager_a)._generate(c.with_user(self.manager_a), True, 'Investigated rendering correction')
        self.assertEqual(second.version, 2)
        self.assertEqual(first.status, 'superseded')
        self.assertFalse(first.current)
        self.assertEqual((binary_bytes(first.pdf_id.raw), binary_bytes(first.zip_id.raw), first.manifest), old)
        first.action_verify_integrity()

    def test_unit_package_corruption_never_silently_regenerated(self):
        p = self.pack()
        p._update_history({'zip_checksum': 'corrupt'})
        with self.assertRaises(ValidationError):
            self.pack(p.case_id)
        self.assertEqual(len(p.case_id.pack_ids), 1)

    def test_accept_does_not_require_contest_package(self):
        review = self.accepted(response_decision='accept', accept_explanation='Merchant accepts documented customer claim')
        review._approve()
        c = review.case_id.with_user(self.agent_a)
        s = self.submit(c, submission_type='accept')
        self.assertFalse(s.package_id)
        self.assertEqual(c.state, 'submitted')
        self.assertFalse(c.outcome_ids)

    def test_late_submission_requires_manager_and_explanation(self):
        p = self.pack()
        date = p.case_id.response_deadline + timedelta(seconds=1)
        vals = {'submission_type': 'contest', 'package_id': p.id, 'actual_at': date, 'channel': 'bank',
            'explanation': 'Synthetic late external submission', 'confirmation_reference': 'LATE', 'confirmation_source': 'declaration'}
        with patch.object(fields.Datetime, 'now', return_value=date):
            with self.assertRaises(AccessError):
                self.as_user('gt.chargeback.submission')._record(p.case_id, vals, True)
            with self.assertRaises(ValidationError):
                self.as_user('gt.chargeback.submission', self.manager_a)._record(p.case_id.with_user(self.manager_a), vals, True)
            s = self.as_user('gt.chargeback.submission', self.manager_a)._record(p.case_id.with_user(self.manager_a), vals, True, 'Provider receipt documented; late acceptance is not guaranteed')
        self.assertEqual(s.compliance, 'late')

    def test_historical_on_time_entered_after_deadline(self):
        p = self.pack()
        with patch.object(fields.Datetime, 'now', return_value=p.case_id.response_deadline + timedelta(days=3)):
            s = self.submit(p.case_id, p, actual_at=p.case_id.response_deadline - timedelta(hours=1))
        self.assertEqual(s.compliance, 'before')
        self.assertGreater(s.recorded_at, s.deadline)

    def test_submission_correction_preserves_original_package(self):
        p = self.pack()
        original = self.submit(p.case_id, p)
        vals = {'submission_type': 'correction', 'corrects_id': original.id, 'actual_at': original.actual_at,
            'channel': 'provider', 'explanation': 'Correct receipt typo', 'confirmation_reference': 'CORRECTED', 'confirmation_source': 'declaration'}
        corrected = self.as_user('gt.chargeback.submission', self.manager_a)._record(p.case_id.with_user(self.manager_a), vals, True, 'Receipt reference transcription error')
        self.assertEqual(corrected.package_id, p)
        self.assertEqual(original.confirmation_reference, 'SYNTHETIC-RECEIPT')
        self.assertFalse(original.current)
        self.assertEqual(corrected.corrects_id, original)

    def test_full_material_amendment(self):
        p = self.pack()
        c = p.case_id
        original = self.submit(c, p)
        with self.assertRaises(ValidationError):
            c.with_user(self.manager_a)._reopen_approval('Unrestricted reopen attempt', True)
        c.with_user(self.manager_a)._authorize_amendment('Provider requests clarified chronology', True)
        self.assertEqual(c.submission_status, 'recorded')
        self.assertEqual(c.state, 'collecting')
        c.with_user(self.agent_a).write({'response_draft': 'Corrected externally relevant factual chronology'})
        c.with_user(self.agent_a).action_request_review()
        review = c.current_review_id.with_user(self.reviewer_a)
        review.action_start()
        review.line_ids._decide('accepted')
        review._approve()
        newer = self.pack(c.with_user(self.agent_a))
        s = self.submit(c.with_user(self.agent_a), newer, submission_type='additional', provider_permits_additional=True, confirmation_reference='SECOND')
        self.assertEqual(s.package_id.version, 2)
        self.assertEqual(original.package_id, p)
        self.assertFalse(p.current)
        p.action_verify_integrity()

    def test_all_outcomes_unknown_and_corrections(self):
        for outcome in ('won', 'lost', 'accepted', 'withdrawn', 'partially_won'):
            c = self.prepared(external_dispute_id='OUT-' + outcome)
            model = self.as_user('gt.chargeback.outcome', self.manager_a)
            vals = {'explanation': 'Synthetic provider decision notice', 'source': 'Synthetic provider', 'outcome_type': outcome,
                'decision_at': fields.Datetime.now()}
            first = model._record(c.with_user(self.manager_a), vals, True)
            self.assertFalse(first.amounts_known)
            self.assertEqual(c.principal_returned, 0)
            second = model._record(c.with_user(self.manager_a), dict(vals, outcome_type='won'), True, 'Provider revised decision')
            self.assertFalse(first.current)
            self.assertTrue(second.current)
            self.assertEqual(first.outcome_type, outcome)
            with self.assertRaises(AccessError):
                first.write({'outcome_type': 'won'})

    def test_partial_allocations_invalid(self):
        c = self.prepared()
        with self.assertRaises(ValidationError):
            self.as_user('gt.chargeback.outcome', self.manager_a)._record(c.with_user(self.manager_a), {
                'explanation': 'Synthetic partial decision', 'source': 'Provider', 'outcome_type': 'partially_won',
                'decision_at': fields.Datetime.now(), 'amounts_known': True, 'resolved_principal': 100,
                'recovered_principal': 80, 'unrecovered_principal': 80}, True)
        self.assertFalse(c.outcome_ids)

    def test_financial_zero_unknown_pending_and_settlement(self):
        c = self.prepared()
        self.assertFalse(c.recovery_available)
        self.assertFalse(c.principal_debit_known)
        c.with_user(self.manager_a)._confirm_settlement(True, True, 'Verified provider statement explicitly confirms no debit and no fee')
        self.assertTrue(c.principal_debit_known)
        self.assertEqual(c.principal_debited, 0)
        self.assertFalse(c.recovery_available)
        self.assertTrue(c.settlement_verified)
        e = self.event(c, 'principal_debit', 50, 'NEW-DEBIT')
        self.assertFalse(c.settlement_verified)
        with self.assertRaises(ValidationError):
            c.with_user(self.manager_a)._confirm_settlement(True, True, 'Unverified event remains')
        e.with_user(self.manager_a)._reverse('Provider reference was unrelated', reject=True)
        self.assertEqual(e.status, 'rejected')

    def test_foreign_currency_requires_actual_conversion(self):
        c = self.prepared()
        eur = self.env.ref('base.EUR')
        eur.active = True
        e = self.as_user('gt.chargeback.financial.event')._propose(c, {'event_type': 'principal_debit', 'amount': 50,
            'currency_id': eur.id, 'event_date': fields.Date.today(), 'external_reference': 'EUR-DEBIT', 'explanation': 'Synthetic provider FX settlement'})
        with self.assertRaises(ValidationError):
            e.with_user(self.manager_a)._verify()
        self.assertEqual(c.principal_debited, 0)
        e.with_user(self.manager_a)._verify(fields.Date.today(), 54.12, 54.12, 'Provider statement confirms both converted values')
        self.assertEqual(e.amount, 50)
        self.assertEqual(c.principal_debited, 54.12)
        self.assertEqual(e.conversion_status, 'provider')

    def test_financial_direction_adjustments_and_unusual_totals(self):
        c = self.prepared()
        for i, (kind, amount) in enumerate([('principal_debit', 100), ('principal_increase', 10), ('principal_return', 80),
            ('principal_decrease', 40), ('fee_charge', 15), ('fee_increase', 2), ('fee_refund', 15), ('fee_decrease', 3)]):
            self.event(c, kind, amount, 'ADJ-' + str(i)).with_user(self.manager_a)._verify()
        self.assertEqual(c.principal_debited, 110)
        self.assertEqual(c.principal_returned, 120)
        self.assertEqual(c.net_fees, -1)
        self.assertEqual(c.net_cash_impact, -11)
        with self.assertRaises(ValidationError):
            c.with_user(self.manager_a)._confirm_settlement(True, True, 'Unusual totals')
        c.with_user(self.manager_a)._confirm_settlement(True, True, 'Provider statement substantiates additional principal and fee adjustment', True)
        self.assertEqual(c.final_realized_loss, -11)

    return {name: value for name, value in locals().items() if name.startswith('test_')}

for _name, _test in _p4_more_tests().items():
    setattr(TestPhase4, _name, _test)

def _p4_security_tests():
    def test_confirmation_upload_and_protection(self):
        import base64
        c = self.prepared()
        wizard = self.as_user('gt.chargeback.operation.wizard', self.manager_a).create({'case_id':c.id,
            'operation':'outcome','confirmed':True,'outcome_type':'won','decision_at':fields.Datetime.now(),
            'source':'Synthetic provider closure','closure_without_submission':True,'reason':'Provider confirms case closure before submission',
            'confirmation_file':base64.b64encode(document()).decode('ascii'),'confirmation_filename':'provider-notice.pdf'})
        wizard.action_confirm()
        o = c.outcome_ids
        self.assertTrue(o.supporting_file_id)
        self.assertEqual(sha(o.supporting_file_id.raw),o.supporting_file_checksum)
        for action in (lambda:o.supporting_file_id.write({'public':True}),lambda:o.supporting_file_id.unlink(),
            lambda:o.supporting_file_id.with_user(self.agent_b).read(['raw'])):
            with self.assertRaises(AccessError): action()

    def test_unknown_and_unverified_deadline(self):
        for label, deadline in [('unknown',False),('unverified',self.future())]:
            c = self.prepared(external_dispute_id='DEADLINE-'+label, response_deadline=deadline, deadline_verified=False)
            c.with_user(self.manager_a).write({'reviewer_id':self.manager_a.id})
            c.action_request_review()
            r = c.current_review_id.with_user(self.manager_a)
            r.action_start(); [line._decide('accepted') for line in r.line_ids]; r._approve(deadline_reason='Uncertain deadline risk documented')
            p = self.pack(c)
            s = self.submit(c,p,confirmation_reference=label)
            self.assertEqual(s.compliance,label)

    def test_historical_submission_exception(self):
        c = self.approved()
        p = self.pack(c)
        c.with_user(self.manager_a)._reopen_approval('Correct response',True)
        c.with_user(self.agent_a).write({'response_draft':'Corrected merchant response'})
        c.with_user(self.agent_a).action_request_review()
        r = c.current_review_id.with_user(self.reviewer_a)
        r.action_start();[line._decide('accepted') for line in r.line_ids];r._approve()
        newer = self.pack(c.with_user(self.agent_a))
        vals={'submission_type':'contest','package_id':p.id,'actual_at':fields.Datetime.now(),'channel':'provider',
            'confirmation_reference':'HISTORICAL','confirmation_source':'provider','explanation':'Receipt confirms original version was actually used'}
        with self.assertRaises(AccessError):
            self.as_user('gt.chargeback.submission')._record(c,vals,True,'Actual historical upload',True)
        s=self.as_user('gt.chargeback.submission',self.manager_a)._record(c.with_user(self.manager_a),vals,True,'Provider receipt identifies original package',True)
        self.assertEqual(s.package_id,p)
        self.assertFalse(p.current)
        self.assertTrue(newer.current)
        self.assertEqual(s.approval_id,p.approval_id)

    def test_direct_history_create_context_and_case_pointers(self):
        c=self.prepared()
        for model in ('pack','submission','outcome','financial.event','settlement'):
            with self.assertRaises(AccessError):
                self.as_user('gt.chargeback.'+model).with_context(skip_security=True,default_case_id=c.id).create({'name':'FORGED','case_id':c.id})
        for vals in ({'settlement_verified':True},{'closed_at':fields.Datetime.now()},{'pack_ids':[]}):
            with self.assertRaises(AccessError): c.write(vals)

    def test_financial_duplicate_reference(self):
        import psycopg2
        c=self.prepared()
        self.event(c,'principal_debit',100,'UNIQUE-EXTERNAL')
        with self.assertRaises((psycopg2.IntegrityError,ValidationError)):
            with self.env.cr.savepoint():
                self.event(c,'principal_debit',100,'UNIQUE-EXTERNAL')
        self.assertEqual(len(c.financial_event_ids),1)

    def test_settlement_correction_preserves_snapshot(self):
        c=self.prepared()
        c.with_user(self.manager_a)._confirm_settlement(True,True,'Verified no principal debit and no fee')
        prior=c.settlement_ids
        c.with_user(self.manager_a)._correct_settlement('Provider statement requires further review')
        self.assertFalse(c.settlement_verified)
        self.assertEqual(len(c.settlement_ids),1)
        self.assertEqual(prior.net_cash_impact,0)
        c.with_user(self.manager_a)._confirm_settlement(True,True,'Rechecked complete provider statement')
        self.assertEqual(len(c.settlement_ids),2)
    return {name:value for name,value in locals().items() if name.startswith('test_')}

for _name,_test in _p4_security_tests().items():
    setattr(TestPhase4,_name,_test)
# Archive collision, hard limits and approved-snapshot isolation boundaries.
def _p4_archive_tests():
    def test_duplicate_filenames_and_image_bytes(self):
        from odoo import Command
        c=self.prepared()
        e=self.as_user('gt.chargeback.evidence')._upload(c,{'category':'other','title':'Second distinct document',
            'source_description':'Synthetic fixture','evidence_date':fields.Date.today()},document(color='second'),'synthetic.pdf')
        image=self.as_user('gt.chargeback.evidence')._upload(c,{'category':'other','title':'Synthetic image',
            'source_description':'Synthetic fixture','evidence_date':fields.Date.today()},document('png'),'image.png')
        c.action_request_review()
        r=c.current_review_id.with_user(self.reviewer_a);r.action_start();[line._decide('accepted') for line in r.line_ids];r._approve()
        p=self.pack(c)
        with zipfile.ZipFile(io.BytesIO(binary_bytes(p.zip_id.raw))) as z:
            names=z.namelist()
            self.assertEqual(len(names),len(set(names)))
            self.assertTrue(any('synthetic_002.pdf' in name for name in names))
            path=next(name for name in names if name.endswith('image.png'))
            self.assertEqual(sha(z.read(path)),image.checksum)

    def test_hard_zip_limit_rollback(self):
        from .test_evidence import padded_document
        c=self.prepared(complete=False)
        e=self.as_user('gt.chargeback.evidence')._upload(c,{'category':'other','title':'Large evidence',
            'source_description':'Synthetic fixture','evidence_date':fields.Date.today()},padded_document(),'large.pdf')
        c.checklist_ids.write({'evidence_ids':[(4,e.id)]})
        c.action_request_review()
        r=c.current_review_id.with_user(self.reviewer_a);r.action_start();[line._decide('accepted') for line in r.line_ids];r._approve()
        c._policy().with_user(self.manager_a).write({'pdf_limit_mb':1,'zip_limit_mb':1})
        with patch.object(type(self.env['ir.actions.report']),'_render_qweb_pdf',return_value=(b'%PDF-'+b'x'*600000,'pdf')):
            with self.assertRaises(ValidationError):self.as_user('gt.chargeback.pack')._generate(c,True)
        self.assertEqual(c.state,'approved');self.assertFalse(c.pack_ids);self.assertTrue(e.attachment_id)

    def test_snapshot_only_and_internal_discussions_excluded(self):
        c=self.prepared()
        c.action_request_review()
        r=c.current_review_id.with_user(self.reviewer_a);r.action_start();[line._decide('accepted') for line in r.line_ids];r._approve(review_notes='CONFIDENTIAL REVIEW SECRET')
        frozen=self.as_user('gt.chargeback.pack')._external(c.current_approval_id)
        c.company_id.sudo().write({'name':'Mutable current company name'})
        c.with_user(self.agent_a).message_post(body='Unapproved chatter-like internal note')
        p=self.pack(c)
        self.assertEqual(p.external_payload['merchant'],frozen['merchant'])
        self.assertEqual(p.external_payload['response'],frozen['response'])
        self.assertNotIn('CONFIDENTIAL REVIEW SECRET',str(p.external_payload))
        self.assertNotIn('Unapproved chatter',p.external_index)
        self.assertNotEqual(p.external_payload['merchant']['name'],c.company_id.name)
    return {name:value for name,value in locals().items() if name.startswith('test_')}

for _name,_test in _p4_archive_tests().items():setattr(TestPhase4,_name,_test)

def _p4_final_boundaries():
    def test_stale_invalidated_and_legacy_approval(self):
        c=self.approved()
        with self.assertRaises(AccessError):self.as_user('gt.chargeback.pack',self.outsider)._generate(c.with_user(self.outsider),True)
        payload=c.current_approval_id.payload.copy();payload.pop('external_business')
        from ..models.review import digest
        c.current_approval_id._update_history({'payload':payload,'fingerprint':digest(payload)})
        with self.assertRaisesRegex(ValidationError,'legacy approval'):self.pack(c)
        c.with_user(self.manager_a)._reopen_approval('Renew legacy approval',True)
        with self.assertRaises(ValidationError):self.pack(c)
        self.assertFalse(c.pack_ids)

    def test_stale_material_rejected(self):
        c=self.approved()
        c._workflow_write({'response_draft':'Simulated material mismatch in imported historical data'})
        with self.assertRaises(ValidationError):self.pack(c)
        self.assertFalse(c.pack_ids)

    def test_both_package_hashes_detect_tampering(self):
        p=self.pack()
        for field in ('pdf_checksum','zip_checksum'):
            value=p[field]
            p._update_history({field:'corrupt'})
            with self.assertRaises(ValidationError):p.action_verify_integrity()
            p._update_history({field:value})
        p.action_verify_integrity()

    def test_submission_confirmation_correction_and_cross_company(self):
        p=self.pack();c=p.case_id
        vals={'submission_type':'contest','package_id':p.id,'actual_at':fields.Datetime.now(),'channel':'provider',
            'confirmation_reference':'EXPLICIT','confirmation_source':'declaration','explanation':'Synthetic actual external action'}
        with self.assertRaises(ValidationError):self.as_user('gt.chargeback.submission')._record(c,vals,False)
        with self.assertRaises(AccessError):self.as_user('gt.chargeback.submission',self.agent_b)._record(c.with_user(self.agent_b),vals,True)
        s=self.as_user('gt.chargeback.submission')._record(c,vals,True)
        with self.assertRaises(AccessError):self.as_user('gt.chargeback.submission')._record(c,dict(vals,submission_type='correction',corrects_id=s.id),True,'Correct metadata')

    def test_lost_cash_rounding_cross_company_and_activity_closure(self):
        c=self.approved();manager=c.with_user(self.manager_a)
        todo=c.activity_schedule(activity_type_id=self.env.ref('mail.mail_activity_data_todo').id,user_id=self.agent_a.id,summary='Unrelated authorized activity')
        c._review_activity(c.current_review_id,self.agent_a,correction=True)
        self.as_user('gt.chargeback.outcome',self.manager_a)._record(manager,{'outcome_type':'lost','decision_at':fields.Datetime.now(),
            'source':'Provider decision','explanation':'Provider closed without merchant submission'},True)
        self.assertTrue(todo.exists())
        self.assertFalse(c.activity_ids.filtered(lambda a:a.activity_type_id==self.env.ref(MODULE+'.activity_correction')))
        self.assertTrue(c.activity_ids.filtered(lambda a:a.activity_type_id==self.env.ref(MODULE+'.activity_financial')))
        debit=self.event(c,'principal_debit',850,'LOST-DEBIT')
        fee=self.event(c,'fee_charge',15,'LOST-FEE')
        other=self.make_user('cb_p4_manager_b','manager',self.company_b)
        with self.assertRaises(AccessError):debit.with_user(other)._verify()
        with self.assertRaises(AccessError):c.outcome_ids.with_user(other).read(['outcome_type'])
        for e in debit|fee:e.with_user(self.manager_a)._verify()
        self.assertEqual(c.net_cash_impact,865)
        self.assertFalse(c.settlement_verified)
        manager._confirm_settlement(True,True,'Provider confirms full debit, no principal return and fee charged')
        self.assertEqual(c.recovery_percentage,0)
        self.assertTrue(c.recovery_available)
        self.assertFalse(c.activity_ids.filtered(lambda a:a.activity_type_id==self.env.ref(MODULE+'.activity_financial')))
        self.assertTrue(todo.exists())
        extra=self.event(c,'fee_charge',10.015,'ROUNDING-CHARGE')
        extra.with_user(self.manager_a)._verify()
        self.assertEqual(extra.dispute_amount,10.02)
        self.assertEqual(c.net_cash_impact,875.02)
    return {name:value for name,value in locals().items() if name.startswith('test_')}
for _name,_test in _p4_final_boundaries().items():setattr(TestPhase4,_name,_test)


def test_external_closure_active_review_and_outcome_currency(self):
    r=self.requested();c=r.case_id.with_user(self.manager_a)
    eur=self.env.ref('base.EUR');eur.active=True
    vals={'outcome_type':'won','decision_at':fields.Datetime.now(),'source':'Synthetic provider closure',
        'explanation':'Provider resolved before response','currency_id':eur.id}
    model=self.as_user('gt.chargeback.outcome',self.manager_a)
    with self.assertRaises(ValidationError):model._record(c,vals,True)
    self.assertFalse(c.outcome_ids)
    vals['currency_id']=c.currency_id.id
    model._record(c,vals,True)
    self.assertEqual(c.state,'closed')
    self.assertEqual(r.status,'withdrawn')
    self.assertFalse(c.submission_ids)
TestPhase4.test_external_closure_active_review_and_outcome_currency=test_external_closure_active_review_and_outcome_currency


def test_unrelated_evidence_cannot_enter_approved_manifest(self):
    c=self.approved()
    unrelated=self.prepared(external_dispute_id='UNRELATED-CASE').evidence_ids
    original=c.current_approval_id.manifest_ids[:1].manifest
    with self.assertRaises(ValidationError),self.env.cr.savepoint():
        self.as_user('gt.chargeback.approval.evidence')._insert_history({'approval_id':c.current_approval_id.id,
            'evidence_id':unrelated.id,'revision':unrelated.revision,'manifest':original})
    p=self.pack(c)
    self.assertNotIn(unrelated.id,{e['evidence_id'] for e in p.manifest['approved_revisions']})
TestPhase4.test_unrelated_evidence_cannot_enter_approved_manifest=test_unrelated_evidence_cannot_enter_approved_manifest


def test_browser_manager_financial_actions(self):
    p=self._pack()
    e=self.as_user('gt.chargeback.financial.event')._propose(p.case_id,{'event_type':'fee_charge','amount':15,
        'currency_id':p.case_id.currency_id.id,'event_date':fields.Date.today(),'external_reference':'UI-FINANCIAL',
        'explanation':'Synthetic provider fee for UI smoke'})
    action=self.env.ref(MODULE+'.action_p4_financial_event')
    self.browser_js('/odoo/action-%s/%s'%(action.id,e.id), """
        (async()=>{const wait=async fn=>{for(let i=0;i<300;i++){if(fn())return;await new Promise(r=>setTimeout(r,100));}throw Error('Financial UI timeout');};
            await wait(()=>document.querySelector('button[name="action_reject"]'));
            if(document.querySelector('button[name="action_reverse"]'))throw Error('Unverified event exposes reversal');
            document.querySelector('button[name="action_reject"]').click();
            await wait(()=>document.querySelector('.modal [name="operation"]'));
            if(document.querySelector('.modal [name="operation"] select'))throw Error('Manager operation is editable');
            if(!document.querySelector('.modal [name="reason"]'))throw Error('Reason missing');
            console.log('test successful');
        })().catch(console.error);
    """,login='cb_manager_a',timeout=120)
TestPhase4Ui.test_browser_manager_financial_actions=test_browser_manager_financial_actions


def test_financial_correction_preserves_provider_identifier(self):
    c=self.prepared()
    original=self.event(c,'principal_debit',850,'PROVIDER-CORRECTED')
    original.with_user(self.manager_a)._verify()
    original.with_user(self.manager_a)._reverse('Original amount was transcribed incorrectly')
    vals={'event_type':'principal_debit','amount':800,'currency_id':c.currency_id.id,'event_date':fields.Date.today(),
        'external_reference':'PROVIDER-CORRECTED','explanation':'Provider statement confirms amount 800','original_event_id':original.id}
    model=self.as_user('gt.chargeback.financial.event')
    with self.assertRaises(ValidationError):model._propose(c,dict(vals,original_event_id=False))
    correction=model._propose(c,vals)
    correction.with_user(self.manager_a)._verify()
    self.assertEqual(original.amount,850)
    self.assertEqual(original.status,'reversed')
    self.assertEqual(correction.external_reference,original.external_reference)
    self.assertEqual(correction.original_event_id,original)
    self.assertEqual(c.principal_debited,800)
    self.assertEqual(len(c.financial_event_ids),2)
    with self.assertRaises(ValidationError):model._propose(c,vals)
TestPhase4.test_financial_correction_preserves_provider_identifier=test_financial_correction_preserves_provider_identifier


def test_provider_history_snapshot_and_case_identity(self):
    c=self.approved();p=self.pack(c)
    original_provider=p.provider_id
    c.with_user(self.manager_a)._reopen_approval('Correct account before external submission',True)
    replacement=self.env['gt.chargeback.provider'].create({'name':'Corrected synthetic account','company_id':c.company_id.id,
        'provider_type':'stripe','merchant_reference':'CORRECTED-MERCHANT'})
    c.with_user(self.agent_a).write({'provider_id':replacement.id})
    self.assertEqual(p.provider_id,original_provider)
    p.action_verify_integrity()
    e=self.event(c,'principal_debit',850,'IDENTITY-DEBIT')
    self.assertEqual(e.provider_id,replacement)
    for vals in ({'provider_id':original_provider.id},{'external_dispute_id':'REASSIGNED'}):
        with self.assertRaises(ValidationError):c.with_user(self.agent_a).write(vals)
    self.assertEqual(e.provider_id,replacement)
    self.assertEqual(c.provider_id,replacement)
TestPhase4.test_provider_history_snapshot_and_case_identity=test_provider_history_snapshot_and_case_identity
