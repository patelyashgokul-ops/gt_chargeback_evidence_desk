"""Preserve case audit metadata during initialization of stored projections."""
def migrate(cr, version):
    if version:
        cr.execute("""CREATE TEMP TABLE IF NOT EXISTS gt_cb_phase5_case_audit ON COMMIT PRESERVE ROWS AS
                      SELECT id, write_date, write_uid FROM gt_chargeback_case""")
