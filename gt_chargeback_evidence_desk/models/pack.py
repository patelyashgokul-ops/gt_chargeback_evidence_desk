"""Approved-snapshot exports. No source records or filesystem trees are exported."""
import hashlib
import io
import json
import re
import zipfile
from pathlib import PurePosixPath

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from .review import canonical, digest

FOLDERS = dict(order='01_Order', payment='02_Payment', invoice='03_Invoice', shipment='04_Shipment',
    delivery='05_Proof_of_Delivery', communication='06_Customer_Communication', refund='07_Refund_and_Return')
MIME_EXT = {'application/pdf': 'pdf', 'image/png': 'png', 'image/jpeg': 'jpg'}


def sha(data):
    return hashlib.sha256(data).hexdigest()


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
    provider_id = fields.Many2one(related='case_id.provider_id', store=True, index=True)
    version = fields.Integer(required=True)
    approval_id = fields.Many2one('gt.chargeback.approval', required=True, check_company=True, ondelete='restrict')
    approval_version = fields.Integer(related='approval_id.version')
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
        fact_keys = ('reference', 'state', 'order_date', 'total', 'amount', 'currency', 'date', 'status',
            'operation', 'payment_type', 'document_type', 'payment_status', 'completion_date', 'carrier', 'tracking',
            'manual_statement', 'note')
        for row in material['evidence']:
            if row['id'] not in approved:
                continue
            m = approved[row['id']]
            snapshot = json.loads(row.get('snapshot') or '{}')
            facts = {k: snapshot[k] for k in fact_keys if snapshot.get(k) is not None and snapshot.get(k) is not False}
            lines = [{k: line[k] for k in ('product', 'quantity', 'uom', 'unit_price', 'amount') if k in line}
                for line in snapshot.get('lines', [])]
            evidence.append({'reference': m['stable_id'], 'title': m['title'], 'category': m['category'],
                'date': m['date'], 'filename': m['filename'], 'size': m['size'], 'facts': facts, 'lines': lines})
        return {'merchant': payload.get('external_business', {}), 'dispute': material['external_dispute_id'],
            'transaction': material['transaction_reference'], 'reason': material['reason']['name'],
            'amount': material['disputed_amount'], 'currency': material['currency']['name'],
            'deadline': material['response_deadline'], 'transaction_at': material['transaction_at'],
            'original_amount': material['original_amount'] if material['original_amount_verified'] else 'Unknown',
            'merchant_reference': material['provider_account']['merchant_reference'],
            'items': [{k: r[k] for k in ('description', 'quantity', 'price')} for r in material['items']],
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
                previous.action_verify_integrity()
                return previous
            if reason.strip():
                case._require_role(manager=True)
            policy = case._policy()
            policy.lock_for_update()
            policy.invalidate_recordset()
            pdf_limit = policy.pdf_limit_mb * 1024**2
            zip_limit = policy.zip_limit_mb * 1024**2
            ext = self._external(approval)
            files, entries, used = [], [], set()
            for row in approval.manifest_ids.sorted('id'):
                e, m = row.evidence_id, row.manifest
                e.check_access('read')
                if e.case_id != case or e.revision != row.revision:
                    raise ValidationError(_('Approved evidence revision does not belong to this case.'))
                e._verify_integrity()
                if not e.attachment_id:
                    continue
                data = e.attachment_id.raw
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
                next(r for r in ext['evidence'] if r['reference'] == m['stable_id'])['filename'] = path
            if sum(len(data) for _, data in files) > zip_limit:
                raise ValidationError(_('Approved files exceed the ZIP size limit; no evidence was omitted.'))
            if previous:
                previous._update_history({'current': False, 'status': 'superseded', 'invalidation_reason': reason,
                    'invalidated_by': self.env.uid, 'invalidated_at': fields.Datetime.now()})
            now = fields.Datetime.now()
            version = max(case.pack_ids.mapped('version') or [0]) + 1
            pack = self._insert_history({'name': '%s/PACK/%03d' % (case.name, version), 'case_id': case.id,
                'version': version, 'approval_id': approval.id, 'package_type': approval.payload['material']['response_decision'],
                'response_decision': approval.payload['material']['response_decision'], 'status': 'generating',
                'generated_by': self.env.uid, 'generated_at': now, 'dispute_reference': ext['dispute'],
                'disputed_amount': float(ext['amount']), 'currency_id': case.currency_id.id,
                'deadline': approval.payload['material']['response_deadline'], 'external_payload': ext,
                'response_fingerprint': digest(ext['response']), 'disclosure_confirmed_by': self.env.uid,
                'disclosure_confirmed_at': now, 'replacement_reason': reason})
            pdf, _format = self.env['ir.actions.report']._render_qweb_pdf('gt_chargeback_evidence_desk.report_response', pack.ids)
            if not pdf.startswith(b'%PDF-') or len(pdf) > pdf_limit:
                raise ValidationError(_('Response PDF is invalid or exceeds the configured size limit.'))
            root = re.sub(r'[^\w-]', '_', pack.name) + '/'
            index = 'Dispute: %s\nPackage: %s\n\n' % (ext['dispute'], pack.name)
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
                'report_filename': '00_Dispute_Response.pdf', 'report_checksum': sha(pdf), 'evidence': entries,
                'archive_entries': {root + path: sha(data) for path, data in content}, 'external_fingerprint': digest(ext)}
            attachments = self.env['ir.attachment']
            pdf_att = attachments._create_pack_file(pack, pdf, 'Dispute_Response.pdf', 'application/pdf')
            zip_att = attachments._create_pack_file(pack, zipped, 'Evidence_Package.zip', 'application/zip')
            pack._update_history({'pdf_id': pdf_att.id, 'zip_id': zip_att.id, 'pdf_checksum': sha(pdf),
                'zip_checksum': sha(zipped), 'manifest': manifest, 'fingerprint': digest(manifest),
                'external_index': index, 'evidence_count': len(ext['evidence']), 'total_size': len(pdf) + len(zipped),
                'status': 'generated', 'current': True})
            self._eligible(case)
            pack.action_verify_integrity()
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

    def action_verify_integrity(self):
        self._access()
        m = self.manifest or {}
        if (digest(m) != self.fingerprint or digest(self.external_payload) != m.get('external_fingerprint') or
                digest(self.approval_id.payload) != self.approval_id.fingerprint or
                m.get('approval_fingerprint') != self.approval_id.fingerprint or m.get('approval') != self.approval_id.id or
                not self.pdf_id or not self.zip_id or sha(self.pdf_id.raw) != self.pdf_checksum or sha(self.zip_id.raw) != self.zip_checksum or
                m.get('report_checksum') != self.pdf_checksum):
            raise ValidationError(_('Package integrity failed. Investigate and use controlled regeneration.'))
        try:
            with zipfile.ZipFile(io.BytesIO(self.zip_id.raw)) as archive:
                names = archive.namelist()
                if len(names) != len(set(names)) or set(names) != set(m['archive_entries']):
                    raise ValueError('Archive entry mismatch')
                for info in archive.infolist():
                    path = PurePosixPath(info.filename)
                    if path.is_absolute() or '..' in path.parts or info.file_size > self.total_size or sha(archive.read(info)) != m['archive_entries'][info.filename]:
                        raise ValueError('Archive content mismatch')
            expected = self.approval_id.payload['evidence']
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

    def _download(self, kind):
        self._access()
        self.action_verify_integrity()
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

    @api.constrains('res_model', 'res_id', 'public', 'access_token', 'company_id', 'chargeback_pack_id', 'type', 'url', 'res_field')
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
