"""Internal-only, transactional reminder ledger and bounded fair scheduler."""
import logging
from datetime import datetime, timedelta
from markupsafe import Markup

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from .configuration import authorized_assignee
from .review import eligible, digest

_logger = logging.getLogger(__name__)
MODULE = 'gt_chargeback_evidence_desk.'


class Policy(models.Model):
    _inherit = 'gt.chargeback.policy'

    reminders_enabled = fields.Boolean(default=True)
    reminder_hours = fields.Char(default='168,72,24,4', required=True)
    escalation_enabled = fields.Boolean(default=True)
    escalation_user_id = fields.Many2one('res.users', string='Escalation manager')
    recurring_escalation = fields.Boolean(default=False)
    escalation_interval = fields.Integer(default=24, required=True)
    missing_followup = fields.Boolean(default=True)
    submission_followup = fields.Boolean(default=True)
    submission_interval_days = fields.Integer(default=7, required=True)
    financial_followup = fields.Boolean(default=True)
    financial_interval_days = fields.Integer(default=7, required=True)

    def _offsets(self):
        self.ensure_one()
        try:
            values = [int(v.strip()) for v in self.reminder_hours.split(',')]
        except (AttributeError, ValueError):
            raise ValidationError(_('Reminder offsets must be distinct whole hours.'))
        if not values or len(values) > 12 or len(set(values)) != len(values) or any(not 1 <= h <= 8760 for h in values):
            raise ValidationError(_('Use up to 12 distinct reminder offsets between 1 and 8760 hours.'))
        return sorted(values)

    @api.constrains('reminder_hours', 'escalation_interval', 'submission_interval_days', 'financial_interval_days', 'escalation_user_id', 'company_id')
    def _validate_reminders(self):
        for p in self:
            p._offsets()
            if not 24 <= p.escalation_interval <= 720 or any(not 1 <= n <= 365 for n in (p.submission_interval_days, p.financial_interval_days)):
                raise ValidationError(_('Escalation interval must be 24–720 hours; follow-up intervals 1–365 days.'))
            u = p.escalation_user_id
            if u and (not authorized_assignee(self.env, u, p.company_id) or not u.sudo().has_group(MODULE + 'group_manager')):
                raise ValidationError(_('Choose an active chargeback manager authorized for this company.'))


class Reminder(models.Model):
    _name = 'gt.chargeback.reminder'
    _inherit = 'gt.chargeback.review.history'
    _description = 'Protected internal reminder history'
    _order = 'id desc'

    case_id = fields.Many2one('gt.chargeback.case', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    key = fields.Char(required=True)
    revision = fields.Char(required=True)
    kind = fields.Char(required=True)
    threshold = fields.Char(required=True)
    deadline = fields.Datetime()
    user_id = fields.Many2one('res.users', ondelete='restrict')
    activity_id = fields.Many2one('mail.activity', ondelete='set null')
    recorded_at = fields.Datetime(required=True)
    recipient_history = fields.Json(default=list, readonly=True)
    status = fields.Selection([('active', 'Activity created'), ('superseded', 'Superseded'), ('resolved', 'Resolved'), ('unassigned', 'Assignment required')], required=True)
    _dedup = models.Constraint('UNIQUE(case_id, key)', 'This reminder has already been processed.')


class Case(models.Model):
    _inherit = 'gt.chargeback.case'

    reminder_checked_at = fields.Datetime(default=lambda s: datetime(1970, 1, 1), readonly=True, copy=False, index=True)
    financial_followup_date = fields.Date(help='Internal follow-up date, not a provider payment promise.')
    reminder_ids = fields.One2many('gt.chargeback.reminder', 'case_id', readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        if any({'reminder_checked_at', 'reminder_ids'} & set(v) for v in vals_list):
            raise AccessError(_('Reminder processing metadata is managed internally.'))
        clean = self.with_context({k: v for k, v in self.env.context.items() if k not in ('default_reminder_checked_at', 'default_reminder_ids')})
        return super(Case, clean).create(vals_list)

    def write(self, vals):
        if {'reminder_checked_at', 'reminder_ids'} & set(vals):
            raise AccessError(_('Reminder history is managed internally.'))
        if 'financial_followup_date' in vals:
            self._require_role(manager=True)
            if set(vals) == {'financial_followup_date'}:
                self.check_access('write')
                return self._workflow_write(vals)
        result = super().write(vals)
        if {'response_deadline', 'deadline_verified', 'deadline_source', 'source_timezone'} & set(vals):
            self._retire_response_reminders()
        return result

    def _reminder_revision(self):
        self.ensure_one()
        # Timeline IDs distinguish A -> B -> A deadline revisions and amendments.
        changes = self.timeline_ids.filtered(lambda e: e.event_type in ('deadline_entered', 'deadline_changed', 'deadline_revised', 'amendment_authorized'))
        return digest({'deadline': self._deadline_snapshot(), 'amendment': self.amendment_authorization or '',
                       'event': max(changes.ids, default=0)})

    def _retire_reminders(self, records, status):
        self.check_access('read')
        for record in records.filtered(lambda r: r.status in ('active', 'unassigned')):
            if record.case_id not in self:
                raise AccessError(_('Reminder must belong to the authorized case.'))
            if record.activity_id:
                record.activity_id.sudo().action_feedback(feedback=_('Chargeback follow-up superseded or resolved.'))
            # Controlled elevation updates only these already-authorized ledger
            # rows when an agent revises a deadline or completes preparation.
            record.sudo()._update_history({'status': status})
            record.case_id._event('reminder_superseded', new=record.kind + ':' + record.threshold)

    def _retire_response_reminders(self):
        for c in self:
            c._retire_reminders(c.reminder_ids.filtered(lambda r: r.kind != 'financial' and not (r.kind == 'outcome' and c.state == 'submitted')), 'superseded')

    def _workflow_write(self, vals):
        result = super()._workflow_write(vals)
        if vals.get('state') in ('submitted', 'closed', 'cancelled'):
            self._retire_response_reminders()
        if vals.get('settlement_verified'):
            for c in self:
                c._retire_reminders(c.reminder_ids.filtered(lambda r: r.kind == 'financial'), 'resolved')
        return result

    def _reminder_recipient(self, policy, kind, urgent=False):
        self.ensure_one()
        manager = kind == 'exception' or (urgent and policy.escalation_enabled and policy.escalation_user_id)
        preferred = (policy.escalation_user_id if manager else
                     (policy.settlement_user_id or self.user_id) if kind == 'financial' else
                     self.reviewer_id if self.state == 'ready_for_review' else self.user_id)
        for user in (preferred, policy.escalation_user_id, policy.default_user_id):
            if not user or not authorized_assignee(self.env, user, self.company_id):
                continue
            if manager and not user.sudo().has_group(MODULE + 'group_manager'):
                continue
            if self.state == 'ready_for_review' and not manager and not eligible(self, user):
                continue
            if self.with_user(user).with_context(allowed_company_ids=[self.company_id.id]).has_access('read'):
                return user
        return self.env['res.users']

    def _remind(self, policy, now, revision, kind, threshold, activity_xmlid, summary, urgent=False):
        self.ensure_one()
        key = digest([revision, kind, threshold])
        history = self.env['gt.chargeback.reminder']
        previous = history.search([('case_id', '=', self.id), ('key', '=', key)], limit=1)
        user = self._reminder_recipient(policy, kind, urgent)
        if previous and previous.user_id == user and not (previous.status == 'unassigned' and user):
            return
        # One outstanding activity per kind. History preserves previous thresholds.
        self._retire_reminders(self.reminder_ids.filtered(lambda r: r.kind == kind), 'superseded')
        activity = self.env['mail.activity']
        if user:
            kind_id = self.env.ref(MODULE + activity_xmlid).id
            # Reuse the Phase 4 settlement follow-up rather than duplicating it.
            activity = self.activity_ids.filtered(lambda a: a.activity_type_id.id == kind_id and a.user_id == user)[:1] if kind == 'financial' else activity
            if activity:
                activity.write({'date_deadline': fields.Date.context_today(self), 'summary': summary})
            if not activity:
                activity = self.activity_schedule(activity_type_id=kind_id,
                    user_id=user.id, summary=summary,
                    date_deadline=fields.Date.context_today(self),
                    note=Markup('<p>%s</p><p>%s</p>') % (self.name, _('Actual provider deadline (UTC): %s. Activity date is internal follow-up only.', self.response_deadline or 'Unknown')))
        values = {'user_id': user.id or False, 'activity_id': activity.id or False,
                  'recorded_at': now, 'status': 'active' if user else 'unassigned',
                  'recipient_history': (previous.recipient_history or [] if previous else []) + [
                      {'user_id': user.id or False, 'at': fields.Datetime.to_string(now)}]}
        if previous:
            previous._update_history(values)
            self._event('reminder_reassigned', new=kind + ':' + threshold)
        else:
            history._insert_history(dict(values, case_id=self.id, key=key, revision=revision, kind=kind,
                threshold=threshold, deadline=self.response_deadline))
            self._event('reminder_created', new=kind + ':' + threshold,
                        reason='Internal automation; no external provider action or financial transaction.')

    def _process_reminders(self, now):
        self.ensure_one()
        self._review_lock()
        policy = self._policy()
        if not policy.reminders_enabled:
            self._retire_reminders(self.reminder_ids, 'superseded')
            return
        revision = self._reminder_revision()
        self._retire_reminders(self.reminder_ids.filtered(lambda r: r.kind != 'financial' and r.revision != revision), 'superseded')
        pending = self.state in ('draft', 'collecting', 'ready_for_review', 'approved', 'pack_ready')
        if pending:
            hours = (self.response_deadline - now).total_seconds()/3600 if self.response_deadline else None
            if hours is None or not self.deadline_verified:
                self._remind(policy, now, revision, 'verification', 'verify', 'activity_deadline_verify', 'Verify actual provider response deadline')
            else:
                thresholds = [h for h in policy._offsets() if hours <= h]
                if hours < 0:
                    threshold = 'overdue'
                    if policy.recurring_escalation:
                        threshold += ':' + str(int(-hours // policy.escalation_interval))
                else:
                    threshold = str(min(thresholds)) if thresholds else None
                if threshold:
                    self._remind(policy, now, revision, 'deadline', threshold, 'activity_deadline',
                        'Overdue provider response — act internally' if hours < 0 else 'Provider response deadline approaching', hours < 0)
                if hours <= policy.due_soon_hours:
                    missing = self.env['gt.chargeback.dashboard']._missing(self)
                    if policy.missing_followup and missing:
                        condition = digest([self.checklist_revision, missing.ids, self.evidence_ids.ids,
                                            self.evidence_ids.mapped('verification_status')])
                        self._remind(policy, now, revision, 'missing', condition, 'activity_missing', _('Resolve %s missing mandatory requirements', len(missing)))
                    else:
                        self._retire_reminders(self.reminder_ids.filtered(lambda r: r.kind == 'missing'), 'resolved')
                    if self.pending_exception_count:
                        self._remind(policy, now, revision, 'exception', 'exception', 'activity_review', 'Manager decision required for mandatory exceptions')
                    if policy.submission_followup and self.current_approval_id.status == 'current' and not self.known_source_discrepancy:
                        self._remind(policy, now, revision, 'submission', 'ready', 'activity_submission', 'Verify current package and record actual external response')
        else:
            self._retire_response_reminders()
        if self.state == 'submitted' and policy.submission_followup and self.latest_submission_at and now >= self.latest_submission_at + timedelta(days=policy.submission_interval_days):
            self._remind(policy, now, revision, 'outcome', 'outcome', 'activity_submission', 'Internal follow-up: provider outcome pending')
        if policy.financial_followup and not self.settlement_verified and (self.outcome_ids or self.financial_event_ids):
            milestone = max(self.outcome_ids.mapped('recorded_at') + self.financial_event_ids.mapped('recorded_at'))
            due = self.financial_followup_date or (milestone + timedelta(days=policy.financial_interval_days)).date()
            if fields.Date.context_today(self, now) >= due:
                self._remind(policy, now, digest([str(due), self.financial_event_ids.ids, self.outcome_ids.ids]), 'financial', 'financial',
                    'activity_financial', 'Verify unresolved provider principal, fees and settlement')
        else:
            self._retire_reminders(self.reminder_ids.filtered(lambda r: r.kind == 'financial'), 'resolved')

    @api.model
    def _cron_chargeback_reminders(self):
        """Private RPC boundary. Batch fairness uses attempt time, including failures."""
        if not self.env.su and not self.env.user.has_group(MODULE + 'group_manager'):
            raise AccessError(_('Chargeback manager access required.'))
        now = fields.Datetime.now()
        # The scheduled superuser service may process all companies; manual
        # manager calls remain confined to enabled companies and record rules.
        companies = self.env['res.company'].search([]) if self.env.su else self.env.companies
        service = self.with_context(allowed_company_ids=companies.ids)
        domain = [('company_id', 'in', companies.ids), '|', '|',
                  ('state', 'not in', ['closed', 'cancelled']),
                  '&', ('settlement_verified', '=', False), '|',
                  ('outcome_ids', '!=', False), ('financial_event_ids', '!=', False),
                  ('reminder_ids', 'any', [('status', 'in', ['active', 'unassigned'])])]
        scheduled = bool(self.env.context.get('cron_id'))
        if scheduled:
            # Exclude this run's attempts while Odoo invokes subsequent batches.
            # Failed cases become retryable on the next normal 30-minute cycle.
            domain.append(('reminder_checked_at', '<=', now - timedelta(minutes=30)))
        records = service.search(domain, order='reminder_checked_at, id', limit=100)
        for c in records:
            try:
                with self.env.cr.savepoint():
                    c._process_reminders(now)
            except Exception as exc:
                _logger.warning('Chargeback reminder case id %s failed (%s); retry retained', c.id, type(exc).__name__)
            # Attempt cursor is operational metadata, never a success marker.
            c._workflow_write({'reminder_checked_at': now})
        if scheduled:
            self.env['ir.cron']._commit_progress(len(records), remaining=service.search_count(domain))
        return len(records)
