"""Fail closed rather than invent review/approval history for reserved states."""
def migrate(cr, version):
    cr.execute("SELECT id, state FROM gt_chargeback_case WHERE state IN ('ready_for_review','approved','pack_ready','submitted','closed')")
    unexpected = cr.fetchall()
    if unexpected:
        raise RuntimeError('Phase 3 migration requires explicit reconciliation of reserved historical states: %s' % unexpected)
