"""Case workflow, material fingerprints and review boundary validation."""
import hashlib
import json
from datetime import timedelta

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import SQL

from .case import Case as FoundationCase
from .collection import RESPONSES, SOURCE_FIELDS
from .review import ACTIVE, digest, eligible, manager

OWNED = {'current_review_id', 'current_approval_id', 'review_ids', 'approval_ids', 'exception_ids', 'known_source_discrepancy'}


class ReviewCase(models.Model):
    _inherit = 'gt.chargeback.case'

    known_source_discrepancy = fields.Boolean(readonly=True, copy=False)
    reviewer_id = fields.Many2one('res.users', string='Assigned reviewer', copy=False)
    current_review_id = fields.Many2one('gt.chargeback.review', readonly=True, copy=False, ondelete='restrict')
    current_approval_id = fields.Many2one('gt.chargeback.approval', readonly=True, copy=False, ondelete='restrict')
    review_ids = fields.One2many('gt.chargeback.review', 'case_id', readonly=True)
    approval_ids = fields.One2many('gt.chargeback.approval', 'case_id', readonly=True)
    exception_ids = fields.One2many('gt.chargeback.exception', 'case_id', readonly=True)
    accept_explanation = fields.Text(string='Accept-dispute decision explanation')
    review_version = fields.Integer(related='current_review_id.version')
    review_status = fields.Selection(related='current_review_id.status')
    review_requested_at = fields.Datetime(related='current_review_id.requested_at')
    review_completed_at = fields.Datetime(related='current_review_id.completed_at')
    approval_version = fields.Integer(related='current_approval_id.version')
    approval_status = fields.Selection(related='current_approval_id.status')
    pending_exception_count = fields.Integer(compute='_compute_pending_exceptions')
    review_line_ids = fields.One2many(related='current_review_id.line_ids', readonly=True)
    review_readiness = fields.Float(related='current_review_id.review_readiness')
    review_warnings = fields.Text(compute='_compute_review_warnings')

    @api.depends('exception_ids.decision', 'exception_ids.superseded')
    def _compute_pending_exceptions(self):
        for case in self:
            case.pending_exception_count = len(case.exception_ids.filtered(lambda e: e.decision == 'pending' and not e.superseded))

    def _deadline_status_sql(self, table):
        """Live grouping uses the same UTC clock and company thresholds as search.

        TableSQL keeps the normal secured query and field joins; no stored
        deadline bucket or reminder cron is needed merely to group a queue.
        """
        now = fields.Datetime.now()
        policies = self.env['gt.chargeback.policy'].search([('company_id', 'in', self.env.companies.ids)])
        hours = {p.company_id.id: p.due_soon_hours for p in policies}
        thresholds = [SQL('WHEN %s = %s THEN %s', table['company_id'], company.id,
            now + timedelta(hours=hours.get(company.id, 48))) for company in self.env.companies]
        threshold = SQL('CASE %s ELSE %s END', SQL(' ').join(thresholds), now + timedelta(hours=48))
        deadline = table['response_deadline']
        return SQL("CASE WHEN %s IN ('submitted','closed','cancelled') THEN 'completed' WHEN %s IS NULL THEN 'unknown' WHEN NOT %s THEN 'unverified' WHEN %s < %s THEN 'overdue' WHEN %s <= %s THEN 'due_soon' ELSE 'upcoming' END",
            table['state'], deadline, table['deadline_verified'], deadline, now, deadline, threshold)

    def _read_group_groupby(self, table, groupby_spec):
        if groupby_spec == 'deadline_status':
            return self._deadline_status_sql(table)
        return super()._read_group_groupby(table, groupby_spec)

    def _compute_review_warnings(self):
        for case in self:
            warnings, blocking = case._review_warnings()
            case.review_warnings = '\n'.join(blocking + warnings + (['Deadline unknown or unverified: manager acknowledgement required.']
                if not case.response_deadline or not case.deadline_verified else []) + (['Overdue: internal approval does not prove late submission is accepted.'] if case.overdue else []))

    @api.model_create_multi
    def create(self, vals_list):
        if any(OWNED.intersection(v) for v in vals_list):
            raise AccessError(_('Review history is controlled by business actions.'))
        for vals in vals_list:
            if vals.get('reviewer_id'):
                self._require_role(manager=True)
        prepared = [dict(v, reviewer_id=v.get('reviewer_id', False), **{f: [] if f.endswith('_ids') else False for f in OWNED}) for v in vals_list]
        records = super().create(prepared)
        for case in records:
            if case.reviewer_id:
                case._validate_reviewer(case.reviewer_id)
                case._event('reviewer_assigned', new=str(case.reviewer_id.id))
        return records

    def write(self, vals):
        if OWNED.intersection(vals):
            raise AccessError(_('Review and approval pointers are controlled by business actions.'))
        if 'reviewer_id' in vals:
            self._require_role(manager=True)
            for case in self:
                case._review_lock()
                if case.current_review_id.status in ACTIVE:
                    raise AccessError(_('Use Reassign Reviewer with a reason during an active review.'))
                if vals['reviewer_id']:
                    case._validate_reviewer(self.env['res.users'].browse(vals['reviewer_id']))
        result = super().write(vals)
        if 'reviewer_id' in vals:
            for case in self:
                case._event('reviewer_assigned', new=str(vals['reviewer_id']))
        if set(vals) - {'active', 'notes', 'user_id', 'reviewer_id', 'deadline_revision_reason'}:
            for case in self:
                case._event('material_updated', reason=', '.join(sorted(vals)))
        return result

    def _workflow_write(self, vals):
        # Deliberately bypass public workflow guards only in private, validated paths.
        return super(FoundationCase, self).write(vals)

    def _review_lock(self):
        self.ensure_one()
        self._require_role()
        self.check_access('write')
        self.lock_for_update()
        self.invalidate_recordset()
        # A physical parent update serializes stale PostgreSQL repeatable-read
        # snapshots too. Lock order: case, policy, review, exception/line, approval.
        self._workflow_write({'evidence_epoch': self.evidence_epoch + 1})
        self.flush_recordset(['evidence_epoch'])

    def _editable(self):
        result = super()._editable()
        # Every material child edit participates, including checklist mappings,
        # item quantities and evidence metadata, not just uploaded files.
        for case in self:
            case._workflow_write({'evidence_epoch': case.evidence_epoch + 1})
            case.flush_recordset(['evidence_epoch'])
        return result

    def _policy(self):
        self.ensure_one()
        return self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_id.id)], limit=1)

    def _validate_reviewer(self, user):
        self.ensure_one()
        if not eligible(self, user):
            raise ValidationError(_('Reviewer must be an active internal chargeback reviewer authorized for this company and case.'))

    def _material_contributors(self):
        self.ensure_one()
        evidence = self.with_context(active_test=False).evidence_ids
        events = self.timeline_ids.filtered(lambda e: e.event_type in ('created', 'order_linked', 'payment_linked',
            'invoice_linked', 'delivery_linked', 'return_linked', 'credit_linked', 'evidence_collected', 'evidence_uploaded',
            'evidence_metadata', 'evidence_mapped', 'evidence_unmapped', 'exception_proposed', 'item_updated', 'response_updated', 'material_updated'))
        return set(evidence.collected_by.ids + self.response_revision_ids.author_id.ids + events.acting_user_id.ids)

    def _review_material(self):
        self.ensure_one()
        self = self.with_context(active_test=False)
        # No remaining-time display, write_date, or evidence_epoch: time and
        # serialization bookkeeping never alter the approved material digest.
        scalar = ['company_id', 'provider_id', 'external_dispute_id', 'transaction_reference', 'external_reason_code',
            'partner_id', 'reason_id', 'currency_id', 'original_currency_id', 'original_amount_verified',
            'response_decision', 'accept_explanation', 'response_deadline', 'deadline_source', 'deadline_verified',
            'source_timezone', 'transaction_at', 'external_order_reference', 'external_order_date', 'external_order_details',
            'checklist_revision', 'checklist_reason_id'] + sorted(RESPONSES)
        result = {}
        for field in scalar:
            value = self[field]
            if self._fields[field].type == 'many2one':
                value = value.id
            elif self._fields[field].type in ('date', 'datetime'):
                value = str(value) if value else False
            result[field] = value
        result.update(case_id=self.id, name=self.name,
            provider_account={'id': self.provider_id.id, 'type': self.provider_id.provider_type, 'merchant_reference': self.provider_id.merchant_reference},
            reason={'id': self.reason_id.id, 'code': self.reason_id.code, 'name': self.reason_id.name},
            currency={'id': self.currency_id.id, 'name': self.currency_id.name, 'rounding': self.currency_id.rounding},
            disputed_amount=self._amount_string(self.disputed_amount, self.currency_id),
            original_amount=self._amount_string(self.original_amount, self.original_currency_id or self.currency_id),
            sources={field: sorted(self[field].ids) for field in SOURCE_FIELDS.values()},
            shipment_scope=self.shipment_scope,
            items=[{'id': i.id, 'line': i.sale_line_id.id, 'description': i.description,
                'quantity': i.disputed_quantity, 'original_quantity': i.original_quantity, 'quantity_verified': i.quantity_verified, 'price': self._amount_string(i.unit_price, self.currency_id),
                'discount': i.discount, 'tax': i.tax_description or False} for i in self.item_ids.sorted('id')],
            response_revision=self.response_revision_ids[:1].id,
            checklist=[{'id': l.id, 'code': l.code, 'name': l.name, 'instructions': l.instructions or False,
                'revision': l.revision, 'category': l.category, 'mandatory': l.mandatory,
                'not_applicable': l.not_applicable, 'applicability_reason': l.applicability_reason or False,
                'evidence': sorted(l.evidence_ids.filtered('active').ids)} for l in self.checklist_ids.filtered('current').sorted('id')],
            evidence=[{'id': e.id, 'revision': e.revision, 'title': e.title, 'description': e.description or False,
                'category': e.category, 'source_type': e.source_type, 'snapshot': e.snapshot or False,
                'checksum': e.checksum or False, 'attachment': e.attachment_id.id,
                'verification': e.verification_status, 'verification_notes': e.verification_notes or False,
                'fingerprint': e.fingerprint} for e in self.evidence_ids.filtered('active').sorted('id')])
        return result

    def _amount_string(self, amount, currency):
        return format(currency.round(amount), '.%sf' % currency.decimal_places)

    def _verify_review_integrity(self):
        for evidence in self.evidence_ids.filtered('active'):
            evidence._verify_integrity()

    def _validate_review_request(self, approval=False):
        self.ensure_one()
        self._validate_business()
        self._validate_source_links()
        if self.company_id not in self.env.companies or not self.provider_id.active or self.provider_id.company_id != self.company_id:
            raise ValidationError(_('An accessible company and active provider account are required.'))
        if not self.normalized_dispute_id or not self.reason_id.active or self.reason_id.company_id != self.company_id:
            raise ValidationError(_('An external dispute identifier and current dispute reason are required.'))
        if not self.checklist_revision or self.checklist_reason_id != self.reason_id or not self.checklist_ids.filtered('current'):
            raise ValidationError(_('Initialize a configured checklist for the current dispute reason.'))
        if self.response_decision == 'undecided':
            raise ValidationError(_('Choose contest or accept-dispute before review.'))
        if self.response_decision == 'contest' and not (self.response_draft or '').strip():
            raise ValidationError(_('A merchant response is required to contest the dispute.'))
        if self.response_decision == 'accept' and not (self.accept_explanation or '').strip():
            raise ValidationError(_('Explain the internal decision to accept the dispute.'))
        if not approval:
            fingerprint = digest(self._review_material())
            for requirement in self.checklist_ids.filtered(lambda l: l.current and l.mandatory and l.status != 'collected'):
                exception = self.exception_ids.filtered(lambda e: e.requirement_id == requirement
                    and e.decision in ('pending', 'approved') and not e.superseded and e.checklist_revision == self.checklist_revision
                    and e.evidence_fingerprint == fingerprint and (e.explanation or '').strip())
                if not exception:
                    raise ValidationError(_('Missing mandatory evidence requires an explicit current exception: %s', requirement.name))
        self._verify_review_integrity()

    def _review_warnings(self):
        self.ensure_one()
        warnings, blocking = [], []
        if self.amount_warning:
            warnings.append(self.amount_warning)
        if self.duplicate_payment_warning:
            warnings.append(self.duplicate_payment_warning)
        if self.original_amount_verified and self.original_currency_id != self.currency_id:
            warnings.append(_('Dispute currency differs from the verified original currency.'))
        snapshots = [(e, json.loads(e.snapshot or '{}')) for e in self.evidence_ids.filtered('active')]
        for e, values in snapshots:
            if e.source_model == 'payment.transaction':
                if values.get('status') in ('pending', 'failed', 'cancelled', 'authorized', 'payment_method_validation_only', 'unknown'):
                    warnings.append(_('Payment evidence %s is not verified successful capture.', e.name))
                if values.get('operation') == 'refund' and self.original_amount_verified and values.get('currency') == self.original_currency_id.name and values.get('amount', 0) > self.original_amount:
                    blocking.append(_('Verified refund exceeds the original transaction.'))
            if e.source_model == 'account.move' and values.get('document_type') == 'out_refund':
                warnings.append(_('Credit note %s does not establish a confirmed card refund.', e.name))
            if e.verification_status == 'attention':
                warnings.append(_('Evidence %s has documented limitations.', e.name))
            if e.source_model:
                try:
                    source = self.env[e.source_model].browse(e.source_res_id)
                    if not source.exists() or json.loads(e._source_values(self, source)) != values:
                        blocking.append(_('Source discrepancy for %s; collect a new revision before review.', e.name))
                except (AccessError, ValidationError):
                    blocking.append(_('Source comparison unavailable for %s.', e.name))
        return warnings, blocking

    def action_request_review(self):
        self.ensure_one()
        with self.env.cr.savepoint():
            self._review_lock()
            if self.state != 'collecting':
                if self.state == 'ready_for_review' and self.current_review_id.status in ACTIVE:
                    return self.current_review_id.action_open_case()
                raise ValidationError(_('Review requests require a collecting case.'))
            policy = self._policy()
            policy.lock_for_update()
            policy.invalidate_recordset()
            assigned = self.reviewer_id or policy.default_reviewer_id
            self._validate_reviewer(assigned)
            if assigned.id in self._material_contributors() | {self.env.uid} and not (policy.allow_manager_self_review and assigned.sudo().has_group('gt_chargeback_evidence_desk.group_manager')):
                raise ValidationError(_('Assign an independent reviewer.'))
            self._validate_review_request()
            material = self._review_material()
            fingerprint = digest(material)
            version = len(self.review_ids) + 1
            review = self.env['gt.chargeback.review']._insert_history({'name': '%s/R%s' % (self.name, version),
                'case_id': self.id, 'version': version, 'status': 'pending', 'requested_by': self.env.uid,
                'requested_at': fields.Datetime.now(), 'reviewer_id': assigned.id, 'checklist_revision': self.checklist_revision,
                'evidence_fingerprint': fingerprint, 'material_snapshot': material,
                'response_revision_id': self.response_revision_ids[:1].id, 'reason_id': self.reason_id.id,
                'disputed_amount': self.disputed_amount, 'currency_id': self.currency_id.id,
                'deadline': self.response_deadline, 'response_decision': self.response_decision,
                'policy_snapshot': {'independent_required': True, 'allow_manager_self_review': policy.allow_manager_self_review}})
            for evidence in self.evidence_ids.filtered('active').sorted('id'):
                self.env['gt.chargeback.review.line']._insert_history({'review_id': review.id,
                    'evidence_id': evidence.id, 'revision': evidence.revision, 'category': evidence.category,
                    'title': evidence.title, 'checksum': evidence.checksum, 'decision': 'pending'})
            for old_exception in self.exception_ids.filtered(lambda e: e.decision in ('pending', 'approved') and
                    (e.evidence_fingerprint != fingerprint or e.checklist_revision != self.checklist_revision)):
                old_exception._update_history({'superseded': True})
            seen_requirements = set()
            for exception in self.exception_ids.filtered(lambda e: e.decision in ('pending', 'approved') and not e.superseded).sorted('id', reverse=True):
                if exception.requirement_id.id in seen_requirements:
                    continue
                if exception.evidence_fingerprint == fingerprint and exception.checklist_revision == self.checklist_revision:
                    # Decisions from previous reviews remain historical. Copy an
                    # approved exception as pending for the new review/version.
                    seen_requirements.add(exception.requirement_id.id)
                    if exception.review_id:
                        if exception.decision == 'pending':
                            exception._update_history({'decision': 'superseded'})
                        self.env['gt.chargeback.exception']._insert_history({'case_id': self.id, 'review_id': review.id,
                            'requirement_id': exception.requirement_id.id, 'exception_type': exception.exception_type,
                            'requested_by': exception.requested_by.id, 'requested_at': fields.Datetime.now(),
                            'explanation': exception.explanation, 'business_impact': exception.business_impact,
                            'alternative_ids': [(6, 0, exception.alternative_ids.ids)], 'decision': 'pending',
                            'checklist_revision': self.checklist_revision, 'evidence_fingerprint': fingerprint})
                    else:
                        exception._update_history({'review_id': review.id})
                elif not exception.review_id:
                    exception._update_history({'decision': 'superseded'})
            if self.current_review_id:
                self.current_review_id._update_history({'superseded': True})
            self._workflow_write({'state': 'ready_for_review', 'current_review_id': review.id, 'reviewer_id': assigned.id})
            self._close_correction_activities()
            self._review_activity(review, assigned)
            self._event('review_requested', new=review.name)
        return True

    def _reassign_reviewer(self, user, reason):
        self._require_role(manager=True)
        self._review_lock()
        self._validate_reviewer(user)
        review = self.current_review_id
        if self.state != 'ready_for_review' or review.status not in ACTIVE or not reason.strip():
            raise ValidationError(_('Reassignment requires an active review and an explanation.'))
        if user.id in self._material_contributors() | {review.requested_by.id} and not (review.policy_snapshot.get('allow_manager_self_review') and user.sudo().has_group('gt_chargeback_evidence_desk.group_manager')):
            raise ValidationError(_('Select an independent eligible reviewer.'))
        old = review.reviewer_id.id
        review._update_history({'reviewer_id': user.id})
        self._workflow_write({'reviewer_id': user.id})
        self._close_review_activity(review)
        self._review_activity(review, user)
        self._event('reviewer_reassigned', previous=str(old), new=str(user.id), reason=reason)
        return True

    def _reopen_approval(self, reason, confirmed):
        self._require_role(manager=True)
        self._review_lock()
        approval = self.current_approval_id
        if self.state != 'approved' or not approval or approval.status != 'current' or not confirmed or not reason.strip():
            raise ValidationError(_('Confirm invalidation of the current approval and provide a reopening reason.'))
        approval._update_history({'status': 'invalidated', 'invalidation_reason': reason,
            'invalidated_by': self.env.uid, 'invalidated_at': fields.Datetime.now()})
        self.current_review_id._update_history({'superseded': True})
        # Historical review outcome remains approved; lifecycle validity is
        # carried independently by the approval snapshot invalidation metadata.
        self._workflow_write({'state': 'collecting', 'current_approval_id': False})
        self._review_activity(self.current_review_id, self.user_id, correction=True)
        self._event('approval_invalidated', new=approval.name, reason=reason)
        self._event('approval_reopened', reason=reason)
        return True

    def _review_activity(self, review, user, correction=False):
        kind = 'activity_correction' if correction else 'activity_review'
        activity_type = self.env.ref('gt_chargeback_evidence_desk.' + kind)
        if not self.activity_ids.filtered(lambda a: a.activity_type_id == activity_type and a.chargeback_review_id == review and a.user_id == user):
            self.activity_schedule(activity_type_id=activity_type.id, user_id=user.id,
                summary='Internal evidence corrections' if correction else 'Internal evidence review',
                chargeback_review_id=review.id)

    def _close_review_activity(self, review):
        kind = self.env.ref('gt_chargeback_evidence_desk.activity_review')
        activities = self.activity_ids.filtered(lambda a: a.activity_type_id == kind and a.chargeback_review_id == review)
        activities.action_feedback(feedback=_('Internal review action completed.'))

    def _close_correction_activities(self):
        kind = self.env.ref('gt_chargeback_evidence_desk.activity_correction')
        self.activity_ids.filtered(lambda a: a.activity_type_id == kind and a.chargeback_review_id).action_feedback(feedback=_('Evidence resubmitted for internal review.'))

    def _review_wizard(self, review=None, line=None, exception=None):
        self.ensure_one()
        self._require_role()
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.chargeback.review.wizard', 'view_mode': 'form',
            'target': 'new', 'context': {'default_case_id': self.id, 'default_review_id': (review or self.current_review_id).id,
                'default_line_id': line.id if line else False, 'default_exception_id': exception.id if exception else False}}

    def action_review_decision(self):
        return self._review_wizard()

    def action_approve_review(self):
        return self._decision_wizard('approve')

    def action_request_corrections(self):
        return self._decision_wizard('corrections')

    def action_withdraw_review(self):
        return self._decision_wizard('withdraw')

    def action_reopen_approved(self):
        return self._decision_wizard('reopen')

    def _decision_wizard(self, action):
        result = self._review_wizard()
        result['context']['default_action'] = action
        return result

    def action_start_review(self):
        return self.current_review_id.action_start()

    def action_view_reviews(self):
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.chargeback.review', 'view_mode': 'list,form', 'domain': [('case_id', '=', self.id)]}

    def action_view_approvals(self):
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.chargeback.approval', 'view_mode': 'list,form', 'domain': [('case_id', '=', self.id)]}

    def action_view_exceptions(self):
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.chargeback.exception', 'view_mode': 'list,form', 'domain': [('case_id', '=', self.id)]}

    def action_check_approval(self):
        from .review import reviewer
        self.ensure_one()
        if not reviewer(self.env):
            raise AccessError(_('A reviewer must check source discrepancies.'))
        self._review_lock()
        if not self.current_approval_id or self.state not in ('approved', 'pack_ready', 'submitted'):
            raise ValidationError(_('A current approved case is required.'))
        result = self.current_approval_id.check_usability()
        mismatch = any(r.startswith('source_discrepancy:') for r in result['reasons'])
        if mismatch and not self.known_source_discrepancy:
            self._workflow_write({'known_source_discrepancy': True})
            self._event('source_discrepancy', reason='Material source comparison changed; reopen and renew review.')
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {
            'title': _('Internal approval readiness'), 'message': _('Approval is currently usable.') if result['usable'] else ', '.join(result['reasons']),
            'type': 'success' if result['usable'] else 'warning', 'sticky': True}}

    def approval_usability(self):
        self.ensure_one()
        self.check_access('read')
        self._require_role()
        return self.current_approval_id.check_usability() if self.current_approval_id else {'usable': False, 'reasons': ['no_current_approval']}


class ReviewEvidence(models.Model):
    _inherit = 'gt.chargeback.evidence'

    def _verify_integrity(self):
        self.ensure_one()
        self.check_access('read')
        if self.attachment_id:
            self.attachment_id.check_access('read')
            raw = self.attachment_id.raw
            data = raw.content if hasattr(raw, 'content') else raw
            if not data or len(data) != self.file_size or hashlib.sha256(data).hexdigest() != self.checksum:
                raise ValidationError(_('Evidence content integrity mismatch: %s', self.name))
        elif self.checksum or self.file_size:
            raise ValidationError(_('Evidence file is missing: %s', self.name))
        else:
            identity = '%s:%s:%s:%s:%s' % (self.category, self.source_model or None, self.source_res_id or None,
                self.external_reference or None, self.snapshot or None)
            if hashlib.sha256(identity.encode()).hexdigest() != self.fingerprint:
                # _insert receives False for some explicit optional values. Both
                # forms are canonical legacy Phase 2 representations.
                variants = [hashlib.sha256(('%s:%s:%s:%s:%s' % (self.category, m, r, x, s)).encode()).hexdigest()
                    for m in (self.source_model or None, self.source_model or False)
                    for r in (self.source_res_id or None, self.source_res_id or False)
                    for x in (self.external_reference or None, self.external_reference or False)
                    for s in (self.snapshot or None, self.snapshot or False)]
                if self.fingerprint not in variants:
                    raise ValidationError(_('Structured evidence integrity mismatch: %s', self.name))
        return True


class ReviewPolicy(models.Model):
    _inherit = 'gt.chargeback.policy'

    default_reviewer_id = fields.Many2one('res.users')
    allow_manager_self_review = fields.Boolean(default=False, help='Explicit small-business exception, limited to managers with a case-specific justification.')

    @api.constrains('default_reviewer_id', 'company_id')
    def _check_default_reviewer(self):
        for policy in self:
            if policy.default_reviewer_id and not (authorized_reviewer(policy)):
                raise ValidationError(_('Default reviewer must be an active internal reviewer in the policy company.'))


def authorized_reviewer(policy):
    from .configuration import authorized_assignee
    return authorized_assignee(policy.env, policy.default_reviewer_id, policy.company_id) and policy.default_reviewer_id.sudo().has_group('gt_chargeback_evidence_desk.group_reviewer')


class ReviewActivity(models.Model):
    _inherit = 'mail.activity'

    chargeback_review_id = fields.Many2one('gt.chargeback.review', ondelete='restrict', index=True)

    @api.constrains('chargeback_review_id', 'res_model', 'res_id')
    def _validate_review_activity_case(self):
        for activity in self.filtered('chargeback_review_id'):
            if activity.res_model != 'gt.chargeback.case' or activity.res_id != activity.chargeback_review_id.case_id.id:
                raise ValidationError(_('A review activity must belong to its review case.'))


class ChecklistReview(models.Model):
    _inherit = 'gt.chargeback.checklist'

    review_status = fields.Selection([('missing', 'Missing'), ('collected', 'Collected but not reviewed'),
        ('accepted', 'Internally accepted'), ('rejected', 'Rejected'), ('exception_requested', 'Exception requested'),
        ('exception_approved', 'Exception approved'), ('exception_denied', 'Exception denied')], compute='_compute_review_status')

    @api.depends('evidence_ids.active', 'case_id.current_review_id.line_ids.decision',
                 'case_id.current_review_id.exception_ids.decision', 'status')
    def _compute_review_status(self):
        for requirement in self:
            review = requirement.case_id.current_review_id.filtered(lambda r: not r.superseded)
            exceptions = review.exception_ids.filtered(lambda e: e.requirement_id == requirement
                and e.checklist_revision == requirement.revision and e.evidence_fingerprint == review.evidence_fingerprint)
            if exceptions.filtered(lambda e: e.decision == 'approved'):
                requirement.review_status = 'exception_approved'
            elif exceptions.filtered(lambda e: e.decision == 'pending'):
                requirement.review_status = 'exception_requested'
            elif review and review._requirement_satisfied(requirement):
                requirement.review_status = 'accepted'
            elif exceptions.filtered(lambda e: e.decision == 'rejected'):
                requirement.review_status = 'exception_denied'
            elif review.line_ids.filtered(lambda l: l.evidence_id in requirement.evidence_ids and l.decision == 'rejected'):
                requirement.review_status = 'rejected'
            else:
                requirement.review_status = 'collected' if requirement.status == 'collected' else 'missing'
