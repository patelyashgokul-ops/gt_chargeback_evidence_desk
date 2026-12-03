"""Case projections and controlled Phase 4 boundaries."""
from datetime import timedelta
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from .external import OUTCOMES

OWNED = {'pack_ids', 'submission_ids', 'outcome_ids', 'financial_event_ids', 'settlement_ids', 'closed_at',
    'amendment_authorization', 'principal_complete', 'fees_complete', 'settlement_verified', 'settlement_explanation',
    'settlement_by', 'settlement_at', 'totals_acknowledged'}


class Case(models.Model):
    _inherit = 'gt.chargeback.case'

    pack_ids = fields.One2many('gt.chargeback.pack', 'case_id', readonly=True)
    submission_ids = fields.One2many('gt.chargeback.submission', 'case_id', readonly=True)
    outcome_ids = fields.One2many('gt.chargeback.outcome', 'case_id', readonly=True)
    financial_event_ids = fields.One2many('gt.chargeback.financial.event', 'case_id', readonly=True)
    settlement_ids = fields.One2many('gt.chargeback.settlement', 'case_id', readonly=True)
    closed_at = fields.Datetime(readonly=True)
    amendment_authorization = fields.Text(readonly=True)
    principal_complete = fields.Boolean(readonly=True, help='Manager explicitly verified principal completeness, including zero where applicable.')
    fees_complete = fields.Boolean(readonly=True, help='Manager explicitly verified fee treatment, including no fee charged.')
    settlement_verified = fields.Boolean(readonly=True, index=True)
    settlement_explanation = fields.Text(readonly=True)
    settlement_by = fields.Many2one('res.users', readonly=True)
    settlement_at = fields.Datetime(readonly=True)
    totals_acknowledged = fields.Boolean(readonly=True)
    current_package_id = fields.Many2one('gt.chargeback.pack', compute='_compute_external')
    current_package_version = fields.Integer(compute='_compute_external')
    final_outcome = fields.Selection(OUTCOMES, compute='_compute_final_outcome', search='_search_final_outcome', store=True, index=True)
    submission_status = fields.Selection([('none', 'No recorded submission'), ('recorded', 'External action recorded')], compute='_compute_external')
    latest_submission_at = fields.Datetime(compute='_compute_external')
    original_submission_at = fields.Datetime(compute='_compute_external')
    deadline_compliance = fields.Char(compute='_compute_external')
    principal_debited = fields.Monetary(compute='_compute_financial')
    principal_returned = fields.Monetary(compute='_compute_financial')
    net_fees = fields.Monetary(compute='_compute_financial')
    net_principal_impact = fields.Monetary(compute='_compute_financial')
    net_cash_impact = fields.Monetary(compute='_compute_financial')
    final_realized_loss = fields.Monetary(compute='_compute_financial')
    recovery_percentage = fields.Float(compute='_compute_financial')
    recovery_available = fields.Boolean(compute='_compute_financial')
    principal_debit_known = fields.Boolean(compute='_compute_financial')
    principal_return_known = fields.Boolean(compute='_compute_financial')
    fees_known = fields.Boolean(compute='_compute_financial')
    financial_warning = fields.Text(compute='_compute_financial')
    settlement_status = fields.Selection([(v, v.replace('_', ' ').title()) for v in ('unknown', 'pending', 'partially_verified', 'verified')], compute='_compute_settlement_status', store=True, index=True)

    @api.model_create_multi
    def create(self, vals_list):
        if any(OWNED.intersection(vals) for vals in vals_list):
            raise AccessError(_('External history and settlement are controlled by business actions.'))
        clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_') or k[8:] not in OWNED})
        return super(Case, clean).create(vals_list)

    def write(self, vals):
        if {'provider_id', 'external_dispute_id'}.intersection(vals):
            for case in self:
                case._review_lock()
                if (case.submission_ids or case.outcome_ids or case.financial_event_ids or case.settlement_ids) and any(
                    (case[field].id if field == 'provider_id' else case[field]) != value
                    for field, value in vals.items() if field in ('provider_id', 'external_dispute_id')):
                    raise ValidationError(_('Provider and dispute identity cannot be reassigned after external or financial history exists. Preserve this history and create the correct case separately.'))
        if OWNED.intersection(vals):
            raise AccessError(_('External history and settlement are controlled by business actions.'))
        return super().write(vals)

    @api.depends('pack_ids.current', 'pack_ids.version', 'submission_ids.current', 'submission_ids.actual_at',
        'outcome_ids.current', 'outcome_ids.outcome_type')
    def _compute_external(self):
        for c in self:
            c.current_package_id = c.pack_ids.filtered('current')[:1]
            c.current_package_version = c.current_package_id.version
            current = c.submission_ids.filtered('current').sorted('actual_at')
            c.submission_status = 'recorded' if current else 'none'
            c.original_submission_at = current[:1].actual_at
            c.latest_submission_at = current[-1:].actual_at
            c.deadline_compliance = current[-1:].compliance

    @api.depends('outcome_ids.current', 'outcome_ids.outcome_type')
    def _compute_final_outcome(self):
        for c in self:
            c.final_outcome = c.outcome_ids.filtered('current')[:1].outcome_type

    def _search_final_outcome(self, operator, value):
        records = self.env['gt.chargeback.outcome'].search([('current', '=', True), ('outcome_type', operator, value)])
        return [('id', 'in', records.case_id.ids)]

    @api.depends('financial_event_ids.status', 'financial_event_ids.dispute_amount', 'settlement_verified',
        'principal_complete', 'fees_complete', 'outcome_ids.current')
    def _compute_financial(self):
        for c in self:
            events = c.financial_event_ids.filtered(lambda e: e.status == 'verified' and e.conversion_status != 'unavailable')
            totals = c._verified_financial_components()
            c.principal_debited = totals['principal_debited']
            c.principal_returned = totals['principal_returned']
            c.net_fees = totals['net_fees']
            c.net_principal_impact = c.currency_id.round(c.principal_debited - c.principal_returned)
            c.net_cash_impact = c.currency_id.round(c.net_principal_impact + c.net_fees)
            c.principal_debit_known = c.principal_complete or bool(events.filtered(lambda e: e.event_type in ('principal_debit', 'principal_increase')))
            c.principal_return_known = c.principal_complete or bool(events.filtered(lambda e: e.event_type in ('principal_return', 'principal_decrease')))
            c.fees_known = c.fees_complete or bool(events.filtered(lambda e: e.event_type.startswith('fee_')))
            c.recovery_available = c.principal_debit_known and c.principal_return_known and c.principal_debited > 0
            c.recovery_percentage = c.principal_returned / c.principal_debited * 100 if c.recovery_available else 0
            c.final_realized_loss = c.net_cash_impact if c.settlement_verified else 0
            unusual = c.currency_id.compare_amounts(c.principal_returned, c.principal_debited) > 0 or c.net_fees < 0 or c.principal_debited > c.disputed_amount
            c.financial_warning = ('Unusual financial totals require manager review. ' if unusual else '') + (
                '' if c.settlement_verified else 'Operational recorded cash impact only. Settlement incomplete; missing amounts remain unknown. No final realized loss is available.')

    @api.depends('settlement_verified', 'financial_event_ids.status', 'financial_event_ids.conversion_status', 'outcome_ids')
    def _compute_settlement_status(self):
        for c in self:
            verified = c.financial_event_ids.filtered(lambda e: e.status == 'verified' and e.conversion_status != 'unavailable')
            c.settlement_status = 'verified' if c.settlement_verified else 'partially_verified' if verified else 'pending' if c.financial_event_ids or c.outcome_ids else 'unknown'

    def _verified_financial_components(self, company_currency=False):
        """One authoritative movement formula for both verified currency bases."""
        self.ensure_one()
        events = self.financial_event_ids.filtered(lambda e: e.status == 'verified' and e.conversion_status != 'unavailable')
        amount = 'company_amount' if company_currency else 'dispute_amount'
        currency = self.company_currency_id if company_currency else self.currency_id
        sums = {key: sum(events.filtered(lambda e: e.event_type == key).mapped(amount)) for key in (
            'principal_debit', 'principal_return', 'fee_charge', 'fee_refund', 'principal_increase', 'principal_decrease', 'fee_increase', 'fee_decrease')}
        debit = currency.round(sums['principal_debit'] + sums['principal_increase'])
        returned = currency.round(sums['principal_return'] + sums['principal_decrease'])
        fees = currency.round(sums['fee_charge'] - sums['fee_refund'] + sums['fee_increase'] - sums['fee_decrease'])
        return {'principal_debited': debit, 'principal_returned': returned, 'net_fees': fees,
                'net_cash_impact': currency.round(debit - returned + fees)}

    def _sync_financial_followup(self):
        self.ensure_one()
        kind = self.env.ref('gt_chargeback_evidence_desk.activity_financial')
        activities = self.activity_ids.filtered(lambda a: a.activity_type_id == kind)
        if self.settlement_verified:
            activities.action_feedback(feedback=_('Operational settlement verified.'))
        elif self.state == 'closed' and not activities and self._policy().reminders_enabled and self._policy().financial_followup:
            policy = self._policy()
            user = self._reminder_recipient(policy, 'financial')
            if user:
                self.activity_schedule(activity_type_id=kind.id, user_id=user.id, summary='Verify provider principal and fee settlement',
                    date_deadline=self.financial_followup_date or fields.Date.context_today(self) + timedelta(days=policy.financial_interval_days))

    def _reset_settlement(self, reason):
        self.ensure_one()
        if self.settlement_verified:
            self._event('settlement_invalidated', reason=reason)
        self._workflow_write({'settlement_verified': False, 'principal_complete': False, 'fees_complete': False,
            'totals_acknowledged': False})
        self._sync_financial_followup()

    def _confirm_settlement(self, principal, fees, reason, acknowledged=False):
        self.ensure_one()
        with self.env.cr.savepoint():
            self._require_role(manager=True)
            self._review_lock()
            if not principal or not fees or not reason.strip():
                raise ValidationError(_('Explicitly verify complete principal and fee treatment and explain the settlement, including any verified zero.'))
            if self.financial_event_ids.filtered(lambda e: e.status == 'unverified' or (e.status == 'verified' and e.conversion_status == 'unavailable')):
                raise ValidationError(_('Resolve all unverified events and conversions before confirming settlement.'))
            self.financial_event_ids._verify_confirmation()
            unusual = self.principal_returned > self.principal_debited or self.net_fees < 0 or self.principal_debited > self.disputed_amount
            if unusual and not acknowledged:
                raise ValidationError(_('Acknowledge and explain unusual financial totals.'))
            if self.settlement_verified:
                raise ValidationError(_('Settlement is already confirmed. Record a correction or new financial event first.'))
            self.env['gt.chargeback.settlement']._insert_history({'name': '%s/SET/%03d' % (self.name, len(self.settlement_ids) + 1),
                'case_id': self.id, 'provider_id': self.provider_id.id, 'external_dispute_id': self.external_dispute_id, 'recorded_by': self.env.uid,
                'recorded_at': fields.Datetime.now(), 'explanation': reason, 'principal_debited': self.principal_debited,
                'principal_returned': self.principal_returned, 'net_fees': self.net_fees, 'net_cash_impact': self.net_cash_impact,
                'events': {'ids': self.financial_event_ids.filtered(lambda e: e.status == 'verified').ids}, 'unusual_acknowledged': acknowledged})
            self._workflow_write({'settlement_verified': True, 'principal_complete': True, 'fees_complete': True,
                'settlement_explanation': reason, 'settlement_by': self.env.uid, 'settlement_at': fields.Datetime.now(),
                'totals_acknowledged': acknowledged})
            self._sync_financial_followup()
            self._event('settlement_confirmed', reason=reason)
            return True

    def _reopen_approval(self, reason, confirmed):
        with self.env.cr.savepoint():
            self._require_role(manager=True)
            self._review_lock()
            if self.state == 'submitted':
                raise ValidationError(_('Authorize a provider-permitted additional evidence amendment first.'))
            if self.state in ('pack_ready', 'submitted'):
                self._workflow_write({'state': 'approved'})
            result = super()._reopen_approval(reason, confirmed)
            for pack in self.pack_ids.filtered('current'):
                pack._update_history({'status': 'invalidated', 'current': False, 'invalidation_reason': reason,
                    'invalidated_by': self.env.uid, 'invalidated_at': fields.Datetime.now()})
                self._event('pack_invalidated', new=pack.name, reason=reason)
            return result

    def _authorize_amendment(self, reason, permitted):
        with self.env.cr.savepoint():
            self._require_role(manager=True)
            self._review_lock()
            if self.state != 'submitted' or not reason.strip() or not permitted:
                raise ValidationError(_('A submitted case, factual reason and explicit provider permission are required.'))
            self._workflow_write({'amendment_authorization': reason, 'state': 'pack_ready'})
            self._event('amendment_authorized', reason=reason)
            return self._reopen_approval(reason, True)

    def action_financial_followup(self):
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.chargeback.case', 'view_mode': 'list,form',
            'domain': [('settlement_verified', '=', False), ('state', '=', 'closed')]}

    def _phase4_wizard(self, operation, event=None):
        self.ensure_one()
        self._require_role(manager=operation in ('outcome', 'verify_financial', 'reverse', 'reject', 'settlement', 'settlement_reopen', 'amendment'))
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.chargeback.operation.wizard', 'view_mode': 'form',
            'target': 'new', 'context': {'default_case_id': self.id, 'default_operation': operation, 'default_submission_type': 'accept' if self.response_decision == 'accept' else 'contest',
                'default_package_id': self.current_package_id.id, 'default_currency_id': self.currency_id.id, 'default_event_id': event.id if event else False}}

    def action_generate_pack(self):
        return self._phase4_wizard('pack')

    def action_record_submission(self):
        return self._phase4_wizard('submission')

    def action_record_outcome(self):
        return self._phase4_wizard('outcome')

    def action_add_financial(self):
        return self._phase4_wizard('financial')

    def action_correct_settlement(self):
        return self._phase4_wizard('settlement_reopen')

    def _correct_settlement(self, reason):
        with self.env.cr.savepoint():
            self._require_role(manager=True)
            self._review_lock()
            if not self.settlement_verified or not reason.strip():
                raise ValidationError(_('Select a verified settlement and explain the required correction.'))
            self._reset_settlement(reason)
            self._event('settlement_corrected', reason=reason)
        return True

    def action_settlement(self):
        return self._phase4_wizard('settlement')

    def action_amendment(self):
        return self._phase4_wizard('amendment')

    def action_download_pdf(self):
        return self.current_package_id.action_download_pdf()

    def action_download_zip(self):
        return self.current_package_id.action_download_zip()

    def action_verify_pack(self):
        return self.current_package_id.action_verify_integrity()

    def action_provider_portal(self):
        self.ensure_one()
        self._require_role()
        self.check_access('read')
        self.provider_id._validate_profile()
        if not self.provider_id.portal_url:
            raise ValidationError(_('Configure the provider HTTPS portal first.'))
        from urllib.parse import urlsplit
        url = urlsplit(self.provider_id.portal_url)
        if url.query or url.fragment:
            raise ValidationError(_('Configure a plain HTTPS provider portal URL without query parameters or fragments.'))
        return {'type': 'ir.actions.act_url', 'url': self.provider_id.portal_url, 'target': 'new'}


class Settlement(models.Model):
    _name = 'gt.chargeback.settlement'
    _inherit = 'gt.chargeback.external.history'
    _description = 'Immutable operational settlement verification history'

    currency_id = fields.Many2one(related='case_id.currency_id')
    principal_debited = fields.Monetary()
    principal_returned = fields.Monetary()
    net_fees = fields.Monetary()
    net_cash_impact = fields.Monetary()
    events = fields.Json(required=True)
    unusual_acknowledged = fields.Boolean()


class Policy(models.Model):
    _inherit = 'gt.chargeback.policy'

    zip_limit_mb = fields.Integer(default=60, required=True)
    pdf_limit_mb = fields.Integer(default=10, required=True)
    pdf_business_note = fields.Text(string='Approved PDF business note', help='Captured at approval; renew approval to apply a changed note to a package.')
    external_index_note = fields.Text(default='Approved evidence documents and factual source references are listed below.', help='Captured at approval; the required evidence index cannot be disabled.')
    export_filename_prefix = fields.Char(default='Chargeback', required=True)
    financial_verification_policy = fields.Text(default='Verify provider cash movements, principal completeness and fee treatment independently. Informational exchange rates do not establish provider settlement values.')
    settlement_user_id = fields.Many2one('res.users', string='Settlement follow-up responsible')

    @api.constrains('settlement_user_id', 'company_id')
    def _check_settlement_user(self):
        from .configuration import authorized_assignee
        for p in self:
            if p.settlement_user_id and not authorized_assignee(self.env, p.settlement_user_id, p.company_id):
                raise ValidationError(_('Settlement responsible must be an authorized chargeback user in this company.'))

    @api.constrains('pdf_business_note', 'external_index_note')
    def _check_export_notes(self):
        for p in self:
            if len(p.pdf_business_note or '') > 2000 or len(p.external_index_note or '') > 2000:
                raise ValidationError(_('External report and index notes are limited to 2,000 characters each.'))

    @api.constrains('export_filename_prefix')
    def _check_export_prefix(self):
        import re
        for p in self:
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', p.export_filename_prefix or ''):
                raise ValidationError(_('Filename prefix must contain 1-32 letters, digits, hyphens or underscores.'))

    @api.constrains('zip_limit_mb', 'pdf_limit_mb')
    def _check_pack_limits(self):
        for p in self:
            if not 1 <= p.pdf_limit_mb <= 25 or not p.pdf_limit_mb <= p.zip_limit_mb <= 120:
                raise ValidationError(_('PDF limit must be 1–25 MB; ZIP must be at least the PDF limit and at most 120 MB.'))


class Provider(models.Model):
    _inherit = 'gt.chargeback.provider'

    submission_instructions = fields.Text(help='Manually maintained; never synchronized with the provider.')
    accepted_formats = fields.Char()
    document_limit_mb = fields.Integer()
    evidence_count_guidance = fields.Integer()
    additional_evidence_policy = fields.Text()
