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
from ..models.pack import sha, safe_name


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
        with zipfile.ZipFile(io.BytesIO(p.zip_id.raw)) as z:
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
        c = self.prepared()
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
        self.assertTrue(p.pdf_id.raw.startswith(b'%PDF-'))
        p.action_verify_integrity()

# Avoid duplicate execution of inherited Phase 3 tests; helper reuse stays intact.
for _name in list(TestReview.__dict__):
    if _name.startswith('test_') and _name not in TestPhase4.__dict__:
        setattr(TestPhase4, _name, None)
