import math
import json
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain

from .configuration import authorized_assignee


STATES = [('draft', 'Draft'), ('collecting', 'Collecting'), ('ready_for_review', 'Ready for review'),
          ('approved', 'Approved'), ('pack_ready', 'Pack ready'), ('submitted', 'Submitted'),
          ('closed', 'Closed'), ('cancelled', 'Cancelled')]


class Case(models.Model):
    _name = 'gt.chargeback.case'
    _description = 'Chargeback case'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True
    _order = 'received_at desc, id desc'
    _mail_post_access = 'write'

    name = fields.Char(required=True, readonly=True, copy=False, default='/')
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    provider_id = fields.Many2one('gt.chargeback.provider', required=True, check_company=True, ondelete='restrict', index=True)
    external_dispute_id = fields.Char(copy=False, help='Original identifier retained exactly as entered. Uniqueness ignores surrounding whitespace only.')
    normalized_dispute_id = fields.Char(compute='_compute_identifier', store=True, copy=False, index=True)
    transaction_reference = fields.Char()
    external_reason_code = fields.Char()
    reason_id = fields.Many2one('gt.chargeback.reason', check_company=True, ondelete='restrict', index=True)
    partner_id = fields.Many2one('res.partner', string='Customer', check_company=True, ondelete='restrict')
    user_id = fields.Many2one('res.users', string='Responsible user', required=True, default=lambda s: s.env.user, index=True)
    received_at = fields.Datetime(required=True, default=fields.Datetime.now)
    transaction_at = fields.Datetime()
    notes = fields.Text(help='Never enter card numbers, authentication secrets or provider credentials.')
    currency_id = fields.Many2one('res.currency', required=True, default=lambda s: s.env.company.currency_id)
    company_currency_id = fields.Many2one(related='company_id.currency_id', string='Company currency')
    disputed_amount = fields.Monetary(required=True)
    original_amount_verified = fields.Boolean(string='Original amount verified', default=False)
    original_amount = fields.Monetary(currency_field='original_currency_id')
    original_currency_id = fields.Many2one('res.currency')
    conversion_date = fields.Date(string='Explicit currency conversion date')
    company_amount = fields.Monetary(compute='_compute_company_amount', currency_field='company_currency_id')
    conversion_status = fields.Selection([('available', 'Available'), ('unavailable', 'Unavailable')], compute='_compute_company_amount')
    response_deadline = fields.Datetime(tracking=True)
    deadline_source = fields.Char()
    deadline_verified = fields.Boolean(default=False)
    source_timezone = fields.Char(default='UTC')
    deadline_revision_reason = fields.Text(string='Reason for deadline revision')
    remaining_hours = fields.Float(compute='_compute_deadline', string='Remaining hours')
    deadline_status = fields.Selection([('unknown', 'Unknown deadline'), ('unverified', 'Unverified deadline'), ('upcoming', 'Upcoming'),
        ('due_soon', 'Due soon'), ('overdue', 'Overdue'), ('completed', 'No outstanding response')],
        compute='_compute_deadline', search='_search_deadline_status')
    overdue = fields.Boolean(compute='_compute_deadline', search='_search_overdue')
    state = fields.Selection(STATES, required=True, default='draft', readonly=True, copy=False, tracking=True, index=True)
    response_decision = fields.Selection([('undecided', 'Undecided'), ('contest', 'Contest dispute'), ('accept', 'Accept dispute')], required=True, default='undecided')
    cancellation_reason = fields.Text()
    active = fields.Boolean(default=True)
    timeline_ids = fields.One2many('gt.chargeback.timeline', 'case_id', readonly=True)
    _external_unique = models.Constraint('UNIQUE(company_id, provider_id, normalized_dispute_id)', 'This provider dispute already exists in this company.')
    _number_unique = models.Constraint('UNIQUE(company_id, name)', 'Case numbers must be unique within a company.')
    _positive_amount = models.Constraint('CHECK(disputed_amount > 0)', 'The disputed amount must be positive.')

    @api.depends('external_dispute_id')
    def _compute_identifier(self):
        for rec in self:
            rec.normalized_dispute_id = (rec.external_dispute_id or '').strip() or False

    @api.depends('disputed_amount', 'currency_id', 'company_id', 'conversion_date')
    def _compute_company_amount(self):
        for rec in self:
            rec.company_amount = 0
            rec.conversion_status = 'unavailable'
            if not rec.conversion_date or not rec.currency_id:
                continue
            currencies = rec.currency_id | rec.company_currency_id
            if rec.currency_id != rec.company_currency_id:
                # Odoo can fall back to future rates or 1.0: require genuine
                # rates dated on/before the explicit conversion date first.
                rates = self.env['res.currency.rate'].sudo()
                if any(not rates.search_count([('currency_id', '=', cur.id),
                        ('company_id', 'in', [False, rec.company_id.root_id.id]),
                        ('name', '<=', rec.conversion_date), ('rate', '>', 0)]) for cur in currencies):
                    continue
            rec.company_amount = rec.currency_id._convert(rec.disputed_amount, rec.company_currency_id, rec.company_id, rec.conversion_date)
            rec.conversion_status = 'available'

    def _deadline_values(self, now, warning_hours=None):
        self.ensure_one()
        if self.state in ('submitted', 'closed', 'cancelled'):
            return 'completed', 0.0
        if not self.response_deadline:
            return 'unknown', 0.0
        hours = (self.response_deadline - now).total_seconds() / 3600
        if not self.deadline_verified:
            return 'unverified', hours
        if warning_hours is None:
            policy = self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_id.id)], limit=1)
            warning_hours = policy.due_soon_hours or 48
        warning = warning_hours
        return ('overdue' if hours < 0 else 'due_soon' if hours <= warning else 'upcoming'), hours

    @api.depends('response_deadline', 'deadline_verified', 'state', 'company_id')
    def _compute_deadline(self):
        now = fields.Datetime.now()
        # Keep the lookup local to this compute and under the requesting user's
        # record rules. Each company retains its own threshold without an
        # additional policy query per case.
        policies = self.env['gt.chargeback.policy'].search([('company_id', 'in', self.company_id.ids)])
        warnings = {p.company_id.id: p.due_soon_hours or 48 for p in policies}
        for rec in self:
            rec.deadline_status, rec.remaining_hours = rec._deadline_values(now, warnings.get(rec.company_id.id, 48))
            rec.overdue = rec.deadline_status == 'overdue'

    def _search_deadline_status(self, operator, value):
        if operator not in ('=', '!=', 'in', 'not in'):
            raise ValidationError(_('Unsupported deadline search operator.'))
        values = [value] if operator in ('=', '!=') else value
        now = fields.Datetime.now()
        pending = Domain('state', 'not in', ['submitted', 'closed', 'cancelled'])
        known = Domain('response_deadline', '!=', False)
        verified = Domain('deadline_verified', '=', True)
        domains = {'unknown': pending & ~known,
                   'unverified': pending & known & ~verified,
                   'completed': ~pending,
                   'overdue': pending & known & verified & Domain('response_deadline', '<', now)}
        soon, upcoming = [], []
        for company in self.env.companies:
            policy = self.env['gt.chargeback.policy'].search([('company_id', '=', company.id)], limit=1)
            threshold = now + timedelta(hours=policy.due_soon_hours or 48)
            scope = pending & verified & Domain('company_id', '=', company.id)
            soon.append(scope & Domain('response_deadline', '>=', now) & Domain('response_deadline', '<=', threshold))
            upcoming.append(scope & Domain('response_deadline', '>', threshold))
        domains['due_soon'] = Domain.OR(soon)
        domains['upcoming'] = Domain.OR(upcoming)
        result = Domain.OR([domains.get(v, Domain.FALSE) for v in values])
        return ~result if operator in ('!=', 'not in') else result

    def _search_overdue(self, operator, value):
        return Domain('deadline_status', operator, 'overdue') if value else Domain('deadline_status', '!=' if operator == '=' else '=', 'overdue')

    def _require_role(self, manager=False):
        group = 'group_manager' if manager else 'group_agent'
        if not self.env.su and not self.env.user.has_group('gt_chargeback_evidence_desk.' + group):
            raise AccessError(_('Your chargeback role does not permit this operation.'))

    def _deadline_snapshot(self, values=None):
        self.ensure_one()
        values = values or {}
        deadline = fields.Datetime.to_datetime(values.get('response_deadline', self.response_deadline))
        return json.dumps({
            'deadline': fields.Datetime.to_string(deadline) if deadline else False,
            'source': values.get('deadline_source', self.deadline_source) or False,
            'timezone': values.get('source_timezone', self.source_timezone) or False,
            'verified': bool(values.get('deadline_verified', self.deadline_verified)),
        }, sort_keys=True)

    def _validate_duplicate_identifier(self, company_id, provider_id, external_id, exclude_ids=()):
        normalized = (external_id or '').strip()
        if normalized and self.search_count([
                ('company_id', '=', company_id), ('provider_id', '=', provider_id),
                ('normalized_dispute_id', '=', normalized), ('id', 'not in', list(exclude_ids)),
        ]):
            raise ValidationError(_('This provider dispute already exists in this company.'))

    @api.constrains('company_id', 'provider_id', 'reason_id', 'user_id', 'currency_id', 'disputed_amount',
                    'original_amount_verified', 'original_amount', 'original_currency_id', 'transaction_at',
                    'received_at', 'response_deadline', 'deadline_verified', 'deadline_source', 'source_timezone')
    def _validate_business(self):
        for rec in self:
            if not authorized_assignee(self.env, rec.user_id, rec.company_id):
                raise ValidationError(_('The responsible user must be an active chargeback user authorized for this company.'))
            if not rec.currency_id.active or not math.isfinite(rec.disputed_amount) or rec.currency_id.compare_amounts(rec.disputed_amount, 0) <= 0:
                raise ValidationError(_('Use an active currency and a positive disputed amount after rounding.'))
            if rec.original_amount_verified:
                if not rec.original_currency_id or not rec.original_currency_id.active or not math.isfinite(rec.original_amount) or rec.original_currency_id.compare_amounts(rec.original_amount, 0) < 0:
                    raise ValidationError(_('A verified original amount requires an active currency and a non-negative amount.'))
                if rec.original_currency_id == rec.currency_id and rec.currency_id.compare_amounts(rec.disputed_amount, rec.original_amount) > 0:
                    raise ValidationError(_('The disputed amount exceeds the verified original transaction amount.'))
            elif rec.original_amount or rec.original_currency_id:
                raise ValidationError(_('Mark an original amount as verified before entering its amount or currency. Unknown amounts must remain empty.'))
            if rec.transaction_at and rec.transaction_at > rec.received_at:
                raise ValidationError(_('The original transaction cannot occur after receipt of the dispute.'))
            if rec.deadline_verified and (not rec.response_deadline or not rec.deadline_source or not rec.source_timezone):
                raise ValidationError(_('A verified deadline requires a deadline, source reference and timezone.'))
            if rec.source_timezone:
                try:
                    ZoneInfo(rec.source_timezone)
                except (ZoneInfoNotFoundError, ValueError):
                    raise ValidationError(_('Use a recognized IANA source timezone, such as UTC or Asia/Kolkata.'))

    @api.model_create_multi
    def create(self, vals_list):
        self._require_role()
        prepared = []
        for source in vals_list:
            vals = dict(source)
            if vals.get('state', 'draft') != 'draft' or any(k in vals for k in ('name', 'timeline_ids', 'normalized_dispute_id')):
                raise AccessError(_('Case numbering, history and workflow are controlled by business actions.'))
            company = self.env['res.company'].browse(vals.get('company_id') or self.env.company.id)
            if company not in self.env.companies:
                raise AccessError(_('Select an allowed company.'))
            policy = self.env['gt.chargeback.policy'].search([('company_id', '=', company.id)], limit=1)
            default_user = policy.default_user_id if self.env.su or self.env.user.has_group('gt_chargeback_evidence_desk.group_manager') else self.env.user
            vals.setdefault('user_id', (default_user or self.env.user).id)
            if vals['user_id'] != self.env.uid:
                self._require_role(manager=True)
            vals.update(company_id=company.id, state='draft')
            vals.setdefault('response_decision', 'undecided')
            vals.setdefault('original_amount_verified', False)
            vals.setdefault('currency_id', company.currency_id.id)
            self.with_context(active_test=False)._validate_duplicate_identifier(
                company.id, vals.get('provider_id'), vals.get('external_dispute_id'))
            vals['name'] = self.env['ir.sequence'].with_company(company).next_by_code('gt.chargeback.case')
            if not vals['name']:
                raise ValidationError(_('Company case numbering is not configured.'))
            if not vals.get('response_deadline'):
                vals['deadline_verified'] = False
            prepared.append(vals)
        cases = super().create(prepared)
        for case in cases:
            case._event('created')
            if case.response_deadline:
                case._event('deadline_entered', new=case._deadline_snapshot(), reason=case.deadline_source)
            if case.response_decision != 'undecided':
                case._event('decision', previous='undecided', new=case.response_decision)
        return cases

    def write(self, vals):
        self._require_role()
        self.check_access('write')
        self.lock_for_update()
        self.invalidate_recordset()
        if any(k in vals for k in ('state', 'name', 'timeline_ids', 'normalized_dispute_id', 'company_id')):
            raise AccessError(_('Use the authorized workflow actions; case identity and company are immutable.'))
        if any(r.state not in ('draft', 'collecting') for r in self):
            if set(vals) != {'active'}:
                raise AccessError(_('Only draft and collecting cases may be edited.'))
            self._require_role(manager=True)
        if 'user_id' in vals:
            self._require_role(manager=True)
        vals = dict(vals)
        changes = []
        for rec in self:
            if 'external_dispute_id' in vals or 'provider_id' in vals:
                rec.with_context(active_test=False)._validate_duplicate_identifier(
                    rec.company_id.id, vals.get('provider_id', rec.provider_id.id),
                    vals.get('external_dispute_id', rec.external_dispute_id), exclude_ids=rec.ids)
            deadline_fields = {'response_deadline', 'deadline_source', 'source_timezone', 'deadline_verified'}
            if deadline_fields.intersection(vals) and (rec.response_deadline or vals.get('response_deadline')) and rec._deadline_snapshot(vals) != rec._deadline_snapshot():
                reason = vals.get('deadline_revision_reason') or ''
                if rec.response_deadline and not reason.strip():
                    raise ValidationError(_('Provide a reason for revising deadline data or verification.'))
                if 'deadline_verified' not in vals:
                    vals['deadline_verified'] = False
                if 'response_deadline' in vals and not vals['response_deadline']:
                    vals['deadline_verified'] = False
                event = 'deadline_revised' if rec.response_deadline else 'deadline_entered'
                changes.append((rec, event, rec._deadline_snapshot(), rec._deadline_snapshot(vals), reason or vals.get('deadline_source') or rec.deadline_source))
            for field, event in [('user_id', 'assignment'), ('response_decision', 'decision')]:
                if field not in vals:
                    continue
                old = rec[field].id if field == 'user_id' else rec[field]
                new = vals[field]
                if old == new:
                    continue
                changes.append((rec, event, str(old) if old else False, str(new) if new else False, False))
        result = super().write(vals)
        for rec, event, old, new, reason in changes:
            rec._event(event, old, new, reason)
        return result

    def unlink(self):
        raise AccessError(_('Cases are historical business records. Archive or cancel them instead.'))

    def copy(self, default=None):
        raise AccessError(_('Create a new case explicitly to preserve dispute identity.'))

    def _allowed_notification_partners(self, partner_ids):
        users = self.env['res.users'].sudo().search([('partner_id', 'in', list(partner_ids)), ('active', '=', True)])
        return {user.partner_id.id for user in users
                if all(authorized_assignee(self.env, user, rec.company_id) for rec in self)}

    def message_subscribe(self, partner_ids=None, subtype_ids=None):
        self.check_access('read')
        if set(partner_ids or []) - self._allowed_notification_partners(partner_ids or []):
            raise AccessError(_('Only authorized internal chargeback users may follow cases.'))
        return super().message_subscribe(partner_ids=partner_ids, subtype_ids=subtype_ids)

    def message_post(self, **kwargs):
        self.check_access('write')
        partners = kwargs.get('partner_ids') or []
        if set(partners) - self._allowed_notification_partners(partners):
            raise AccessError(_('Case messages may only be addressed to authorized internal chargeback users.'))
        return super().message_post(**kwargs)

    def _notify_get_recipients(self, message, **kwargs):
        recipients = super()._notify_get_recipients(message, **kwargs)
        allowed = self._allowed_notification_partners([r['id'] for r in recipients])
        return [r for r in recipients if r['id'] in allowed]

    def _event(self, event, previous=False, new=False, reason=False):
        self.ensure_one()
        return self.env['gt.chargeback.timeline']._append(self, event, previous, new, reason)

    def action_start_collection(self):
        self._require_role()
        self.check_access('write')
        self.lock_for_update()
        self.invalidate_recordset()
        for rec in self:
            if rec.state != 'draft' or not rec.normalized_dispute_id:
                raise ValidationError(_('Only a draft case with an external dispute ID can start collection.'))
            if not rec.provider_id.active or (rec.reason_id and not rec.reason_id.active):
                raise ValidationError(_('Select active provider and reason configuration before starting collection.'))
            rec._validate_business()
        super(Case, self).write({'state': 'collecting'})
        for rec in self:
            rec._event('collection', 'draft', 'collecting')
        return True

    def action_cancel(self):
        self._require_role(manager=True)
        self.check_access('write')
        self.lock_for_update()
        self.invalidate_recordset()
        for rec in self:
            if rec.state not in ('draft', 'collecting') or not (rec.cancellation_reason or '').strip():
                raise ValidationError(_('Cancellation requires a draft or collecting case and a justification.'))
        previous = {rec.id: rec.state for rec in self}
        super(Case, self).write({'state': 'cancelled'})
        for rec in self:
            rec._event('cancelled', previous=previous[rec.id], new='cancelled', reason=rec.cancellation_reason)
        return True
