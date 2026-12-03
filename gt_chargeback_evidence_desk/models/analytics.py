"""Manager-only operational exports and QWeb report, shared dashboard scope."""
import csv
import io

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import BinaryBytes

MODULE = 'gt_chargeback_evidence_desk.'


def safe_text(value):
    text = str(value or '')
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@', '\t', '\r', '\n')) or text.startswith(('\t', '\r', '\n')) else text


class ReportWizard(models.TransientModel):
    _name = 'gt.chargeback.analytics.wizard'
    _description = 'Internal operational chargeback reporting'

    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    provider_id = fields.Many2one('gt.chargeback.provider')
    user_id = fields.Many2one('res.users', string='Responsible user')
    reason_id = fields.Many2one('gt.chargeback.reason')
    date_from = fields.Date()
    date_to = fields.Date()
    export_kind = fields.Selection([('register', 'Chargeback Register'), ('deadline', 'Historical Submission Compliance'),
                                    ('financial', 'Financial Recovery'), ('provider', 'Provider Summary'), ('reason', 'Reason Summary'), ('outcome', 'Outcome Summary')], default='register', required=True)
    export_file = fields.Binary(readonly=True, attachment=False)
    export_filename = fields.Char(readonly=True)

    def write(self, vals):
        if set(vals) & {'company_id', 'provider_id', 'user_id', 'reason_id', 'date_from', 'date_to', 'export_kind'}:
            vals = dict(vals, export_file=False, export_filename=False)
        return super().write(vals)

    def _filters(self):
        self.ensure_one()
        self.env['gt.chargeback.case']._require_role(manager=True)
        self.check_access('read')
        return {key: self[key].id if key.endswith('_id') else fields.Date.to_string(self[key])
                for key in ('company_id', 'provider_id', 'user_id', 'reason_id', 'date_from', 'date_to') if self[key]}

    def action_pdf(self):
        filters = self._filters()
        self.env['gt.chargeback.dashboard']._scope(filters)
        return self.env.ref(MODULE + 'action_management_pdf').report_action(self)

    def action_csv(self):
        service = self.env['gt.chargeback.dashboard']
        filters = self._filters()
        _, domain = service._scope(filters)
        cases = service._cases(domain)
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        if self.export_kind == 'deadline':
            writer.writerow(['Case', 'Provider', 'Submission record', 'Obligation type', 'Historical deadline UTC', 'Verified deadline', 'Actual external time UTC', 'Recorded time UTC', 'Compliance', 'Late acknowledgement'])
            for c in cases:
                for s in c.submission_ids.filtered('current'):
                    writer.writerow([safe_text(c.name), safe_text(s.provider_id.name), safe_text(s.name), safe_text(s.submission_type),
                        s.deadline or '', s.deadline_verified, s.actual_at, s.recorded_at, safe_text(s.compliance), bool(s.authorized_by)])
                if c.state not in ('submitted', 'closed', 'cancelled'):
                    writer.writerow([safe_text(c.name), safe_text(c.provider_id.name), '', 'Outstanding response', c.response_deadline or '', c.deadline_verified,
                                     '', '', service._attention(c, fields.Datetime.now()), ''])
        elif self.export_kind == 'financial':
            writer.writerow(['Case', 'Provider', 'Outcome', 'Currency', 'Disputed principal', 'Verified principal debited', 'Verified principal returned',
                             'Net fees', 'Net recorded cash impact', 'Verified final realized loss', 'Recovery %', 'Settlement', 'Incomplete information'])
            for c in cases:
                known = c.principal_debit_known and c.principal_return_known and c.fees_known
                writer.writerow([safe_text(c.name), safe_text(c.provider_id.name), safe_text(c.final_outcome), c.currency_id.name, c.disputed_amount,
                    c.principal_debited if c.principal_debit_known else '', c.principal_returned if c.principal_return_known else '',
                    c.net_fees if c.fees_known else '', c.net_cash_impact if known else '', c.final_realized_loss if c.settlement_verified else '',
                    c.recovery_percentage if c.recovery_available else '', c.settlement_status, not known])
        elif self.export_kind in ('provider', 'reason', 'outcome'):
            writer.writerow(['Classification', 'Dispute currency', 'Cases', 'Open', 'Closed', 'Won', 'Lost', 'Accepted', 'Withdrawn', 'Partially won',
                'On-time submission records', 'Late submission records', 'Unknown/unverified submission records', 'Missing evidence cases',
                'Average hours receipt to first actual external action', 'Disputed principal', 'Open principal', 'Verified principal debited',
                'Verified principal returned', 'Net fees', 'Net recorded cash impact', 'Verified final realized loss', 'Partial financial coverage'])
            # Currency is part of the row grain, so neither counts nor amounts
            # repeat across financial metric rows.
            for currency in cases.currency_id:
                for row in service._analysis(cases.filtered(lambda c: c.currency_id == currency), self.export_kind):
                    values = row['financial'][0]['values']
                    writer.writerow([safe_text(row['label']), currency.name, row['cases'], row['open'], row['closed'],
                        *[row['outcomes'][o] for o in ('won', 'lost', 'accepted', 'withdrawn', 'partially_won')],
                        row['on_time_submissions'], row['late_submissions'], row['uncertain_submissions'], row['missing_evidence_cases'],
                        row['average_preparation_hours'] if row['average_preparation_hours'] is not None else '',
                        *[v['amount'] if v['amount'] is not None else '' for v in values], any(v['partial'] for v in values)])
        else:
            writer.writerow(['Case', 'Provider', 'Received UTC', 'State', 'Reason', 'Currency', 'Disputed principal', 'Deadline UTC', 'Verified deadline', 'Outcome'])
            for c in cases:
                writer.writerow([safe_text(c.name), safe_text(c.provider_id.name), c.received_at, c.state, safe_text(c._report_reason()), c.currency_id.name,
                                 c.disputed_amount, c.response_deadline or '', c.deadline_verified, c.final_outcome or ''])
        self.write({'export_file': BinaryBytes(output.getvalue().encode('utf-8-sig')), 'export_filename': 'Chargeback-%s.csv' % self.export_kind})
        return {'type': 'ir.actions.act_url', 'url': '/web/content?model=gt.chargeback.analytics.wizard&id=%s&field=export_file&filename_field=export_filename&download=true' % self.id, 'target': 'download'}


class ManagementReport(models.AbstractModel):
    _name = 'report.gt_chargeback_evidence_desk.management_summary'
    _description = 'Secured internal chargeback management summary'

    @api.model
    def _get_report_values(self, docids, data=None):
        self.env['gt.chargeback.case']._require_role(manager=True)
        if not docids or len(docids) != 1 or any(type(i) is not int for i in docids):
            raise ValidationError(_('Select one reporting wizard.'))
        wizard = self.env['gt.chargeback.analytics.wizard'].browse(docids).exists()
        if not wizard:
            raise AccessError(_('Reporting session unavailable.'))
        filters = wizard._filters()
        payload = self.env['gt.chargeback.dashboard'].get_dashboard_data(filters)
        return {'doc_ids': wizard.ids, 'doc_model': wizard._name, 'docs': wizard, 'summary': payload,
                'period': '%s — %s (case received date, user timezone)' % (wizard.date_from or 'All dates', wizard.date_to or 'Present'),
                'filter_label': 'Company: %s | Provider: %s | Responsible: %s | Reason: %s' % (
                    wizard.company_id.display_name or 'Enabled companies', wizard.provider_id.display_name or 'All',
                    wizard.user_id.display_name or 'All', wizard.reason_id.display_name or 'All')}


class ManagementReportLayout(models.Model):
    _inherit = 'ir.actions.report'

    def _get_layout(self):
        if len(self) == 1 and self.report_name == 'gt_chargeback_evidence_desk.management_summary':
            return self.env.ref(MODULE + 'response_minimal_layout')
        return super()._get_layout()
