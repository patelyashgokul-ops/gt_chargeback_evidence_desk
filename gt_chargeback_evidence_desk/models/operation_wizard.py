"""One explicit, validated confirmation boundary for Phase 4 operations."""
from odoo import api, fields, models, _
from odoo.exceptions import ValidationError
from .external import EVENTS, OUTCOMES
from .review import canonical


class Operation(models.TransientModel):
    _name = 'gt.chargeback.operation.wizard'
    _description = 'Chargeback external operation confirmation'
    _check_company_auto = True

    case_id = fields.Many2one('gt.chargeback.case', required=True, check_company=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True)
    operation = fields.Selection([(v, n) for v, n in [('pack', 'Generate Evidence Pack'), ('submission', 'Record External Submission'),
        ('outcome', 'Record Dispute Outcome / Correction'), ('financial', 'Add Financial Event'), ('verify_financial', 'Verify Financial Event'),
        ('reverse', 'Reverse Financial Event'), ('reject', 'Reject Financial Event'), ('settlement', 'Confirm Financial Settlement'),
        ('amendment', 'Authorize Additional Evidence')]], required=True)
    preview = fields.Text(compute='_compute_preview')
    confirmed = fields.Boolean(string='I confirm this action and the facts entered')
    disclosure = fields.Boolean(string='All included documents and facts are appropriate for external disclosure')
    reason = fields.Text(string='Factual explanation / correction or replacement reason')
    authorization = fields.Text(string='Manager acknowledgement / historical or late submission explanation')
    historical = fields.Boolean(string='Record the actual historical package used')
    package_id = fields.Many2one('gt.chargeback.pack', check_company=True)
    submission_type = fields.Selection([(v, v.title()) for v in ('contest', 'accept', 'additional', 'correction')], default='contest')
    corrects_id = fields.Many2one('gt.chargeback.submission', check_company=True)
    actual_at = fields.Datetime()
    channel = fields.Selection([('provider', 'Provider portal'), ('bank', 'Bank portal'), ('email', 'Authorized email'), ('other', 'Other documented channel')], default='provider')
    confirmation_reference = fields.Char()
    confirmation_source = fields.Selection([('declaration', 'Internal user declaration'), ('provider', 'Documented provider acknowledgement')], default='declaration')
    provider_permits_additional = fields.Boolean(string='Provider explicitly permits this additional submission')
    supporting_evidence_id = fields.Many2one('gt.chargeback.evidence', check_company=True)
    outcome_type = fields.Selection(OUTCOMES)
    decision_at = fields.Datetime()
    source = fields.Char()
    external_reference = fields.Char()
    closure_without_submission = fields.Boolean(string='Provider genuinely closed the case without a submission')
    amounts_known = fields.Boolean(string='All decision allocations below are known')
    currency_id = fields.Many2one('res.currency', default=lambda s: s.env.company.currency_id)
    decision_amount = fields.Monetary()
    recovered_principal = fields.Monetary()
    unrecovered_principal = fields.Monetary()
    resolved_principal = fields.Monetary()
    event_id = fields.Many2one('gt.chargeback.financial.event', check_company=True)
    original_event_id = fields.Many2one('gt.chargeback.financial.event', check_company=True)
    event_type = fields.Selection(EVENTS)
    event_date = fields.Date()
    amount = fields.Monetary()
    conversion_date = fields.Date()
    dispute_amount = fields.Float()
    company_amount = fields.Float()
    conversion_evidence = fields.Text()
    principal_complete = fields.Boolean(string='Complete principal treatment verified, including any explicit zero')
    fees_complete = fields.Boolean(string='Complete fee treatment verified, including any explicit zero')
    unusual_acknowledged = fields.Boolean(string='Unusual totals investigated and explained')

    @api.depends('case_id', 'operation')
    def _compute_preview(self):
        for w in self:
            if w.operation == 'pack' and w.case_id.current_approval_id:
                data = w.env['gt.chargeback.pack']._external(w.case_id.current_approval_id)
                w.preview = canonical(data)
            else:
                w.preview = False

    def action_confirm(self):
        self.ensure_one()
        self.check_access('write')
        if not self.confirmed:
            raise ValidationError(_('Explicit confirmation is required.'))
        c = self.case_id
        c._require_role()
        c.check_access('write')
        evidence = self.supporting_evidence_id
        if self.package_id and self.package_id.case_id != c or self.event_id and self.event_id.case_id != c or self.corrects_id and self.corrects_id.case_id != c:
            raise ValidationError(_('Every selected record must belong to this case.'))
        vals = {key: self[key] for key in ('submission_type', 'actual_at', 'channel', 'confirmation_reference', 'confirmation_source',
            'provider_permits_additional', 'outcome_type', 'decision_at', 'source', 'external_reference', 'amounts_known',
            'decision_amount', 'recovered_principal', 'unrecovered_principal', 'resolved_principal', 'event_type', 'event_date', 'amount')}
        vals.update(explanation=self.reason, package_id=self.package_id.id, corrects_id=self.corrects_id.id,
            currency_id=self.currency_id.id, original_event_id=self.original_event_id.id)
        with self.env.cr.savepoint():
            if self.operation == 'pack':
                pack = self.env['gt.chargeback.pack']._generate(c, self.disclosure, self.reason or '')
                return pack.action_manifest()
            elif self.operation == 'submission':
                self.env['gt.chargeback.submission']._record(c, vals, self.confirmed, self.authorization or '', self.historical, evidence)
            elif self.operation == 'outcome':
                self.env['gt.chargeback.outcome']._record(c, vals, self.closure_without_submission, self.authorization or '', evidence)
            elif self.operation == 'financial':
                self.env['gt.chargeback.financial.event']._propose(c, vals, evidence, self.authorization or '')
            elif self.operation == 'verify_financial':
                self.event_id._verify(self.conversion_date, self.dispute_amount, self.company_amount, self.conversion_evidence or '')
            elif self.operation in ('reverse', 'reject'):
                self.event_id._reverse(self.reason or '', self.operation == 'reject')
            elif self.operation == 'settlement':
                c._confirm_settlement(self.principal_complete, self.fees_complete, self.reason or '', self.unusual_acknowledged)
            elif self.operation == 'amendment':
                c._authorize_amendment(self.reason or '', self.provider_permits_additional)
        return {'type': 'ir.actions.act_window_close'}
