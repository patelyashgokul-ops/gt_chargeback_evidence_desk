"""Protect only evidence attachments; unrelated attachments retain core behavior."""
from odoo import api, fields, models, _
from odoo.exceptions import AccessError


class Attachment(models.Model):
    _inherit = 'ir.attachment'

    chargeback_evidence_id = fields.Many2one('gt.chargeback.evidence', readonly=True, ondelete='restrict', index=True)

    @api.depends('res_model', 'res_id', 'chargeback_evidence_id')
    def _compute_chargeback_case(self):
        super()._compute_chargeback_case()
        for record in self.filtered('chargeback_evidence_id'):
            record.chargeback_case_id = record.chargeback_evidence_id.case_id

    @api.constrains('res_model', 'res_id', 'public', 'access_token', 'chargeback_case_id', 'chargeback_evidence_id', 'company_id')
    def _check_private_chargeback_attachment(self):
        normal = self.filtered(lambda a: not a.chargeback_evidence_id)
        super(Attachment, normal)._check_private_chargeback_attachment()
        for attachment in self.filtered('chargeback_evidence_id'):
            evidence = attachment.chargeback_evidence_id
            if (attachment.res_model != evidence._name or attachment.res_id != evidence.id or
                    attachment.public or attachment.access_token or attachment.company_id != evidence.company_id or
                    attachment.chargeback_case_id != evidence.case_id or attachment.type != 'binary' or attachment.url or attachment.res_field):
                raise AccessError(_('Evidence files must retain their private case identity.'))

    @api.model_create_multi
    def create(self, vals_list):
        if any(v.get('res_model', self.env.context.get('default_res_model')) == 'gt.chargeback.evidence'
               or v.get('chargeback_evidence_id', self.env.context.get('default_chargeback_evidence_id')) for v in vals_list):
            raise AccessError(_('Evidence files can only be created through validated evidence collection.'))
        return super().create(vals_list)

    def _create_evidence_file(self, evidence, data, filename, mimetype):
        evidence.ensure_one()
        evidence.check_access('write')
        evidence.case_id._editable()
        # No elevation. Bypass this public create guard only after private
        # evidence validation; disable core image rewriting to preserve bytes.
        return super(Attachment, self.with_context(image_no_postprocess=True)).create({
            'name': filename, 'raw': data, 'mimetype': mimetype,
            'res_model': evidence._name, 'res_id': evidence.id,
            'chargeback_evidence_id': evidence.id, 'company_id': evidence.company_id.id,
            'public': False, 'type': 'binary'})

    def write(self, vals):
        # Inspect protection metadata under sudo only; never expose file data.
        if self.sudo().filtered(lambda a: a.chargeback_evidence_id or a.res_model == 'gt.chargeback.evidence') or vals.get('res_model') == 'gt.chargeback.evidence' or vals.get('chargeback_evidence_id'):
            raise AccessError(_('Collected evidence attachments cannot be modified or reassigned.'))
        return super().write(vals)

    def unlink(self):
        if self.sudo().filtered(lambda a: a.chargeback_evidence_id or a.res_model == 'gt.chargeback.evidence'):
            raise AccessError(_('Collected evidence files cannot be deleted.'))
        return super().unlink()

    def copy(self, default=None):
        if self.sudo().filtered('chargeback_evidence_id'):
            raise AccessError(_('Collect a separate authorized snapshot rather than duplicating an evidence attachment.'))
        return super().copy(default)


class Binary(models.AbstractModel):
    _inherit = 'ir.binary'

    def _find_record(self, xmlid=None, res_model='ir.attachment', res_id=None, access_token=None, field=None):
        record = super()._find_record(xmlid, res_model, res_id, access_token, field)
        # Core accepts limited-field tokens before record access. Revalidate
        # with the requesting environment so tokens never bypass this boundary.
        original = record.with_env(self.env)
        if original._name == 'ir.attachment':
            case = original.sudo().chargeback_case_id
            if case:
                case = case.with_env(self.env)
                case._require_role()
                case.check_access('read')
                original.check_access('read')
        return record
