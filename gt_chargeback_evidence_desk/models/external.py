"""Append-only external facts and operational cash tracking; no accounting writes."""
import math
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

OUTCOMES = [(v, v.replace('_', ' ').title()) for v in ('won', 'lost', 'accepted', 'withdrawn', 'partially_won')]
EVENTS = [(v, v.replace('_', ' ').title()) for v in ('principal_debit', 'principal_return', 'fee_charge', 'fee_refund',
    'principal_increase', 'principal_decrease', 'fee_increase', 'fee_decrease')]


class ExternalHistory(models.AbstractModel):
    _name = 'gt.chargeback.external.history'
    _inherit = 'gt.chargeback.review.history'
    _description = 'Protected external business history'
    _check_company_auto = True
    _order = 'id desc'

    name = fields.Char(required=True)
    case_id = fields.Many2one('gt.chargeback.case', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    provider_id = fields.Many2one('gt.chargeback.provider', required=True, check_company=True, ondelete='restrict', index=True)
    external_dispute_id = fields.Char(required=True)
    recorded_by = fields.Many2one('res.users', required=True, ondelete='restrict')
    recorded_at = fields.Datetime(required=True)
    explanation = fields.Text(required=True)
    supporting_evidence_id = fields.Many2one('gt.chargeback.evidence', check_company=True, ondelete='restrict')

    @api.constrains('case_id', 'supporting_evidence_id')
    def _check_support(self):
        for record in self:
            e = record.supporting_evidence_id
            if e:
                e.check_access('read')
                if e.case_id != record.case_id:
                    raise ValidationError(_('Supporting evidence must belong to this case.'))

    @api.model
    def _base(self, case, explanation, evidence=None):
        case._review_lock()
        if case.company_id not in self.env.companies or not (explanation or '').strip():
            raise ValidationError(_('An allowed company and factual explanation are required.'))
        if evidence:
            evidence.ensure_one()
            evidence.check_access('read')
            if evidence.case_id != case:
                raise ValidationError(_('Supporting evidence must belong to this case.'))
        return {'case_id': case.id, 'provider_id': case.provider_id.id, 'external_dispute_id': case.external_dispute_id, 'recorded_by': self.env.uid,
            'recorded_at': fields.Datetime.now(), 'explanation': explanation.strip(), 'supporting_evidence_id': evidence.id if evidence else False}


class Submission(models.Model):
    _name = 'gt.chargeback.submission'
    _inherit = 'gt.chargeback.external.history'
    _description = 'Manual external submission record'

    sequence = fields.Integer(required=True)
    package_id = fields.Many2one('gt.chargeback.pack', check_company=True, ondelete='restrict')
    approval_id = fields.Many2one('gt.chargeback.approval', check_company=True, ondelete='restrict')
    submission_type = fields.Selection([(v, v.title()) for v in ('contest', 'accept', 'additional', 'correction')], required=True)
    channel = fields.Selection([(v, n) for v, n in [('provider', 'Provider portal'), ('bank', 'Bank portal'), ('email', 'Authorized email'), ('other', 'Other documented channel')]], required=True)
    actual_at = fields.Datetime(required=True)
    confirmation_reference = fields.Char()
    confirmation_source = fields.Selection([('declaration', 'Internal user declaration'), ('provider', 'Documented provider acknowledgement')], required=True)
    deadline = fields.Datetime()
    deadline_source = fields.Char()
    deadline_verified = fields.Boolean()
    compliance = fields.Selection([(v, v.title()) for v in ('before', 'at', 'late', 'unknown', 'unverified')], required=True, index=True)
    authorization_reason = fields.Text()
    authorized_by = fields.Many2one('res.users', ondelete='restrict')
    provider_permits_additional = fields.Boolean()
    historical_exception = fields.Boolean()
    corrects_id = fields.Many2one('gt.chargeback.submission', check_company=True, ondelete='restrict')
    current = fields.Boolean(default=True)
    _sequence_unique = models.Constraint('UNIQUE(case_id, sequence)', 'Submission sequence already exists.')
    _reference_unique = models.UniqueIndex('(company_id, provider_id, external_dispute_id, confirmation_reference) WHERE current AND confirmation_reference IS NOT NULL', 'This external submission reference is already recorded.')

    def action_correct(self):
        self.ensure_one()
        self.case_id._require_role(manager=True)
        self.check_access('read')
        if not self.current:
            raise ValidationError(_('Select the current submission record to correct.'))
        action = self.case_id._phase4_wizard('submission')
        action['context'].update(default_submission_type='correction', default_corrects_id=self.id,
            default_actual_at=fields.Datetime.to_string(self.actual_at), default_channel=self.channel,
            default_confirmation_reference=self.confirmation_reference, default_confirmation_source=self.confirmation_source)
        return action

    @api.model
    def _record(self, case, values, confirmed=False, authorization='', historical=False, evidence=None):
        with self.env.cr.savepoint():
            vals = self._base(case, values.get('explanation'), evidence)
            actual = fields.Datetime.to_datetime(values.get('actual_at'))
            kind = values.get('submission_type')
            if not confirmed or not actual or actual > fields.Datetime.now() or not values.get('channel'):
                raise ValidationError(_('Confirm an external action that actually occurred, with its channel and non-future datetime.'))
            original_state = case.state
            if kind != 'correction' and case.state in ('draft', 'collecting', 'ready_for_review', 'cancelled', 'closed'):
                raise ValidationError(_('Complete approval and amendment preparation before recording submission.'))
            correction = self.browse(values.get('corrects_id')).exists()
            package = self.env['gt.chargeback.pack'].browse(values.get('package_id')).exists()
            if kind == 'correction':
                case._require_role(manager=True)
                if not correction or correction.case_id != case or not correction.current or not authorization.strip():
                    raise ValidationError(_('Choose the current original submission and explain the correction.'))
                # A metadata correction cannot rewrite the package actually used.
                package = correction.package_id
                approval = correction.approval_id
            else:
                approval = case.current_approval_id
                if historical:
                    case._require_role(manager=True)
                    if not authorization.strip() or not package or package.case_id != case or not (evidence or values.get('document_supplied') or values.get('confirmation_reference')):
                        raise ValidationError(_('Historical recording requires manager reason and supporting information.'))
                    approval = package.approval_id
                else:
                    self.env['gt.chargeback.pack']._eligible(case)
                if kind == 'accept':
                    if approval.payload['material']['response_decision'] != 'accept':
                        raise ValidationError(_('External acceptance requires an approved accept-dispute decision.'))
                elif kind in ('contest', 'additional'):
                    if not package or approval.payload['material']['response_decision'] != 'contest':
                        raise ValidationError(_('Contest submission requires the actual approved contest package.'))
                else:
                    raise ValidationError(_('Select a valid submission type.'))
                existing = case.submission_ids.filtered(lambda s: s.current)
                if existing and kind != 'additional':
                    raise ValidationError(_('Use the additional evidence or correction workflow for further submissions.'))
                if kind == 'additional' and (not existing or not values.get('provider_permits_additional') or not case.amendment_authorization):
                    raise ValidationError(_('A manager-authorized amendment and explicit provider permission are required.'))
                if kind == 'additional' and not historical and package.approval_id in existing.approval_id:
                    raise ValidationError(_('Additional material requires renewed approval and a new package.'))
            if package:
                package._access()
                package._verify_package_integrity()
                if package.case_id != case or (kind != 'correction' and not historical and
                    (not package.current or package.status != 'generated' or package.approval_id != approval)):
                    raise ValidationError(_('Select the current eligible package for this case.'))
            snapshot = approval.payload['material']
            deadline = correction.deadline if correction else fields.Datetime.to_datetime(snapshot['response_deadline'])
            verified = correction.deadline_verified if correction else snapshot['deadline_verified']
            source = correction.deadline_source if correction else snapshot['deadline_source']
            compliance = 'unknown' if not deadline else 'unverified' if not verified else 'late' if actual > deadline else 'at' if actual == deadline else 'before'
            if compliance == 'late':
                case._require_role(manager=True)
                if not authorization.strip():
                    raise ValidationError(_('Late submission requires a manager acknowledgement with a factual explanation.'))
            if not values.get('confirmation_reference') and not (evidence or values.get('document_supplied') or authorization.strip()):
                raise ValidationError(_('Document a confirmation reference or explain its absence.'))
            if values.get('confirmation_source') == 'provider' and not (evidence or values.get('document_supplied') or values.get('confirmation_reference')):
                raise ValidationError(_('Document the provider acknowledgement.'))
            if correction:
                correction._update_history({'current': False})
            seq = max(case.submission_ids.mapped('sequence') or [0]) + 1
            vals.update({k: values.get(k) for k in ('channel', 'confirmation_source', 'provider_permits_additional')})
            vals.update(name='%s/SUB/%03d' % (case.name, seq), sequence=seq, package_id=package.id,
                approval_id=approval.id, submission_type=kind, actual_at=actual,
                confirmation_reference=(values.get('confirmation_reference') or '').strip() or False,
                deadline=deadline, deadline_source=source, deadline_verified=verified, compliance=compliance,
                authorization_reason=authorization, authorized_by=self.env.uid if authorization else False,
                historical_exception=historical, corrects_id=correction.id)
            record = self._insert_history(vals)
            case._workflow_write({'state': original_state if correction else 'submitted',
                'amendment_authorization': case.amendment_authorization if correction else False})
            case._event('submission_corrected' if correction else 'additional_submitted' if kind == 'additional' else 'submission_recorded', new=record.name, reason=vals['explanation'])
            if compliance == 'late':
                case._event('late_acknowledged', new=record.name, reason=authorization)
            if historical:
                case._event('historical_submission', new=record.name, reason=authorization)
            return record


class Outcome(models.Model):
    _name = 'gt.chargeback.outcome'
    _inherit = 'gt.chargeback.external.history'
    _description = 'Externally confirmed dispute outcome'

    version = fields.Integer(required=True)
    outcome_type = fields.Selection(OUTCOMES, required=True, index=True)
    decision_at = fields.Datetime(required=True)
    external_reference = fields.Char()
    source = fields.Char(required=True)
    currency_id = fields.Many2one('res.currency', required=True)
    amounts_known = fields.Boolean()
    decision_amount = fields.Monetary()
    recovered_principal = fields.Monetary()
    unrecovered_principal = fields.Monetary()
    resolved_principal = fields.Monetary()
    confirmed_by = fields.Many2one('res.users', required=True, ondelete='restrict')
    confirmed_at = fields.Datetime(required=True)
    current = fields.Boolean(default=True, index=True)
    corrects_id = fields.Many2one('gt.chargeback.outcome', check_company=True, ondelete='restrict')
    correction_reason = fields.Text()
    closure_without_submission = fields.Boolean()
    _version_unique = models.Constraint('UNIQUE(case_id, version)', 'Outcome version already exists.')
    _current_unique = models.UniqueIndex('(case_id) WHERE current', 'Only one current outcome is allowed.')

    @api.model
    def _record(self, case, values, no_submission=False, correction_reason='', evidence=None):
        with self.env.cr.savepoint():
            case._require_role(manager=True)
            vals = self._base(case, values.get('explanation'), evidence)
            date = fields.Datetime.to_datetime(values.get('decision_at'))
            if not date or date > fields.Datetime.now() or not (values.get('source') or '').strip() or values.get('outcome_type') not in dict(OUTCOMES):
                raise ValidationError(_('A genuine external decision, non-future date and factual source are required.'))
            if not case.submission_ids and not no_submission:
                raise ValidationError(_('Explicitly confirm documented provider closure without a submission.'))
            if case.state == 'cancelled':
                raise ValidationError(_('A cancelled internal case cannot be closed through this action.'))
            previous = case.outcome_ids.filtered('current')
            if previous and not correction_reason.strip():
                raise ValidationError(_('A new outcome version requires a correction reason.'))
            if values.get('currency_id') and values['currency_id'] != case.currency_id.id:
                raise ValidationError(_('Outcome allocations must be recorded in the dispute currency. Document any foreign-currency decision separately before allocating.'))
            known = bool(values.get('amounts_known'))
            amounts = {k: values.get(k, 0) for k in ('decision_amount', 'recovered_principal', 'unrecovered_principal', 'resolved_principal')}
            if any(not math.isfinite(v) or v < 0 for v in amounts.values()) or (not known and any(amounts.values())):
                raise ValidationError(_('Known decision amounts must be non-negative; leave unknown allocations empty.'))
            if known:
                c = case.currency_id
                if c.compare_amounts(amounts['recovered_principal'] + amounts['unrecovered_principal'], amounts['resolved_principal']) != 0 or c.compare_amounts(amounts['resolved_principal'], case.disputed_amount) > 0 or c.compare_amounts(amounts['decision_amount'], case.disputed_amount) > 0:
                    raise ValidationError(_('Decision allocations must reconcile and cannot exceed the comparable disputed principal.'))
            if previous:
                previous._update_history({'current': False})
            version = max(case.outcome_ids.mapped('version') or [0]) + 1
            vals.update({k: values.get(k) for k in ('outcome_type', 'external_reference', 'source')})
            vals.update(amounts, name='%s/OUT/%03d' % (case.name, version), version=version, decision_at=date,
                currency_id=case.currency_id.id, amounts_known=known, confirmed_by=self.env.uid, confirmed_at=fields.Datetime.now(),
                corrects_id=previous.id, correction_reason=correction_reason, closure_without_submission=not bool(case.submission_ids))
            record = self._insert_history(vals)
            review = case.current_review_id
            if review.status in ('pending', 'in_review'):
                review._update_history({'status': 'withdrawn', 'decision': 'withdrawn', 'reviewed_by': self.env.uid,
                    'completed_at': fields.Datetime.now(), 'rejection_reason': 'External provider closure: ' + vals['explanation']})
                case._event('review_withdrawn', new=review.name, reason='Provider closure recorded as ' + record.name)
            case._workflow_write({'state': 'closed', 'closed_at': fields.Datetime.now()})
            case._close_correction_activities()
            if case.current_review_id:
                case._close_review_activity(case.current_review_id)
            case._reset_settlement('External outcome confirmed or revised; settlement completeness requires renewed verification')
            case._event('outcome_corrected' if previous else 'outcome_recorded', new=record.name, reason=correction_reason or vals['explanation'])
            case._event('outcome_confirmed', new=record.name)
            case._event('case_closed', new=record.name)
            return record


class FinancialEvent(models.Model):
    _name = 'gt.chargeback.financial.event'
    _inherit = 'gt.chargeback.external.history'
    _description = 'Operational dispute cash movement, not accounting balance'

    event_type = fields.Selection(EVENTS, required=True)
    event_date = fields.Date(required=True)
    external_reference = fields.Char()
    amount = fields.Monetary(required=True)
    currency_id = fields.Many2one('res.currency', required=True)
    dispute_currency_id = fields.Many2one(related='case_id.currency_id', string='Dispute currency')
    company_currency_id = fields.Many2one(related='company_id.currency_id', string='Company currency')
    conversion_date = fields.Date()
    dispute_amount = fields.Monetary(currency_field='dispute_currency_id')
    company_amount = fields.Monetary(currency_field='company_currency_id')
    conversion_status = fields.Selection([('unavailable', 'Unavailable'), ('native', 'Same currency'), ('provider', 'Verified provider conversion')], required=True)
    conversion_evidence = fields.Text()
    status = fields.Selection([(v, v.title()) for v in ('unverified', 'verified', 'rejected', 'reversed')], required=True, default='unverified', index=True)
    verified_by = fields.Many2one('res.users', ondelete='restrict')
    verified_at = fields.Datetime()
    original_event_id = fields.Many2one('gt.chargeback.financial.event', check_company=True, ondelete='restrict')
    reversal_reason = fields.Text()
    reversed_by = fields.Many2one('res.users', ondelete='restrict')
    reversed_at = fields.Datetime()
    duplicate_acknowledgement = fields.Text()
    _positive = models.Constraint('CHECK(amount > 0)', 'Financial amounts must be positive.')
    _reference_unique = models.UniqueIndex("(company_id, provider_id, external_reference) WHERE external_reference IS NOT NULL AND status IN ('unverified', 'verified')", 'This provider financial event is already recorded.')

    @api.model
    def _propose(self, case, values, evidence=None, acknowledgement=''):
        with self.env.cr.savepoint():
            vals = self._base(case, values.get('explanation'), evidence)
            currency = self.env['res.currency'].browse(values.get('currency_id')).exists()
            amount, date = values.get('amount', 0), fields.Date.to_date(values.get('event_date'))
            if not currency or not currency.active or not math.isfinite(amount) or currency.compare_amounts(amount, 0) <= 0 or not date or date > fields.Date.today() or values.get('event_type') not in dict(EVENTS):
                raise ValidationError(_('Use a positive amount, active currency, valid event type and non-future date.'))
            ref = (values.get('external_reference') or '').strip()
            if not ref:
                case._require_role(manager=True)
                if not acknowledgement.strip():
                    raise ValidationError(_('Without a reliable external identifier, a manager must acknowledge duplicate risk.'))
            original = self.browse(values.get('original_event_id')).exists()
            if original and (original.case_id != case or original.status not in ('reversed', 'rejected')):
                raise ValidationError(_('Corrections must reference a reversed or rejected event on this case.'))
            if ref:
                prior = self.search([('company_id', '=', case.company_id.id), ('provider_id', '=', case.provider_id.id), ('external_reference', '=', ref)])
                if prior.filtered(lambda e: e.status in ('unverified', 'verified')):
                    raise ValidationError(_('This active provider financial event is already recorded.'))
                if prior and (not original or original not in prior):
                    raise ValidationError(_('Reusing a corrected provider reference requires the related reversed or rejected original event.'))
            vals.update(name='%s/FIN/%03d' % (case.name, len(case.financial_event_ids) + 1),
                event_type=values['event_type'], amount=amount, currency_id=currency.id, event_date=date,
                external_reference=ref or False, conversion_status='unavailable', duplicate_acknowledgement=acknowledgement,
                original_event_id=original.id)
            event = self._insert_history(vals)
            case._reset_settlement('New financial event proposed')
            case._event('financial_proposed', new=event.name)
            return event

    def _verify(self, conversion_date=None, dispute_amount=None, company_amount=None, conversion_evidence=''):
        self.ensure_one()
        with self.env.cr.savepoint():
            case = self.case_id
            case._require_role(manager=True)
            case._review_lock()
            self.check_access('write')
            self.invalidate_recordset()
            if self.status != 'unverified' or not (self.external_reference or self.supporting_evidence_id or self.supporting_file_id):
                raise ValidationError(_('Only unverified events with a source reference or supporting evidence can be verified.'))
            self._verify_confirmation()
            native = self.currency_id == case.currency_id == case.company_currency_id
            if native:
                d_amount = c_amount = self.amount
                status = 'native'
            else:
                date = fields.Date.to_date(conversion_date)
                if not date or date > fields.Date.today() or not conversion_evidence.strip() or dispute_amount is None or company_amount is None or any(not math.isfinite(v) or v <= 0 for v in (dispute_amount, company_amount)):
                    raise ValidationError(_('Document actual provider conversion amounts in both currencies, conversion date and evidence.'))
                if self.currency_id == case.currency_id and case.currency_id.compare_amounts(dispute_amount, self.amount):
                    raise ValidationError(_('Same-currency dispute equivalent must equal the original amount.'))
                if self.currency_id == case.company_currency_id and case.company_currency_id.compare_amounts(company_amount, self.amount):
                    raise ValidationError(_('Same-currency company equivalent must equal the original amount.'))
                d_amount, c_amount, status = dispute_amount, company_amount, 'provider'
            self._update_history({'status': 'verified', 'verified_by': self.env.uid, 'verified_at': fields.Datetime.now(),
                'conversion_date': conversion_date or self.event_date, 'conversion_status': status,
                'dispute_amount': case.currency_id.round(d_amount), 'company_amount': case.company_currency_id.round(c_amount),
                'conversion_evidence': conversion_evidence})
            case._reset_settlement('Financial verification changed')
            case._event('financial_verified', new=self.name)
            return True

    def _reverse(self, reason, reject=False):
        self.ensure_one()
        with self.env.cr.savepoint():
            case = self.case_id
            case._require_role(manager=True)
            case._review_lock()
            self.check_access('write')
            self.invalidate_recordset()
            if not reason.strip() or self.status != ('unverified' if reject else 'verified'):
                raise ValidationError(_('Provide a reason and select an eligible financial event.'))
            self._update_history({'status': 'rejected' if reject else 'reversed', 'reversal_reason': reason, 'reversed_by': self.env.uid, 'reversed_at': fields.Datetime.now()})
            case._reset_settlement(reason)
            case._event('financial_rejected' if reject else 'financial_reversed', new=self.name, reason=reason)
            return True

    def action_reverse(self):
        return self.case_id._phase4_wizard('reverse', event=self)

    def action_reject(self):
        return self.case_id._phase4_wizard('reject', event=self)

    def action_verify(self):
        return self.case_id._phase4_wizard('verify_financial', event=self)
