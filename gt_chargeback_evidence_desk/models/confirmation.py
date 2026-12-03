"""Private supporting documents for external confirmations, separate from approved evidence."""
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from .evidence import validate_file
from .pack import sha

PROTECTED = ('gt.chargeback.submission', 'gt.chargeback.outcome', 'gt.chargeback.financial.event', 'gt.chargeback.settlement')


class History(models.AbstractModel):
    _inherit = 'gt.chargeback.external.history'

    supporting_file_id = fields.Many2one('ir.attachment', ondelete='restrict', readonly=True)
    supporting_file_checksum = fields.Char(readonly=True)

    def _verify_confirmation(self):
        for record in self:
            if record.supporting_file_id and sha(record.supporting_file_id.raw) != record.supporting_file_checksum:
                raise ValidationError(_('Supporting confirmation document checksum mismatch.'))

    def _attach_confirmation(self, data, filename):
        self.ensure_one()
        self.case_id._require_role()
        self.case_id.check_access('write')
        if self.supporting_file_id:
            raise ValidationError(_('Supporting confirmation documents cannot be replaced.'))
        limit = self.case_id._policy().upload_limit_mb * 1024**2
        mime = validate_file(data, filename, None, limit, self.env._)
        attachment = self.env['ir.attachment']._create_confirmation_file(self, data, filename, mime)
        self._update_history({'supporting_file_id': attachment.id, 'supporting_file_checksum': sha(data)})


class Attachment(models.Model):
    _inherit = 'ir.attachment'

    chargeback_confirmation_case_id = fields.Many2one('gt.chargeback.case', readonly=True, ondelete='restrict', index=True)

    @api.depends('res_model', 'res_id', 'chargeback_pack_id', 'chargeback_evidence_id', 'chargeback_confirmation_case_id')
    def _compute_chargeback_case(self):
        super()._compute_chargeback_case()
        for a in self.filtered('chargeback_confirmation_case_id'):
            a.chargeback_case_id = a.chargeback_confirmation_case_id

    @api.constrains('res_model', 'res_id', 'company_id', 'public', 'access_token', 'chargeback_confirmation_case_id', 'type', 'res_field', 'url', 'chargeback_case_id', 'chargeback_evidence_id', 'chargeback_pack_id')
    def _check_private_chargeback_attachment(self):
        normal = self.filtered(lambda a: a.res_model not in PROTECTED and not a.chargeback_confirmation_case_id)
        super(Attachment, normal)._check_private_chargeback_attachment()
        for a in self - normal:
            if a.res_model not in PROTECTED or not a.res_id:
                raise AccessError(_('Invalid external confirmation identity.'))
            record = self.env[a.res_model].browse(a.res_id)
            if (not record.exists() or a.chargeback_confirmation_case_id != record.case_id or
                a.chargeback_case_id != record.case_id or a.company_id != record.company_id or
                a.public or a.access_token or a.type != 'binary' or a.url or a.res_field or a.chargeback_pack_id or a.chargeback_evidence_id):
                raise AccessError(_('External confirmation documents must remain private and immutable.'))

    @api.model_create_multi
    def create(self, vals_list):
        if any(v.get('res_model', self.env.context.get('default_res_model')) in PROTECTED or
            v.get('chargeback_confirmation_case_id', self.env.context.get('default_chargeback_confirmation_case_id')) for v in vals_list):
            raise AccessError(_('Use a controlled external confirmation action to attach documentation.'))
        return super().create(vals_list)

    def _create_confirmation_file(self, record, data, filename, mime):
        record.check_access('read')
        record.case_id._require_role()
        record.case_id.check_access('write')
        return super(Attachment, self.with_context({k: v for k,v in self.env.context.items() if not k.startswith('default_')},
            image_no_postprocess=True)).create({'name': filename, 'raw': data, 'mimetype': mime,
                'company_id': record.company_id.id, 'res_model': record._name, 'res_id': record.id,
                'chargeback_confirmation_case_id': record.case_id.id, 'public': False, 'type': 'binary'})

    def write(self, vals):
        if self.sudo().filtered(lambda a: a.res_model in PROTECTED or a.chargeback_confirmation_case_id) or vals.get('res_model') in PROTECTED or vals.get('chargeback_confirmation_case_id'):
            raise AccessError(_('Confirmation documents cannot be modified.'))
        return super().write(vals)

    def unlink(self):
        if self.sudo().filtered(lambda a: a.res_model in PROTECTED or a.chargeback_confirmation_case_id):
            raise AccessError(_('Confirmation documents cannot be deleted.'))
        return super().unlink()

    def copy(self, default=None):
        if self.sudo().filtered(lambda a: a.res_model in PROTECTED or a.chargeback_confirmation_case_id):
            raise AccessError(_('Confirmation documents cannot be copied.'))
        return super().copy(default)
