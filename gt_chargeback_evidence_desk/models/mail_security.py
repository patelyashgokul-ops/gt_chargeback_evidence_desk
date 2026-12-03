"""Keep standard mail access paths inside the case security boundary.

Core mail grants recipients access independently of the source document.
Explicit case relations let global rules also cover former recipients, users
whose roles changed, and attachments reached through generic mail endpoints.
"""
from odoo import api, fields, models, _
from odoo.exceptions import AccessError


def validate_link(record, model):
    expected = record.res_id if model == 'gt.chargeback.case' else False
    if (record.chargeback_case_id.id or False) != (expected or False):
        raise AccessError(record.env._('The case security relation is managed internally.'))


class Message(models.Model):
    _inherit = 'mail.message'

    chargeback_case_id = fields.Many2one('gt.chargeback.case', compute='_compute_chargeback_case', store=True, index=True)

    @api.depends('model', 'res_id')
    def _compute_chargeback_case(self):
        for rec in self:
            rec.chargeback_case_id = rec.res_id if rec.model == 'gt.chargeback.case' else False

    @api.constrains('model', 'res_id', 'partner_ids', 'partner_cc_ids', 'chargeback_case_id')
    def _check_chargeback_recipients(self):
        for rec in self:
            validate_link(rec, rec.model)
        for rec in self.filtered('chargeback_case_id'):
            partners = rec.partner_ids | rec.partner_cc_ids
            if set(partners.ids) - rec.chargeback_case_id._allowed_notification_partners(partners.ids):
                raise AccessError(_('Chargeback messages may only have authorized internal recipients.'))


class Activity(models.Model):
    _inherit = 'mail.activity'

    chargeback_case_id = fields.Many2one('gt.chargeback.case', compute='_compute_chargeback_case', store=True, index=True)

    @api.depends('res_model', 'res_id')
    def _compute_chargeback_case(self):
        for rec in self:
            rec.chargeback_case_id = rec.res_id if rec.res_model == 'gt.chargeback.case' else False

    @api.constrains('res_model', 'res_id', 'user_id', 'chargeback_case_id')
    def _check_chargeback_assignee(self):
        for rec in self:
            validate_link(rec, rec.res_model)
        for rec in self.filtered('chargeback_case_id'):
            if not rec.chargeback_case_id._allowed_notification_partners(rec.user_id.partner_id.ids):
                raise AccessError(_('Chargeback activities must be assigned to authorized internal users.'))


class Attachment(models.Model):
    _inherit = 'ir.attachment'

    chargeback_case_id = fields.Many2one('gt.chargeback.case', compute='_compute_chargeback_case', store=True, index=True)

    @api.depends('res_model', 'res_id')
    def _compute_chargeback_case(self):
        for rec in self:
            rec.chargeback_case_id = rec.res_id if rec.res_model == 'gt.chargeback.case' else False

    @api.constrains('res_model', 'res_id', 'public', 'access_token', 'chargeback_case_id')
    def _check_private_chargeback_attachment(self):
        for rec in self:
            validate_link(rec, rec.res_model)
        if any(rec.public or rec.access_token for rec in self.filtered('chargeback_case_id')):
            raise AccessError(_('Case attachments must remain private and cannot use public sharing tokens.'))
