from odoo import api, fields, models, _
from odoo.exceptions import AccessError


EVENTS = [('created', 'Case created'), ('collection', 'Collection started'),
          ('assignment', 'Responsible user changed'), ('deadline_entered', 'Deadline entered'),
          ('deadline_revised', 'Deadline revised'), ('decision', 'Response decision changed'),
          ('cancelled', 'Case cancelled'),
          ('order_linked', 'Sales order linked'), ('payment_linked', 'Payment linked'),
          ('invoice_linked', 'Invoice linked'), ('credit_linked', 'Credit note linked'),
          ('delivery_linked', 'Delivery linked'), ('return_linked', 'Return transfer linked'),
          ('evidence_collected', 'Evidence collected'), ('evidence_uploaded', 'Evidence uploaded'),
          ('evidence_superseded', 'Evidence superseded'), ('evidence_revised', 'Evidence revision created'),
          ('evidence_metadata', 'Evidence metadata updated'),
          ('checklist_initialized', 'Checklist initialized'), ('checklist_revised', 'Checklist revised'),
          ('evidence_mapped', 'Evidence mapped to requirement'), ('evidence_unmapped', 'Evidence mapping removed'),
          ('exception_proposed', 'Applicability exception proposed'),
          ('response_updated', 'Merchant response updated'), ('item_updated', 'Disputed items updated')]

EVENTS += [(key, label) for key, label in [
    ('material_updated', 'Material case information changed'), ('review_requested', 'Internal review requested'),
    ('reviewer_assigned', 'Reviewer assigned'), ('reviewer_reassigned', 'Reviewer reassigned'),
    ('review_started', 'Review started'), ('evidence_reviewed', 'Evidence decision recorded'),
    ('exception_requested', 'Mandatory exception requested'), ('exception_decided', 'Mandatory exception decided'),
    ('exception_recommended', 'Exception recommendation recorded'), ('warning_acknowledged', 'Financial or evidence warning acknowledged'),
    ('deadline_acknowledged', 'Deadline risk acknowledged'), ('review_changes_requested', 'Corrections requested'),
    ('review_withdrawn', 'Review withdrawn'), ('review_approved', 'Internal review approved'),
    ('approval_created', 'Immutable approval snapshot created'), ('approval_invalidated', 'Approval invalidated'),
    ('approval_reopened', 'Approved case reopened'), ('self_review_exception', 'Manager self-review exception applied'),
    ('source_discrepancy', 'Known source discrepancy identified'), ('source_resolved', 'Source discrepancy resolved')]]


EVENTS += [(v, v.replace('_', ' ').title()) for v in ('pack_generated', 'submission_recorded', 'outcome_recorded', 'financial_proposed', 'financial_verified', 'financial_reversed', 'settlement_confirmed', 'settlement_invalidated', 'amendment_authorized', 'pack_requested', 'pack_integrity_verified', 'pack_invalidated', 'pack_superseded', 'submission_corrected', 'additional_submitted', 'late_acknowledged', 'historical_submission', 'outcome_corrected', 'outcome_confirmed', 'case_closed', 'financial_rejected', 'settlement_corrected')]
EVENTS += [('reminder_created', 'Automated internal reminder created'),
           ('reminder_superseded', 'Internal reminder superseded or resolved'),
           ('reminder_reassigned', 'Internal reminder responsibility reassigned')]

class Timeline(models.Model):
    _name = 'gt.chargeback.timeline'
    _description = 'Append-only chargeback business event'
    _order = 'event_datetime, id'
    _check_company_auto = True

    case_id = fields.Many2one('gt.chargeback.case', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one('res.company', required=True, index=True)
    event_type = fields.Selection(EVENTS, required=True)
    event_datetime = fields.Datetime(required=True)
    acting_user_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    previous_value = fields.Char()
    new_value = fields.Char()
    reason = fields.Text()
    description = fields.Char(required=True)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Timeline events are generated only by validated case operations.'))

    def write(self, vals):
        raise AccessError(_('Timeline events cannot be modified.'))

    def unlink(self):
        raise AccessError(_('Timeline events cannot be deleted.'))

    def _append(self, case, event_type, previous=False, new=False, reason=False):
        """Not RPC-callable. Caller must hold write access to the actual case.

        Only event insertion is elevated, using server-generated actor/company.
        No context switch can authorize public create/write/unlink.
        """
        case.ensure_one()
        case.check_access('write')
        description = dict(EVENTS)[event_type]
        return super(Timeline, self.sudo()).create({
            'case_id': case.id, 'company_id': case.company_id.id,
            'event_type': event_type, 'event_datetime': fields.Datetime.now(),
            'acting_user_id': self.env.uid, 'previous_value': previous,
            'new_value': new, 'reason': reason, 'description': description,
        })
