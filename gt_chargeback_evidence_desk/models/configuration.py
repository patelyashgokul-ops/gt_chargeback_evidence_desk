from urllib.parse import urlsplit

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError


CATEGORIES = [
    ('order', 'Order'), ('payment', 'Payment'), ('invoice', 'Invoice'),
    ('shipment', 'Shipment'), ('delivery', 'Proof of delivery'),
    ('communication', 'Customer communication'), ('refund', 'Refund'),
    ('policy', 'Return policy'), ('product', 'Product description'),
    ('service', 'Service fulfillment'), ('authorization', 'Authorization evidence'),
    ('other', 'Other'),
]
REASONS = [
    ('not_received', 'Product not received', 'delivery'),
    ('unauthorized', 'Unauthorized transaction', 'authorization'),
    ('not_described', 'Product not as described', 'product'),
    ('duplicate', 'Duplicate charge', 'payment'),
    ('refund_missing', 'Refund not received', 'refund'),
    ('wrong_amount', 'Incorrect transaction amount', 'invoice'),
    ('subscription_cancelled', 'Subscription cancelled', 'communication'),
    ('other', 'Other', 'other'),
]


def authorized_assignee(env, user, company):
    # Membership lookup only: never return protected user information to clients.
    user = user.sudo()
    return bool(user.active and not user.share and company in user.company_ids
                and user.has_group('gt_chargeback_evidence_desk.group_agent'))


class ProtectedConfiguration(models.AbstractModel):
    _name = 'gt.chargeback.configuration.mixin'
    _description = 'Non-destructive chargeback configuration'

    def unlink(self):
        raise AccessError(_('Archive chargeback configuration instead of deleting it.'))

    def write(self, vals):
        if 'company_id' in vals and any(r.company_id.id != vals['company_id'] for r in self):
            raise ValidationError(_('Configuration cannot be transferred between companies.'))
        return super().write(vals)


class Provider(models.Model):
    _name = 'gt.chargeback.provider'
    _inherit = 'gt.chargeback.configuration.mixin'
    _description = 'Manual provider account'
    _check_company_auto = True
    _order = 'name, id'

    name = fields.Char(required=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    provider_type = fields.Selection([(v, n) for v, n in [
        ('stripe', 'Stripe'), ('paypal', 'PayPal'), ('razorpay', 'Razorpay'),
        ('adyen', 'Adyen'), ('shopify', 'Shopify Payments'), ('square', 'Square'), ('other', 'Other'),
    ]], required=True, default='other')
    merchant_reference = fields.Char(required=True)
    active = fields.Boolean(default=True)
    notes = fields.Text(help='Operational notes only. Never enter payment credentials or card data.')
    reminder_offsets = fields.Char(default='72,24', help='Legacy provider guidance in hours. Active automation uses the company policy reminder offsets.')
    portal_url = fields.Char(string='Provider portal HTTPS URL')
    _account_unique = models.Constraint('UNIQUE(company_id, provider_type, merchant_reference)', 'This merchant account already exists for this company and provider.')

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([dict(v, merchant_reference=(v.get('merchant_reference') or '').strip()) for v in vals_list])

    def write(self, vals):
        if 'merchant_reference' in vals:
            vals = dict(vals, merchant_reference=(vals['merchant_reference'] or '').strip())
        return super().write(vals)

    @api.constrains('portal_url', 'reminder_offsets', 'merchant_reference', 'name')
    def _validate_profile(self):
        for rec in self:
            if not rec.name.strip() or not rec.merchant_reference:
                raise ValidationError(_('A name and merchant account reference are required.'))
            if rec.portal_url:
                try:
                    url = urlsplit(rec.portal_url)
                    valid = url.scheme == 'https' and url.hostname and not url.username and not url.password
                    url.port
                except ValueError:
                    valid = False
                if not valid:
                    raise ValidationError(_('Use an HTTPS portal URL without embedded credentials.'))
            try:
                offsets = [int(v.strip()) for v in rec.reminder_offsets.split(',')] if rec.reminder_offsets else []
                if any(v <= 0 or v > 8760 for v in offsets) or len(offsets) != len(set(offsets)):
                    raise ValueError
            except ValueError:
                raise ValidationError(_('Reminder offsets must be unique positive hours, at most 8760.'))


class Reason(models.Model):
    _name = 'gt.chargeback.reason'
    _inherit = 'gt.chargeback.configuration.mixin'
    _description = 'Internal dispute classification'
    _order = 'sequence, id'

    name = fields.Char(required=True)
    code = fields.Char(required=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    description = fields.Text()
    active = fields.Boolean(default=True)
    sequence = fields.Integer(default=10)
    _code_unique = models.Constraint('UNIQUE(company_id, code)', 'Reason codes must be unique within a company.')


class Requirement(models.Model):
    _name = 'gt.chargeback.requirement'
    _inherit = 'gt.chargeback.configuration.mixin'
    _description = 'Internal evidence preparation template'
    _check_company_auto = True
    _order = 'sequence, id'

    name = fields.Char(required=True)
    code = fields.Char(required=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    reason_id = fields.Many2one('gt.chargeback.reason', required=True, check_company=True, ondelete='restrict')
    category = fields.Selection(CATEGORIES, required=True, default='other')
    mandatory = fields.Boolean(default=True)
    instructions = fields.Text()
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    _code_unique = models.Constraint('UNIQUE(company_id, code)', 'Requirement codes must be unique within a company.')


class Policy(models.Model):
    _name = 'gt.chargeback.policy'
    _inherit = 'gt.chargeback.configuration.mixin'
    _description = 'Company chargeback preparation policy'
    _rec_name = 'company_id'

    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    default_user_id = fields.Many2one('res.users', string='Default responsible user')
    due_soon_hours = fields.Integer(default=48, required=True)
    upload_limit_mb = fields.Integer(default=10, required=True)
    case_storage_limit_mb = fields.Integer(default=50, required=True)
    case_history_limit_mb = fields.Integer(default=250, required=True, help='Includes superseded documents, preventing unlimited retention through repeated revisions.')

    @api.constrains('upload_limit_mb', 'case_storage_limit_mb', 'case_history_limit_mb')
    def _validate_storage_limits(self):
        for rec in self:
            if not 1 <= rec.upload_limit_mb <= 25 or not rec.upload_limit_mb <= rec.case_storage_limit_mb <= 250:
                raise ValidationError(_('File limit must be 1â€“25 MB; case limit must be at least the file limit and at most 250 MB.'))
            if not rec.case_storage_limit_mb <= rec.case_history_limit_mb <= 1000:
                raise ValidationError(_('Historical storage must be at least the active storage limit and at most 1,000 MB.'))
    preparation_instructions = fields.Text(default='Collect genuine source records. Check provider instructions and obtain internal review before external submission.')
    _company_unique = models.Constraint('UNIQUE(company_id)', 'Only one chargeback policy is allowed per company.')

    @api.constrains('due_soon_hours', 'default_user_id', 'company_id')
    def _validate_policy(self):
        for rec in self:
            if not 1 <= rec.due_soon_hours <= 8760:
                raise ValidationError(_('The warning interval must be between 1 and 8760 hours.'))
            if rec.default_user_id and not authorized_assignee(self.env, rec.default_user_id, rec.company_id):
                raise ValidationError(_('The default responsible user must be an active chargeback user in the company.'))


class Company(models.Model):
    _inherit = 'res.company'

    @api.model_create_multi
    def create(self, vals_list):
        companies = super().create(vals_list)
        companies._seed_chargeback_configuration()
        return companies

    def _seed_chargeback_configuration(self):
        """Private setup path; only companies authorized by create/install callers.

        Company rows serialize repeat setup. Existing/archived templates are
        preserved; upgrade never overwrites a manager's configuration.
        """
        for company in self:
            company.check_access('write')
            self.env.cr.execute('SELECT id FROM res_company WHERE id = %s FOR UPDATE', [company.id])
            ctx = dict(self.env.context, allowed_company_ids=[company.id], active_test=False)
            Reason = self.env['gt.chargeback.reason'].sudo().with_context(ctx)
            Requirement = self.env['gt.chargeback.requirement'].sudo().with_context(ctx)
            for sequence, (code, name, category) in enumerate(REASONS, 1):
                reason = Reason.search([('company_id', '=', company.id), ('code', '=', code)], limit=1)
                if not reason:
                    reason = Reason.create({'company_id': company.id, 'name': name, 'code': code, 'sequence': sequence * 10,
                                            'description': 'Internal classification; not an official card-network reason code.'})
                if not Requirement.search_count([('company_id', '=', company.id), ('code', '=', code + '_source')]):
                    Requirement.create({'company_id': company.id, 'reason_id': reason.id, 'code': code + '_source',
                                        'name': name + ': source records', 'category': category,
                                        'instructions': 'Preserve genuine source records and review the provider instructions. This template does not guarantee acceptance.'})
            Policy = self.env['gt.chargeback.policy'].sudo().with_context(ctx)
            if not Policy.search_count([('company_id', '=', company.id)]):
                Policy.create({'company_id': company.id})
            Sequence = self.env['ir.sequence'].sudo()
            if not Sequence.search_count([('code', '=', 'gt.chargeback.case'), ('company_id', '=', company.id)]):
                Sequence.create({'name': 'Chargeback cases', 'code': 'gt.chargeback.case', 'company_id': company.id,
                                 'prefix': 'CB/%(year)s/', 'padding': 5})
