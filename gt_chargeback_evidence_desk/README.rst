Chargeback Evidence Desk
========================

Golok Technology | Odoo 20 Community | Version 20.0.5.0.0 | OPL-1 | USD 149
Support: patelyash.gokul@gmail.com

Prepare factual, independently reviewed dispute responses from genuine merchant
evidence, then record actual external submissions, provider outcomes and verified
financial movements. Read USER_GUIDE.rst for the complete operating procedures.

Installation and first use
--------------------------
1. Back up the database and filestore before installing or upgrading.
2. Extract the ZIP so gt_chargeback_evidence_desk is directly inside an Odoo
   custom addons directory. Include that directory in the server addons path.
3. Restart Odoo, update the Apps list in developer mode, and install Chargeback
   Evidence Desk. Community mail, sale_stock and account_payment are required.
   Use the PDF renderer and fonts supported by your Odoo installation.
4. Assign Chargeback Manager to the configuration owner. Assign Agent and
   Reviewer roles with the correct allowed companies to operational users.
5. Configure provider profiles, actual merchant references, dispute reasons,
   reason-based evidence requirements, and Company Policy for every company.
6. Select an independent reviewer and eligible escalation manager. Review
   upload/storage limits, reminder thresholds and scheduled actions.
7. Practice with clearly synthetic records before handling live disputes.

Operational workflow
---------------------
Register a dispute and verify its actual deadline. Link authorized source
orders, payments, invoices and deliveries; collect document revisions and
complete the reason-based checklist. Write a factual merchant response and
request independent review. Correct rejected or unclear material, or request
a documented authorized exception for genuinely unavailable evidence.

After approval, generate and inspect the response PDF and evidence ZIP. Submit
through the provider portal or another authorized channel yourself, then record
the actual external action, time, reference and exact package version. Package
generation or download never constitutes submission. Record externally supported
outcomes separately from financial events; managers verify the movements and
confirm complete principal/fee settlement only when the facts support it.

Evidence and integrity
-----------------------
PDF, PNG and JPEG uploads are subject to content, format, size and configured
storage checks. Collected revisions, approval snapshots, package versions and
audit history are protected. Reopen approved material through authorized actions
and obtain renewed approval when correcting it. SHA-256 detects changed bytes;
it does not prove a document's factual authenticity. Malware scanning is not
provided. Never store full payment card numbers, CVV/PINs or provider credentials.

An internal completed shipment does not prove carrier-confirmed customer receipt.
A credit note does not establish a confirmed card refund. Pending or failed
payments do not establish successful payment. Merchants must supply the actual
proof and check the provider's current document and upload requirements.

Financial definitions
----------------------
Only applicable verified movements with documented conversion values contribute.
Confirmed principal debit minus confirmed principal returned plus net fees equals
net recorded cash outflow. Recovery is eligible principal returned divided by
eligible principal debit. Different currencies remain separate; missing values
remain unavailable. Final realized loss requires verified complete settlement.
A favorable provider outcome alone never establishes recovered funds.

Synthetic illustration: USD 850 debit - USD 500 returned + USD 15 fee = USD 365
net outflow, with 58.82% principal recovery. This is not a promised result.

Dashboard, reminders and management reporting
---------------------------------------------
The operational dashboard shows deadline attention, evidence gaps, review queues,
submission readiness and settlement follow-up. Reporting date filters use case
receipt dates; urgent queues retain their explicitly labeled all-open scope.
Managers can generate management PDF and secure UTF-8 CSV exports. Case-count
charts avoid adding principal across incompatible currencies. Internal scheduled
activities follow the configured company policy and preserve reminder history.

Known limits and troubleshooting
--------------------------------
Dashboard/report scopes are bounded at 5,000 cases; narrow company/provider/user
filters for larger installations. Priority tables show 50 records, recent activity
15 events, provider/reason pickers up to 500 entries, and reminder batches 100 cases.
Assess local runtime, renderer and database throughput for your own workload.

For access errors, check the application role, active companies and source-record
permissions. For missing financial values, verify real movements and provider
conversions instead of inventing zeros. For stale approvals or packages, run the
explicit integrity/readiness action and follow controlled correction/reapproval.
For PDF issues, check the Odoo rendering engine and fonts. After an upgrade,
legacy approvals without required merchant facts need renewed approval before
current package generation; original history remains preserved.

Scope exclusions
-----------------
Provider profiles are manual. No gateway API integration, automatic external
submission, refund, accounting entry or bank reconciliation is performed. There
is no formal security certification, document authenticity certification, or
guarantee that a provider will accept the evidence or decide in your favor.

Upgrade, uninstall and support
-------------------------------
Back up both database and filestore before upgrade; update the addon through Apps
and verify company policy, roles, existing history and report generation afterward.
Uninstall removes module-owned dispute/evidence/review/package/submission/outcome/
financial history. Reinstallation initializes the application; it does not restore
that history. Standard Odoo source documents have their own application lifecycle.
Never uninstall to troubleshoot a live dispute without a verified backup.

For support, send the addon version, Odoo version/edition, affected workflow,
reproduction steps and anonymized error text to patelyash.gokul@gmail.com. Exclude
credentials, card data and genuine customer evidence. No response-time SLA or
outcome guarantee is included. See LICENSE and COPYRIGHT for distribution terms.
