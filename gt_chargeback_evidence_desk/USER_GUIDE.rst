Chargeback Evidence Desk - Customer User Guide
=========================================================

Scope and installation
----------------------
This Odoo 20 Community addon organizes genuine merchant evidence, independent
internal review, preserved PDF/ZIP packages, manually recorded external facts,
and verified operational financial tracking. Install its declared mail,
sale_stock and account_payment dependencies, a supported PostgreSQL database,
and the Odoo PDF rendering engine. Update the custom addons path and install
Chargeback Evidence Desk. Upgrade an existing installation through Apps after
backing up the database and filestore. Never replace Odoo core files.

First-use configuration
-----------------------
Managers configure Provider Accounts with a merchant reference and optional
HTTPS portal link. A portal link opens the provider website; it is not an API
connection. Review Dispute Reasons and company-specific Evidence Requirements.
Configure company policy, upload/storage limits, the default responsible user,
independent reviewer, and an eligible escalation manager. Check reminder and
financial follow-up settings before creating the first case.

Roles and companies
-------------------
Agents prepare cases and propose financial facts. Reviewers independently
review exact evidence revisions. Managers decide mandatory exceptions,
authorize corrections and exceptional late actions, verify financial facts,
confirm settlement, and generate management PDFs/CSV exports. Users require
both the application role and enabled company access. Dashboard drill-downs
continue to enforce current record permissions. Never share package download
links with unauthorized external users; download and inspect approved files
before manually uploading to a provider.

Preparing a case
----------------
Create a chargeback with the original provider dispute reference, positive
disputed principal and currency, received timestamp, reason, and responsible
user. Record the actual provider deadline, source, timezone and verification.
Unknown and unverified deadlines stay explicit. A date-only provider notice
must be clarified with the provider; no automatic midnight is inferred.
Changing a deadline requires a factual revision reason and preserves history.

Start collection to initialize a checklist from the reason's requirements.
Link the original order and use Collect Evidence for accessible standard Odoo
payment, invoice, refund, shipment and delivery facts. Upload genuine documents
with their source descriptions and map them to the correct requirements.
Completed stock movements establish dispatch, not carrier-confirmed receipt.
Credit notes establish accounting credits, not completed card refunds. A
transaction and its linked accounting payment must not be counted twice.

Inspect missing POD, source discrepancy and checklist warnings. Evidence marked
for attention, rejected or superseded is not presented as supplied evidence.
Approved mandatory exceptions remain labeled as exceptions. Completeness is
an evidence preparation indicator, never a probability of winning a dispute.

Review, exceptions and approval
-------------------------------
Prepare a factual merchant response and request review. The assigned eligible
reviewer starts review and decides each exact evidence revision. Corrections
return preparation to collection while preserving earlier decisions. Resubmit
after correcting genuine facts or uploading replacement revisions. Managers
decide documented mandatory exceptions; unavailable evidence must never be
described as supplied. Overdue or uncertain deadlines require documented
manager risk acknowledgement by an eligible assigned manager reviewer.

Approval preserves immutable snapshot facts and document checksums. A material
contributor cannot bypass independent review. The explicitly configured small
business manager exception requires case-specific justification. Managers must
reopen approved material with confirmation and a reason before changing it;
renewed approval and a new package are required.

Packages, submission and outcomes
---------------------------------
Generate Evidence Pack opens a disclosure preview. Review every document,
including sensitive text and hidden metadata. Confirm disclosure only after
checking provider requirements. PDF and ZIP files preserve the approved bytes
and history. Full integrity verification happens at generation, verification,
download and submission boundaries. The dashboard uses lightweight readiness
indicators and shows the last recorded package integrity check.

Perform the external action manually. Then Record External Submission with
the actual action timestamp, exact package, channel, source and confirmation.
Downloading files does not submit a dispute. An action exactly at the stored
deadline is classified on time internally; this does not promise provider
acceptance. Recording an earlier actual action later does not make it late.
Managers document actual late actions. Provider-permitted additional evidence
requires authorization, renewed preparation, review and a new current package.
Historical submissions retain their applied deadline snapshots.

Managers record externally confirmed Won, Lost, Accepted, Withdrawn or Partially
Won outcomes. An overdue case is never automatically lost. Favorable closure
does not invent a principal credit. Corrections create new history versions.

Verifying operational financial recovery
----------------------------------------
Propose actual provider principal debits, returns, fees and documented
adjustments. Managers verify the source independently. Reversed, rejected and
unverified events do not contribute to confirmed amounts. Foreign-currency
events require actual documented provider equivalents, conversion date and
evidence in both dispute and company currencies. Informational Odoo rates are
not silently substituted for provider settlement conversions.

Principal debited minus principal returned plus net fees is net recorded cash
impact. It becomes verified final realized loss only after complete principal
and fee treatment is explicitly confirmed. Verified zero differs from unknown.
Settlement confirmation requires resolving pending verification and conversions
and explaining unusual totals. New events or corrections revoke settlement
completeness while retaining prior settlement snapshots.

Reminder settings and behavior
------------------------------
Company policy enables internal reminders by default at 168, 72, 24 and 4 hours,
plus overdue. Change the distinct whole-hour offsets within policy limits.
Provider account offsets are legacy informational guidance; active automation
uses company policy. Due Soon is independently configurable, default 48 hours.
A private cron every 30 minutes processes at most 100 cases in oldest-attempt order.
Retries use case locking and a unique protected history key. The closest
applicable threshold is selected on late runs; obsolete earlier thresholds do
not produce a burst. Subsequent more urgent thresholds remain eligible.

Default assignment is the responsible user, or the assigned eligible reviewer
for review work. Mandatory exceptions and optional overdue escalation require
an eligible configured manager. Invalid recipients use only configured eligible
fallbacks. Otherwise Assignment Required is visible; arbitrary admins are not
selected. Recipient changes retain a protected reassignment history.

Recurring overdue escalation is disabled by default. If enabled, the interval
must be 24–720 hours. Missing evidence follows its unresolved evidence condition.
Completing an activity does not submit, accept, refund or close a chargeback.
Deadline revisions supersede owned obsolete tasks while retaining the ledger
and archived Odoo activities. Unrelated activities remain unchanged.

Financial follow-up defaults to seven days, remains eligible after operational
closure and stops after verified resolution. Managers may set an explicit
internal follow-up date. This date is not a provider payment promise. Submission
outcome follow-up uses a configurable internal interval, not an assumed provider
decision date. Disabling reminders stops new automated follow-up.

Dashboard and reports
---------------------
The dashboard is the landing page. Filter by enabled company, provider account,
responsible user, reason and received-date range. Period presets use the Odoo
user timezone, including local midnight and daylight-saving boundaries. Every
refresh uses one UTC reference timestamp. Deadline and evidence queues cover
all currently open cases in the selected non-date scope; the received-date
period does not hide older urgent obligations. Other cards, financial summaries,
analysis tables and recent activity use the selected received-date cohort.

Primary deadline categories do not overlap. Overdue means strictly before the
reference timestamp; the exact deadline is due now. Unknown or unverified
deadlines have their own priority category. Due Soon may overlap the explicitly
labeled priority categories because it uses company policy.

KPI drill-downs use the contributing authorized case IDs at refresh time.
Refresh after changing records. Financial metric links also expose contributing
verified event records. Amounts stay grouped by dispute currency and honor each currency decimal precision. Verified
company-currency movements stay separated when company currencies differ.
Partial coverage and unavailable amounts are explicit. Recovery is total
eligible returns / total eligible debits, not an average of case percentages.
The full-win ratio includes closed Won, Lost, Accepted and Partially Won cases
in its denominator; Withdrawn is shown separately. Neither ratio predicts
future outcomes or measures chargebacks as a share of all payment transactions.

Provider, reason and outcome details distinguish case counts from submission
record counts. Preparation duration uses receipt to first actual external
action and excludes invalid negative durations. New cases retain reason label
snapshots; legacy approved cases use protected approval reason facts when
available. Older unapproved cases have no reconstructable historical label.

Standard graph and pivot analysis deliberately expose case counts; mixed-currency
principal is not offered as a summed measure. Use the currency-grouped dashboard
or focused secure exports for monetary analysis. Managers open Management
Summary / Secure Exports to generate a real internal PDF or UTF-8 CSV register,
historical submission compliance, financial, provider, reason or outcome report.
CSV text is protected from spreadsheet formula injection. Evidence bytes,
merchant response contents, credentials and reviewer notes are excluded.

Known limits and troubleshooting
--------------------------------
Dashboard and report scopes support at most 5,000 cases; narrow company,
provider or responsible-user scope when prompted. Operational queues retain
their all-open date scope. Recent activity is limited to 15 safe event labels;
priority tables show the first 50 cases. Filter pickers return up to 500 provider
accounts and reasons. The reminder batch is 100 cases. Odoo receives actual remaining work and can
continue further batches within its scheduled time budget. Large installations
must assess throughput before deployment.

For access errors, check application role, enabled companies and filter scope.
Reset Filters recovers from invalid scope selections. For missing financial
amounts, verify real events and provider conversions rather than entering
invented zeros. For stale approval/package status, use the explicit full
readiness/integrity action and the authorized correction/reapproval workflow.
For PDF problems, check the installed Odoo rendering engine and fonts.

There is no payment provider API integration, automatic external submission,
automatic refund, automatic accounting entry, bank reconciliation, document
authenticity certification or guarantee of dispute success. Merchants must
verify provider-specific requirements.

Uninstall and support
---------------------
Uninstall removes module-owned dispute history and supporting application records.
Reinstallation does not restore them. Back up both database and filestore first.
Support: Golok Technology, patelyash.gokul@gmail.com. Provide the version, workflow
and anonymized reproduction steps; never send credentials, card data or genuine
customer evidence in an initial support request.
