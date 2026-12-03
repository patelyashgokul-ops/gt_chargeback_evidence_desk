"""Synthetic Phase 2 business, integrity and access attempts on real ORM APIs."""
import base64
import hashlib
import io
import json

from PIL import Image
from odoo import Command, fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged, HttpCase
from odoo.tests.common import new_test_user
from odoo.tools.pdf import PdfWriter, ArrayObject, NameObject, NullObject, DictionaryObject, TextStringObject

from .common import ChargebackCase, MODULE


def document(kind='pdf', color='white'):
    output = io.BytesIO()
    if kind == 'pdf':
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.add_metadata({'/Title': 'Synthetic POD ' + color})
        writer.write(output)
    else:
        Image.new('RGB', (20, 20), color=color).save(output, format=kind.upper())
    return output.getvalue()


def padded_document(marker='x'):
    # A legal PDF comment before startxref makes a large, structurally valid
    # fixture without spending time encoding a huge metadata literal.
    return document().replace(b'startxref', b'%' + marker.encode() * 700000 + b'\nstartxref')


class Phase2Case(ChargebackCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.source_agent = new_test_user(cls.env, login='cb_source_agent', password='test-password',
            groups=f'base.group_user,{MODULE}.group_agent,sales_team.group_sale_salesman,account.group_account_invoice,stock.group_stock_user',
            company_id=cls.company_a.id)
        cls.portal = new_test_user(cls.env, login='cb_portal', password='test-password', groups='base.group_portal', company_id=cls.company_a.id)
        cls.agent_a.password = 'test-password'
        cls.agent_b.password = 'test-password'
        cls.outsider.password = 'test-password'
        cls.partner = cls.env['res.partner'].create({'name': 'Synthetic Dispute Customer'})
        cls.child = cls.env['res.partner'].create({'name': 'Authorized Delivery Contact', 'parent_id': cls.partner.id, 'type': 'delivery'})
        cls.other_partner = cls.env['res.partner'].create({'name': 'Unrelated Customer'})
        cls.products = cls.env['product.product'].create([
            {'name': 'Product A', 'default_code': 'CB-A', 'list_price': 500, 'type': 'consu'},
            {'name': 'Product B', 'default_code': 'CB-B', 'list_price': 350, 'type': 'consu'},
            {'name': 'Digital subscription', 'type': 'service', 'list_price': 850},
        ])
        cls.order = cls.env['sale.order'].with_company(cls.company_a).create({
            'name': 'SO-CB-DEMO-001', 'company_id': cls.company_a.id, 'partner_id': cls.partner.id,
            'partner_shipping_id': cls.child.id, 'currency_id': cls.usd.id, 'user_id': cls.source_agent.id,
            'order_line': [Command.create({'product_id': p.id, 'name': p.name, 'product_uom_qty': 1,
                                         'price_unit': p.list_price, 'tax_ids': [Command.clear()]}) for p in cls.products[:2]]})
        cls.order_other = cls.order.copy({'name': 'SO-UNRELATED', 'partner_id': cls.other_partner.id})
        cls.order_b = cls.env['sale.order'].with_company(cls.company_b).create({'company_id': cls.company_b.id,
            'partner_id': cls.partner.id, 'currency_id': cls.usd.id})
        cls.online_provider = cls.env['payment.provider'].with_company(cls.company_a).create({
            'name': 'Synthetic Provider (no network)', 'code': 'none', 'company_id': cls.company_a.id})
        cls.method = cls.env['payment.method'].create({'name': 'Synthetic Method', 'code': 'cb_synthetic',
            'provider_id': cls.online_provider.id})
        # The fixture is isolated and rolled back by TransactionCase. Use the
        # explicit Odoo 20 test-safe write API, never a production payment action.
        cls.tx = cls.env['payment.transaction'].with_context(payment_safe_write=True).create({'provider_id': cls.online_provider.id, 'payment_method_id': cls.method.id,
            'reference': 'TX-DEMO-001', 'amount': 850, 'currency_id': cls.usd.id, 'partner_id': cls.partner.id,
            'state': 'done', 'operation': 'online_direct', 'sale_order_ids': [Command.link(cls.order.id)]})
        # Supported stock APIs; these are internal synthetic transfers, never carrier-confirmed receipt.
        warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.company_a.id)], limit=1)
        cls.pickings = cls.env['stock.picking']
        for product in cls.products[:2]:
            picking = cls.env['stock.picking'].with_company(cls.company_a).create({
                'partner_id': cls.child.id, 'company_id': cls.company_a.id,
                'picking_type_id': warehouse.out_type_id.id,
                'location_id': warehouse.lot_stock_id.id, 'location_dest_id': cls.env.ref('stock.stock_location_customers').id,
                'move_ids': [Command.create({'product_id': product.id, 'product_uom_qty': 1,
                    'uom_id': product.uom_id.id, 'location_id': warehouse.lot_stock_id.id,
                    'location_dest_id': cls.env.ref('stock.stock_location_customers').id,
                    'sale_line_id': cls.order.order_line.filtered(lambda l: l.product_id == product).id})]})
            cls.pickings |= picking
        cls.pdf = document()
        cls.png = document('png')
        cls.jpeg = document('jpeg')
        cls.env['account.chart.template'].with_company(cls.company_a).try_loading('generic_coa', cls.company_a)
        cls.invoice = cls.env['account.move'].with_company(cls.company_a).create({
            'move_type': 'out_invoice', 'partner_id': cls.partner.id, 'company_id': cls.company_a.id,
            'currency_id': cls.usd.id, 'invoice_date': fields.Date.today(),
            'invoice_line_ids': [Command.create({'name': 'Synthetic invoice', 'product_id': cls.products[0].id,
                'quantity': 1, 'price_unit': 850, 'tax_ids': [Command.clear()], 'sale_line_ids': [Command.link(cls.order.order_line[0].id)]})]})
        cls.credit = cls.env['account.move'].with_company(cls.company_a).create({
            'move_type': 'out_refund', 'partner_id': cls.partner.id, 'company_id': cls.company_a.id,
            'currency_id': cls.usd.id, 'invoice_date': fields.Date.today(), 'reversed_entry_id': cls.invoice.id,
            'invoice_line_ids': [Command.create({'name': 'Synthetic credit', 'product_id': cls.products[0].id,
                'quantity': 1, 'price_unit': 100, 'tax_ids': [Command.clear()]})]})
        bank = cls.env['account.journal'].search([('company_id', '=', cls.company_a.id), ('type', '=', 'bank')], limit=1)
        cls.account_payment = cls.env['account.payment'].with_company(cls.company_a).create({
            'partner_id': cls.partner.id, 'company_id': cls.company_a.id, 'amount': 850,
            'currency_id': cls.usd.id, 'payment_type': 'inbound', 'partner_type': 'customer', 'journal_id': bank.id})
        cls.tx.payment_id = cls.account_payment
        # Explicit source limitation, independent of whichever standard default
        # roles this Community checkout assigns to new internal users.
        cls.env['ir.access'].create({'name': 'Synthetic source read denial',
            'model_id': cls.env['ir.model']._get_id('sale.order'), 'operation': 'r',
            'domain': "[('id', '=', 0)] if user.id == %s else []" % cls.agent_a.id})

    def prepared_case(self, **extra):
        case = self.new_case(partner_id=self.partner.id, **extra).with_user(self.source_agent)
        case.write({'order_id': self.order.id})
        return case

    def evidence_model(self, case):
        return self.env['gt.chargeback.evidence'].with_env(case.env)

    def upload(self, case, data=None, filename='synthetic.pdf', category='delivery', delivery=None):
        return self.evidence_model(case)._upload(case, dict(title='Synthetic document', category=category,
            evidence_date=fields.Date.today(), source_description='Synthetic fixture only', delivery_id=delivery.id if delivery else False),
            data if data is not None else self.pdf, filename)

    def collect(self, case, source=None, category='order'):
        return self.evidence_model(case)._collect_source(case, (source or self.order).with_env(case.env), category)


@tagged('post_install', '-at_install', 'chargeback_phase2')
class TestEvidence(Phase2Case):
    def test_t02_valid_order(self):
        case = self.prepared_case()
        self.assertEqual(case.order_id.id, self.order.id)
        self.assertEqual(self.order.state, 'draft')

    def test_t03_unrelated_order(self):
        case = self.new_case(partner_id=self.partner.id).with_user(self.source_agent)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            case.write({'order_id': self.order_other.id})

    def test_t04_company(self):
        case = self.prepared_case()
        with self.assertRaises((AccessError, ValidationError)), self.cr.savepoint():
            case.write({'order_id': self.order_b.id})

    def test_t05_source_access(self):
        case = self.new_case(partner_id=self.partner.id)
        self.assertFalse(case.env.su)
        with self.assertRaises(AccessError), self.cr.savepoint():
            self.order.with_env(case.env).read(['name'])
        with self.assertRaises(AccessError), self.cr.savepoint():
            case.write({'order_id': self.order.id})

    def test_t06_external_order(self):
        case = self.new_case(external_order_reference='EXT-048', external_order_details='Manual service order USD 850')
        self.assertFalse(case.order_id)
        self.assertEqual(case.external_order_reference, 'EXT-048')

    def test_t07_partial_item(self):
        case = self.prepared_case()
        item = self.env['gt.chargeback.item'].with_env(case.env).create({'case_id': case.id,
            'sale_line_id': self.order.order_line[0].id, 'disputed_quantity': 0.5})
        self.assertEqual(item.original_quantity, 1)
        self.assertEqual(item.line_amount, 250)
        self.assertTrue(case.amount_warning)
        self.assertEqual(case.disputed_amount, 850)

    def test_t08_quantity(self):
        case = self.prepared_case()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.env['gt.chargeback.item'].with_env(case.env).create({'case_id': case.id,
                'sale_line_id': self.order.order_line[0].id, 'disputed_quantity': 2})

    def test_t09_service(self):
        reason = self.env['gt.chargeback.reason'].search([('company_id', '=', self.company_a.id), ('code', '=', 'subscription_cancelled')])
        case = self.new_case(external_order_reference='SERVICE-048', reason_id=reason.id)
        self.env['gt.chargeback.item'].with_env(case.env).create({'case_id': case.id,
            'description': 'External digital subscription', 'disputed_quantity': 1, 'unit_price': 850})
        self.assertFalse(case.picking_ids)
        self.assertFalse(case.missing_pod)
        case.action_initialize_checklist()
        self.assertNotIn('delivery', case.checklist_ids.mapped('category'))
        evidence = self.upload(case, category='communication')
        case.checklist_ids.write({'evidence_ids': [Command.link(evidence.id)]})
        self.assertEqual(case.completeness, 100)

    def test_t10_payment(self):
        case = self.prepared_case()
        case.write({'transaction_ids': [Command.link(self.tx.id)]})
        evidence = self.collect(case, self.tx, 'payment')
        self.assertEqual(json.loads(evidence.snapshot)['status'], 'captured_or_completed')

    def test_t11_pending(self):
        self.tx.state = 'pending'
        case = self.prepared_case()
        case.write({'transaction_ids': [Command.link(self.tx.id)]})
        self.assertEqual(json.loads(self.collect(case, self.tx, 'payment').snapshot)['status'], 'pending')

    def test_t12_failed(self):
        self.tx.state = 'error'
        case = self.prepared_case()
        case.write({'transaction_ids': [Command.link(self.tx.id)]})
        self.assertEqual(json.loads(self.collect(case, self.tx, 'payment').snapshot)['status'], 'failed')

    def test_t13_duplicate_payment(self):
        case = self.prepared_case()
        case.write({'transaction_ids': [Command.link(self.tx.id)], 'payment_ids': [Command.link(self.account_payment.id)]})
        self.collect(case, self.tx, 'payment')
        self.collect(case, self.account_payment, 'payment')
        self.assertTrue(case.duplicate_payment_warning)

    def test_t14_invoice(self):
        case = self.prepared_case()
        self.invoice.action_post()
        case.write({'invoice_ids': [Command.link(self.invoice.id)]})
        self.assertEqual(json.loads(self.collect(case, self.invoice, 'invoice').snapshot)['state'], 'posted')

    def test_t15_draft_invoice(self):
        case = self.prepared_case()
        case.write({'invoice_ids': [Command.link(self.invoice.id)]})
        self.assertEqual(json.loads(self.collect(case, self.invoice, 'invoice').snapshot)['state'], 'draft')

    def test_t16_credit_note(self):
        case = self.prepared_case()
        case.write({'invoice_ids': [Command.link(self.credit.id)]})
        snapshot = json.loads(self.collect(case, self.credit, 'refund').snapshot)
        self.assertEqual(snapshot['document_type'], 'out_refund')
        self.assertIn('not proof', snapshot['note'])
        self.assertFalse(case.financial_event_ids)
        self.assertFalse(case.principal_return_known)

    def test_authorization_is_not_capture(self):
        self.online_provider.support_manual_capture = 'partial'
        self.tx.state = 'authorized'
        case = self.prepared_case()
        case.write({'transaction_ids': [Command.link(self.tx.id)]})
        self.assertEqual(json.loads(self.collect(case, self.tx, 'authorization').snapshot)['status'], 'authorized')

    def test_refund_transaction_state(self):
        self.online_provider.support_refund = 'partial'
        refund = self.tx.copy({'reference': 'TX-SYNTHETIC-REFUND', 'operation': 'refund', 'source_transaction_id': self.tx.id,
            'amount': -100, 'state': 'done'})
        case = self.prepared_case()
        case.write({'transaction_ids': [Command.set((self.tx | refund).ids)]})
        self.assertEqual(json.loads(self.collect(case, refund, 'refund').snapshot)['status'], 'refunded')
        self.assertFalse(case.financial_event_ids)
        self.assertFalse(case.principal_return_known)

    def test_t17_partial_shipments(self):
        case = self.prepared_case()
        case.write({'picking_ids': [Command.set(self.pickings.ids)]})
        for picking in self.pickings:
            self.collect(case, picking, 'shipment')
        self.assertEqual(len(case.evidence_ids), 2)
        self.assertEqual(len(case.picking_ids), 2)

    def test_t18_pending_shipment(self):
        case = self.prepared_case()
        case.write({'picking_ids': [Command.link(self.pickings[0].id)]})
        facts = json.loads(self.collect(case, self.pickings[0], 'shipment').snapshot)
        self.assertEqual(facts['state'], 'draft')
        self.assertFalse(facts['customer_receipt_confirmed'])

    def test_t19_internal_done_not_pod(self):
        case = self.prepared_case()
        picking = self.pickings[0]
        picking.action_confirm()
        picking.move_ids.quantity = 1
        picking.move_ids.picked = True
        picking._action_done()
        case.write({'picking_ids': [Command.link(picking.id)]})
        facts = json.loads(self.collect(case, picking, 'shipment').snapshot)
        self.assertEqual(facts['state'], 'done')
        self.assertFalse(facts['customer_receipt_confirmed'])
        self.assertTrue(case.missing_pod)

    def test_t20_return(self):
        original = self.pickings[0]
        returned = original.copy({'return_id': original.id, 'location_id': original.location_dest_id.id,
                                  'location_dest_id': original.location_id.id})
        case = self.prepared_case()
        case.write({'picking_ids': [Command.link(returned.id)]})
        self.assertEqual(json.loads(self.collect(case, returned, 'shipment').snapshot)['return_of'], original.id)

    def test_t21_pod(self):
        case = self.prepared_case()
        case.write({'picking_ids': [Command.link(self.pickings[0].id)]})
        evidence = self.upload(case, delivery=self.pickings[0])
        self.assertEqual(evidence.verification_status, 'unverified')
        self.assertEqual(evidence.delivery_id.id, self.pickings[0].id)

    def test_t22_pdf(self):
        self.assertEqual(self.upload(self.new_case()).mimetype, 'application/pdf')

    def test_pdf_local_initial_view(self):
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer._root_object[NameObject('/OpenAction')] = ArrayObject([
            writer._pages.get_object()['/Kids'][0], NameObject('/FitH'), NullObject()])
        output = io.BytesIO()
        writer.write(output)
        self.assertEqual(self.upload(self.new_case(), output.getvalue()).mimetype, 'application/pdf')

    def test_pdf_text_is_not_an_action(self):
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.add_metadata({'/Title': 'Ordinary reference /JS /OpenAction text is not executable'})
        output = io.BytesIO()
        writer.write(output)
        self.assertEqual(self.upload(self.new_case(), output.getvalue()).mimetype, 'application/pdf')

    def test_pdf_active_actions_rejected(self):
        case = self.new_case()
        for javascript in (True, False):
            writer = PdfWriter()
            writer.add_blank_page(width=200, height=200)
            if javascript:
                writer.add_js("app.alert('Synthetic test only')")
            else:
                writer._root_object[NameObject('/OpenAction')] = DictionaryObject({
                    NameObject('/S'): NameObject('/URI'), NameObject('/URI'): TextStringObject('https://example.invalid/')})
            output = io.BytesIO()
            writer.write(output)
            with self.subTest(javascript=javascript), self.assertRaises(ValidationError), self.cr.savepoint():
                self.upload(case, output.getvalue())

    def test_t23_png(self):
        self.assertEqual(self.upload(self.new_case(), self.png, 'synthetic.png').mimetype, 'image/png')

    def test_t24_jpeg(self):
        self.assertEqual(self.upload(self.new_case(), self.jpeg, 'synthetic.jpg').mimetype, 'image/jpeg')

    def test_t25_unsupported(self):
        case = self.new_case()
        for name, data in [('file.exe', b'MZ executable'), ('file.html', b'<html>'), ('file.svg', b'<svg/>'), ('file.zip', b'PK archive')]:
            with self.subTest(name=name), self.assertRaises(ValidationError), self.cr.savepoint():
                self.upload(case, data, name)

    def test_t26_mime(self):
        case = self.new_case()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.evidence_model(case)._upload(case, {'title': 'MIME spoof', 'category': 'other', 'source_description': 'Synthetic'}, self.pdf, 'file.pdf', 'image/png')
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.upload(case, self.png, 'file.pdf')

    def test_t27_filename(self):
        case = self.new_case()
        for name in ('../file.pdf', 'C:\\file.pdf', 'file.exe.pdf', '.pdf', 'file.html.pdf'):
            with self.subTest(name=name), self.assertRaises(ValidationError), self.cr.savepoint():
                self.upload(case, filename=name)

    def test_t28_size(self):
        case = self.new_case()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.upload(case, b'x' * (10 * 1024 * 1024 + 1))

    def test_t29_aggregate_quota(self):
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_a.id)])
        policy.write({'upload_limit_mb': 1, 'case_storage_limit_mb': 1})
        case = self.new_case()
        # Valid trailing PDF whitespace keeps each file below 1 MB.
        self.upload(case, padded_document('a'))
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.upload(case, padded_document('b'))

    def test_t30_empty(self):
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.upload(self.new_case(), b'')

    def test_t31_duplicates(self):
        case = self.new_case()
        a, b = self.upload(case), self.upload(case)
        self.assertEqual(a, b)
        self.assertEqual(len(case.evidence_ids), 1)

    def test_t32_checksum(self):
        evidence = self.upload(self.new_case())
        self.assertEqual(evidence.checksum, hashlib.sha256(self.pdf).hexdigest())
        self.assertEqual(evidence.attachment_id.raw.content, self.pdf)

    def test_t33_replace(self):
        evidence = self.upload(self.new_case())
        with self.assertRaises(AccessError), self.cr.savepoint():
            evidence.write({'snapshot': 'fabricated'})
        with self.assertRaises(AccessError), self.cr.savepoint():
            evidence.attachment_id.write({'raw': self.png})

    def test_t34_refresh_revision(self):
        case = self.prepared_case()
        original = self.collect(case)
        before = original.snapshot
        self.order.order_line[0].price_unit = 490
        original.action_refresh()
        revised = case.evidence_ids
        self.assertEqual(len(revised), 1)
        self.assertEqual(revised.revision, 2)
        self.assertEqual(revised.previous_id, original)
        self.assertEqual(original.snapshot, before)
        self.assertFalse(original.active)

    def test_t35_original_document(self):
        case = self.prepared_case()
        attachment = self.env['ir.attachment'].create({'name': 'original.pdf', 'raw': self.pdf,
            'res_model': 'sale.order', 'res_id': self.order.id, 'company_id': self.company_a.id})
        evidence = self.evidence_model(case)._collect_source(case, self.order.with_env(case.env), 'order',
            source_attachment=attachment.with_env(case.env))
        self.assertNotEqual(evidence.attachment_id.id, attachment.id)
        self.assertEqual(attachment.res_model, 'sale.order')
        self.assertEqual(attachment.raw.content, self.pdf)

    def test_t36_historical_snapshot(self):
        case = self.prepared_case()
        evidence = self.collect(case)
        old = evidence.snapshot
        self.order.note = 'Later unrelated source change'
        self.assertEqual(evidence.snapshot, old)

    def test_t37_checklist(self):
        case = self.new_case()
        case.action_start_collection()
        self.assertEqual(len(case.checklist_ids), len(self.requirement_a))
        self.assertEqual(case.checklist_ids.instructions, self.requirement_a.instructions)

    def test_t38_idempotent(self):
        case = self.new_case()
        case.action_initialize_checklist()
        ids = case.checklist_ids.ids
        case.action_initialize_checklist()
        self.assertEqual(ids, case.checklist_ids.ids)

    def test_t39_missing(self):
        case = self.new_case()
        case.action_initialize_checklist()
        self.assertEqual(case.missing_count, 1)
        self.assertEqual(case.completeness, 0)

    def test_t40_multiple_requirements(self):
        case = self.new_case()
        self.requirement_a.category = 'communication'
        second = self.requirement_a.copy({'code': 'second_requirement'})
        case.action_initialize_checklist()
        evidence = self.upload(case, category='communication')
        case.checklist_ids.write({'evidence_ids': [Command.link(evidence.id)]})
        self.assertEqual(case.satisfied_count, 2)
        self.assertEqual(len(evidence.checklist_ids), 2)

    def test_t41_multiple_documents(self):
        self.requirement_a.category = 'communication'
        case = self.new_case()
        case.action_initialize_checklist()
        a = self.upload(case, category='communication')
        b = self.upload(case, self.png, 'different.png', category='communication')
        case.checklist_ids.write({'evidence_ids': [Command.set((a | b).ids)]})
        self.assertEqual(case.satisfied_count, 1)
        self.assertEqual(len(case.checklist_ids.evidence_ids), 2)

    def test_t42_cross_case(self):
        first = self.new_case()
        second = self.new_case(external_dispute_id='DSP-OTHER')
        first.action_initialize_checklist()
        evidence = self.upload(second)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            first.checklist_ids.write({'evidence_ids': [Command.link(evidence.id)]})

    def test_t43_superseded(self):
        self.requirement_a.category = 'communication'
        case = self.new_case()
        case.action_initialize_checklist()
        evidence = self.upload(case, category='communication')
        case.checklist_ids.write({'evidence_ids': [Command.link(evidence.id)]})
        self.assertEqual(case.completeness, 100)
        evidence.action_supersede()
        self.assertEqual(case.satisfied_count, 0)

    def test_t44_template_preserved(self):
        case = self.new_case()
        case.action_initialize_checklist()
        old = case.checklist_ids.instructions
        self.requirement_a.instructions = 'New template instructions'
        self.assertEqual(case.checklist_ids.instructions, old)

    def test_t45_reason_history(self):
        case = self.new_case().with_user(self.manager_a)
        case.action_initialize_checklist()
        ids = case.checklist_ids.ids
        reason = self.env['gt.chargeback.reason'].search([('company_id', '=', self.company_a.id), ('code', '=', 'other')])
        case._change_reason(reason.with_env(case.env), 'Synthetic corrected classification', True)
        self.assertEqual(case.checklist_revision, 2)
        self.assertTrue(set(ids) <= set(case.checklist_ids.ids))
        self.assertFalse(self.env['gt.chargeback.checklist'].browse(ids).current)

    def test_t46_waiver(self):
        case = self.new_case()
        case.action_initialize_checklist()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            case.checklist_ids.write({'not_applicable': True, 'applicability_reason': 'Agent waiver'})
        case.checklist_ids.write({'applicability_reason': 'Proposed exception, unresolved'})
        self.assertEqual(case.checklist_ids.status, 'attention')
        self.assertEqual(case.missing_count, 1)

    def test_t47_completeness(self):
        self.requirement_a.category = 'communication'
        self.requirement_a.copy({'code': 'second_mandatory'})
        case = self.new_case()
        case.action_initialize_checklist()
        evidence = self.upload(case, category='communication')
        case.checklist_ids[0].write({'evidence_ids': [Command.link(evidence.id)]})
        self.assertEqual(case.completeness, 50)
        self.assertEqual(case.missing_count, 1)

    def test_t48_zero_mandatory(self):
        self.requirement_a.mandatory = False
        case = self.new_case()
        case.action_initialize_checklist()
        self.assertEqual(case.completeness, 0)
        self.assertEqual(case.mandatory_count, 0)
        self.assertNotEqual(case.readiness, 'unconfigured')

    def test_t49_uninitialized(self):
        case = self.new_case()
        self.assertEqual(case.readiness, 'uninitialized')
        self.assertEqual(case.completeness, 0)

    def test_t50_eligibility(self):
        self.requirement_a.category = 'communication'
        case = self.new_case()
        case.action_initialize_checklist()
        evidence = self.upload(case, category='communication')
        case.checklist_ids.write({'evidence_ids': [Command.link(evidence.id)]})
        self.assertEqual(case.completeness, 100)
        evidence.write({'verification_status': 'attention'})
        self.assertEqual(case.completeness, 0)
        self.assertEqual(case.readiness, 'attention')

    def test_t51_response(self):
        case = self.new_case()
        case.write({'response_draft': 'Factual manual response'})
        self.assertEqual(case.response_draft, 'Factual manual response')
        self.assertIn('response_updated', case.timeline_ids.mapped('event_type'))

    def test_t52_html(self):
        case = self.new_case()
        case.write({'response_draft': '<script>alert(1)</script>'})
        self.assertEqual(case._fields['response_draft'].type, 'text')
        self.assertNotEqual(case._fields['response_draft'].type, 'html')

    def test_t53_wizard_access(self):
        case = self.new_case()
        with self.assertRaises(AccessError), self.cr.savepoint():
            self.as_user('gt.chargeback.collect.wizard', self.outsider).create({'case_id': case.id})
        wizard = self.as_user('gt.chargeback.collect.wizard').create({'case_id': case.id, 'order_id': self.order.id})
        with self.assertRaises(AccessError), self.cr.savepoint():
            wizard.action_collect()

    def test_t54_arbitrary_model(self):
        case = self.new_case()
        with self.assertRaises((ValueError, ValidationError)), self.cr.savepoint():
            self.as_user('gt.chargeback.collect.wizard').create({'case_id': case.id, 'document_source_model': 'res.users', 'document_source_id': 1})

    def test_t55_attachment_create(self):
        evidence = self.upload(self.new_case())
        with self.assertRaises(AccessError), self.cr.savepoint():
            self.as_user('ir.attachment').create({'name': 'injected.pdf', 'raw': self.pdf, 'res_model': evidence._name, 'res_id': evidence.id})

    def test_t56_download_orm(self):
        evidence = self.upload(self.new_case())
        with self.assertRaises(AccessError), self.cr.savepoint():
            evidence.attachment_id.with_user(self.outsider).read(['raw'])
        evidence.attachment_id.read(['raw'])

    def test_t57_anonymous_orm(self):
        evidence = self.upload(self.new_case())
        with self.assertRaises(AccessError), self.cr.savepoint():
            evidence.attachment_id.with_user(self.env.ref('base.public_user')).read(['raw'])

    def test_t58_portal_orm(self):
        evidence = self.upload(self.new_case())
        with self.assertRaises(AccessError), self.cr.savepoint():
            evidence.attachment_id.with_user(self.portal).read(['raw'])

    def test_t59_cross_company_download(self):
        evidence = self.upload(self.new_case())
        with self.assertRaises(AccessError), self.cr.savepoint():
            evidence.attachment_id.with_user(self.agent_b).with_context(allowed_company_ids=[self.company_b.id]).read(['raw'])

    def test_t60_reassignment(self):
        evidence = self.upload(self.new_case())
        for vals in ({'res_model': 'res.partner', 'res_id': self.partner.id}, {'res_id': 0}, {'chargeback_evidence_id': False}, {'company_id': self.company_b.id}):
            with self.subTest(vals=vals), self.assertRaises(AccessError), self.cr.savepoint():
                evidence.attachment_id.write(vals)

    def test_t61_public_token(self):
        attachment = self.upload(self.new_case()).attachment_id
        for vals in ({'public': True}, {'access_token': 'fake-token'}):
            with self.subTest(vals=vals), self.assertRaises(AccessError), self.cr.savepoint():
                attachment.write(vals)
        with self.assertRaises(AccessError), self.cr.savepoint():
            attachment.generate_access_token()

    def test_t62_deletion(self):
        evidence = self.upload(self.new_case())
        with self.assertRaises(AccessError):
            evidence.unlink()
        with self.assertRaises(AccessError):
            evidence.attachment_id.unlink()

    def test_t63_cancelled(self):
        case = self.new_case()
        case.with_user(self.manager_a).write({'cancellation_reason': 'Synthetic cancellation'})
        case.with_user(self.manager_a).action_cancel()
        with self.assertRaises(AccessError), self.cr.savepoint():
            self.upload(case)

    def test_t64_direct_orm(self):
        case = self.new_case()
        with self.assertRaises(AccessError), self.cr.savepoint():
            self.evidence_model(case).with_context(authorized=True, chargeback_internal=True).create({'case_id': case.id, 'title': 'Fake'})

    def test_t65_timeline(self):
        case = self.new_case()
        self.upload(case)
        self.assertIn('evidence_uploaded', case.timeline_ids.mapped('event_type'))
        with self.assertRaises(AccessError):
            case.timeline_ids.write({'description': 'Tampered'})

    def test_t66_rollback(self):
        case = self.prepared_case()
        other = self.new_case(external_dispute_id='DSP-ROLLBACK')
        other.action_initialize_checklist()
        wizard = self.as_user('gt.chargeback.collect.wizard', self.source_agent).create({'case_id': case.id,
            'order_id': self.order.id, 'checklist_ids': [Command.set(other.checklist_ids.ids)]})
        # Same category forces an actual mapping attempt after evidence insertion.
        self.env['gt.chargeback.checklist'].browse(other.checklist_ids.ids).case_id.check_access('read')
        self.requirement_a.category = 'order'
        other2 = self.new_case(external_dispute_id='DSP-ROLLBACK-2')
        other2.action_initialize_checklist()
        wizard.checklist_ids = other2.checklist_ids
        before = case.timeline_ids.ids
        with self.assertRaises(ValidationError):
            wizard.action_collect()
        self.assertFalse(case.evidence_ids)
        self.assertEqual(case.timeline_ids.ids, before)

    def test_t68_case_actions(self):
        case = self.new_case()
        self.assertEqual(case.action_collect()['res_model'], 'gt.chargeback.collect.wizard')
        self.assertEqual(case.action_upload()['res_model'], 'gt.chargeback.upload.wizard')
        self.assertIn('arch', self.as_user('gt.chargeback.case').get_view(view_type='form'))

    def test_t69_library_views(self):
        for model in ('gt.chargeback.evidence', 'gt.chargeback.checklist'):
            for view_type in ('list', 'form', 'search'):
                self.assertIn('arch', self.as_user(model).get_view(view_type=view_type))

    def test_no_context_attachment_bypass(self):
        attachment = self.upload(self.new_case()).attachment_id
        with self.assertRaises(AccessError), self.cr.savepoint():
            attachment.with_context(chargeback_internal=True).copy()

    def test_context_defaults_cannot_forge_history(self):
        case = self.as_user('gt.chargeback.case').with_context(default_checklist_revision=99, default_shipment_scope=[{'id': 1}]).create({
            'provider_id': self.provider_a.id, 'company_id': self.company_a.id, 'reason_id': self.reason_a.id,
            'currency_id': self.usd.id, 'disputed_amount': 850})
        self.assertEqual(case.checklist_revision, 0)
        self.assertFalse(case.shipment_scope)
        evidence = self.evidence_model(case).with_context(default_source_model='account.move', default_source_res_id=999,
            default_snapshot='forged')._upload(case, {'category': 'other', 'title': 'Real upload', 'source_description': 'Synthetic',
                'evidence_date': fields.Date.today()}, self.pdf, 'safe.pdf')
        self.assertFalse(evidence.source_model)
        self.assertFalse(evidence.snapshot)
        with self.assertRaises(AccessError), self.cr.savepoint():
            self.as_user('ir.attachment').with_context(default_res_model=evidence._name, default_res_id=evidence.id).create({'name': 'bypass.pdf', 'raw': self.pdf})

    def test_superseding_does_not_bypass_retention_quota(self):
        policy = self.env['gt.chargeback.policy'].search([('company_id', '=', self.company_a.id)])
        policy.write({'upload_limit_mb': 1, 'case_storage_limit_mb': 1, 'case_history_limit_mb': 1})
        case = self.new_case()
        evidence = self.upload(case, padded_document('a'))
        evidence.action_supersede()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.upload(case, padded_document('b'))

    def test_pod_cannot_be_generated_from_stock_state(self):
        case = self.prepared_case()
        case.write({'picking_ids': [Command.link(self.pickings[0].id)]})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.collect(case, self.pickings[0], 'delivery')

    def test_uncollected_linked_shipment_keeps_pod_missing(self):
        case = self.prepared_case()
        case.action_initialize_checklist()
        case.write({'picking_ids': [Command.set(self.pickings.ids)]})
        first = self.upload(case, delivery=self.pickings[0])
        case.checklist_ids.write({'evidence_ids': [Command.link(first.id)]})
        self.assertEqual(case.completeness, 0)
        self.assertIn(self.pickings[1].name, case.missing_pod)

    def test_same_customer_wrong_original_order(self):
        unrelated = self.order.copy({'name': 'SO-SAME-CUSTOMER-UNRELATED'})
        case = self.new_case(partner_id=self.partner.id).with_user(self.source_agent)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            case.write({'order_id': unrelated.id})

    def test_company_validation_with_both_companies_allowed(self):
        self.source_agent.company_ids = self.company_a | self.company_b
        self.order_b.user_id = self.source_agent
        case = self.prepared_case().with_context(allowed_company_ids=(self.company_a | self.company_b).ids)
        self.order_b.with_env(case.env).check_access('read')
        with self.assertRaises(ValidationError), self.cr.savepoint():
            case.write({'order_id': self.order_b.id})

    def test_manual_statement_and_external_reference(self):
        case = self.new_case()
        evidence = self.evidence_model(case)._statement(case, {'title': 'Manual factual statement', 'category': 'service',
            'evidence_date': fields.Date.today(), 'source_description': 'Merchant statement'}, 'external', 'Service performed on the recorded date.', 'https://example.invalid/reference')
        self.assertEqual(evidence.source_type, 'external')
        self.assertFalse(evidence.attachment_id)
        self.assertFalse(json.loads(evidence.snapshot)['verified_odoo_source'])

    def test_response_revisions_preserve_contents(self):
        case = self.new_case()
        case.write({'response_draft': 'First factual statement'})
        original = case.response_revision_ids
        case.write({'response_draft': 'Revised factual statement'})
        self.assertEqual(len(case.response_revision_ids), 2)
        self.assertEqual(json.loads(original.content)['response_draft'], 'First factual statement')
        with self.assertRaises(AccessError):
            original.write({'content': 'Tampered'})

    def test_binary_revision_preserves_original(self):
        case = self.new_case()
        original = self.upload(case, category='communication')
        revised = self.evidence_model(case)._upload(case, {'title': 'Revised genuine document', 'category': 'communication',
            'source_description': 'Synthetic revised source', 'evidence_date': fields.Date.today()},
            self.png, 'revision.png', previous=original)
        self.assertEqual(revised.previous_id, original)
        self.assertEqual(revised.revision, 2)
        self.assertEqual(original.attachment_id.raw.content, self.pdf)
        self.assertFalse(original.active)
        self.assertNotEqual(original.checksum, revised.checksum)

    def test_source_and_snapshot_have_distinct_access_boundaries(self):
        case = self.prepared_case()
        evidence = self.collect(case).with_user(self.agent_a)
        with self.assertRaises(AccessError):
            self.order.with_user(self.agent_a).read(['name'])
        self.assertIn('SO-CB-DEMO-001', evidence.snapshot)
        with self.assertRaises(AccessError), self.cr.savepoint():
            evidence.action_refresh()

    def test_mapping_events_record_actual_changes(self):
        self.requirement_a.category = 'communication'
        case = self.new_case()
        case.action_initialize_checklist()
        evidence = self.upload(case, category='communication')
        case.checklist_ids.write({'evidence_ids': [Command.link(evidence.id)]})
        count = len(case.timeline_ids)
        case.checklist_ids.write({'evidence_ids': [Command.link(evidence.id)]})
        self.assertEqual(len(case.timeline_ids), count)
        case.checklist_ids.write({'evidence_ids': [Command.unlink(evidence.id)]})
        self.assertIn('evidence_unmapped', case.timeline_ids.mapped('event_type'))

    def test_source_document_reference_workflow(self):
        case = self.prepared_case()
        attachment = self.env['ir.attachment'].create({'name': 'source.pdf', 'raw': self.pdf,
            'res_model': 'sale.order', 'res_id': self.order.id, 'company_id': self.company_a.id})
        wizard = self.as_user('gt.chargeback.collect.wizard', self.source_agent).create({'case_id': case.id,
            'document_source': 'sale.order,%s' % self.order.id, 'source_attachment_id': attachment.id, 'category': 'order'})
        wizard.action_collect()
        self.assertEqual(len(case.evidence_ids), 1)
        self.assertEqual(case.evidence_ids.attachment_id.raw.content, self.pdf)
        self.assertEqual(attachment.res_id, self.order.id)

    def test_document_reference_requires_case_link(self):
        case = self.prepared_case()
        wizard = self.as_user('gt.chargeback.collect.wizard', self.source_agent).create({'case_id': case.id,
            'document_source': 'account.move,%s' % self.invoice.id, 'generate_report': True})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            wizard.action_collect()

    def test_case_commands_cannot_modify_sources(self):
        case = self.prepared_case()
        before = self.invoice.narration
        for command in (Command.update(self.invoice.id, {'narration': 'Unwanted source modification'}),
                        Command.delete(self.invoice.id), Command.create({'move_type': 'out_invoice', 'partner_id': self.partner.id})):
            with self.subTest(command=command[0]), self.assertRaises(AccessError), self.cr.savepoint():
                case.write({'invoice_ids': [command]})
        self.assertEqual(self.invoice.narration, before)
        self.assertTrue(self.invoice.exists())

    def test_wizard_commands_cannot_modify_sources(self):
        case = self.prepared_case()
        with self.assertRaises(AccessError), self.cr.savepoint():
            self.as_user('gt.chargeback.collect.wizard', self.source_agent).create({'case_id': case.id,
                'invoice_ids': [Command.update(self.invoice.id, {'narration': 'Unwanted modification'})]})
        wizard = self.as_user('gt.chargeback.collect.wizard', self.source_agent).create({'case_id': case.id})
        with self.assertRaises(AccessError), self.cr.savepoint():
            wizard.write({'picking_ids': [Command.delete(self.pickings[0].id)]})
        self.assertTrue(self.pickings[0].exists())

    def test_default_source_commands_cannot_modify_sources(self):
        with self.assertRaises(AccessError), self.cr.savepoint():
            self.as_user('gt.chargeback.case', self.source_agent).with_context(default_invoice_ids=[Command.delete(self.invoice.id)]).create({
                'company_id': self.company_a.id, 'provider_id': self.provider_a.id, 'currency_id': self.usd.id,
                'disputed_amount': 850, 'external_dispute_id': 'DSP-CONTEXT-COMMAND'})
        self.assertTrue(self.invoice.exists())

    def test_initial_order_link_after_manual_notice(self):
        case = self.new_case().with_user(self.source_agent)
        self.upload(case, category='communication')
        case.write({'partner_id': self.partner.id, 'order_id': self.order.id})
        self.assertEqual(case.order_id.id, self.order.id)
        self.assertEqual(case.evidence_count, 1)

    def test_superseded_history_still_protects_currency(self):
        case = self.new_case()
        self.upload(case).action_supersede()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            case.write({'currency_id': self.eur.id})

    def test_unrelated_attachment_injection(self):
        case = self.prepared_case()
        original = self.env['ir.attachment'].create({'name': 'file.pdf', 'raw': self.pdf,
            'res_model': 'res.partner', 'res_id': self.partner.id})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.evidence_model(case)._collect_source(case, self.order.with_env(case.env), 'order', source_attachment=original.with_env(case.env))

    def test_real_upload_wizard(self):
        case = self.new_case()
        wizard = self.as_user('gt.chargeback.upload.wizard').create({'case_id': case.id, 'title': 'Synthetic POD',
            'category': 'delivery', 'source_description': 'Synthetic carrier', 'filename': 'pod.pdf',
            'file': base64.b64encode(self.pdf).decode(), 'confirmed': True})
        result = wizard.action_upload()
        self.assertTrue(result['res_id'])
        self.assertFalse(wizard.exists())

    def test_collect_wizard_success(self):
        case = self.new_case(partner_id=self.partner.id)
        wizard = self.as_user('gt.chargeback.collect.wizard', self.source_agent).create({'case_id': case.id, 'order_id': self.order.id,
            'transaction_ids': [Command.link(self.tx.id)], 'picking_ids': [Command.set(self.pickings.ids)]})
        wizard.action_collect()
        self.assertEqual(len(case.evidence_ids), 4)

    def test_functional_two_shipments(self):
        case = self.prepared_case()
        case.action_start_collection()
        case.write({'picking_ids': [Command.set(self.pickings.ids)]})
        for picking in self.pickings:
            self.collect(case, picking, 'shipment')
        first = self.upload(case, delivery=self.pickings[0])
        case.checklist_ids.write({'evidence_ids': [Command.link(first.id)]})
        self.assertEqual(case.completeness, 0)
        self.assertIn(self.pickings[1].name, case.missing_pod)
        second = self.upload(case, document(color='blue'), delivery=self.pickings[1])
        case.checklist_ids.write({'evidence_ids': [Command.link(second.id)]})
        self.assertEqual(case.completeness, 100)
        self.assertFalse(case.missing_pod)
        self.assertEqual(self.upload(case, document(color='blue'), delivery=self.pickings[1]), second)


@tagged('post_install', '-at_install', 'chargeback_http')
class TestEvidenceHttp(Phase2Case, HttpCase):
    def test_standard_report_snapshot_and_reuse(self):
        case = self.prepared_case()
        self.env['ir.config_parameter'].set_str('report.url', self.base_url())
        self.env['ir.config_parameter'].set_str('web.base.url', self.base_url())
        # Build the real legacy-renderer CSS variants sequentially before
        # wkhtmltopdf requests them in parallel through the shared test cursor.
        for bundle in ('web.report_assets_common', 'web.report_assets_pdf'):
            self.env['ir.qweb']._get_asset_bundle(bundle, css=True, js=False, autoprefix=True).css()
        before = self.env['ir.attachment'].search([('res_model', '=', 'sale.order'), ('res_id', '=', self.order.id)]).ids
        evidence = self.evidence_model(case)._collect_source(case, self.order.with_env(case.env), 'order', report=True)
        self.assertEqual(evidence.mimetype, 'application/pdf')
        self.assertTrue(evidence.attachment_id.raw.content.startswith(b'%PDF-'))
        again = self.evidence_model(case)._collect_source(case, self.order.with_env(case.env), 'order', report=True)
        self.assertEqual(evidence, again)
        self.assertEqual(before, self.env['ir.attachment'].search([('res_model', '=', 'sale.order'), ('res_id', '=', self.order.id)]).ids)

    def test_http_download_roles(self):
        case = self.new_case()
        evidence = self.upload(case)
        url = '/web/content/%s?download=true' % evidence.attachment_id.id
        self.authenticate('cb_agent_a', 'test-password')
        response = self.url_open(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(hashlib.sha256(response.content).hexdigest(), evidence.checksum)
        for login in ('cb_unauthorized', 'cb_agent_b', 'cb_portal', None):
            with self.subTest(login=login):
                self.authenticate(login, 'test-password' if login else None)
                self.assertIn(self.url_open(url).status_code, (403, 404))
                self.assertIn(self.url_open('/web/content/ir.attachment/%s/raw?download=true' % evidence.attachment_id.id).status_code, (403, 404))
                self.assertIn(self.url_open('/web/content/ir.attachment/%s/db_datas?download=true' % evidence.attachment_id.id).status_code, (403, 404))

    def test_http_limited_token_cannot_bypass(self):
        evidence = self.upload(self.new_case())
        token = evidence.attachment_id._get_raw_access_token()
        self.authenticate(None, None)
        response = self.url_open('/web/content/%s?access_token=%s&download=true' % (evidence.attachment_id.id, token))
        self.assertIn(response.status_code, (403, 404))


@tagged('post_install', '-at_install', 'chargeback_ui')
class TestEvidenceUi(Phase2Case, HttpCase):
    def test_browser_case_and_collection_dialogs(self):
        case = self.new_case()
        case.write({'response_draft': '<img src=x onerror="window.__cb_xss=1">'})
        case.action_initialize_checklist()
        action = self.env.ref(MODULE + '.action_cases')
        self.browser_js('/odoo/action-%s/%s' % (action.id, case.id), """
            (async () => {
                const waitFor = async (fn) => {
                    for (let i = 0; i < 300; i++) {
                        const value = fn(); if (value) return value;
                        await new Promise(resolve => setTimeout(resolve, 100));
                    }
                    throw new Error('Expected chargeback UI did not render');
                };
                await waitFor(() => document.querySelector('.o_form_view'));
                const tabs = [...document.querySelectorAll('.o_notebook .nav-link')];
                for (const label of ['Evidence Checklist', 'Evidence Documents', 'Merchant Response', 'Delivery and POD']) {
                    const tab = tabs.find(el => el.textContent.trim() === label);
                    if (!tab) throw new Error('Missing tab: ' + label);
                    tab.click();
                    await new Promise(resolve => setTimeout(resolve, 100));
                }
                if (window.__cb_xss) throw new Error('Unsafe response HTML executed');
                document.querySelector('button[name="action_upload"]').click();
                await waitFor(() => document.querySelector('.modal input[type="file"]'));
                if (!document.querySelector('.modal').textContent.includes('Do not upload payment secrets')) throw new Error('Missing upload notice');
                const cancel = [...document.querySelectorAll('.modal button')].find(el => el.textContent.trim() === 'Cancel');
                cancel.click();
                await waitFor(() => !document.querySelector('.modal'));
                document.querySelector('button[name="action_collect"]').click();
                await waitFor(() => document.querySelector('.modal [name="permission_notice"]'));
                if (!document.querySelector('.modal').textContent.includes('Source access unavailable')) throw new Error('Missing source permission notice');
                console.log('test successful');
            })().catch(error => console.error(error));
        """, login='cb_agent_a', timeout=120)

    def test_browser_evidence_library(self):
        self.upload(self.new_case())
        action = self.env.ref(MODULE + '.action_evidence')
        self.browser_js('/odoo/action-%s' % action.id, """
            (async () => {
                for (let i = 0; i < 300; i++) {
                    if (document.querySelector('.o_list_view .o_data_row')) {
                        if (!document.querySelector('.o_searchview')) throw new Error('Missing library search');
                        console.log('test successful'); return;
                    }
                    await new Promise(resolve => setTimeout(resolve, 100));
                }
                throw new Error('Evidence library failed to render');
            })().catch(error => console.error(error));
        """, login='cb_agent_a', timeout=120)
