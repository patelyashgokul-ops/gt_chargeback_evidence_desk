from odoo import fields, models, _
from odoo.exceptions import AccessError, ValidationError

from .review import digest


class ReviewWizard(models.TransientModel):
    _name = 'gt.chargeback.review.wizard'
    _description = 'Documented internal review action'
    _check_company_auto = True

    case_id = fields.Many2one('gt.chargeback.case', required=True, check_company=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True)
    review_id = fields.Many2one('gt.chargeback.review', check_company=True)
    line_id = fields.Many2one('gt.chargeback.review.line', check_company=True)
    exception_id = fields.Many2one('gt.chargeback.exception', check_company=True)
    action = fields.Selection([('evidence', 'Decide evidence'), ('exception_request', 'Request mandatory exception'),
        ('exception_approve', 'Approve mandatory exception'), ('exception_reject', 'Reject mandatory exception'),
        ('recommend', 'Recommend exception'), ('corrections', 'Request corrections'), ('approve', 'Approve internal review'),
        ('withdraw', 'Withdraw review'), ('reassign', 'Reassign reviewer'), ('reopen', 'Reopen approved case')], required=True, default='evidence')
    evidence_decision = fields.Selection([('accepted', 'Accepted for Internal Review'), ('rejected', 'Rejected'),
        ('clarification', 'Needs Clarification'), ('irrelevant', 'Not Relevant')], default='accepted')
    reason = fields.Text(string='Reason / evidence review notes')
    instructions = fields.Text(string='Required correction instructions')
    responsible_id = fields.Many2one('res.users', string='Responsible agent / new reviewer')
    self_review_reason = fields.Text(string='Manager self-review exception justification')
    warning_reason = fields.Text(string='Financial / evidence warning acknowledgement')
    deadline_reason = fields.Text(string='Manager deadline risk acknowledgement')
    confirmed = fields.Boolean(string='Confirm current approval will be invalidated')
    requirement_id = fields.Many2one('gt.chargeback.checklist', check_company=True)
    exception_type = fields.Selection([('not_applicable', 'Requirement not applicable'), ('unavailable', 'Evidence unavailable'),
        ('alternative', 'Alternative evidence provided'), ('inaccessible', 'Source inaccessible'),
        ('unobtainable', 'External document unobtainable'), ('other', 'Other documented exception')], default='unavailable')
    alternative_ids = fields.Many2many('gt.chargeback.evidence', check_company=True)
    business_impact = fields.Text(string='Business impact and remaining risk')

    def action_confirm(self):
        self.ensure_one()
        self.check_access('write')
        case = self.case_id
        case._require_role()
        case.check_access('write')
        if (self.review_id and self.review_id.case_id != case) or (self.line_id and self.line_id.review_id != self.review_id) or (self.exception_id and self.exception_id.case_id != case):
            raise ValidationError(_('Wizard references must belong to the same case and review.'))
        with self.env.cr.savepoint():
            if self.action == 'exception_request':
                case._editable()
                req = self.requirement_id
                req.check_access('read')
                if not req or req.case_id != case or not req.current or not req.mandatory:
                    raise ValidationError(_('Select a current mandatory requirement in this case.'))
                if not (self.reason or '').strip() or not (self.business_impact or '').strip():
                    raise ValidationError(_('Explain the missing evidence and remaining business risk.'))
                for evidence in self.alternative_ids:
                    evidence.check_access('read')
                    if evidence.case_id != case or not evidence.active:
                        raise ValidationError(_('Alternative evidence must be active evidence in this case.'))
                if self.exception_type == 'alternative' and not self.alternative_ids:
                    raise ValidationError(_('Identify the alternative evidence.'))
                prior = case.exception_ids.filtered(lambda e: e.requirement_id == req and e.decision == 'pending')
                for exception in prior:
                    if exception.evidence_fingerprint == digest(case._review_material()) and not exception.review_id:
                        raise ValidationError(_('A pending exception already exists for these revisions.'))
                    exception._update_history({'decision': 'superseded'})
                exception = self.env['gt.chargeback.exception']._insert_history({'case_id': case.id,
                    'requirement_id': req.id, 'exception_type': self.exception_type, 'requested_by': self.env.uid,
                    'requested_at': fields.Datetime.now(), 'explanation': self.reason, 'business_impact': self.business_impact,
                    'alternative_ids': [(6, 0, self.alternative_ids.ids)], 'decision': 'pending',
                    'checklist_revision': case.checklist_revision, 'evidence_fingerprint': digest(case._review_material())})
                case._event('exception_requested', new=str(exception.id), reason=self.reason)
            elif self.action == 'evidence':
                if not self.line_id:
                    raise ValidationError(_('Select an evidence review line.'))
                self.line_id._decide(self.evidence_decision, self.reason or '')
            elif self.action in ('exception_approve', 'exception_reject'):
                if not self.exception_id:
                    raise ValidationError(_('Select the exception.'))
                self.exception_id._decide('approved' if self.action == 'exception_approve' else 'rejected', self.reason or '')
            elif self.action == 'recommend':
                self.exception_id._recommend(self.reason or '')
            elif self.action == 'approve':
                self.review_id._approve(self.self_review_reason or '', self.warning_reason or '', self.deadline_reason or '', review_notes=self.reason or '')
            elif self.action in ('corrections', 'withdraw'):
                self.review_id._finish('changes_requested' if self.action == 'corrections' else 'withdrawn',
                    self.reason or '', self.instructions or '', self.responsible_id)
            elif self.action == 'reassign':
                case._reassign_reviewer(self.responsible_id, self.reason or '')
            elif self.action == 'reopen':
                case._reopen_approval(self.reason or '', self.confirmed)
            else:
                raise AccessError(_('Unsupported action.'))
        return {'type': 'ir.actions.act_window_close'}
