"""Source integration: no source elevation and no writes to business records."""
import json
import math

from odoo import api, fields, models, _, Command
from odoo.exceptions import AccessError, ValidationError

SOURCE_MODELS = [('sale.order', 'Sales order'), ('payment.transaction', 'Online transaction'),
                 ('account.payment', 'Accounting payment'), ('account.move', 'Invoice / credit note'),
                 ('stock.picking', 'Delivery / return')]
SOURCE_FIELDS = {'sale.order': 'order_id', 'payment.transaction': 'transaction_ids',
                 'account.payment': 'payment_ids', 'account.move': 'invoice_ids', 'stock.picking': 'picking_ids'}
RESPONSES = {'response_draft', 'transaction_summary', 'merchant_position', 'communication_summary',
             'fulfillment_explanation', 'refund_explanation', 'factual_notes'}


def source_link_values(model, values, defaults=False):
    """References may link/unlink records, never perform source-model CRUD.

    Check context defaults as well as explicit RPC values before the ORM can
    execute nested create/update/delete commands on a genuine business record.
    """
    values = dict(values)
    for field in ('transaction_ids', 'payment_ids', 'invoice_ids', 'picking_ids'):
        if field not in model._fields:
            continue
        if field not in values and defaults and 'default_' + field in model.env.context:
            values[field] = model.env.context['default_' + field]
        if field not in values or values[field] is False:
            continue
        commands = values[field]
        if not isinstance(commands, (list, tuple)) or any(
            not isinstance(command, (list, tuple)) or not command or command[0] not in (3, 4, 5, 6)
            for command in commands
        ):
            raise AccessError(model.env._('Source references may only link or unlink existing records. Creating, modifying or deleting source documents through a chargeback case or wizard is forbidden.'))
    return values


class CollectionCase(models.Model):
    _inherit = 'gt.chargeback.case'

    order_id = fields.Many2one('sale.order', check_company=True, ondelete='restrict', copy=False)
    external_order_reference = fields.Char()
    external_order_date = fields.Datetime()
    external_order_details = fields.Text(help='Manual factual information; include only relevant customer, item, price, tax and confirmation details.')
    transaction_ids = fields.Many2many('payment.transaction', 'gt_cb_case_transaction_rel', check_company=True, copy=False)
    payment_ids = fields.Many2many('account.payment', 'gt_cb_case_payment_rel', check_company=True, copy=False)
    invoice_ids = fields.Many2many('account.move', 'gt_cb_case_invoice_rel', check_company=True, copy=False)
    picking_ids = fields.Many2many('stock.picking', 'gt_cb_case_picking_rel', check_company=True, copy=False)
    shipment_scope = fields.Json(readonly=True, copy=False, default=list)
    item_ids = fields.One2many('gt.chargeback.item', 'case_id', copy=False)
    evidence_ids = fields.One2many('gt.chargeback.evidence', 'case_id', readonly=True)
    checklist_ids = fields.One2many('gt.chargeback.checklist', 'case_id', readonly=True)
    checklist_revision = fields.Integer(default=0, readonly=True, copy=False)
    checklist_reason_id = fields.Many2one('gt.chargeback.reason', readonly=True, copy=False)
    evidence_epoch = fields.Integer(default=0, readonly=True, copy=False)
    response_draft = fields.Text()
    transaction_summary = fields.Text()
    merchant_position = fields.Text()
    communication_summary = fields.Text()
    fulfillment_explanation = fields.Text()
    refund_explanation = fields.Text()
    factual_notes = fields.Text()
    response_revision_ids = fields.One2many('gt.chargeback.response', 'case_id', readonly=True)
    item_amount = fields.Monetary(compute='_compute_item_amount')
    amount_warning = fields.Char(compute='_compute_item_amount')

    @api.depends('item_ids.line_amount', 'disputed_amount', 'currency_id')
    def _compute_item_amount(self):
        for case in self:
            case.item_amount = sum(case.item_ids.mapped('line_amount'))
            case.amount_warning = (_('Selected items differ from the disputed amount. Shipping, tax, discounts, fees or a partial transaction may explain this difference.')
                                   if case.item_ids and case.currency_id.compare_amounts(case.item_amount, case.disputed_amount) else False)

    def _editable(self):
        self._require_role()
        self.check_access('write')
        self.lock_for_update()
        self.invalidate_recordset()
        if any(c.state not in ('draft', 'collecting') for c in self):
            raise AccessError(_('Evidence preparation is restricted to draft and collecting cases.'))

    def _validate_source(self, source, require_link=True):
        self.ensure_one()
        self._require_role()
        self.check_access('read')
        if source._name not in SOURCE_FIELDS:
            raise ValidationError(_('Unsupported evidence source model.'))
        source.ensure_one()
        source.check_access('read')
        if not source.exists():
            raise ValidationError(_('The selected source no longer exists.'))
        if source.company_id != self.company_id:
            raise ValidationError(_('The source must belong to the case company.'))
        if not self.partner_id or not source.partner_id or source.partner_id.commercial_partner_id != self.partner_id.commercial_partner_id:
            raise ValidationError(_('Select a source for the same commercial customer, including authorized child addresses.'))
        if 'currency_id' in source._fields and source.currency_id != self.currency_id:
            raise ValidationError(_('Source currency must match the case currency.'))
        if require_link and source not in self[SOURCE_FIELDS[source._name]]:
            raise ValidationError(_('Link the relevant source to this case before collecting it.'))
        order = self.order_id
        if order and source._name != 'sale.order':
            if source._name == 'payment.transaction':
                related = source.sale_order_ids | source.source_transaction_id.sale_order_ids
                relevant = order in related
            elif source._name == 'account.move':
                relevant = order in source.invoice_line_ids.sale_line_ids.order_id
                if not relevant and source.reversed_entry_id:
                    source.reversed_entry_id.check_access('read')
                    relevant = order in source.reversed_entry_id.invoice_line_ids.sale_line_ids.order_id
                if source.move_type not in ('out_invoice', 'out_refund'):
                    raise ValidationError(_('Only customer invoices and customer credit notes are eligible.'))
            elif source._name == 'stock.picking':
                relevant = source.sale_id == order or source.return_id.sale_id == order
            else:
                # Accounting payments may be matched through invoices or an accessible online transaction.
                relevant = bool(self.env['payment.transaction'].search_count([
                    ('payment_id', '=', source.id), ('sale_order_ids', 'in', order.ids)])) if self.env['payment.transaction'].has_access('read') else False
                if not relevant:
                    relevant = order in source.reconciled_invoice_ids.invoice_line_ids.sale_line_ids.order_id
            if not relevant:
                raise ValidationError(_('The source is unrelated to the linked sales order.'))
        elif not order and source._name != 'sale.order' and not (self.external_order_reference or '').strip():
            raise ValidationError(_('Enter an external order reference when no Odoo sales order exists.'))
        if source._name == 'account.move' and source.move_type not in ('out_invoice', 'out_refund'):
            raise ValidationError(_('Only customer invoices and credit notes are eligible.'))
        if source._name == 'stock.picking' and source.picking_type_code != 'outgoing' and not source.return_id:
            raise ValidationError(_('Select an outgoing delivery or a related customer return.'))
        if source._name == 'sale.order' and self.transaction_ids:
            for tx in self.transaction_ids:
                tx.check_access('read')
                if source not in (tx.sale_order_ids | tx.source_transaction_id.sale_order_ids):
                    raise ValidationError(_('The order does not match an original linked transaction.'))
        if source._name == 'sale.order' and self.transaction_reference and self.env['payment.transaction'].has_access('read'):
            originals = self.env['payment.transaction'].search([
                ('company_id', '=', self.company_id.id), '|',
                ('reference', '=', self.transaction_reference), ('provider_reference', '=', self.transaction_reference)])
            if originals and not any(source in (tx.sale_order_ids | tx.source_transaction_id.sale_order_ids) for tx in originals):
                raise ValidationError(_('The order does not match the accessible original transaction identified by this case.'))
        return source

    @api.constrains('order_id', 'transaction_ids', 'payment_ids', 'invoice_ids', 'picking_ids', 'partner_id', 'currency_id', 'transaction_reference')
    def _validate_source_links(self):
        for case in self:
            for model, field in SOURCE_FIELDS.items():
                for source in case[field]:
                    case._validate_source(source)
            if case.transaction_ids and case.transaction_reference:
                refs = set()
                for transaction in case.transaction_ids:
                    refs.update(filter(None, [transaction.reference, transaction.provider_reference,
                        transaction.source_transaction_id.reference, transaction.source_transaction_id.provider_reference]))
                if case.transaction_reference not in refs:
                    raise ValidationError(_('The selected transactions do not include the case original transaction reference.'))

    @api.model_create_multi
    def create(self, vals_list):
        vals_list = [source_link_values(self, v, defaults=True) for v in vals_list]
        forbidden = {'checklist_revision', 'checklist_reason_id', 'evidence_ids', 'checklist_ids', 'response_revision_ids', 'shipment_scope', 'evidence_epoch'}
        if any(forbidden.intersection(v) for v in vals_list):
            raise AccessError(_('Evidence and checklist history are controlled by collection actions.'))
        # Context defaults are user input too. Force all history-owned values.
        prepared = [dict(v, checklist_revision=0, checklist_reason_id=False, evidence_ids=[], checklist_ids=[],
                         response_revision_ids=[], shipment_scope=[], evidence_epoch=0) for v in vals_list]
        cases = super().create(prepared)
        # Odoo 20 executes @constrains under sudo. Access authorization must also
        # run explicitly on the caller's original environment.
        cases._validate_source_links()
        for case in cases:
            case._audit_links({})
            if any(case[f] for f in RESPONSES):
                case._record_response_revision()
        return cases

    def _audit_links(self, before):
        for case in self:
            if set(case.picking_ids.ids) != set(before.get((case.id, 'picking_ids'), [])):
                scope = [{'id': p.id, 'reference': p.name, 'return_of': p.return_id.id} for p in case.picking_ids]
                super(CollectionCase, case).write({'shipment_scope': scope})
            for model, field in SOURCE_FIELDS.items():
                for source in case[field].filtered(lambda s: s.id not in before.get((case.id, field), [])):
                    event = {'sale.order': 'order_linked', 'payment.transaction': 'payment_linked',
                             'account.payment': 'payment_linked', 'account.move': 'credit_linked' if model == 'account.move' and source.move_type == 'out_refund' else 'invoice_linked',
                             'stock.picking': 'return_linked' if model == 'stock.picking' and source.return_id else 'delivery_linked'}[model]
                    case._event(event, new='%s,%s' % (model, source.id))

    def write(self, vals):
        vals = source_link_values(self, vals)
        if {'checklist_revision', 'checklist_reason_id', 'evidence_ids', 'checklist_ids', 'response_revision_ids', 'shipment_scope', 'evidence_epoch'}.intersection(vals):
            raise AccessError(_('Evidence and checklist history are controlled by collection actions.'))
        if 'reason_id' in vals and any(c.checklist_revision and c.reason_id.id != vals['reason_id'] for c in self):
            raise ValidationError(_('Use Change Reason with confirmation and a justification to preserve checklist history.'))
        if {'order_id', 'partner_id', 'currency_id'}.intersection(vals):
            for case in self:
                if case.with_context(active_test=False).evidence_ids:
                    for field in ('order_id', 'partner_id', 'currency_id'):
                        if field not in vals or vals[field] == case[field].id:
                            continue
                        # A merchant may upload the dispute notice before
                        # identifying its original order/customer. Initial
                        # authorized links remain possible; historical identity
                        # and currency cannot then be replaced, even if every
                        # evidence revision has been superseded.
                        if field in ('order_id', 'partner_id') and not case[field]:
                            continue
                        if field == 'partner_id' and vals[field]:
                            partner = self.env['res.partner'].browse(vals[field])
                            partner.check_access('read')
                            if partner.commercial_partner_id == case.partner_id.commercial_partner_id:
                                continue
                        raise ValidationError(_('Collected evidence protects the established customer, order and currency. Initial authorized customer/order links are still allowed.'))
        before = {(c.id, f): c[f].ids for c in self for f in SOURCE_FIELDS.values()}
        result = super().write(vals)
        if set(SOURCE_FIELDS.values()).union({'partner_id', 'currency_id', 'transaction_reference'}).intersection(vals):
            self._validate_source_links()
        self._audit_links(before)
        if RESPONSES.intersection(vals):
            for case in self:
                case._record_response_revision()
                case._event('response_updated', reason=', '.join(sorted(RESPONSES.intersection(vals))))
        return result

    def _record_response_revision(self):
        self.ensure_one()
        self._editable()
        self.env['gt.chargeback.response']._append(self, json.dumps({f: self[f] for f in sorted(RESPONSES)}, ensure_ascii=False))

    def _touch_evidence(self):
        """Create a parent-row version change for repeatable-read transactions.

        A row lock alone does not invalidate a snapshot taken before another
        upload committed. A physical ORM update makes a stale competing writer
        fail/retry instead of accepting an out-of-date aggregate storage total.
        """
        self.ensure_one()
        self._editable()
        super(CollectionCase, self).write({'evidence_epoch': self.evidence_epoch + 1})
        self.flush_recordset(['evidence_epoch'])

    def action_start_collection(self):
        result = super().action_start_collection()
        self.action_initialize_checklist()
        return result

    def action_initialize_checklist(self):
        self._editable()
        for case in self:
            if not case.checklist_revision:
                case._new_checklist()
        return True

    def _new_checklist(self):
        self.ensure_one()
        self._editable()
        revision = self.checklist_revision + 1
        super(CollectionCase, self).write({'checklist_revision': revision, 'checklist_reason_id': self.reason_id.id})
        requirements = self.env['gt.chargeback.requirement'].search([('reason_id', '=', self.reason_id.id), ('company_id', '=', self.company_id.id)]) if self.reason_id else []
        for req in requirements:
            self.env['gt.chargeback.checklist']._snapshot(self, req, revision)
        self._event('checklist_initialized' if revision == 1 else 'checklist_revised', new=str(revision))

    def _change_reason(self, reason, justification, confirmed):
        self.ensure_one()
        self._editable()
        self._require_role(manager=True)
        reason.check_access('read')
        if not confirmed or not (justification or '').strip() or not reason.active or reason.company_id != self.company_id:
            raise ValidationError(_('Confirm an active reason in the case company and explain the change.'))
        super(CollectionCase, self).write({'reason_id': reason.id})
        self._new_checklist()
        self._event('checklist_revised', reason=justification)

    def _wizard_action(self, model):
        self.ensure_one()
        self._editable()
        return {'type': 'ir.actions.act_window', 'res_model': model, 'view_mode': 'form', 'target': 'new',
                'context': {'default_case_id': self.id}}

    def action_collect(self):
        return self._wizard_action('gt.chargeback.collect.wizard')

    def action_upload(self):
        return self._wizard_action('gt.chargeback.upload.wizard')

    def action_change_reason(self):
        return self._wizard_action('gt.chargeback.reason.wizard')

    def action_view_checklist(self):
        self.ensure_one()
        self._require_role()
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.chargeback.checklist', 'view_mode': 'list,form', 'domain': [('case_id', '=', self.id)]}

    def action_refresh_evidence(self):
        self._editable()
        for case in self:
            for evidence in case.evidence_ids.filtered(lambda e: e.active and e.source_model and e.source_type == 'odoo' and not e.external_reference):
                evidence.action_refresh()
        return True

    def _view_source(self, model):
        self.ensure_one()
        self._require_role()
        self.check_access('read')
        records = self[SOURCE_FIELDS[model]]
        records.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': model, 'view_mode': 'list,form', 'domain': [('id', 'in', records.ids)]}

    def action_view_orders(self):
        return self._view_source('sale.order')

    def action_view_payments(self):
        return self._view_source('payment.transaction')

    def action_view_account_payments(self):
        return self._view_source('account.payment')

    def action_view_invoices(self):
        return self._view_source('account.move')

    def action_view_deliveries(self):
        return self._view_source('stock.picking')


class DisputedItem(models.Model):
    _name = 'gt.chargeback.item'
    _description = 'Case-specific disputed item'
    _check_company_auto = True

    case_id = fields.Many2one('gt.chargeback.case', required=True, ondelete='restrict', check_company=True, index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='case_id.currency_id')
    sale_line_id = fields.Many2one('sale.order.line', ondelete='restrict', check_company=True)
    product_id = fields.Many2one('product.product', check_company=True)
    description = fields.Text(required=True)
    original_quantity = fields.Float(readonly=True)
    quantity_verified = fields.Boolean(readonly=True)
    disputed_quantity = fields.Float(required=True, default=1)
    uom_id = fields.Many2one('uom.uom')
    unit_price = fields.Monetary()
    discount = fields.Float()
    tax_description = fields.Char()
    line_amount = fields.Monetary(compute='_compute_amount')
    notes = fields.Text()
    _unique_source_line = models.Constraint('UNIQUE(case_id, sale_line_id)', 'Use one disputed item per original order line and adjust its disputed quantity.')

    @api.onchange('sale_line_id')
    def _onchange_sale_line(self):
        if self.sale_line_id:
            line = self.sale_line_id
            line.check_access('read')
            self.case_id._validate_source(line.order_id)
            self.description = line.name
            self.product_id = line.product_id
            self.uom_id = line.product_uom_id
            self.unit_price = line.price_unit
            self.discount = line.discount

    @api.depends('disputed_quantity', 'unit_price', 'discount')
    def _compute_amount(self):
        for item in self:
            item.line_amount = item.disputed_quantity * item.unit_price * (1 - item.discount / 100)

    @api.model_create_multi
    def create(self, vals_list):
        prepared = []
        for vals in vals_list:
            vals = dict(vals)
            case = self.env['gt.chargeback.case'].browse(vals.get('case_id') or self.env.context.get('default_case_id'))
            case._editable()
            vals['case_id'] = case.id
            if {'original_quantity', 'quantity_verified', 'company_id', 'currency_id'}.intersection(vals):
                raise AccessError(_('Original quantities and company are derived from verified source records.'))
            vals.update(original_quantity=0, quantity_verified=False)
            if vals.get('sale_line_id'):
                line = self.env['sale.order.line'].browse(vals['sale_line_id'])
                line.check_access('read')
                case._validate_source(line.order_id)
                vals.update(description=line.name, product_id=line.product_id.id, original_quantity=line.product_uom_qty,
                            quantity_verified=True, uom_id=line.product_uom_id.id, unit_price=line.price_unit,
                            discount=line.discount, tax_description=', '.join(line.tax_ids.mapped('name')))
            prepared.append(vals)
        clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')})
        records = super(DisputedItem, clean).create(prepared)
        for case in records.case_id:
            case._event('item_updated')
        return records

    @api.constrains('disputed_quantity', 'original_quantity', 'discount', 'unit_price', 'sale_line_id', 'case_id')
    def _validate_quantity(self):
        for item in self:
            if not all(math.isfinite(v) for v in (item.disputed_quantity, item.unit_price, item.discount)) or item.disputed_quantity <= 0 or not 0 <= item.discount <= 100:
                raise ValidationError(_('Use a positive finite disputed quantity and a discount between 0 and 100.'))
            if item.quantity_verified and item.disputed_quantity > item.original_quantity:
                raise ValidationError(_('Disputed quantity exceeds the verified original quantity.'))
            if item.sale_line_id and item.sale_line_id.order_id != item.case_id.order_id:
                raise ValidationError(_('The disputed line must belong to the original order.'))

    def write(self, vals):
        self.check_access('write')
        self.case_id._editable()
        if set(vals) - {'disputed_quantity', 'notes'}:
            raise AccessError(_('Historical item values are immutable; create another item for a different source.'))
        result = super().write(vals)
        for case in self.case_id:
            case._event('item_updated')
        return result

    def unlink(self):
        raise AccessError(_('Disputed items are historical case records.'))


class ResponseRevision(models.Model):
    _name = 'gt.chargeback.response'
    _description = 'Immutable manual merchant response revision'
    _order = 'id desc'

    case_id = fields.Many2one('gt.chargeback.case', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    content = fields.Text(required=True, readonly=True)
    author_id = fields.Many2one('res.users', required=True, readonly=True)
    recorded_at = fields.Datetime(required=True, readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Response revisions are generated from authorized case edits.'))

    def _append(self, case, content):
        case._editable()
        return super().create({'case_id': case.id, 'content': content, 'author_id': self.env.uid, 'recorded_at': fields.Datetime.now()})

    def write(self, vals):
        raise AccessError(_('Response revision history is immutable.'))

    def unlink(self):
        raise AccessError(_('Response revision history is immutable.'))
