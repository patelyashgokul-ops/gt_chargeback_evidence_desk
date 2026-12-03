"""Add reporting labels without rewriting historical rows or audit timestamps."""
from odoo import api, SUPERUSER_ID


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    env.flush_all()
    # This additive projection uses an existing protected approval label where
    # available. An older unapproved case has no reconstructable historic label.
    cr.execute("""
        UPDATE gt_chargeback_case c
           SET report_reason_name = COALESCE(
               (SELECT a.payload->'material'->'reason'->>'name'
                  FROM gt_chargeback_approval a WHERE a.id=c.current_approval_id),
               (SELECT r.name FROM gt_chargeback_reason r WHERE r.id=c.reason_id),
               'Unclassified')
         WHERE c.report_reason_name IS NULL
    """)
    cr.execute("SELECT to_regclass('pg_temp.gt_cb_phase5_case_audit')")
    if cr.fetchone()[0]:
        # Stored projection initialization is not a business edit. Preserve the
        # real last actor/time rather than recording the module updater as one.
        cr.execute("""UPDATE gt_chargeback_case c SET write_date=a.write_date, write_uid=a.write_uid
                        FROM gt_cb_phase5_case_audit a WHERE c.id=a.id""")
        cr.execute('DROP TABLE gt_cb_phase5_case_audit')
    env.invalidate_all()
