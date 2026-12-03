"""Internal review records. Private helpers are the only history mutation paths."""
import hashlib
import json

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

from .configuration import CATEGORIES, authorized_assignee

MODULE = 'gt_chargeback_evidence_desk.'
ACTIVE = ('pending', 'in_review')
DECISIONS = [('pending', 'Pending'), ('accepted', 'Accepted for Internal Review'),
             ('rejected', 'Rejected'), ('clarification', 'Needs Clarification'), ('irrelevant', 'Not Relevant')]


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


def manager(env):
    return env.user.has_group(MODULE + 'group_manager')


def reviewer(env):
    return env.user.has_group(MODULE + 'group_reviewer')


def eligible(case, user):
    return bool(authorized_assignee(case.env, user, case.company_id)
                and user.sudo().has_group(MODULE + 'group_reviewer')
                and case.with_user(user).with_context(allowed_company_ids=[case.company_id.id]).has_access('read'))


class History(models.AbstractModel):
    _name = 'gt.chargeback.review.history'
    _description = 'Protected review history'

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Use a controlled review action.'))

    def write(self, vals):
        raise AccessError(_('Review history is changed only through controlled actions.'))

    def unlink(self):
        raise AccessError(_('Review history cannot be deleted.'))

    def copy(self, default=None):
        raise AccessError(_('Review history cannot be copied.'))

    def _insert_history(self, vals):
        clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')})
        return super(History, clean).create(vals)

    def _update_history(self, vals):
        result = super(History, self).write(vals)
        self.flush_recordset(list(vals))
        return result


class Review(models.Model):
    _name = 'gt.chargeback.review'
    _inherit = 'gt.chargeback.review.history'
    _description = 'Internal evidence review'
    _check_company_auto = True
    _order = 'id desc'

    name = fields.Char(required=True, readonly=True)
    case_id = fields.Many2one('gt.chargeback.case', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    version = fields.Integer(required=True)
    status = fields.Selection([(v, n) for v, n in [('pending', 'Pending'), ('in_review', 'In Review'),
        ('changes_requested', 'Changes Requested'), ('approved', 'Approved'), ('withdrawn', 'Withdrawn'), ('invalidated', 'Invalidated')]], required=True, index=True)
    requested_by = fields.Many2one('res.users', required=True, ondelete='restrict')
    requested_at = fields.Datetime(required=True)
    reviewer_id = fields.Many2one('res.users', required=True, ondelete='restrict', index=True)
    started_at = fields.Datetime()
    reviewed_by = fields.Many2one('res.users', ondelete='restrict')
    completed_at = fields.Datetime()
    decision = fields.Char()
    notes = fields.Text()
    rejection_reason = fields.Text()
    correction_instructions = fields.Text()
    checklist_revision = fields.Integer(required=True)
    evidence_fingerprint = fields.Char(required=True)
    material_snapshot = fields.Json(required=True)
    response_revision_id = fields.Many2one('gt.chargeback.response', ondelete='restrict')
    reason_id = fields.Many2one('gt.chargeback.reason', check_company=True, ondelete='restrict')
    disputed_amount = fields.Monetary()
    currency_id = fields.Many2one('res.currency')
    deadline = fields.Datetime()
    response_decision = fields.Char()
    approval_id = fields.Many2one('gt.chargeback.approval', ondelete='restrict')
    superseded = fields.Boolean(default=False)
    policy_snapshot = fields.Json(required=True)
    self_review_justification = fields.Text()
    warning_acknowledgements = fields.Json()
    line_ids = fields.One2many('gt.chargeback.review.line', 'review_id')
    exception_ids = fields.One2many('gt.chargeback.exception', 'review_id')
    provider_id = fields.Many2one(related='case_id.provider_id', store=True, index=True)
    deadline_status = fields.Selection(related='case_id.deadline_status')
    review_readiness = fields.Float(compute='_compute_readiness')
    _version_unique = models.Constraint('UNIQUE(case_id, version)', 'Review version already exists.')
    _active_unique = models.UniqueIndex("(case_id) WHERE status IN ('pending', 'in_review')", 'An active review already exists.')

    @api.depends('line_ids.decision', 'exception_ids.decision')
    def _compute_readiness(self):
        for record in self:
            lines = record.case_id.checklist_ids.filtered(lambda l: l.current and l.mandatory)
            record.review_readiness = 100 * sum(record._requirement_satisfied(l) for l in lines) / len(lines) if lines else 0

    def _read_group_groupby(self, table, groupby_spec):
        if groupby_spec == 'deadline_status':
            case_table = self._fields['case_id'].join(table)
            return case_table._model._deadline_status_sql(case_table)
        return super()._read_group_groupby(table, groupby_spec)

    def _guard(self, assigned=True):
        self.ensure_one()
        self.check_access('read')
        self.case_id._review_lock()
        self.invalidate_recordset()
        if self.status not in ACTIVE or self.case_id.state != 'ready_for_review' or self.case_id.current_review_id != self:
            raise ValidationError(_('This is not the active review.'))
        if assigned and (not reviewer(self.env) or self.reviewer_id != self.env.user or not eligible(self.case_id, self.env.user)):
            raise AccessError(_('Only the eligible assigned reviewer may perform this action.'))
        if digest(self.case_id._review_material()) != self.evidence_fingerprint:
            raise ValidationError(_('The evidence, checklist, response or case changed. Withdraw and request a new review.'))

    def _requirement_satisfied(self, requirement):
        exceptions = self.exception_ids.filtered(lambda e: e.requirement_id == requirement and e.decision == 'approved' and not e.superseded
            and e.checklist_revision == self.case_id.checklist_revision and e.evidence_fingerprint == self.evidence_fingerprint)
        if exceptions:
            return True
        accepted = self.line_ids.filtered(lambda l: l.decision == 'accepted' and l.evidence_id.active
            and l.evidence_id.verification_status != 'attention').evidence_id & requirement.evidence_ids
        if not accepted:
            return False
        if requirement.category == 'delivery':
            expected = {p['id'] for p in self.case_id.shipment_scope or [] if not p['return_of']}
            expected |= set(self.case_id.evidence_ids.filtered(lambda e: e.active and e.category == 'shipment'
                and e.delivery_id and not json.loads(e.snapshot or '{}').get('return_of')).delivery_id.ids)
            covered = set(accepted.filtered(lambda e: e.category == 'delivery' and e.attachment_id).delivery_id.ids)
            return bool(expected and expected <= covered)
        return True

    def action_start(self):
        self._guard()
        if self.status != 'pending':
            raise ValidationError(_('Only pending reviews can start.'))
        self._update_history({'status': 'in_review', 'started_at': fields.Datetime.now()})
        self.case_id._event('review_started', new=self.name)
        return True

    def action_open_case(self):
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.chargeback.case', 'res_id': self.case_id.id, 'view_mode': 'form'}

    def action_decision(self):
        self.check_access('read')
        return self.case_id._review_wizard(review=self)

    def _validate_approval_material(self):
        """Authoritative material validator shared with future pack freshness.

        Actor, live workflow, policy and late-review acknowledgements belong to
        the approval boundary. Immutable approvals retain their historical policy
        and acknowledgements; mere passage of time does not invalidate them.
        """
        self.ensure_one()
        self.check_access('read')
        case = self.case_id
        case.check_access('read')
        if case.current_review_id != self or digest(case._review_material()) != self.evidence_fingerprint:
            raise ValidationError(_('The submitted review material is no longer current.'))
        case._validate_review_request(approval=True)
        if self.line_ids.filtered(lambda l: l.decision in ('pending', 'clarification')):
            raise ValidationError(_('Resolve every evidence decision before approval.'))
        missing = case.checklist_ids.filtered(lambda l: l.current and l.mandatory and not self._requirement_satisfied(l))
        if missing:
            raise ValidationError(_('Mandatory requirements need accepted evidence or manager-approved exceptions: %s', ', '.join(missing.mapped('name'))))
        warnings, blocking = case._review_warnings()
        if blocking:
            raise ValidationError('\n'.join(blocking))
        case._verify_review_integrity()
        return warnings

    def _validate_approval(self, self_reason='', warning_reason='', deadline_reason=''):
        self._guard()
        if self.status != 'in_review':
            raise ValidationError(_('Start the review before approving.'))
        case = self.case_id
        policy = case._policy()
        policy.lock_for_update()
        policy.invalidate_recordset()
        if self.policy_snapshot != {'independent_required': True, 'allow_manager_self_review': policy.allow_manager_self_review}:
            raise ValidationError(_('Approval policy changed; withdraw and request a new review.'))
        warnings = self._validate_approval_material()
        contributors = case._material_contributors() | {self.requested_by.id}
        if self_reason.strip() and (self.env.uid not in contributors or not manager(self.env) or not self.policy_snapshot.get('allow_manager_self_review')):
            raise AccessError(_('Self-review exceptions are limited to contributing managers under the explicit company policy.'))
        if self.env.uid in contributors:
            if not self.policy_snapshot.get('allow_manager_self_review') or not manager(self.env) or not self_reason.strip():
                raise AccessError(_('Independent review is required. A configured manager exception requires a case-specific justification.'))
        if warnings and not warning_reason.strip():
            raise ValidationError(_('Acknowledge the financial and evidence warnings with a factual explanation.'))
        late = case.response_deadline and case.response_deadline <= fields.Datetime.now()
        uncertain = not case.response_deadline or not case.deadline_verified
        if (late or uncertain) and (not manager(self.env) or not deadline_reason.strip()):
            raise AccessError(_('A manager must acknowledge the late, unknown or unverified deadline and explain the risk.'))
        case._verify_review_integrity()
        return {'warnings': warnings, 'warning_reason': warning_reason, 'deadline_reason': deadline_reason,
                'late': bool(late), 'uncertain_deadline': uncertain}

    def _approve(self, self_reason='', warning_reason='', deadline_reason='', review_notes=''):
        review_notes = (review_notes or '').strip()
        self_reason = (self_reason or '').strip()
        warning_reason = (warning_reason or '').strip()
        deadline_reason = (deadline_reason or '').strip()
        # A savepoint also protects callers that catch a validation exception.
        with self.env.cr.savepoint():
            acknowledgements = self._validate_approval(self_reason, warning_reason, deadline_reason)
            case = self.case_id
            version = len(case.approval_ids) + 1
            manifest = [line._manifest() for line in self.line_ids.sorted('id') if line.decision == 'accepted']
            company = case.company_id
            payload = {'schema': 1, 'material': self.material_snapshot, 'review': self.id,
                'external_business': {'name': company.name, 'address': company.partner_id.contact_address,
                    'email': company.email, 'phone': company.phone,
                    'original_currency': (case.original_currency_id or case.currency_id).name,
                    'pdf_business_note': case._policy().pdf_business_note,
                    'external_index_note': case._policy().external_index_note,
                    'received_at': fields.Datetime.to_string(case.received_at)},
                'review_version': self.version, 'review_notes': review_notes, 'policy': self.policy_snapshot, 'self_review': self_reason,
                'approved_by': self.env.uid, 'approved_at': fields.Datetime.to_string(fields.Datetime.now()),
                'evidence': manifest, 'exceptions': [e._manifest() for e in self.exception_ids.sorted('id') if e.decision == 'approved'],
                'decisions': [{'evidence': l.evidence_id.id, 'decision': l.decision, 'notes': l.notes or False,
                    'reviewed_by': l.reviewed_by.id, 'reviewed_at': fields.Datetime.to_string(l.reviewed_at)} for l in self.line_ids.sorted('id')],
                'acknowledgements': acknowledgements}
            approval = self.env['gt.chargeback.approval']._insert_history({'name': '%s/A%s' % (case.name, version),
                'case_id': case.id, 'version': version, 'review_id': self.id, 'approved_by': self.env.uid,
                'approved_at': fields.Datetime.now(), 'payload': payload, 'fingerprint': digest(payload), 'status': 'current'})
            for line in self.line_ids.filtered(lambda l: l.decision == 'accepted'):
                self.env['gt.chargeback.approval.evidence']._insert_history({'approval_id': approval.id,
                    'evidence_id': line.evidence_id.id, 'revision': line.evidence_id.revision, 'manifest': line._manifest()})
            self._update_history({'status': 'approved', 'decision': 'approved', 'reviewed_by': self.env.uid,
                'completed_at': fields.Datetime.now(), 'approval_id': approval.id,
                'notes': review_notes, 'self_review_justification': self_reason, 'warning_acknowledgements': acknowledgements})
            if case.known_source_discrepancy:
                case._event('source_resolved', reason='Renewed internal review verified current collected source revisions.')
            case._workflow_write({'state': 'approved', 'current_approval_id': approval.id, 'known_source_discrepancy': False})
            case._close_review_activity(self)
            if self_reason:
                case._event('self_review_exception', new=self.name, reason=self_reason)
            if warning_reason:
                case._event('warning_acknowledged', reason=warning_reason)
            if deadline_reason:
                case._event('deadline_acknowledged', reason=deadline_reason)
            case._event('approval_created', new=approval.name)
            case._event('review_approved', new=self.name)
        return True

    def _finish(self, outcome, reason, instructions='', responsible=None):
        if outcome not in ('withdrawn', 'changes_requested'):
            raise ValidationError(_('Unsupported review outcome.'))
        self._guard(assigned=outcome == 'changes_requested')
        if outcome == 'withdrawn' and self.env.user != self.requested_by and not manager(self.env):
            raise AccessError(_('Only the requester or a manager may withdraw this review.'))
        if not reason.strip() or (outcome == 'changes_requested' and not instructions.strip()):
            raise ValidationError(_('A reason and correction instructions are required.'))
        responsible = responsible or self.case_id.user_id
        if not authorized_assignee(self.env, responsible, self.company_id):
            raise ValidationError(_('Select an authorized responsible agent.'))
        self._update_history({'status': outcome, 'decision': outcome, 'rejection_reason': reason,
            'correction_instructions': instructions, 'reviewed_by': self.env.uid, 'completed_at': fields.Datetime.now()})
        self.case_id._workflow_write({'state': 'collecting'})
        self.case_id._close_review_activity(self)
        self.case_id._review_activity(self, responsible, correction=True)
        self.case_id._event('review_' + outcome, new=self.name, reason=reason)
        return True


class ReviewLine(models.Model):
    _name = 'gt.chargeback.review.line'
    _inherit = 'gt.chargeback.review.history'
    _description = 'Exact evidence revision review decision'
    _check_company_auto = True
    _order = 'id'

    review_id = fields.Many2one('gt.chargeback.review', required=True, check_company=True, ondelete='restrict', index=True)
    case_id = fields.Many2one(related='review_id.case_id', store=True, index=True)
    company_id = fields.Many2one(related='review_id.company_id', store=True, index=True)
    evidence_id = fields.Many2one('gt.chargeback.evidence', required=True, check_company=True, ondelete='restrict')
    revision = fields.Integer(required=True)
    category = fields.Selection(CATEGORIES, required=True)
    title = fields.Char(required=True)
    checksum = fields.Char()
    decision = fields.Selection(DECISIONS, default='pending', required=True)
    notes = fields.Text()
    reviewed_by = fields.Many2one('res.users', ondelete='restrict')
    reviewed_at = fields.Datetime()
    _revision_unique = models.Constraint('UNIQUE(review_id, evidence_id)', 'Evidence revision already included.')

    @api.constrains('review_id', 'evidence_id', 'revision')
    def _check_relation(self):
        for line in self:
            if line.evidence_id.case_id != line.case_id or line.revision != line.evidence_id.revision:
                raise ValidationError(_('Review evidence must be the exact revision from this case.'))

    def _decide(self, decision, notes=''):
        self.ensure_one()
        self.check_access('read')
        self.review_id._guard()
        if self.review_id.status != 'in_review' or decision not in dict(DECISIONS) or decision == 'pending':
            raise ValidationError(_('Start review and choose a resolved evidence decision.'))
        if decision != 'accepted' and not notes.strip():
            raise ValidationError(_('Explain rejected, irrelevant or unclear evidence.'))
        if self.evidence_id.verification_status == 'attention' and not notes.strip():
            raise ValidationError(_('Document the evidence limitations.'))
        self.evidence_id._verify_integrity()
        self._update_history({'decision': decision, 'notes': notes, 'reviewed_by': self.env.uid, 'reviewed_at': fields.Datetime.now()})
        self.case_id._event('evidence_reviewed', new=self.evidence_id.name, reason=decision + (': ' + notes if notes else ''))
        return True

    def action_decide(self):
        self.check_access('read')
        return self.case_id._review_wizard(review=self.review_id, line=self)

    def action_download(self):
        self.check_access('read')
        return self.evidence_id.action_download()

    def _manifest(self):
        e = self.evidence_id
        return {'evidence_id': e.id, 'stable_id': e.name, 'revision': self.revision,
            'title': self.title, 'category': self.category, 'checksum': self.checksum or False,
            'source_type': e.source_type, 'source_model': e.source_model or False,
            'source_id': e.source_res_id, 'source_reference': e.source_reference or e.external_reference or False,
            'date': str(e.evidence_date), 'collected_at': fields.Datetime.to_string(e.collected_at),
            'filename': e.original_filename or False, 'mime': e.mimetype or False, 'size': e.file_size,
            'decision': self.decision, 'notes': self.notes or False,
            'requirements': sorted((e.checklist_ids & self.case_id.checklist_ids.filtered('current')).ids)}


class ExceptionRequest(models.Model):
    _name = 'gt.chargeback.exception'
    _inherit = 'gt.chargeback.review.history'
    _description = 'Documented mandatory requirement exception'
    _check_company_auto = True
    _order = 'id desc'

    case_id = fields.Many2one('gt.chargeback.case', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    review_id = fields.Many2one('gt.chargeback.review', check_company=True, ondelete='restrict', index=True)
    requirement_id = fields.Many2one('gt.chargeback.checklist', required=True, check_company=True, ondelete='restrict')
    exception_type = fields.Selection([(k, v) for k, v in [('not_applicable', 'Requirement not applicable'),
        ('unavailable', 'Evidence unavailable'), ('alternative', 'Alternative evidence provided'),
        ('inaccessible', 'Source document inaccessible'), ('unobtainable', 'External document not obtainable'), ('other', 'Other documented exception')]], required=True)
    requested_by = fields.Many2one('res.users', required=True, ondelete='restrict')
    requested_at = fields.Datetime(required=True)
    explanation = fields.Text(required=True)
    alternative_ids = fields.Many2many('gt.chargeback.evidence', check_company=True)
    business_impact = fields.Text(required=True)
    superseded = fields.Boolean(default=False)
    reviewer_comments = fields.Text()
    decision = fields.Selection([(s, s.title()) for s in ('pending', 'approved', 'rejected', 'withdrawn', 'superseded')], required=True, default='pending', index=True)
    decided_by = fields.Many2one('res.users', ondelete='restrict')
    decided_at = fields.Datetime()
    justification = fields.Text()
    checklist_revision = fields.Integer(required=True)
    evidence_fingerprint = fields.Char(required=True)
    _pending_unique = models.UniqueIndex("(case_id, requirement_id) WHERE decision = 'pending'", 'A pending exception already exists.')

    @api.constrains('case_id', 'requirement_id', 'review_id', 'alternative_ids')
    def _check_relation(self):
        for record in self:
            if (record.requirement_id.case_id != record.case_id or
                (record.review_id and record.review_id.case_id != record.case_id) or
                any(e.case_id != record.case_id for e in record.alternative_ids)):
                raise ValidationError(_('Exception references must belong to the same case.'))

    def _decide(self, decision, justification):
        self.ensure_one()
        self.check_access('read')
        self.case_id._review_lock()
        self.invalidate_recordset()
        if not manager(self.env):
            raise AccessError(_('Only managers may decide mandatory exceptions.'))
        if self.case_id.state not in ('collecting', 'ready_for_review') or self.decision != 'pending':
            raise ValidationError(_('Only current pending exceptions can be decided.'))
        if not justification.strip() or decision not in ('approved', 'rejected'):
            raise ValidationError(_('Record the decision justification and remaining risk.'))
        if self.checklist_revision != self.case_id.checklist_revision or self.evidence_fingerprint != digest(self.case_id._review_material()):
            raise ValidationError(_('The exception is stale; request an exception for current revisions.'))
        self._update_history({'decision': decision, 'decided_by': self.env.uid,
            'decided_at': fields.Datetime.now(), 'justification': justification})
        self.case_id._event('exception_decided', new=str(self.id), reason=decision + ': ' + justification)
        return True

    def _recommend(self, comments):
        self.ensure_one()
        self.check_access('read')
        if not self.review_id or not comments.strip():
            raise ValidationError(_('An assigned review and recommendation are required.'))
        self.review_id._guard()
        if self.decision != 'pending':
            raise ValidationError(_('Only pending exceptions can be recommended.'))
        self._update_history({'reviewer_comments': comments})
        self.case_id._event('exception_recommended', new=str(self.id), reason=comments)
        return True

    def action_decide(self):
        self.check_access('read')
        return self.case_id._review_wizard(exception=self)

    def _manifest(self):
        return {'id': self.id, 'requirement': self.requirement_id.id, 'mandatory': self.requirement_id.mandatory,
            'type': self.exception_type, 'explanation': self.explanation, 'impact': self.business_impact,
            'alternatives': sorted(self.alternative_ids.ids), 'justification': self.justification,
            'decided_by': self.decided_by.id, 'decided_at': fields.Datetime.to_string(self.decided_at),
            'checklist_revision': self.checklist_revision, 'evidence_fingerprint': self.evidence_fingerprint}


class Approval(models.Model):
    _name = 'gt.chargeback.approval'
    _inherit = 'gt.chargeback.review.history'
    _description = 'Immutable internal approval snapshot'
    _check_company_auto = True
    _order = 'id desc'

    name = fields.Char(required=True)
    case_id = fields.Many2one('gt.chargeback.case', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    version = fields.Integer(required=True)
    review_id = fields.Many2one('gt.chargeback.review', required=True, check_company=True, ondelete='restrict')
    approved_by = fields.Many2one('res.users', required=True, ondelete='restrict')
    approved_at = fields.Datetime(required=True)
    schema_version = fields.Integer(default=1, required=True)
    payload = fields.Json(required=True)
    fingerprint = fields.Char(required=True)
    status = fields.Selection([('current', 'Currently usable subject to freshness check'), ('invalidated', 'Invalidated'), ('superseded', 'Superseded')], required=True, index=True)
    invalidation_reason = fields.Text()
    invalidated_by = fields.Many2one('res.users', ondelete='restrict')
    invalidated_at = fields.Datetime()
    manifest_ids = fields.One2many('gt.chargeback.approval.evidence', 'approval_id')
    integrity_valid = fields.Boolean(compute='_compute_integrity')
    applied_policy = fields.Char(compute='_compute_summary')
    approved_evidence_count = fields.Integer(compute='_compute_summary')
    approved_exception_count = fields.Integer(compute='_compute_summary')
    _version_unique = models.Constraint('UNIQUE(case_id, version)', 'Approval version already exists.')
    _current_unique = models.UniqueIndex("(case_id) WHERE status = 'current'", 'A current approval already exists.')

    @api.depends('payload')
    def _compute_summary(self):
        for approval in self:
            approval.approved_evidence_count = len((approval.payload or {}).get('evidence', []))
            approval.approved_exception_count = len((approval.payload or {}).get('exceptions', []))
            approval.applied_policy = _('Documented manager self-review exception') if (approval.payload or {}).get('self_review') else _('Independent internal review')

    @api.depends('payload', 'fingerprint')
    def _compute_integrity(self):
        for record in self:
            record.integrity_valid = digest(record.payload) == record.fingerprint

    def check_usability(self):
        self.ensure_one()
        self.check_access('read')
        case = self.case_id
        case._require_role()
        case.check_access('read')
        reasons = []
        if case.known_source_discrepancy:
            reasons.append('known_source_discrepancy_requires_renewed_review')
        if self.status != 'current' or case.current_approval_id != self or case.state not in ('approved', 'pack_ready', 'submitted'):
            reasons.append('approval_not_current')
        if digest(self.payload) != self.fingerprint:
            reasons.append('snapshot_integrity_mismatch')
        if digest(case._review_material()) != digest(self.payload['material']):
            reasons.append('material_content_changed')
        try:
            case._verify_review_integrity()
        except (ValidationError, AccessError):
            reasons.append('evidence_integrity_or_access_failed')
        try:
            self.review_id._validate_approval_material()
        except (ValidationError, AccessError):
            reasons.append('approval_material_validation_failed')
        for row in self.manifest_ids:
            if row.manifest != next((m for m in self.payload['evidence'] if m['evidence_id'] == row.evidence_id.id), None):
                reasons.append('manifest_mismatch')
        if set(self.manifest_ids.evidence_id.ids) != {m['evidence_id'] for m in self.payload['evidence']}:
            reasons.append('manifest_incomplete')
        for e in case.evidence_ids.filtered('active'):
            if e.source_model:
                try:
                    source = self.env[e.source_model].browse(e.source_res_id)
                    if not source.exists() or json.loads(e.snapshot or '{}') != json.loads(e._source_values(case, source)):
                        reasons.append('source_discrepancy:%s' % e.id)
                except (AccessError, ValidationError):
                    reasons.append('source_comparison_unavailable:%s' % e.id)
        for item in self.payload['exceptions']:
            exception = self.env['gt.chargeback.exception'].browse(item['id'])
            if not exception.exists() or exception.decision != 'approved' or exception.superseded or exception._manifest() != item:
                reasons.append('exception_changed')
        return {'usable': not reasons, 'reasons': sorted(set(reasons)), 'approval_id': self.id}


class ApprovalEvidence(models.Model):
    _name = 'gt.chargeback.approval.evidence'
    _inherit = 'gt.chargeback.review.history'
    _description = 'Protected approved evidence revision manifest'
    _check_company_auto = True

    approval_id = fields.Many2one('gt.chargeback.approval', required=True, check_company=True, ondelete='restrict', index=True)
    case_id = fields.Many2one(related='approval_id.case_id', store=True, index=True)
    company_id = fields.Many2one(related='approval_id.company_id', store=True, index=True)
    evidence_id = fields.Many2one('gt.chargeback.evidence', required=True, check_company=True, ondelete='restrict')
    revision = fields.Integer(required=True)
    manifest = fields.Json(required=True)
    _unique = models.Constraint('UNIQUE(approval_id, evidence_id)', 'Duplicate approved revision.')

    @api.constrains('approval_id', 'evidence_id', 'revision')
    def _check_relation(self):
        for row in self:
            if row.evidence_id.case_id != row.case_id or row.revision != row.evidence_id.revision:
                raise ValidationError(_('Manifest evidence must belong to the approved case and revision.'))

    def action_download(self):
        self.check_access('read')
        return self.evidence_id.action_download()
