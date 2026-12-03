from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

from .configuration import CATEGORIES


class Checklist(models.Model):
    _name = 'gt.chargeback.checklist'
    _description = 'Historical case requirement snapshot'
    _check_company_auto = True
    _order = 'revision desc, sequence, id'

    case_id = fields.Many2one('gt.chargeback.case', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    template_id = fields.Many2one('gt.chargeback.requirement', readonly=True, ondelete='restrict')
    code = fields.Char(required=True, readonly=True)
    name = fields.Char(required=True, readonly=True)
    instructions = fields.Text(readonly=True)
    category = fields.Selection(CATEGORIES, required=True, readonly=True)
    mandatory = fields.Boolean(readonly=True)
    sequence = fields.Integer(readonly=True)
    revision = fields.Integer(required=True, readonly=True, index=True)
    current = fields.Boolean(compute='_compute_current', store=True, index=True)
    evidence_ids = fields.Many2many('gt.chargeback.evidence', 'gt_cb_checklist_evidence_rel', 'checklist_id', 'evidence_id', check_company=True)
    applicability_reason = fields.Text(help='Mandatory exceptions remain unresolved until the Phase 3 review workflow.')
    not_applicable = fields.Boolean(help='Only optional requirements can be excluded in this phase.')
    missing_explanation = fields.Text()
    collection_notes = fields.Text()
    status = fields.Selection([('missing', 'Missing'), ('collected', 'Collected'), ('attention', 'Needs Attention'), ('not_applicable', 'Not Applicable')], compute='_compute_status', store=True, index=True)
    _template_revision = models.Constraint('UNIQUE(case_id, revision, code)', 'Checklist initialization must not duplicate requirements.')

    @api.depends('revision', 'case_id.checklist_revision')
    def _compute_current(self):
        for line in self:
            line.current = line.revision == line.case_id.checklist_revision

    @api.depends('evidence_ids.active', 'evidence_ids.verification_status', 'category', 'not_applicable',
                 'applicability_reason', 'mandatory', 'case_id.evidence_ids.active',
                 'case_id.evidence_ids.category', 'case_id.evidence_ids.delivery_id',
                 'case_id.evidence_ids.verification_status', 'evidence_ids.delivery_id', 'case_id.shipment_scope')
    def _compute_status(self):
        for line in self:
            evidence = line.with_context(active_test=False).evidence_ids
            eligible = evidence.filtered(lambda e: e.active and e.verification_status != 'attention')
            if line.not_applicable and not line.mandatory:
                line.status = 'not_applicable'
            elif line.applicability_reason and line.mandatory:
                line.status = 'attention'
            elif not eligible:
                line.status = 'attention' if evidence else 'missing'
            elif evidence.filtered(lambda e: e.active and e.verification_status == 'attention'):
                line.status = 'attention'
            elif line.category == 'delivery':
                import json
                shipments = line.case_id.evidence_ids.filtered(lambda e: e.active and e.category == 'shipment' and e.delivery_id and not json.loads(e.snapshot or '{}').get('return_of'))
                covered = set(eligible.filtered(lambda e: e.category == 'delivery').mapped('delivery_id').ids)
                expected = set(shipments.mapped('delivery_id').ids) | {p['id'] for p in line.case_id.shipment_scope or [] if not p['return_of']}
                line.status = 'collected' if expected and expected <= covered else 'attention'
            else:
                line.status = 'collected'

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Checklist requirements are generated from reason templates.'))

    def _snapshot(self, case, template, revision):
        case._editable()
        template.check_access('read')
        clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')})
        return super(Checklist, clean).create(dict(case_id=case.id, template_id=template.id, code=template.code,
            name=template.name, instructions=template.instructions, category=template.category,
            mandatory=template.mandatory, sequence=template.sequence, revision=revision))

    def write(self, vals):
        self.check_access('write')
        self.case_id._editable()
        if set(vals) - {'evidence_ids', 'applicability_reason', 'not_applicable', 'missing_explanation', 'collection_notes'}:
            raise AccessError(_('Requirement history cannot be rewritten.'))
        if any(not line.current for line in self):
            raise AccessError(_('Historical checklist revisions are immutable.'))
        before = {line.id: set(line.with_context(active_test=False).evidence_ids.ids) for line in self}
        result = super().write(vals)
        for line in self:
            if 'evidence_ids' in vals:
                after = set(line.with_context(active_test=False).evidence_ids.ids)
                if after - before[line.id]:
                    line.case_id._event('evidence_mapped', new=','.join(map(str, sorted(after - before[line.id]))), reason=line.code)
                if before[line.id] - after:
                    line.case_id._event('evidence_unmapped', previous=','.join(map(str, sorted(before[line.id] - after))), reason=line.code)
            if {'not_applicable', 'applicability_reason'}.intersection(vals):
                line.case_id._event('exception_proposed', new=line.code)
        return result

    @api.constrains('evidence_ids', 'not_applicable', 'applicability_reason')
    def _validate_mapping(self):
        for line in self:
            for evidence in line.with_context(active_test=False).evidence_ids:
                evidence.check_access('read')
                if evidence.case_id != line.case_id or evidence.company_id != line.company_id:
                    raise ValidationError(_('Evidence must belong to the same case and company.'))
            if line.not_applicable and (line.mandatory or not (line.applicability_reason or '').strip()):
                raise ValidationError(_('Only optional requirements may be excluded, with a factual explanation. Mandatory exceptions remain unresolved.'))

    def unlink(self):
        raise AccessError(_('Checklist history cannot be deleted.'))


class Completeness(models.Model):
    _inherit = 'gt.chargeback.case'

    applicable_count = fields.Integer(compute='_compute_completeness')
    mandatory_count = fields.Integer(compute='_compute_completeness')
    satisfied_count = fields.Integer(compute='_compute_completeness')
    missing_count = fields.Integer(compute='_compute_completeness')
    optional_collected_count = fields.Integer(compute='_compute_completeness')
    attention_count = fields.Integer(compute='_compute_completeness')
    evidence_count = fields.Integer(compute='_compute_completeness')
    completeness = fields.Float(compute='_compute_completeness')
    readiness = fields.Selection([('uninitialized', 'Checklist not initialized'), ('unconfigured', 'No requirements configured'),
        ('incomplete', 'Evidence incomplete'), ('attention', 'Evidence requires attention'),
        ('complete', 'Evidence complete for internal preparation')], compute='_compute_completeness')
    missing_pod = fields.Text(compute='_compute_completeness')
    duplicate_payment_warning = fields.Char(compute='_compute_completeness')

    @api.depends('checklist_revision', 'checklist_ids.status', 'checklist_ids.mandatory', 'checklist_ids.current',
                 'evidence_ids.active', 'evidence_ids.verification_status', 'evidence_ids.delivery_id', 'evidence_ids.snapshot', 'shipment_scope')
    def _compute_completeness(self):
        # Relational prefetch batches these reads for all cases. No source-model
        # queries, PDF generation or sudo are used to display case summaries.
        import json
        for case in self:
            lines = case.checklist_ids.filtered('current')
            applicable = lines.filtered(lambda l: l.status != 'not_applicable')
            mandatory = applicable.filtered('mandatory')
            collected = mandatory.filtered(lambda l: l.status == 'collected')
            evidence = case.evidence_ids.filtered('active')
            case.applicable_count = len(applicable)
            case.mandatory_count = len(mandatory)
            case.satisfied_count = len(collected)
            case.missing_count = len(mandatory - collected)
            case.optional_collected_count = len(lines.filtered(lambda l: not l.mandatory and l.status == 'collected'))
            case.attention_count = len(lines.filtered(lambda l: l.status == 'attention')) + len(evidence.filtered(lambda e: e.verification_status == 'attention'))
            case.evidence_count = len(evidence)
            case.completeness = 100 * len(collected) / len(mandatory) if mandatory else 0
            case.readiness = ('uninitialized' if not case.checklist_revision else 'unconfigured' if not lines else
                              'attention' if case.attention_count else 'incomplete' if case.missing_count else 'complete')
            shipments = evidence.filtered(lambda e: e.category == 'shipment' and e.delivery_id and not json.loads(e.snapshot or '{}').get('return_of'))
            covered = set(evidence.filtered(lambda e: e.category == 'delivery' and e.verification_status != 'attention').mapped('delivery_id').ids)
            expected = {p['id']: p['reference'] for p in case.shipment_scope or [] if not p['return_of']}
            expected.update({e.delivery_id.id: e.source_reference or e.title for e in shipments})
            case.missing_pod = '\n'.join(name for ident, name in expected.items() if ident not in covered)
            tx_payment_ids, accounting_ids = set(), set()
            for e in evidence.filtered(lambda e: e.source_model in ('payment.transaction', 'account.payment')):
                values = json.loads(e.snapshot or '{}')
                if e.source_model == 'payment.transaction' and values.get('accounting_payment_id'):
                    tx_payment_ids.add(values['accounting_payment_id'])
                elif e.source_model == 'account.payment':
                    accounting_ids.add(e.source_res_id)
            case.duplicate_payment_warning = _('Online transaction and accounting evidence represent the same payment. Do not add their amounts together.') if tx_payment_ids & accounting_ids else False
