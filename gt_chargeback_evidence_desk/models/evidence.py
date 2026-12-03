"""Immutable evidence snapshots. Public create is deliberately unavailable.

Private collection helpers run as the caller. Only attachment insertion uses
the inherited implementation after case/source/file validation. No context
flag is an authorization capability.
"""
import base64
import hashlib
import io
import json
import re
import warnings

from PIL import Image
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.tools.pdf import PdfReader, ArrayObject, DictionaryObject, IndirectObject

from .configuration import CATEGORIES
from .collection import SOURCE_MODELS

SOURCES = [('odoo', 'Standard Odoo record'), ('report', 'Generated standard Odoo document'),
           ('upload', 'Manual uploaded document'), ('statement', 'Manual factual statement'), ('external', 'External reference')]
_PDF_VIEW_TOKEN = object()


class SaleOrderPdfView(models.Model):
    _inherit = 'sale.order'

    def _get_edi_builders(self):
        # Supported sales-report hook: generate a new presentation PDF for the
        # case without embedding unrelated machine-readable sales data files.
        # No original document is changed; ordinary sales printing is unchanged.
        if self.env.context.get('chargeback_pdf_view') is _PDF_VIEW_TOKEN:
            return []
        return super()._get_edi_builders()


def _pdf_name(value):
    value = value.get_object() if isinstance(value, IndirectObject) else value
    return re.sub(r'#([0-9a-fA-F]{2})', lambda m: chr(int(m[1], 16)), str(value))


def _validate_pdf_objects(reader):
    """Inspect bounded PDF structure without executing or expanding streams.

    Keywords in ordinary text or image bytes are not executable PDF actions.
    Resolve actual objects so encoded/compressed action dictionaries are checked
    without falsely classifying harmless document content as script code.
    """
    pending, references, containers = [reader.trailer], set(), set()
    forbidden_keys = {'/JavaScript', '/JS', '/Launch', '/AA', '/EmbeddedFiles', '/XFA',
                      '/RichMediaContent', '/RichMediaSettings'}
    forbidden_actions = {'/JavaScript', '/Launch', '/GoToR', '/GoToE', '/SubmitForm',
                         '/ImportData', '/Rendition', '/Sound', '/Movie'}
    examined = 0
    while pending:
        examined += 1
        if examined > 100000:
            raise ValueError('PDF structure exceeds the inspection limit')
        node = pending.pop()
        if isinstance(node, IndirectObject):
            key = (node.idnum, node.generation)
            if key in references:
                continue
            references.add(key)
            node = node.get_object()
        if isinstance(node, (DictionaryObject, ArrayObject)):
            if id(node) in containers:
                continue
            containers.add(id(node))
            if len(containers) > 20000:
                raise ValueError('PDF object count exceeds the inspection limit')
        if isinstance(node, DictionaryObject):
            if forbidden_keys.intersection(_pdf_name(key) for key in node):
                raise ValueError('Active or embedded PDF content')
            action_name, object_type = _pdf_name(node.get('/S')), _pdf_name(node.get('/Type'))
            if action_name in forbidden_actions or object_type == '/EmbeddedFile':
                raise ValueError('Unsupported PDF action %s or object type %s' % (action_name, object_type))
            if _pdf_name(node.get('/Subtype')) in ('/RichMedia', '/3D', '/Movie', '/Sound'):
                raise ValueError('Unsupported embedded PDF media')
            pending.extend(node.values())
        elif isinstance(node, ArrayObject):
            pending.extend(node)


def validate_file(data, filename, mimetype, limit, translate):
    if not isinstance(data, bytes) or not data or len(data) > limit:
        raise ValidationError(translate('The file must be non-empty and within the configured upload limit.'))
    # A single extension prevents ambiguous executable double extensions.
    if not filename or not re.fullmatch(r'[\w ()-]{1,150}\.(pdf|png|jpg|jpeg)', filename, flags=re.IGNORECASE):
        raise ValidationError(translate('Use a safe filename with a single PDF, PNG or JPEG extension.'))
    ext = filename.rsplit('.', 1)[1].lower()
    expected = {'pdf': 'application/pdf', 'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg'}[ext]
    if mimetype and mimetype != expected:
        raise ValidationError(translate('The declared MIME type does not match the file extension.'))
    try:
        if ext == 'pdf':
            if not data.startswith(b'%PDF-') or b'%%EOF' not in data[-2048:]:
                raise ValueError('PDF signature')
            reader = PdfReader(io.BytesIO(data), strict=True)
            if reader.is_encrypted or not len(reader.pages):
                raise ValueError('Encrypted or empty PDF')
            # This is structural format validation, not malware scanning.
            _validate_pdf_objects(reader)
            # Qt's standard Odoo renderer uses an OpenAction destination array
            # to select the initial page/zoom. It is not an executable action.
            # Permit only local page-view destinations, never action dictionaries.
            action = reader.trailer['/Root'].get('/OpenAction')
            if action is not None:
                action = action.get_object() if hasattr(action, 'get_object') else action
                if not isinstance(action, ArrayObject) or len(action) < 2 or str(action[1]) not in {
                    '/XYZ', '/Fit', '/FitH', '/FitV', '/FitR', '/FitB', '/FitBH', '/FitBV',
                }:
                    raise ValueError('Unsupported automatic PDF action')
        else:
            if not (data.startswith(b'\x89PNG\r\n\x1a\n') if ext == 'png' else data.startswith(b'\xff\xd8\xff')):
                raise ValueError('Image signature')
            with warnings.catch_warnings():
                warnings.simplefilter('error', Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data)) as image:
                    if image.format != ('PNG' if ext == 'png' else 'JPEG') or image.width * image.height > 25000000:
                        raise ValueError('Image format or resolution')
                    image.verify()
    except Exception as exc:
        raise ValidationError(translate('The document has an invalid, unsupported or unsafe structure.')) from exc
    return expected


class Evidence(models.Model):
    _name = 'gt.chargeback.evidence'
    _description = 'Protected collected evidence revision'
    _check_company_auto = True
    _order = 'collected_at desc, id desc'

    name = fields.Char(required=True, readonly=True, index=True)
    case_id = fields.Many2one('gt.chargeback.case', required=True, ondelete='restrict', check_company=True, index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    provider_id = fields.Many2one(related='case_id.provider_id', store=True, index=True)
    category = fields.Selection(CATEGORIES, required=True, index=True)
    title = fields.Char(required=True)
    description = fields.Text()
    source_type = fields.Selection(SOURCES, required=True, index=True)
    source_model = fields.Selection(SOURCE_MODELS, index=True)
    source_res_id = fields.Integer(index=True)
    source_reference = fields.Char()
    source_modified_at = fields.Datetime()
    snapshot = fields.Text(readonly=True)
    source_description = fields.Char(required=True)
    external_reference = fields.Char(help='Informational only. No URL is fetched.')
    evidence_date = fields.Date(required=True)
    collected_at = fields.Datetime(required=True, readonly=True)
    collected_by = fields.Many2one('res.users', required=True, readonly=True, ondelete='restrict')
    original_filename = fields.Char(readonly=True)
    mimetype = fields.Char(readonly=True)
    file_size = fields.Integer(readonly=True)
    checksum = fields.Char(readonly=True, index=True)
    fingerprint = fields.Char(required=True, readonly=True, index=True)
    attachment_id = fields.Many2one('ir.attachment', readonly=True, ondelete='restrict', copy=False)
    delivery_id = fields.Many2one('stock.picking', check_company=True, readonly=True, ondelete='restrict', index=True)
    tracking_reference = fields.Char()
    verification_status = fields.Selection([('unverified', 'Unverified'), ('checked', 'Checked by collector'), ('attention', 'Needs attention')], default='unverified', required=True)
    verification_notes = fields.Text()
    revision = fields.Integer(default=1, required=True, readonly=True)
    previous_id = fields.Many2one('gt.chargeback.evidence', readonly=True, ondelete='restrict', check_company=True)
    active = fields.Boolean(default=True, readonly=True, index=True)
    source_changed = fields.Boolean(compute='_compute_source_changed')
    source_access_limited = fields.Boolean(compute='_compute_source_changed')
    checklist_ids = fields.Many2many('gt.chargeback.checklist', 'gt_cb_checklist_evidence_rel', 'evidence_id', 'checklist_id', readonly=True)
    _duplicate = models.Constraint('UNIQUE(case_id, fingerprint)', 'This identical evidence already exists in the case. Reuse the existing revision.')

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Use the authorized evidence collection or upload wizard.'))

    def write(self, vals):
        self.check_access('write')
        self.case_id._editable()
        if set(vals) - {'title', 'description', 'verification_status', 'verification_notes'}:
            raise AccessError(_('Evidence content, provenance and revisions cannot be replaced. Supersede or refresh through an authorized action.'))
        result = super().write(vals)
        for evidence in self:
            evidence.case_id._event('evidence_metadata', new=evidence.name)
        return result

    def unlink(self):
        raise AccessError(_('Preserve historical evidence. Supersede it instead of deleting it.'))

    def copy(self, default=None):
        raise AccessError(_('Collect explicitly into the authorized case.'))

    @api.depends('source_model', 'source_res_id', 'source_modified_at')
    @api.depends_context('uid', 'allowed_company_ids')
    def _compute_source_changed(self):
        for evidence in self:
            evidence.source_changed = False
            evidence.source_access_limited = False
            if evidence.source_model and evidence.source_res_id:
                source = self.env[evidence.source_model].browse(evidence.source_res_id)
                try:
                    source.check_access('read')
                    evidence.source_changed = not source.exists() or source.write_date != evidence.source_modified_at
                except AccessError:
                    evidence.source_access_limited = True

    def _source_values(self, case, source):
        case._validate_source(source)
        model = source._name
        result = {'model': model, 'id': source.id, 'reference': source.display_name, 'state': source.state}
        if model == 'sale.order':
            source.order_line.check_access('read')
            result.update(order_date=str(source.date_order), customer=source.partner_id.display_name,
                          invoice_customer=source.partner_invoice_id.display_name, delivery_customer=source.partner_shipping_id.display_name,
                          total=source.amount_total, currency=source.currency_id.name,
                          lines=[{'id': l.id, 'product': l.name, 'internal_reference': l.product_id.default_code,
                                  'quantity': l.product_uom_qty, 'uom': l.product_uom_id.name, 'unit_price': l.price_unit,
                                  'discount': l.discount, 'taxes': l.tax_ids.mapped('name'), 'amount': l.price_total}
                                 for l in source.order_line if not l.display_type])
        elif model == 'payment.transaction':
            status = {'authorized': 'authorized', 'done': 'captured_or_completed', 'pending': 'pending',
                      'cancel': 'cancelled', 'error': 'failed'}.get(source.state, 'unknown')
            if source.state == 'done' and source.operation == 'refund':
                status = 'refunded'
            if source.operation == 'validation' and source.state == 'done':
                status = 'payment_method_validation_only'
            result.update(reference=source.reference, provider_reference=source.provider_reference,
                          date=str(source.create_date), last_state_change=str(source.last_state_change), amount=source.amount, currency=source.currency_id.name,
                          status=status, operation=source.operation,
                          method=source.payment_method_id.name if source.payment_method_id.has_access('read') else False,
                          accounting_payment_id=source.payment_id.id, source_transaction_id=source.source_transaction_id.id,
                          order_ids=source.sale_order_ids.ids, invoice_ids=source.invoice_ids.ids,
                          note='Authorization is not capture; pending and failed transactions are not successful payments.')
        elif model == 'account.payment':
            result.update(date=str(source.date), amount=source.amount, currency=source.currency_id.name,
                          payment_type=source.payment_type,
                          status={'paid': 'recorded_payment', 'reconciled': 'reconciled_payment', 'draft': 'pending', 'canceled': 'cancelled', 'rejected': 'failed'}.get(source.state, 'unknown'),
                          note='Accounting record only; this does not prove card authorization or a card refund.')
        elif model == 'account.move':
            result.update(date=str(source.invoice_date), total=source.amount_total, currency=source.currency_id.name,
                          document_type=source.move_type, payment_status=source.payment_state,
                          reversed_entry_id=source.reversed_entry_id.id,
                          note='A credit note is not proof of money returned to a card.')
        else:
            source.move_ids.check_access('read')
            result.update(scheduled_date=str(source.scheduled_date), completion_date=str(source.date_done),
                          destination=source.partner_id.display_name, order_id=source.sale_id.id,
                          destination_city=source.partner_id.city, destination_postal_code=source.partner_id.zip,
                          destination_country=source.partner_id.country_id.code,
                          return_of=source.return_id.id, backorder_of=source.backorder_id.id,
                          internal_dispatch_only=True, customer_receipt_confirmed=False,
                          carrier=source.carrier_id.name if 'carrier_id' in source._fields else False,
                          tracking=source.carrier_tracking_ref if 'carrier_tracking_ref' in source._fields else False,
                          lines=[{'product': m.product_id.display_name, 'quantity': m.quantity, 'uom': m.uom_id.name, 'state': m.state}
                                 for m in source.move_ids],
                          note='Done indicates an internal stock operation, not carrier-confirmed customer receipt. Quantities on pending operations are not delivered quantities.')
        return json.dumps(result, sort_keys=True, ensure_ascii=False)

    def _collect_source(self, case, source, category, title=None, previous=None, source_attachment=None, report=False):
        case._editable()
        case._validate_source(source)
        if category == 'delivery' and not source_attachment:
            raise ValidationError(_('An Odoo stock record or generated delivery slip is not proof of customer receipt. Select a genuine POD source document or upload it.'))
        if report and source_attachment:
            raise ValidationError(_('Choose either a source attachment or a standard report for each collection operation.'))
        snapshot = self._source_values(case, source)
        data, filename, mime = None, None, None
        if source_attachment:
            source_attachment.check_access('read')
            if source_attachment.res_model != source._name or source_attachment.res_id != source.id or source_attachment.type != 'binary' or source_attachment.res_field:
                raise ValidationError(_('Select an accessible original document attached to the selected source record.'))
            if source_attachment.company_id and source_attachment.company_id != case.company_id:
                raise ValidationError(_('The source attachment belongs to a different company.'))
            # The original attachment is never moved or modified.
            raw = source_attachment.raw
            data = raw.content if hasattr(raw, 'content') else raw
            filename, mime = source_attachment.name, source_attachment.mimetype
        if report:
            xmlid = {'sale.order': 'sale.action_report_saleorder', 'account.move': 'account.account_invoices',
                     'stock.picking': 'stock.action_report_delivery'}.get(source._name)
            if not xmlid:
                raise ValidationError(_('No supported standard document report exists for this source.'))
            # Reuse an unchanged snapshot before invoking an expensive renderer.
            existing = self.with_context(active_test=False).search([('case_id', '=', case.id), ('source_model', '=', source._name),
                ('source_res_id', '=', source.id), ('source_type', '=', 'report'), ('snapshot', '=', snapshot), ('category', '=', category)], limit=1)
            if existing:
                return existing
            data, _format = self.env['ir.actions.report'].with_context(
                report_pdf_no_attachment=True, force_report_rendering=True,
                chargeback_pdf_view=_PDF_VIEW_TOKEN)._render_qweb_pdf(xmlid, res_ids=source.ids)
            if _format != 'pdf':
                raise ValidationError(_('Configure a working standard Odoo PDF engine before collecting generated PDF documents. Structured snapshots and authorized original documents remain available.'))
            filename, mime = 'document.pdf', 'application/pdf'
        vals = dict(case_id=case.id, category=category, title=title or source.display_name,
                    source_type='report' if report else 'odoo', source_model=source._name, source_res_id=source.id,
                    source_reference=source.display_name, source_modified_at=source.write_date, snapshot=snapshot,
                    source_description=('Generated standard PDF view; embedded sales data files omitted' if report else 'Explicit authorized Odoo snapshot'),
                    evidence_date=fields.Date.context_today(self),
                    delivery_id=source.id if source._name == 'stock.picking' else False)
        # Source content identity distinguishes snapshots from selected documents.
        vals['external_reference'] = 'source_attachment:%s' % source_attachment.id if source_attachment else ('standard_report' if report else False)
        return self._insert(case, vals, data, filename, mime, previous=previous)

    def _upload(self, case, values, data, filename, mimetype=None, previous=None):
        case._editable()
        allowed = {'category', 'title', 'description', 'evidence_date', 'source_description', 'delivery_id', 'tracking_reference', 'verification_notes'}
        if set(values) - allowed:
            raise AccessError(_('Unsupported upload metadata.'))
        if not (values.get('source_description') or '').strip() or not (values.get('title') or '').strip():
            raise ValidationError(_('A factual title and original source description are required.'))
        if values.get('delivery_id'):
            case._validate_source(self.env['stock.picking'].browse(values['delivery_id']))
        return self._insert(case, dict(values, case_id=case.id, source_type='upload'), data, filename, mimetype, previous=previous)

    def _statement(self, case, values, source_type, statement, reference):
        case._editable()
        if source_type not in ('statement', 'external') or values.get('category') == 'delivery':
            raise ValidationError(_('Use a genuine document for POD. Manual statements and external references must be identified as such.'))
        if not (statement or '').strip() or len(statement) > 50000 or len(reference or '') > 1000:
            raise ValidationError(_('Enter a factual statement of at most 50,000 characters and a reference of at most 1,000 characters.'))
        if source_type == 'external' and not (reference or '').strip():
            raise ValidationError(_('Enter an informational external reference.'))
        vals = {k: v for k, v in values.items() if k in {'title', 'category', 'evidence_date', 'source_description', 'verification_notes'}}
        vals.update(case_id=case.id, source_type=source_type, description=statement, external_reference=reference,
                    snapshot=json.dumps({'manual_statement': statement, 'reference': reference, 'verified_odoo_source': False}, sort_keys=True))
        return self._insert(case, vals)

    def _insert(self, case, vals, data=None, filename=None, mimetype=None, previous=None):
        case._editable()  # Parent row lock serializes quota and duplicate checks.
        case._touch_evidence()
        if previous:
            previous = previous.with_env(self.env)
            previous.check_access('write')
            if previous.case_id != case or not previous.active or previous.category != vals.get('category'):
                raise ValidationError(_('Only an active evidence revision in the same case and category may be superseded.'))
        if vals.get('category') not in dict(CATEGORIES):
            raise ValidationError(_('Choose a valid evidence category.'))
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', case.company_id.id)], limit=1)
        file_limit = (policy.upload_limit_mb or 10) * 1024 * 1024
        quota = (policy.case_storage_limit_mb or 50) * 1024 * 1024
        history_quota = (policy.case_history_limit_mb or 250) * 1024 * 1024
        checksum = None
        if data is not None:
            mimetype = validate_file(data, filename, mimetype, file_limit, self.env._)
            checksum = hashlib.sha256(data).hexdigest()
        identity = checksum if data is not None else '%s:%s:%s:%s:%s' % (
            vals.get('category'), vals.get('source_model'), vals.get('source_res_id'), vals.get('external_reference'), vals.get('snapshot'))
        fingerprint = hashlib.sha256(identity.encode()).hexdigest()
        existing = self.with_context(active_test=False).search([('case_id', '=', case.id), ('fingerprint', '=', fingerprint)], limit=1)
        if existing:
            if not existing.active:
                raise ValidationError(_('This historical evidence already exists. Collect a genuine revised version.'))
            return existing
        if data is not None:
            used = sum(case.evidence_ids.filtered('active').mapped('file_size'))
            if used + len(data) - (previous.file_size if previous and previous.active else 0) > quota:
                raise ValidationError(_('The active evidence storage limit for this case would be exceeded.'))
            all_evidence = self.with_context(active_test=False).search([('case_id', '=', case.id)])
            if sum(all_evidence.mapped('file_size')) + len(data) > history_quota:
                raise ValidationError(_('The retained evidence storage limit for this case would be exceeded, including superseded revisions.'))
        vals.update(collected_at=fields.Datetime.now(), collected_by=self.env.uid, checksum=checksum,
                    fingerprint=fingerprint, original_filename=filename, mimetype=mimetype,
                    file_size=len(data) if data is not None else 0, verification_status='unverified',
                    revision=previous.revision + 1 if previous else 1, previous_id=previous.id if previous else False,
                    name='CB-E/%s/%s' % (case.id, fingerprint[:16]))
        clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')})
        evidence = super(Evidence, clean).create(vals)
        if data is not None:
            attachment = evidence.env['ir.attachment']._create_evidence_file(evidence, data, filename, mimetype)
            super(Evidence, evidence).write({'attachment_id': attachment.id})
        if previous:
            previous._supersede()
            for line in previous.checklist_ids:
                if line.revision == case.checklist_revision:
                    line.write({'evidence_ids': [(3, previous.id), (4, evidence.id)]})
            case._event('evidence_revised', previous=previous.name, new=evidence.name)
        case._event('evidence_uploaded' if vals['source_type'] == 'upload' else 'evidence_collected', new=evidence.name)
        return evidence

    def _supersede(self):
        self.case_id._editable()
        for evidence in self:
            if evidence.active:
                super(Evidence, evidence).write({'active': False})
                evidence.case_id._event('evidence_superseded', new=evidence.name)

    def action_supersede(self):
        self.check_access('write')
        self._supersede()
        return True

    def action_refresh(self):
        self.ensure_one()
        self.check_access('write')
        self.case_id._editable()
        if not self.active or not self.source_model or self.source_type != 'odoo' or self.external_reference:
            raise ValidationError(_('Refresh is available for active structured Odoo snapshots. Collect revised source documents explicitly.'))
        source = self.env[self.source_model].browse(self.source_res_id)
        return bool(self._collect_source(self.case_id, source, self.category, self.title, previous=self))

    def action_download(self):
        self.ensure_one()
        self.case_id._require_role()
        self.check_access('read')
        if not self.attachment_id:
            raise ValidationError(_('This is a structured snapshot without a binary document.'))
        self.attachment_id.check_access('read')
        return {'type': 'ir.actions.act_url', 'url': '/web/content/%s?download=true' % self.attachment_id.id, 'target': 'new'}
