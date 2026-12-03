import base64
import binascii

from odoo import api, fields, models, _, Command
from odoo.exceptions import AccessError, ValidationError

from .configuration import CATEGORIES
from .collection import SOURCE_MODELS, SOURCE_FIELDS, source_link_values


class WizardMixin(models.AbstractModel):
    _name = 'gt.chargeback.wizard.mixin'
    _description = 'Authorized case collection wizard'
    _check_company_auto = True

    case_id = fields.Many2one('gt.chargeback.case', required=True, check_company=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True)

    @api.model_create_multi
    def create(self, vals_list):
        vals_list = [source_link_values(self, v, defaults=True) for v in vals_list]
        for vals in vals_list:
            self.env['gt.chargeback.case'].browse(vals.get('case_id') or self.env.context.get('default_case_id'))._editable()
        return super().create(vals_list)

    def write(self, vals):
        vals = source_link_values(self, vals)
        self.check_access('write')
        self.case_id._editable()
        if 'case_id' in vals:
            raise AccessError(_('Create a new wizard for another case.'))
        return super().write(vals)

    def _authorize(self):
        self.ensure_one()
        self.check_access('write')
        self.case_id._editable()

    def _map_evidence(self, evidence, requirements):
        for requirement in requirements:
            requirement.check_access('write')
            if requirement.case_id != self.case_id or not requirement.current:
                raise ValidationError(_('Choose requirements from the current checklist of this case.'))
            requirement.write({'evidence_ids': [Command.link(evidence.id)]})


class CollectWizard(models.TransientModel):
    _name = 'gt.chargeback.collect.wizard'
    _inherit = 'gt.chargeback.wizard.mixin'
    _description = 'Collect selected authorized Odoo evidence'

    order_id = fields.Many2one('sale.order', check_company=True)
    transaction_ids = fields.Many2many('payment.transaction', check_company=True)
    payment_ids = fields.Many2many('account.payment', check_company=True)
    invoice_ids = fields.Many2many('account.move', check_company=True)
    picking_ids = fields.Many2many('stock.picking', check_company=True)
    document_source_model = fields.Selection(SOURCE_MODELS)
    document_source_id = fields.Integer(string='Selected source document record ID')
    document_source = fields.Reference(selection=SOURCE_MODELS, string='Selected Source Record')
    source_attachment_id = fields.Many2one('ir.attachment', string='Selected original attachment')
    generate_report = fields.Boolean(string='Collect standard PDF for selected source',
        help='Generate the standard PDF view without embedded sales data files. The original source remains unchanged.')
    category = fields.Selection(CATEGORIES, default='other', required=True, string='Selected document category')
    checklist_ids = fields.Many2many('gt.chargeback.checklist', check_company=True)
    permission_notice = fields.Text(compute='_compute_notice')
    preview = fields.Text(compute='_compute_preview')

    @api.onchange('document_source')
    def _onchange_document_source(self):
        self.document_source_model = self.document_source._name if self.document_source else False
        self.document_source_id = self.document_source.id if self.document_source else 0

    @api.depends_context('uid')
    def _compute_notice(self):
        for wizard in self:
            missing = [title for model, title in SOURCE_MODELS if not self.env[model].has_access('read')]
            wizard.permission_notice = (_('Source access unavailable: %s. Ask an authorized colleague to collect these sources.') % ', '.join(missing)) if missing else _('Source access is checked again on confirmation. Only accessible relevant records can be collected.')

    @api.depends('order_id', 'transaction_ids', 'payment_ids', 'invoice_ids', 'picking_ids')
    def _compute_preview(self):
        for wizard in self:
            wizard.preview = '\n'.join('%s: %s' % (title, ', '.join(wizard[field].mapped('display_name')))
                                       for model, title in SOURCE_MODELS for field in [SOURCE_FIELDS[model]] if wizard[field])

    def action_collect(self):
        self._authorize()
        with self.env.cr.savepoint():
            links = {}
            for model, field in SOURCE_FIELDS.items():
                if self[field]:
                    for source in self[field]:
                        source.check_access('read')
                    links[field] = self[field].id if field == 'order_id' else [Command.link(r.id) for r in self[field]]
            if links:
                self.case_id.write(links)
            # Revalidate the whole final selection, including actual order relationships.
            self.case_id._validate_source_links()
            Evidence = self.env['gt.chargeback.evidence']
            for model, field in SOURCE_FIELDS.items():
                for source in self[field]:
                    category = {'sale.order': 'order', 'payment.transaction': 'refund' if model == 'payment.transaction' and source.operation == 'refund' else 'payment', 'account.payment': 'payment',
                                'account.move': 'refund' if model == 'account.move' and source.move_type == 'out_refund' else 'invoice',
                                'stock.picking': 'shipment'}[model]
                    evidence = Evidence._collect_source(self.case_id, source, category)
                    self._map_evidence(evidence, self.checklist_ids.filtered(lambda r: r.category == category))
            if self.source_attachment_id or self.generate_report:
                if self.document_source:
                    source = self.document_source
                elif self.document_source_model and self.document_source_id:
                    source = self.env[self.document_source_model].browse(self.document_source_id)
                else:
                    raise ValidationError(_('Select an explicit supported source for the original attachment or standard report.'))
                evidence = Evidence._collect_source(self.case_id, source, self.category,
                    source_attachment=self.source_attachment_id, report=self.generate_report)
                self._map_evidence(evidence, self.checklist_ids)
            if not links and not self.source_attachment_id and not self.generate_report:
                raise ValidationError(_('Select at least one relevant source record or document.'))
        return {'type': 'ir.actions.act_window_close'}


class UploadWizard(models.TransientModel):
    _name = 'gt.chargeback.upload.wizard'
    _inherit = 'gt.chargeback.wizard.mixin'
    _description = 'Upload genuine dispute document'

    category = fields.Selection(CATEGORIES, required=True, default='other')
    source_type = fields.Selection([('upload', 'Uploaded document'), ('statement', 'Manual factual statement'), ('external', 'Informational external reference')], default='upload', required=True)
    title = fields.Char(required=True)
    evidence_date = fields.Date(required=True, default=fields.Date.context_today)
    source_description = fields.Char(required=True)
    file = fields.Binary(attachment=False)
    filename = fields.Char()
    mimetype = fields.Char(string='Declared MIME type (optional)')
    delivery_id = fields.Many2one('stock.picking', check_company=True)
    tracking_reference = fields.Char()
    checklist_ids = fields.Many2many('gt.chargeback.checklist', check_company=True)
    collection_notes = fields.Text()
    statement = fields.Text()
    external_reference = fields.Char()
    previous_id = fields.Many2one('gt.chargeback.evidence', string='Supersedes uploaded revision', check_company=True)
    confirmed = fields.Boolean(string='I confirm this genuine document is appropriate for this dispute')

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            case = self.env['gt.chargeback.case'].browse(vals.get('case_id') or self.env.context.get('default_case_id'))
            case._editable()
            self._check_input_size(vals.get('file') or self.env.context.get('default_file'), case)
        return super().create(vals_list)

    def _check_input_size(self, value, case):
        if not value:
            return
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', case.company_id.id)], limit=1)
        limit = (policy.upload_limit_mb or 10) * 1024 * 1024
        if isinstance(value, dict):
            value = value.get('content')
        size = value.size if hasattr(value, 'size') else (len(value) * 3 // 4 - (len(value) - len(value.rstrip('='))) if isinstance(value, str) else limit + 1)
        if size > limit:
            raise ValidationError(_('The file exceeds the configured upload limit.'))

    def write(self, vals):
        if 'file' in vals:
            self._check_input_size(vals['file'], self.case_id)
        return super().write(vals)

    def action_upload(self):
        self._authorize()
        if not self.confirmed:
            raise ValidationError(_('Confirm the document is appropriate. This confirmation does not detect sensitive information.'))
        if self.source_type != 'upload':
            with self.env.cr.savepoint():
                evidence = self.env['gt.chargeback.evidence']._statement(self.case_id, {
                    'category': self.category, 'title': self.title, 'evidence_date': self.evidence_date,
                    'source_description': self.source_description, 'verification_notes': self.collection_notes},
                    self.source_type, self.statement, self.external_reference)
                self._map_evidence(evidence, self.checklist_ids)
                self.unlink()
            return {'type': 'ir.actions.act_window', 'res_model': evidence._name, 'res_id': evidence.id, 'view_mode': 'form'}
        if self.previous_id and self.previous_id.source_type != 'upload':
            raise ValidationError(_('Select an uploaded document revision to supersede.'))
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_id.id)], limit=1)
        limit = (policy.upload_limit_mb or 10) * 1024 * 1024
        # Reject oversized encoded input before allocating a decoded copy.
        encoded = self.file
        if hasattr(encoded, 'content'):
            encoded = base64.b64encode(encoded.content)
        if not encoded or len(encoded) > 4 * ((limit + 2) // 3) + 4:
            raise ValidationError(_('The upload is empty or exceeds the configured file limit.'))
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValidationError(_('Invalid binary upload encoding.')) from exc
        with self.env.cr.savepoint():
            evidence = self.env['gt.chargeback.evidence']._upload(self.case_id, {
                'category': self.category, 'title': self.title, 'evidence_date': self.evidence_date,
                'source_description': self.source_description, 'delivery_id': self.delivery_id.id,
                'tracking_reference': self.tracking_reference, 'verification_notes': self.collection_notes,
            }, data, self.filename, self.mimetype, previous=self.previous_id)
            self._map_evidence(evidence, self.checklist_ids)
            # Completed uploads retain only the protected permanent copy.
            self.unlink()
        return {'type': 'ir.actions.act_window', 'res_model': evidence._name, 'res_id': evidence.id, 'view_mode': 'form'}


class ReasonWizard(models.TransientModel):
    _name = 'gt.chargeback.reason.wizard'
    _inherit = 'gt.chargeback.wizard.mixin'
    _description = 'Confirmed checklist reason revision'

    reason_id = fields.Many2one('gt.chargeback.reason', required=True, check_company=True)
    justification = fields.Text(required=True)
    confirmed = fields.Boolean(string='Preserve history and create a new checklist revision')

    def action_confirm(self):
        self._authorize()
        self.case_id._change_reason(self.reason_id, self.justification, self.confirmed)
        return {'type': 'ir.actions.act_window_close'}
