"""Narrow, record-rule-aware operational projections. No evidence binary reads."""
from collections import defaultdict
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain

MODULE = 'gt_chargeback_evidence_desk.'
LIMIT = 5000
OPEN = ('draft', 'collecting', 'ready_for_review', 'approved', 'pack_ready', 'submitted')


class Dashboard(models.AbstractModel):
    _name = 'gt.chargeback.dashboard'
    _description = 'Authorized chargeback operational dashboard'

    def _scope(self, filters):
        self.env['gt.chargeback.case']._require_role()
        if self.env.user.share:
            raise AccessError(_('Internal chargeback access required.'))
        filters = filters or {}
        if not isinstance(filters, dict) or set(filters) - {'company_id', 'provider_id', 'user_id', 'reason_id', 'date_from', 'date_to'}:
            raise ValidationError(_('Unsupported dashboard filters.'))
        domain = [('company_id', 'in', self.env.companies.ids)]
        company_ids = self.env.companies.ids
        for key, model in [('company_id', 'res.company'), ('provider_id', 'gt.chargeback.provider'),
                           ('user_id', 'res.users'), ('reason_id', 'gt.chargeback.reason')]:
            value = filters.get(key)
            if value in (None, False, ''):
                continue
            if type(value) is not int or value <= 0:
                raise ValidationError(_('Filter identifiers must be positive integers.'))
            rec = self.env[model].browse(value).exists()
            if not rec or not rec.has_access('read'):
                raise AccessError(_('The selected filter is unavailable.'))
            if key == 'company_id':
                if value not in company_ids:
                    raise AccessError(_('Select an enabled company.'))
                company_ids = [value]
            elif key == 'user_id':
                from .configuration import authorized_assignee
                if not any(authorized_assignee(self.env, rec, c) for c in self.env['res.company'].browse(company_ids)):
                    raise AccessError(_('Select an authorized responsible user.'))
            elif rec.company_id.id not in company_ids:
                raise AccessError(_('The filter does not belong to the selected companies.'))
            domain.append((key, '=', value))
        dates = []
        for key in ('date_from', 'date_to'):
            value = filters.get(key)
            try:
                if value and (not isinstance(value, str) or len(value) != 10):
                    raise ValueError()
                dates.append(fields.Date.to_date(value) if value else None)
            except (TypeError, ValueError):
                raise ValidationError(_('Use ISO calendar dates for the reporting period.'))
        start, end = dates
        if start and end and start > end:
            raise ValidationError(_('The start date must precede the end date.'))
        zone = ZoneInfo(self.env.context.get('tz') or self.env.user.tz or 'UTC')
        cohort = list(domain)
        for date, op in [(start, '>='), (end + timedelta(days=1) if end else None, '<')]:
            if date:
                utc = datetime.combine(date, time.min, tzinfo=zone).astimezone(ZoneInfo('UTC')).replace(tzinfo=None)
                cohort.append(('received_at', op, utc))
        return domain, cohort

    def _cases(self, domain):
        records = self.env['gt.chargeback.case'].search(domain, limit=LIMIT + 1, order='id')
        if len(records) > LIMIT:
            raise ValidationError(_('This view supports 5,000 cases. Narrow company, provider or responsible-user filters.'))
        return records

    def _action(self, cases, name):
        return {'type': 'ir.actions.act_window', 'name': name, 'res_model': 'gt.chargeback.case',
                'views': [(False, 'list'), (False, 'form')], 'domain': [('id', 'in', cases.ids)],
                'context': {'create': False}}

    def _attention(self, case, now):
        if case.state not in OPEN or case.state == 'submitted':
            return 'completed'
        if not case.response_deadline or not case.deadline_verified:
            return 'unknown'
        hours = (case.response_deadline - now).total_seconds() / 3600
        return ('overdue' if hours < 0 else '24h' if hours <= 24 else '72h' if hours <= 72
                else '7d' if hours <= 168 else 'later')

    def _missing(self, case):
        # Reuse historical checklist decisions, including applicable approved exceptions.
        return case.checklist_ids.filtered(lambda l: l.current and l.mandatory and
            l.review_status not in ('accepted', 'exception_approved') and
            (l.status != 'collected' or l.review_status in ('rejected', 'exception_denied')))

    @api.model
    def get_dashboard_data(self, filters=None):
        scope, cohort = self._scope(filters)
        now = fields.Datetime.now()
        cases = self._cases(cohort)
        all_cases = self._cases(scope)
        current = all_cases.filtered(lambda c: c.state in OPEN)
        pending = current.filtered(lambda c: c.state != 'submitted')
        policies = self.env['gt.chargeback.policy'].search([('company_id', 'in', pending.company_id.ids)])
        warning_hours = {p.company_id.id: p.due_soon_hours or 48 for p in policies}
        buckets = {k: pending.filtered(lambda c: self._attention(c, now) == k)
                   for k in ('overdue', '24h', '72h', '7d', 'unknown', 'later')}
        ready = cases.filtered(lambda c: c._dashboard_package_ready())
        groups = {
            'total': ('Total Disputes', cases), 'open': ('Open Disputes', cases.filtered(lambda c: c.state in OPEN)),
            'due_soon': ('Due Soon - within company threshold', pending.filtered(lambda c: c.deadline_verified and c.response_deadline and
                now <= c.response_deadline <= now + timedelta(hours=warning_hours.get(c.company_id.id, 48)))),
            'overdue': ('Overdue', buckets['overdue']), 'unknown': ('Unknown / Unverified Deadlines', buckets['unknown']),
            'missing': ('Missing Mandatory Evidence', current.filtered(lambda c: bool(self._missing(c)))),
            'uninitialized': ('Uninitialized Checklists', current.filtered(lambda c: not c.checklist_revision)),
            'clarification': ('Evidence Needs Clarification', current.filtered(lambda c: bool(c.attention_count))),
            'pod': ('Missing POD', current.filtered(lambda c: bool(c.missing_pod))),
            'exceptions': ('Pending Manager Exceptions', current.filtered(lambda c: bool(c.pending_exception_count))),
            'rejected': ('Rejected Evidence', current.filtered(lambda c: any(l.review_status == 'rejected' for l in c.checklist_ids.filtered('current')))),
            'discrepancy': ('Known Source Discrepancies', current.filtered('known_source_discrepancy')),
            'review': ('Awaiting Review', cases.filtered(lambda c: c.review_status in ('pending', 'in_review'))),
            'changes': ('Changes Requested', cases.filtered(lambda c: c.review_status == 'changes_requested')),
            'approved': ('Approved Cases', cases.filtered(lambda c: c.state in ('approved', 'pack_ready'))),
            'ready': ('Ready for Submission - full check on submission', ready),
            'no_package': ('Approved Without Current Package', cases.filtered(lambda c: c.state == 'approved' and not c.current_package_id)),
            'invalidated': ('Package Regeneration Required', cases.filtered(lambda c: bool(c.pack_ids) and not c.current_package_id and c.state in ('collecting', 'ready_for_review', 'approved'))),
            'submitted': ('Submitted / Awaiting Outcome', cases.filtered(lambda c: c.state == 'submitted')),
            'closed': ('Closed Cases', cases.filtered(lambda c: c.state == 'closed')),
            'settlement': ('Pending Financial Settlement', cases.filtered(lambda c: not c.settlement_verified and bool(c.outcome_ids or c.financial_event_ids))),
            'verification': ('Pending Financial Verification', cases.filtered(lambda c: any(e.status == 'unverified' for e in c.financial_event_ids))),
            'conversion': ('Missing Provider Conversions', cases.filtered(lambda c: any(e.conversion_status == 'unavailable' and e.status in ('unverified', 'verified') and
                (e.currency_id != c.currency_id or c.currency_id != c.company_currency_id) for e in c.financial_event_ids))),
            'assignment': ('Reminder Assignment Required', cases.filtered(lambda c: any(r.status == 'unassigned' for r in c.reminder_ids))),
            'my_cases': ('My Chargebacks', cases.filtered(lambda c: c.user_id == self.env.user)),
            'collect': ('Collect Evidence — select a preparation case', current.filtered(lambda c: c.state in ('draft', 'collecting'))),
            'my_reviews': ('My Pending Reviews', current.filtered(lambda c: c.reviewer_id == self.env.user and c.review_status in ('pending', 'in_review'))),
        }
        for outcome in ('won', 'lost', 'accepted', 'withdrawn', 'partially_won'):
            groups[outcome] = (outcome.replace('_', ' ').title(), cases.filtered(lambda c: c.final_outcome == outcome))
        all_open_keys = {'due_soon', 'overdue', 'unknown', 'missing', 'uninitialized', 'clarification', 'pod', 'exceptions', 'rejected', 'discrepancy', 'my_reviews', 'collect'}
        cards = [{'key': key, 'label': label, 'count': len(records), 'scope': 'All currently open cases' if key in all_open_keys else 'Selected received-date cohort',
                  'action': self._action(records, label)} for key, (label, records) in groups.items()]
        financial = self._financial(cases)
        def distribution(field):
            result = defaultdict(list)
            for c in cases:
                value = c[field]
                label = c._report_reason() if field == 'reason_id' else value.display_name if hasattr(value, 'display_name') else (value or 'Undecided').replace('_', ' ').title()
                result[label].append(c.id)
            return [{'label': label, 'count': len(ids), 'action': self._action(cases.browse(ids), label)} for label, ids in sorted(result.items())]
        trend = defaultdict(lambda: {'opened': 0, 'closed': 0})
        for c in cases:
            month = fields.Datetime.context_timestamp(self, c.received_at).strftime('%Y-%m')
            trend[month]['opened'] += 1
            if c.closed_at:
                trend[fields.Datetime.context_timestamp(self, c.closed_at).strftime('%Y-%m')]['closed'] += 1
        reviews = self.env['gt.chargeback.review'].search([('case_id', 'in', all_cases.ids), ('superseded', '=', False)])
        workload = []
        for user in reviews.reviewer_id:
            assigned = reviews.filtered(lambda r: r.reviewer_id == user)
            active = assigned.filtered(lambda r: r.status in ('pending', 'in_review') and r.case_id.state in OPEN)
            completed = assigned.filtered(lambda r: r.status == 'approved' and r.completed_at and r.completed_at >= r.requested_at)
            workload.append({'reviewer': user.display_name, 'pending': len(active.filtered(lambda r: r.status == 'pending')),
                'in_progress': len(active.filtered(lambda r: r.status == 'in_review')),
                'urgent': len(active.filtered(lambda r: self._attention(r.case_id, now) in ('24h', 'overdue'))),
                'overdue': len(active.filtered(lambda r: self._attention(r.case_id, now) == 'overdue')),
                'oldest': fields.Datetime.to_string(min(active.mapped('requested_at'))) if active else False,
                'average_hours': sum((r.completed_at-r.requested_at).total_seconds()/3600 for r in completed)/len(completed) if completed else None,
                'action': self._action(active.case_id, 'Assigned open reviews')})
        events = self.env['gt.chargeback.timeline'].search([('case_id', 'in', cases.ids)], order='event_datetime desc, id desc', limit=15)
        labels = dict(self.env['gt.chargeback.timeline']._fields['event_type'].selection)
        attention = (buckets['overdue'] | buckets['24h'] | buckets['72h'] | buckets['7d'] | buckets['unknown']).sorted(
            key=lambda c: (['overdue', '24h', '72h', '7d', 'unknown'].index(self._attention(c, now)), c.response_deadline or datetime.max, c.id))[:50]
        decided = cases.filtered(lambda c: c.state == 'closed' and c.final_outcome in ('won', 'lost', 'accepted', 'partially_won'))
        return {'refreshed_at': fields.Datetime.to_string(now), 'filters': filters or {}, 'cards': cards, 'financial': financial,
            'company_financial': self._company_financial(cases),
            'analysis': {key: self._analysis(cases, key) for key in ('provider', 'reason', 'outcome')},
            'packages': [{'id': c.id, 'case': c.name, 'package': c.current_package_id.name,
                          'last_verified': fields.Datetime.to_string(c.current_package_id.last_integrity_at)} for c in ready[:50]],
            'full_win_rate': 100 * len(decided.filtered(lambda c: c.final_outcome == 'won')) / len(decided) if decided else None,
            'full_win_definition': 'Closed Won / closed (Won + Lost + Accepted + Partially Won). Withdrawn excluded. Historical outcomes do not predict success.',
            'charts': {'outcomes': distribution('final_outcome'), 'providers': distribution('provider_id'), 'reasons': distribution('reason_id'),
                       'deadlines': [{'label': k, 'count': len(v), 'action': self._action(v, k)} for k, v in buckets.items() if k != 'later'],
                       'trend': [{'label': k, **v} for k, v in sorted(trend.items())]},
            'workload': workload, 'attention': [{'id': c.id, 'name': c.name, 'provider': c.provider_id.display_name,
                'customer': c.partner_id.display_name or '', 'amount': c.disputed_amount, 'currency': c.currency_id.name, 'decimals': c.currency_id.decimal_places,
                'deadline': fields.Datetime.to_string(c.response_deadline), 'verified': c.deadline_verified,
                'hours': (c.response_deadline-now).total_seconds()/3600 if c.response_deadline else None,
                'category': self._attention(c, now), 'completeness': c.completeness, 'missing': len(self._missing(c)),
                'responsible': c.user_id.display_name, 'state': c.state} for c in attention],
            'activity': [{'case_id': e.case_id.id, 'case': e.case_id.name, 'label': labels[e.event_type],
                          'at': fields.Datetime.to_string(e.event_datetime), 'actor': e.acting_user_id.display_name} for e in events],
            'options': self._options(filters or {}), 'manager': self.env.user.has_group(MODULE + 'group_manager')}

    def _options(self, filters):
        def pairs(records):
            return [{'id': r.id, 'name': r.display_name} for r in records]
        domain = [('company_id', '=', filters['company_id'])] if filters.get('company_id') else []
        return {'companies': pairs(self.env.companies),
                'providers': pairs(self.env['gt.chargeback.provider'].search(domain, limit=500)),
                'reasons': pairs(self.env['gt.chargeback.reason'].search(domain, limit=500)),
                'users': pairs(self.env['gt.chargeback.case'].search(domain, limit=LIMIT).user_id)}

    def _financial(self, cases):
        result = []
        metrics = [('disputed_amount', 'Total Disputed Principal', lambda c: True),
            ('open_disputed', 'Open Disputed Principal', lambda c: c.state in OPEN),
            ('principal_debited', 'Verified Principal Debited', lambda c: c.principal_debit_known),
            ('principal_returned', 'Verified Principal Returned', lambda c: c.principal_return_known),
            ('net_fees', 'Net Chargeback Fees', lambda c: c.fees_known),
            ('net_cash_impact', 'Net Recorded Cash Impact', lambda c: c.principal_debit_known and c.principal_return_known and c.fees_known),
            ('final_realized_loss', 'Verified Final Realized Loss', lambda c: c.settlement_verified)]
        for currency in cases.currency_id:
            records = cases.filtered(lambda c: c.currency_id == currency)
            values = []
            for field, label, predicate in metrics:
                eligible = records.filtered(predicate)
                source = 'disputed_amount' if field == 'open_disputed' else field
                types = {'principal_debited': ('principal_debit', 'principal_increase'), 'principal_returned': ('principal_return', 'principal_decrease'),
                         'net_fees': ('fee_charge', 'fee_refund', 'fee_increase', 'fee_decrease')}
                events = eligible.financial_event_ids.filtered(lambda e: e.status == 'verified' and e.conversion_status != 'unavailable' and
                    (field not in types or e.event_type in types[field]))
                event_action = {'type': 'ir.actions.act_window', 'name': label + ' — Verified Events', 'res_model': 'gt.chargeback.financial.event',
                                'views': [(False, 'list'), (False, 'form')], 'domain': [('id', 'in', events.ids)]} if field not in ('disputed_amount', 'open_disputed') else False
                values.append({'key': field, 'label': label, 'amount': currency.round(sum(eligible.mapped(source))) if eligible else None,
                    'partial': len(eligible) != len(records) and field not in ('disputed_amount', 'open_disputed'),
                    'known_cases': len(eligible), 'total_cases': len(records), 'action': self._action(eligible, label), 'event_action': event_action})
            eligible = records.filtered(lambda c: c.principal_debit_known and c.principal_return_known)
            debit = currency.round(sum(eligible.mapped('principal_debited')))
            returned = currency.round(sum(eligible.mapped('principal_returned')))
            result.append({'currency': currency.name, 'decimals': currency.decimal_places, 'values': values, 'recovery_rate': returned/debit*100 if debit > 0 else None,
                           'recovery_cases': len(eligible), 'recovery_partial': len(eligible) != len(records)})
        return result

    def _company_financial(self, cases):
        """Verified provider company equivalents, separated by company currency."""
        result = []
        for currency in cases.company_currency_id:
            records = cases.filtered(lambda c: c.company_currency_id == currency)
            values = []
            for key, known in [('principal_debited', 'principal_debit_known'), ('principal_returned', 'principal_return_known'), ('net_fees', 'fees_known')]:
                contributors = records.filtered(known)
                values.append({'key': key, 'amount': currency.round(sum(c._verified_financial_components(True)[key] for c in contributors)) if contributors else None,
                               'partial': len(contributors) != len(records), 'count': len(contributors)})
            result.append({'currency': currency.name, 'decimals': currency.decimal_places, 'values': values})
        return result

    def _analysis(self, cases, kind):
        """One case grain; submission counts explicitly retain their own grain."""
        grouped = defaultdict(list)
        for c in cases:
            label = c.provider_id.display_name if kind == 'provider' else c._report_reason() if kind == 'reason' else (c.final_outcome or 'Undecided').replace('_', ' ').title()
            grouped[label].append(c.id)
        result = []
        for label, ids in sorted(grouped.items()):
            records = cases.browse(ids)
            submissions = records.submission_ids.filtered('current')
            durations = [(c.original_submission_at-c.received_at).total_seconds()/3600 for c in records
                         if c.original_submission_at and c.original_submission_at >= c.received_at]
            result.append({'label': label, 'cases': len(records), 'open': len(records.filtered(lambda c: c.state in OPEN)),
                'closed': len(records.filtered(lambda c: c.state == 'closed')),
                'outcomes': {o: len(records.filtered(lambda c: c.final_outcome == o)) for o in ('won', 'lost', 'accepted', 'withdrawn', 'partially_won')},
                'on_time_submissions': len(submissions.filtered(lambda s: s.compliance in ('before', 'at'))),
                'late_submissions': len(submissions.filtered(lambda s: s.compliance == 'late')),
                'uncertain_submissions': len(submissions.filtered(lambda s: s.compliance in ('unknown', 'unverified'))),
                'missing_evidence_cases': len(records.filtered(lambda c: bool(self._missing(c)))),
                'average_preparation_hours': sum(durations)/len(durations) if durations else None,
                'financial': self._financial(records), 'action': self._action(records, label)})
        return result


class DashboardCase(models.Model):
    _inherit = 'gt.chargeback.case'

    disputed_amount = fields.Monetary(aggregator=None)
    original_amount = fields.Monetary(aggregator=None)
    checklist_revision = fields.Integer(aggregator=None)
    evidence_epoch = fields.Integer(aggregator=None)
    report_reason_name = fields.Char(readonly=True, copy=False, string='Reason classification snapshot')
    due_today = fields.Boolean(compute='_compute_due_today', search='_search_due_today')
    dashboard_ready = fields.Boolean(compute='_compute_dashboard_flags', search='_search_dashboard_ready', string='Current Package Ready')
    dashboard_missing = fields.Boolean(compute='_compute_dashboard_flags', search='_search_dashboard_missing', string='Unresolved Mandatory Evidence')

    @api.model_create_multi
    def create(self, vals_list):
        self._require_role()
        if any('report_reason_name' in v for v in vals_list):
            raise AccessError(_('Reason reporting snapshots are managed internally.'))
        prepared = []
        for vals in vals_list:
            reason = self.env['gt.chargeback.reason'].browse(vals.get('reason_id', self.env.context.get('default_reason_id'))).exists()
            if reason:
                reason.check_access('read')
            prepared.append(dict(vals, report_reason_name=reason.name or 'Unclassified'))
        clean = self.with_context({k:v for k,v in self.env.context.items() if k != 'default_report_reason_name'})
        return super(DashboardCase, clean).create(prepared)

    def write(self, vals):
        if 'report_reason_name' in vals:
            raise AccessError(_('Reason reporting snapshots cannot be rewritten directly.'))
        result = super().write(vals)
        if 'reason_id' in vals:
            for c in self:
                c._workflow_write({'report_reason_name': c.reason_id.name or 'Unclassified'})
        return result

    def _report_reason(self):
        self.ensure_one()
        return self.report_reason_name or (self.current_approval_id.payload or {}).get('material', {}).get('reason', {}).get('name') or self.reason_id.name or 'Unclassified'

    def _review_material(self):
        material = super()._review_material()
        material['reason']['name'] = self._report_reason()
        return material

    def _compute_dashboard_flags(self):
        service = self.env['gt.chargeback.dashboard']
        for c in self:
            c.dashboard_ready = c._dashboard_package_ready()
            c.dashboard_missing = c.state in OPEN and bool(service._missing(c))

    def _compute_due_today(self):
        now = fields.Datetime.now()
        today = fields.Datetime.context_timestamp(self, now).date()
        for c in self:
            c.due_today = bool(c.state in OPEN and c.state != 'submitted' and c.deadline_verified and c.response_deadline and
                              fields.Datetime.context_timestamp(self, c.response_deadline).date() == today)

    def _search_due_today(self, operator, value):
        if operator not in ('=', '!=') or type(value) is not bool:
            raise ValidationError(_('Use a boolean Due Today filter.'))
        zone = ZoneInfo(self.env.context.get('tz') or self.env.user.tz or 'UTC')
        today = fields.Datetime.context_timestamp(self, fields.Datetime.now()).date()
        start, end = [datetime.combine(day, time.min, tzinfo=zone).astimezone(ZoneInfo('UTC')).replace(tzinfo=None)
                      for day in (today, today + timedelta(days=1))]
        domain = Domain.AND([Domain('state', 'in', [s for s in OPEN if s != 'submitted']), Domain('deadline_verified', '=', True),
                             Domain('response_deadline', '>=', start), Domain('response_deadline', '<', end)])
        return domain if (operator == '=') == value else ~domain

    def _search_dashboard_flag(self, operator, value, flag):
        self._require_role()
        if operator not in ('=', '!=') or type(value) is not bool:
            raise ValidationError(_('Use a boolean operational queue filter.'))
        service = self.env['gt.chargeback.dashboard']
        cases = service._cases([('state', 'in', list(OPEN))])
        selected = cases.filtered(lambda c: c._dashboard_package_ready() if flag == 'ready' else bool(service._missing(c)))
        return [('id', 'in' if (operator == '=') == value else 'not in', selected.ids)]

    def _search_dashboard_ready(self, operator, value):
        return self._search_dashboard_flag(operator, value, 'ready')

    def _search_dashboard_missing(self, operator, value):
        return self._search_dashboard_flag(operator, value, 'missing')

    def _dashboard_package_ready(self):
        """Lightweight indicators only; full verification stays at controlled boundaries."""
        self.ensure_one()
        approval, package = self.current_approval_id, self.current_package_id
        eligible = bool(self.state in ('approved', 'pack_ready') and approval.status == 'current'
                    and not self.known_source_discrepancy and package.current and package.status == 'generated'
                    and package.approval_id == approval and approval.payload.get('external_business', {}).get('name'))
        if not eligible:
            return False
        from .review import digest
        # Metadata fingerprints and source write timestamps are lightweight;
        # no attachment contents or binary checksums are recomputed here.
        return digest(self._review_material()) == digest(approval.payload.get('material')) and not any(
            e.source_changed or e.source_access_limited for e in self.evidence_ids.filtered('active'))


class PackageVerification(models.Model):
    _inherit = 'gt.chargeback.pack'

    last_integrity_at = fields.Datetime(readonly=True, copy=False)

    def _verify_package_integrity(self):
        result = super()._verify_package_integrity()
        self.sudo()._update_history({'last_integrity_at': fields.Datetime.now()})
        return result
