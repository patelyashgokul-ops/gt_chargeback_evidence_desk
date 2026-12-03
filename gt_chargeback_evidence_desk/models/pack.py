"""Approved-snapshot exports. No source records or filesystem trees are exported."""
import hashlib
from decimal import Decimal
import io
import json
import re
import zipfile
from pathlib import PurePosixPath

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from .review import canonical, digest

_PACK_RENDER_TOKEN = object()

FOLDERS = dict(order='01_Order', payment='02_Payment', invoice='03_Invoice', shipment='04_Shipment',
    delivery='05_Proof_of_Delivery', communication='06_Customer_Communication', refund='07_Refund_and_Return')
MIME_EXT = {'application/pdf': 'pdf', 'image/png': 'png', 'image/jpeg': 'jpg'}


def binary_bytes(value):
    return value.content if hasattr(value, 'content') else value


def sha(data):
    return hashlib.sha256(binary_bytes(data)).hexdigest()


def safe_name(name, mime):
    if mime not in MIME_EXT:
        raise ValidationError('Only validated PDF, PNG and JPEG evidence can be exported.')
    stem = re.sub(r'[^\w -]', '_', str(name or 'Evidence').replace('\\', '/').split('/')[-1].rsplit('.', 1)[0])
    return (stem.strip(' _-')[:100] or 'Evidence') + '.' + MIME_EXT[mime]


class Pack(models.Model):
    _name = 'gt.chargeback.pack'
    _inherit = 'gt.chargeback.review.history'
    _description = 'Immutable approved evidence package'
    _check_company_auto = True
    _order = 'id desc'

    name = fields.Char(required=True)
    case_id = fields.Many2one('gt.chargeback.case', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    provider_id = fields.Many2one('gt.chargeback.provider', required=True, check_company=True, ondelete='restrict', index=True)
    version = fields.Integer(required=True)
    approval_id = fields.Many2one('gt.chargeback.approval', required=True, check_company=True, ondelete='restrict')
    approval_version = fields.Integer(related='approval_id.version', string='Approval version')
    review_id = fields.Many2one(related='approval_id.review_id')
    package_type = fields.Selection([('contest', 'Contest dispute'), ('accept', 'Accept documentation')], required=True)
    status = fields.Selection([(s, s.title()) for s in ('generating', 'generated', 'failed', 'invalidated', 'superseded')], required=True)
    current = fields.Boolean(default=False, index=True)
    generated_by = fields.Many2one('res.users', required=True, ondelete='restrict')
    generated_at = fields.Datetime(required=True)
    dispute_reference = fields.Char(required=True)
    disputed_amount = fields.Monetary(required=True)
    currency_id = fields.Many2one('res.currency', required=True)
    deadline = fields.Datetime()
    response_decision = fields.Char(required=True)
    response_fingerprint = fields.Char(required=True)
    evidence_count = fields.Integer()
    total_size = fields.Integer()
    pdf_id = fields.Many2one('ir.attachment', ondelete='restrict')
    zip_id = fields.Many2one('ir.attachment', ondelete='restrict')
    pdf_checksum = fields.Char()
    zip_checksum = fields.Char()
    manifest = fields.Json()
    fingerprint = fields.Char()
    schema_version = fields.Integer(default=1, required=True)
    external_payload = fields.Json(required=True)
    external_index = fields.Text()
    disclosure_confirmed_by = fields.Many2one('res.users', required=True, ondelete='restrict')
    disclosure_confirmed_at = fields.Datetime(required=True)
    replacement_reason = fields.Text()
    invalidation_reason = fields.Text()
    invalidated_by = fields.Many2one('res.users', ondelete='restrict')
    invalidated_at = fields.Datetime()
    _version_unique = models.Constraint('UNIQUE(case_id, version)', 'Package version already exists.')
    _current_unique = models.UniqueIndex('(case_id) WHERE current', 'Only one current package is allowed.')

    @api.model
    def _eligible(self, case):
        case.ensure_one()
        case._require_role()
        case.check_access('write')
        if case.company_id not in self.env.companies or case.state not in ('approved', 'pack_ready', 'submitted'):
            raise ValidationError(_('An accessible approved case is required.'))
        approval = case.current_approval_id
        if not approval:
            raise ValidationError(_('Obtain internal approval first.'))
        if not approval.payload.get('external_business', {}).get('name'):
            raise ValidationError(_('This legacy approval lacks approved merchant information. Reopen and obtain renewed approval before package generation.'))
        result = approval.check_usability()
        if not result['usable']:
            raise ValidationError(_('Renew approval before packaging: %s', ', '.join(result['reasons'])))
        return approval

    @api.model
    def _external(self, approval):
        """Allowlist export fields; never export raw review payloads or internal notes."""
        payload, material = approval.payload, approval.payload['material']
        approved = {r['evidence_id']: r for r in payload['evidence']}
        evidence = []
        digits = max(0, -Decimal(str(material['currency']['rounding'])).normalize().as_tuple().exponent)
        currency_name = material['currency']['name']
        labels = {'out_invoice': 'Customer invoice', 'out_refund': 'Customer credit note'}
        fact_keys = ('reference', 'state', 'order_date', 'total', 'amount', 'currency', 'date', 'status',
            'operation', 'payment_type', 'document_type', 'payment_status', 'completion_date', 'carrier', 'tracking',
            'manual_statement', 'note')
        for row in material['evidence']:
            if row['id'] not in approved:
                continue
            m = approved[row['id']]
            snapshot = json.loads(row.get('snapshot') or '{}')
            facts = {k: snapshot[k] for k in fact_keys if snapshot.get(k) is not None and snapshot.get(k) is not False}
            for key in ('amount', 'total'):
                if key in facts and snapshot.get('currency') == currency_name:
                    facts[key] = ('{:,.%sf} %%s' % digits).format(facts[key]) % currency_name
            for key in ('state', 'status', 'operation', 'document_type', 'payment_status'):
                if key in facts:
                    facts[key] = labels.get(facts[key], str(facts[key]).replace('_', ' ').capitalize())
            lines = [{k: line[k] for k in ('product', 'quantity', 'uom', 'unit_price', 'amount') if k in line}
                for line in snapshot.get('lines', [])]
            for line, source_line in zip(lines, snapshot.get('lines', [])):
                line['product'] = line.get('product') or source_line.get('internal_reference') or 'Description not captured in approved snapshot'
                if 'amount' in line and snapshot.get('currency') == currency_name:
                    line['amount'] = ('{:,.%sf} %%s' % digits).format(line['amount']) % currency_name
            evidence.append({'reference': 'EVID-%03d' % (len(evidence) + 1), 'title': m['title'], 'category': m['category'],
                'date': m['date'], 'filename': m['filename'], 'size': m['size'], 'facts': facts, 'lines': lines})
        return {'merchant': payload.get('external_business', {}), 'dispute': material['external_dispute_id'],
            'transaction': material['transaction_reference'], 'reason': material['reason']['name'],
            'amount': material['disputed_amount'], 'currency': material['currency']['name'],
            'deadline': material['response_deadline'], 'transaction_at': material['transaction_at'],
            'original_amount': material['original_amount'] if material['original_amount_verified'] else 'Unknown',
            'merchant_reference': material['provider_account']['merchant_reference'],
            'items': [dict({k: r[k] for k in ('description', 'quantity', 'price')}, original_quantity=r.get('original_quantity') if r.get('quantity_verified') else 'Unknown') for r in material['items']],
            'response': material.get('response_draft') if material['response_decision'] == 'contest' else material.get('accept_explanation'),
            'sections': {k: material.get(k) for k in ('transaction_summary', 'merchant_position', 'communication_summary',
                'fulfillment_explanation', 'refund_explanation', 'factual_notes')},
            'limitations': [e['explanation'] for e in payload['exceptions']], 'evidence': evidence}

    @api.model
    def _generate(self, case, disclosure=False, reason=''):
        with self.env.cr.savepoint():
            case._review_lock()
            approval = self._eligible(case)
            if not disclosure:
                raise ValidationError(_('Review the complete disclosure preview and confirm all included documents are appropriate for external use.'))
            previous = case.pack_ids.filtered('current')
            if previous and not reason.strip():
                if previous.approval_id != approval or previous.status != 'generated':
                    raise ValidationError(_('The current package does not represent this approval. Investigate and authorize a replacement with a reason.'))
                previous._verify_package_integrity()
                return previous
            if reason.strip():
                case._require_role(manager=True)
            if case.state == 'submitted':
                raise ValidationError(_('Authorize an amendment before generating another submission package.'))
            case._event('pack_requested', new=approval.name)
            policy = case._policy()
            policy.lock_for_update()
            policy.invalidate_recordset()
            pdf_limit = policy.pdf_limit_mb * 1024**2
            zip_limit = policy.zip_limit_mb * 1024**2
            if len(approval.manifest_ids) > 500 or len(canonical(approval.payload).encode('utf-8')) > 5 * 1024**2:
                raise ValidationError(_('Approval exceeds bounded package rendering limits (500 evidence records / 5 MB snapshot).'))
            ext = self._external(approval)
            files, entries, used = [], [], set()
            approved_ids = {r['evidence_id'] for r in approval.payload['evidence']}
            external_positions = {r['id']: n for n, r in enumerate(r for r in approval.payload['material']['evidence'] if r['id'] in approved_ids)}
            for row in approval.manifest_ids.sorted('id'):
                e, m = row.evidence_id, row.manifest
                e.check_access('read')
                if e.case_id != case or e.revision != row.revision:
                    raise ValidationError(_('Approved evidence revision does not belong to this case.'))
                e._verify_integrity()
                if not e.attachment_id:
                    continue
                data = binary_bytes(e.attachment_id.raw)
                if len(data) != m['size'] or sha(data) != m['checksum']:
                    raise ValidationError(_('Approved file checksum or size mismatch: %s', e.name))
                filename = safe_name(m['filename'], m['mime'])
                folder = FOLDERS.get(m['category'], '08_Policies_and_Other')
                stem, suffix = filename.rsplit('.', 1)
                i, path = 1, folder + '/' + filename
                while path.casefold() in used:
                    i += 1
                    path = '%s/%s_%03d.%s' % (folder, stem, i, suffix)
                used.add(path.casefold())
                files.append((path, data))
                entries.append(dict(m, export_filename=path, revision=row.revision))
                ext['evidence'][external_positions[e.id]]['filename'] = path
            if sum(len(data) for _, data in files) > zip_limit:
                raise ValidationError(_('Approved files exceed the ZIP size limit; no evidence was omitted.'))
            if previous:
                case._event('pack_superseded', new=previous.name, reason=reason)
                previous._update_history({'current': False, 'status': 'superseded', 'invalidation_reason': reason,
                    'invalidated_by': self.env.uid, 'invalidated_at': fields.Datetime.now()})
            now = fields.Datetime.now()
            version = max(case.pack_ids.mapped('version') or [0]) + 1
            pack = self._insert_history({'name': '%s/PACK/%03d' % (case.name, version), 'case_id': case.id,
                'version': version, 'provider_id': case.provider_id.id, 'approval_id': approval.id, 'package_type': approval.payload['material']['response_decision'],
                'response_decision': approval.payload['material']['response_decision'], 'status': 'generating',
                'generated_by': self.env.uid, 'generated_at': now, 'dispute_reference': ext['dispute'],
                'disputed_amount': float(ext['amount']), 'currency_id': case.currency_id.id,
                'deadline': approval.payload['material']['response_deadline'], 'external_payload': ext,
                'response_fingerprint': digest(ext['response']), 'disclosure_confirmed_by': self.env.uid,
                'disclosure_confirmed_at': now, 'replacement_reason': reason})
            pdf, _format = self.env['ir.actions.report'].with_context(force_report_rendering=True, report_pdf_no_attachment=True, chargeback_pack_render=_PACK_RENDER_TOKEN)._render_qweb_pdf('gt_chargeback_evidence_desk.report_response', pack.ids)
            if not pdf.startswith(b'%PDF-') or len(pdf) > pdf_limit:
                raise ValidationError(_('Response PDF is invalid or exceeds the configured size limit.'))
            root = re.sub(r'[^\w-]', '_', pack.name) + '/'
            index = 'Dispute: %s\nPackage: %s\n\n' % (ext['dispute'], pack.name)
            if ext['merchant'].get('external_index_note'):
                index += ext['merchant']['external_index_note'] + '\n\n'
            for e in ext['evidence']:
                index += '%s | %s | %s | %s | %s\n' % (e['reference'], e['title'], e['category'], e['date'], e['filename'] or 'Approved facts in response PDF')
            for entry in entries:
                index += 'SHA-256 %s: %s\n' % (entry['export_filename'], entry['checksum'])
            content = [('00_Dispute_Response.pdf', pdf)] + files + [('Evidence_Index.txt', index.encode('utf-8'))]
            output = io.BytesIO()
            with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_STORED) as archive:
                for path, data in content:
                    archive.writestr(root + path, data)
                    if output.tell() > zip_limit:
                        raise ValidationError(_('ZIP size limit exceeded; approved bytes were preserved.'))
            zipped = output.getvalue()
            if len(zipped) > zip_limit:
                raise ValidationError(_('ZIP size limit exceeded.'))
            manifest = {'schema': 1, 'name': pack.name, 'company': case.company_id.id, 'case': case.id,
                'approval': approval.id, 'approval_fingerprint': approval.fingerprint,
                'generated_at': fields.Datetime.to_string(now), 'generated_by': self.env.uid,
                'type': pack.package_type, 'response_decision': pack.response_decision,
                'report_filename': '00_Dispute_Response.pdf', 'report_checksum': sha(pdf), 'zip_checksum': sha(zipped), 'evidence': entries,
                'approved_revisions': [r.manifest for r in approval.manifest_ids.sorted('id')],
                'configuration': {'pdf_limit_mb': policy.pdf_limit_mb, 'zip_limit_mb': policy.zip_limit_mb, 'filename_prefix': policy.export_filename_prefix},
                'archive_entries': {root + path: sha(data) for path, data in content}, 'external_fingerprint': digest(ext)}
            attachments = self.env['ir.attachment']
            pdf_att = attachments._create_pack_file(pack, pdf, policy.export_filename_prefix + '_' + root[:-1] + '_Response.pdf', 'application/pdf')
            zip_att = attachments._create_pack_file(pack, zipped, policy.export_filename_prefix + '_' + root[:-1] + '_Evidence.zip', 'application/zip')
            pack._update_history({'pdf_id': pdf_att.id, 'zip_id': zip_att.id, 'pdf_checksum': sha(pdf),
                'zip_checksum': sha(zipped), 'manifest': manifest, 'fingerprint': digest(manifest),
                'external_index': index, 'evidence_count': len(ext['evidence']), 'total_size': len(pdf) + len(zipped),
                'status': 'generated', 'current': True})
            self._eligible(case)
            pack._verify_package_integrity()
            case._workflow_write({'state': 'pack_ready'})
            case._event('pack_generated', new=pack.name, reason=reason)
            return pack

    def _access(self):
        self.ensure_one()
        self.check_access('read')
        self.case_id._require_role()
        self.case_id.check_access('read')
        if self.company_id not in self.env.companies:
            raise AccessError(_('Package company is not accessible.'))

    def _verify_package_integrity(self):
        self._access()
        m = self.manifest or {}
        if (digest(m) != self.fingerprint or digest(self.external_payload) != m.get('external_fingerprint') or
                digest(self.approval_id.payload) != self.approval_id.fingerprint or
                m.get('approval_fingerprint') != self.approval_id.fingerprint or m.get('approval') != self.approval_id.id or
                not self.pdf_id or not self.zip_id or sha(self.pdf_id.raw) != self.pdf_checksum or sha(self.zip_id.raw) != self.zip_checksum or
                m.get('report_checksum') != self.pdf_checksum or m.get('zip_checksum') != self.zip_checksum or
                m.get('name') != self.name or m.get('case') != self.case_id.id or m.get('company') != self.company_id.id or
                self.response_fingerprint != digest(self.external_payload['response'])):
            raise ValidationError(_('Package integrity failed. Investigate and use controlled regeneration.'))
        try:
            with zipfile.ZipFile(io.BytesIO(binary_bytes(self.zip_id.raw))) as archive:
                names = archive.namelist()
                if len(names) != len(set(names)) or set(names) != set(m['archive_entries']):
                    raise ValueError('Archive entry mismatch')
                for info in archive.infolist():
                    path = PurePosixPath(info.filename)
                    if path.is_absolute() or '..' in path.parts or info.file_size > self.total_size or sha(archive.read(info)) != m['archive_entries'][info.filename]:
                        raise ValueError('Archive content mismatch')
            expected = self.approval_id.payload['evidence']
            if m.get('approved_revisions') != [r.manifest for r in self.approval_id.manifest_ids.sorted('id')]:
                raise ValueError('Approved revisions differ from package manifest')
            if {r.evidence_id.id for r in self.approval_id.manifest_ids} != {e['evidence_id'] for e in expected}:
                raise ValueError('Approval manifest incomplete')
            binary = []
            for row in self.approval_id.manifest_ids:
                row.evidence_id._verify_integrity()
                if row.manifest not in expected or row.revision != row.evidence_id.revision or row.evidence_id.case_id != self.case_id:
                    raise ValueError('Revision mismatch')
                if row.evidence_id.attachment_id:
                    binary.append(row.evidence_id.id)
            if set(binary) != {e['evidence_id'] for e in m['evidence']}:
                raise ValueError('Manifest evidence mismatch')
            for entry in m['evidence']:
                original = next(e for e in expected if e['evidence_id'] == entry['evidence_id'])
                if any(entry[k] != v for k, v in original.items()):
                    raise ValueError('Manifest metadata mismatch')
        except (ValueError, KeyError, zipfile.BadZipFile) as exc:
            raise ValidationError(_('Package archive or manifest integrity failed: %s', str(exc))) from exc
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {'title': _('File integrity verified'),
            'message': _('Historical integrity is separate from current submission eligibility. SHA-256 is not a legal signature.'), 'type': 'success'}}

    def action_verify_integrity(self):
        result = self._verify_package_integrity()
        self.case_id._event('pack_integrity_verified', new=self.name)
        return result

    def _download(self, kind):
        self._access()
        self._verify_package_integrity()
        return {'type': 'ir.actions.act_url', 'url': '/web/content/%s?download=true' % self[kind].id, 'target': 'new'}

    def action_download_pdf(self):
        return self._download('pdf_id')

    def action_download_zip(self):
        return self._download('zip_id')

    def action_evidence(self):
        self._access()
        return {'type': 'ir.actions.act_window', 'name': _('Individual approved evidence'), 'res_model': 'gt.chargeback.approval.evidence',
            'view_mode': 'list,form', 'domain': [('approval_id', '=', self.approval_id.id)]}

    def action_manifest(self):
        self._access()
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id, 'view_mode': 'form'}


class Attachment(models.Model):
    _inherit = 'ir.attachment'

    chargeback_pack_id = fields.Many2one('gt.chargeback.pack', readonly=True, ondelete='restrict', index=True)

    @api.depends('res_model', 'res_id', 'chargeback_evidence_id', 'chargeback_pack_id')
    def _compute_chargeback_case(self):
        super()._compute_chargeback_case()
        for record in self.filtered('chargeback_pack_id'):
            record.chargeback_case_id = record.chargeback_pack_id.case_id

    @api.constrains('res_model', 'res_id', 'public', 'access_token', 'company_id', 'chargeback_pack_id', 'type', 'url', 'res_field', 'chargeback_case_id', 'chargeback_evidence_id')
    def _check_private_chargeback_attachment(self):
        super(Attachment, self.filtered(lambda a: not a.chargeback_pack_id))._check_private_chargeback_attachment()
        for a in self.filtered('chargeback_pack_id'):
            p = a.chargeback_pack_id
            if (a.res_model != p._name or a.res_id != p.id or a.company_id != p.company_id or a.chargeback_case_id != p.case_id or
                    a.public or a.access_token or a.type != 'binary' or a.url or a.res_field or a.chargeback_evidence_id):
                raise AccessError(_('Package files must retain their private immutable case identity.'))

    @api.model_create_multi
    def create(self, vals_list):
        if any(v.get('chargeback_pack_id', self.env.context.get('default_chargeback_pack_id')) or
               v.get('res_model', self.env.context.get('default_res_model')) == 'gt.chargeback.pack' for v in vals_list):
            raise AccessError(_('Package attachments are created only by package generation.'))
        return super().create(vals_list)

    def _create_pack_file(self, pack, data, filename, mime):
        pack._access()
        return super(Attachment, self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')},
            image_no_postprocess=True)).create({'name': filename, 'raw': data, 'mimetype': mime,
                'company_id': pack.company_id.id, 'res_model': pack._name, 'res_id': pack.id, 'chargeback_pack_id': pack.id,
                'public': False, 'type': 'binary'})

    def write(self, vals):
        if self.sudo().filtered(lambda a: a.chargeback_pack_id or a.res_model == 'gt.chargeback.pack') or vals.get('chargeback_pack_id') or vals.get('res_model') == 'gt.chargeback.pack':
            raise AccessError(_('Generated package files cannot be modified.'))
        return super().write(vals)

    def unlink(self):
        if self.sudo().filtered(lambda a: a.chargeback_pack_id or a.res_model == 'gt.chargeback.pack'):
            raise AccessError(_('Historical package files cannot be deleted.'))
        return super().unlink()

    def copy(self, default=None):
        if self.sudo().filtered(lambda a: a.chargeback_pack_id or a.res_model == 'gt.chargeback.pack'):
            raise AccessError(_('Use controlled package regeneration.'))
        return super().copy(default)



class ResponseReport(models.Model):
    _inherit = 'ir.actions.report'

    def _render_qweb_pdf(self, report_ref, res_ids=None, data=None):
        report = self._get_report(report_ref)
        if report.report_name == 'gt_chargeback_evidence_desk.response_document':
            ids = [res_ids] if isinstance(res_ids, int) else res_ids or []
            if len(ids) != 1:
                raise ValidationError(_('Download one immutable response package at a time.'))
            pack = self.env['gt.chargeback.pack'].browse(ids)
            pack._access()
            if pack.status != 'generating':
                pack._verify_package_integrity()
                return binary_bytes(pack.pdf_id.raw), 'pdf'
            if self.env.context.get('chargeback_pack_render') is not _PACK_RENDER_TOKEN:
                raise AccessError(_('PDF creation is restricted to the package generation service.'))
        return super()._render_qweb_pdf(report_ref, res_ids=res_ids, data=data)

    def _get_layout(self):
        # Supported report-layout hook, restricted to this report. All styles
        # are embedded so report rendering needs no HTTP assets or remote URLs.
        if len(self) == 1 and self.report_name == 'gt_chargeback_evidence_desk.response_document':
            return self.env.ref('gt_chargeback_evidence_desk.response_minimal_layout')
        return super()._get_layout()
