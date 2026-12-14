# Housekeeper implementation plan for Unix-like systems

## Product scope

Install once from the terminal with Python 3.11+. Use `housekeeper gui` for the local
browser interface or `housekeeper duplicates PATH` for an unattended scan. Both use the
same workspace and exact-duplicate pipeline. Keep `dashboard` available for inspecting
existing results without starting jobs. Only the CLI can move or restore files.

## Implementation handoff

| Ticket | Implemented in this workspace | Remaining acceptance work |
|---|---|---|
| A1 | Browser quick start, linked guides, everyday help and `--help-all` | Verify clean-account installation and upgrade |
| A2 | Read-only `status`, JSON, Quickstart guidance and priority actions on Home | Unify remaining UI states and measure large inventories |
| A4 | `duplicates PATH`, scoped summaries, dashboard runner and resume mapping | Demonstrate interrupted scan restart and large-group memory bounds |
| A5 | Home links, folder picker, one-button scan and keeper preview | Live stage details, keyboard walkthrough and timed first-use study |
| B1 | `/drives` saved snapshots, rename and on-demand identity checks | Physical reconnect trials, scope all explorers and add protected path preferences |
| B2 | `/basket` chooser, creation from wizard, counts, exclusions, removal and CLI guidance | Revision tracking and bounded aggregation |
| B3 | `/folder-review` verified pairs, conflicts, preview digest and revalidation | Cross-drive retention policies, folder pagination and preferences |
| B4 | `/coverage` target selection, two-sided verification, volume evidence | Resumable verify-unknowns, live verification and retirement checklist. Different volume IDs alone cannot prove separate physical devices. |
| C1 | Internal `transfer_plan.py` and synthetic tests for preview, stale plans and single-use execution | Independent review before exposing the locked plan executor |
| C2 | `/history`, read-only `reconcile` and `preview-restore` | Expand crash coverage, implement audited recovery and selection-bound restore |

### Verification notes

- A plain install includes `housekeeper gui`. Run `python scripts/browser_smoke.py` in
  a fresh install to check loopback startup, synthetic scan, review link
  and storage pages. The check uses HTTP.
- A scan's review link and new basket carry its run ID. Tests cover cross-source groups,
  unavailable keepers and stale decisions. Wizard and folder decisions commit in batches.
- Plans share a workspace lock with legacy transfers, register snapshots atomically and
  check policy before execution. History reads receipts and file evidence through guarded
  descriptors. Process-exit tests interrupt moves and restores before and after unlink,
  then repeat read-only reconciliation.

## Acceptance criteria

The checklists below describe the intended behavior. The handoff table tracks remaining work.
Use synthetic files in temporary workspaces. Where filesystem safeguards are unavailable,
refuse transfers and keep inventory and review usable.

### A2 · Create one status model and one next-action policy

- [ ] Introduce a small application service for status. Accept a workspace and optional source ID. Return structured facts for workspace identity, source, latest complete snapshot, latest attempt and its health, active root jobs, review counts, unresolved transfers, capability limits and recommended action. Use stable action codes with presentation-specific links or commands.
- [ ] Implement `housekeeper status [--source ID] [--json]`. Register it as an observer in CLI context creation. Open existing data read-only. A missing workspace should produce setup guidance without creating a folder, log, database or migration. Distinguish busy, inaccessible and upgrade-required from empty.
- [ ] Rank recommendations by unresolved transfer, active work, interrupted work, stale approvals, ready basket, reviewable groups and first scan. Scope them to the selected source, with global recovery warnings. When several sources are possible, ask the user to choose. Never silently choose a target for movement.
- [ ] Use the same policy on Home and in human-readable CLI completion output including `quickstart.next_steps`. Preserve config and workspace context in suggested commands. Keep existing structured and progressive streams unchanged.

**Pass when** table-driven tests cover every state including a failed latest attempt with a valid older snapshot, simultaneous warnings, a busy database and a disconnected source. Dashboard and CLI agree on the action. No expensive filesystem walk or file hashing occurs on page load.

### A4 · Build the narrow review-ready pipeline

- [ ] Extract a use case such as `run_duplicate_review_scan(database, config, source_root, ...)`. Expose it through the runner and one headless equivalent, proposed as `housekeeper duplicates PATH`. Preserve `find-duplicates` as report-only. Use existing jobs, stage progress, pause, cancel and resume mechanisms. Persist source, profile and run identity.
- [ ] Inventory the selected source, resolve its actual completed run ID from the scanner, ensure verified candidate links, publish exact groups, resolve keepers, apply scoped policy and prepare review summaries. Inspect `analysers/scope.py`, `duplicate_publication.py`, `policies.py` and `review/wizard.py`. Prove whether single-run publication affects shared cross-source groups. If it does, preserve global facts and scope the displayed candidates separately.
- [ ] Only offer verified exact non-keepers from the selected source in this journey. Exclude unrelated policy suggestions. Ensure missing deep-analysis evidence cannot bypass protections. If the only known keeper is outside the scope, explain the conflict and require a valid in-scope keeper or skip the group. Do not rewrite a global keeper silently.
- [ ] Do not invoke document parsing, image similarity, chunking, project inference or all reports. Preserve algorithm identity, legacy hashes and unchanged work reuse. Never use provisional events to create approvals. A partial scan must display the actual issue count and leave uncertain groups unavailable.
- [ ] Offer Inventory for disk usage and Deep analysis for optional exploration. Reuse a compatible current inventory for follow-up analysis, explicitly showing its date. If the user requests a refresh, rescan. Keep Quickstart available for its existing broad workflow.

**Pass when** tests compare eligible results against the manual scoped pipeline on identical fixtures, assert deep stages never run, and cover a second drive, rescan, protected member, hard links, stale keeper, interrupted run, unreadable file and zero matches. Inspect `tests/test_find_duplicates.py`, `test_duplicate_publication.py`, `test_review_wizard.py` and `test_quickstart.py`. Verify one eligible group reaches a valid decision manifest and mover dry run on a supported fixture.

### A5 · Deliver the first usable browser journey

- [ ] Reuse the current dashboard templates, local assets, folder picker and `OperationRunner`. Start at Home, select Find duplicates, pick a folder and show read-only scan scope before starting. Keep one obvious primary action per state. Reuse existing routes and offer an accessible text path fallback where supported.
- [ ] Show stage, processed counts, bytes, rate and last update. Show percentages and ETA only with meaningful totals and stable observations. Label early results provisional and disable decisions on them. Keep pause, stop, resume and retry attached to the correct root job. Explain whether stopping the server interrupts a running job.
- [ ] On completion show groups, estimated redundant content, issues, exclusions and a direct link to guided review. Handle no results, prior results, failed startup, permission errors, partial completion and disconnected media explicitly. Hide unavailable controls in viewer mode and enforce the same restriction server-side.
- [ ] Use cached summaries with freshness checks, bounded queries and keyset pagination. Avoid expensive polling while idle. Preserve keyboard focus, readable paths, screen-reader labels and non-colour status indicators.

**Milestone A gate** A first-time tester on a supported installation starts a scan in three primary actions from Home, reaches a verified group, identifies the keeper and explains why nothing has moved. Repeat with no duplicates and an interrupted job. Record launch-to-scan time, first useful result and completion time separately. Ship as a read-only-source preview if later milestones are incomplete.

### B1 · Build My drives

- [ ] Back the library with `source_roots` and latest complete snapshots. Distinguish folder sources from physical drives. Support friendly names, last seen, last successfully indexed, latest attempt, errors, usage and an explicit refresh. Display disconnected snapshots without touching their original paths during normal browsing.
- [ ] Treat mount paths as hints. Verify available identity evidence including filesystem identity and selected subdirectory before reconnecting. Distinguish connected, disconnected and identity uncertain. A reused mount point or ambiguous identity requires user resolution and revalidation. Never carry approvals to new entry IDs by path alone.
- [ ] Expose treemap, file types, largest folders, protected paths and changes since the previous comparable snapshot. Scope each view by source. Mark historical evidence clearly. Offer local settings for default data location and protected folders.

**Pass when** two roots on one volume, a remounted drive, a replacement at the same path and an offline source all display correctly. Opening history offline must not start scans or imply fresh verification.

### B2 · Turn review sessions into a persistent basket

- [ ] Use one active basket per selected source for the initial UX. Reuse review sessions and decisions, preserving existing multi-source sessions for advanced users. Offer a chooser when several sessions fit. Never merge them implicitly. Create lazily on first selection and resume after restart.
- [ ] Present Keep, Add to basket, Skip and Undo. Show retained and selected paths, size, evidence and exclusions. Use current decisions for totals and keep an audit trail. Removing a selection must supersede its approval. Reopening an exported basket should create an editable revision without changing its previous snapshot.
- [ ] Separate eligible, selected, stale and blocked counts. Rescans, keeper changes, policy changes and missing sources must invalidate affected approvals or block preview. Show a reason and a re-review action. Preserve stale entries visibly even when no longer in current views.
- [ ] Build an inspection-only preview with totals and paginated per-file rows. No move transactions, destination writes or implicit approvals. Until C3, provide supported session export, validation and dry-run instructions using the actual workspace, quoted paths and chosen review root. Keep CSV compatibility out of the normal journey.

**Pass when** a user can select, undo, restart, switch sources, export and re-open without losing decisions or accidentally approving anything. The wizard, basket, exported approved entry IDs and dry-run candidates agree. Missing or blocked approvals cannot silently disappear during export.

### B3 · Reduce review work through folder and rule previews

- [ ] Start with the existing wizard rules. Show side-by-side folder trees, counts, exceptions, keeper conflicts and proposed changes. Only label folders identical when complete relative-path and verified-content sets agree under a documented comparison policy. Account for unreadable entries, links, empty directories, case and Unicode differences. Otherwise describe overlap.
- [ ] Treat folder actions as explicit sets of eligible file decisions. Never move or recursively remove a directory. Deduplicate nested selections by entry ID. Skip conflicting or incomplete groups. Keep unselected pages unchanged. Preserve server-side re-derivation and preview fingerprints.
- [ ] Add preferences incrementally for preferred locations, excluded paths and minimum independent copies. Protection wins over preference. Unknown device independence cannot satisfy a multiple-drive retention rule. If a proposed keeper conflicts with the current canonical choice, require explicit resolution and a fresh preview.

**Pass when** tests cover nested folders, changed membership between preview and confirmation, a protected child, similar content, duplicate names, an offline keeper and a second page of groups. The user can review exceptions before accepting a rule.

### B4 · Promote backup comparison

- [ ] Let users select one source and one or more comparison sources. Validate IDs and exclude the source itself. Display snapshot dates, scope, error counts, file counts and logical bytes. Reuse `coverage.py` for consistent CLI and GUI results.
- [ ] Audit both sides of the content-link query for verified hash, size, link status and current snapshot. Distinguish “matched in selected indexes”, “no verified match found” and “unknown”. Missing hashes or incomplete target coverage must never be presented as proof of uniqueness. Separate same-volume matches from independent storage evidence. Avoid double-counting a source file matching several targets.
- [ ] Add a bounded, resumable Verify unknowns job for connected sources and targets. Include unique-size files missed by duplicate-only hashing. Report exactly which files were reread and when. Offer a stronger live verification action only when both sides can be checked. Preserve the prior report if interrupted and mark its age.
- [ ] Provide drill-down, export and a drive retirement checklist covering unverified files, missing matches, independent media and last live verification. Never offer automatic retirement, deletion or movement from this report.

**Milestone B gate** With three synthetic sources, a tester can identify content absent from chosen targets, distinguish historical from current verification and return to a saved basket. Validate bucket totals against a known fixture including same-device aliases, multiple target matches and unreadable data.

### C1 · Bind confirmation to the exact inspected plan

- [ ] Put shared preparation and execution behind application services. Reuse `validate_session`, decision export, snapshot registration, schema and database validation, mover preflight and verified transfer. Preserve the explicit legacy CSV path. The new flow must require a registered session snapshot and must never fall back to CSV or unregistered JSON.
- [ ] Prepare only after destination selection. Use a consistent read of session revision, current decisions, policy, source runs, keeper identities and file metadata. Check the selected set equals the eligible approved set. Refuse empty, stale, conflicting or incomplete selections with actionable reasons. Write a new private, exclusive snapshot and register its digest. Handle partial writes and registration failures without exposing an executable plan.
- [ ] Bind a plan ID to workspace identity, session revision, snapshot digest, selected source runs, ordered entries, hashes and algorithms, keepers, normalized destination and volume identity, policy version and operation type. Store trusted fields locally. Never accept a client-supplied file list as execution authority. Parse and verify the same bytes. A digest alone does not authorize a transfer.
- [ ] Show full source and destination, retained paths, exclusions, file count, selected bytes, free space, metadata limitations and whether a dry run was performed. Reject nested trees, workspace overlap, ambiguous identity, unsupported environments, duplicate destinations, existing paths and known insufficient capacity. State when support cannot be proven before actual publication.
- [ ] Require a fresh explicit confirmation tied to the displayed plan. Revalidate at execution, atomically claim once, serialize competing mutations across CLI processes, and retain per-file final checks. A change before execution invalidates the plan. An error during execution leaves a truthful per-file receipt and remaining work for review. Never promise batch atomicity.
- [ ] If adding a CLI convenience command, use separate prepare and execute invocations with a specific plan ID and explicit confirmation. Do not infer the latest session, workspace or destination. A dry run must never implicitly authorize a subsequent changed plan.

**Pass when** edits to session, manifest bytes, keeper, policy, destination mount or inventory invalidate confirmation. Test double submit, two processes, stale plan after restart, source changed mid-transfer and legacy SHA-256 receipts. Existing `tests/test_manifests.py` and `test_review_mover.py` must still pass.

### C2 · Make interrupted transfers understandable and recoverable

- [ ] Add a read-only reconciliation service over `move_transactions`, transaction JSONL, plan records and current path evidence. Cover PLANNED, PREPARED, MOVED, FAILED, DRY_RUN and restore outcomes. A crash can occur between publication, database writes, source removal and receipt flush. Inspect inconsistent terminal rows as well as unfinished rows. Preserve original evidence.
- [ ] Classify each affected row using guarded identity and hash checks. Do not follow links. An inaccessible volume is unavailable, never proof of absence. Block overlapping operations while evidence is unresolved. Present a specific recovery recommendation and require confirmation for any repair. Never automatically remove a remaining source.

| Observed evidence after interruption | Required behavior |
|---|---|
| Source intact, destination absent on verified mounted media | Explain that the source survives. Offer fresh validation and a new plan. |
| Both copies verified | Retain both. Explain possible publication before interruption. Require explicit reconciliation. |
| Source absent on verified media, destination verified | Offer documented receipt repair only with matching plan and transaction evidence. Enable restore after reconciliation. |
| Missing both, mismatched content, unexpected link or conflicting evidence | Block automatic action, preserve logs and surface manual recovery guidance. |
| Either drive offline or identity uncertain | Request reconnection or identity resolution before conclusions. |

- [ ] Build History with run status, per-file outcomes, original and staged paths, reasons, verification time, receipt access and recovery actions. Keep dry runs distinct. Store repair events append-only with original transaction references. Re-running reconciliation must be idempotent.
- [ ] Extend restore to preview one file, a selection or the full transaction using trusted receipt identities. Keep existing full-transaction CLI behavior. Bind preview and confirmation to selected rows. Handle occupied originals, already satisfied paths, missing or altered review copies and unsupported filesystems. Refuse overwrite and preserve both copies on doubt. Record restore interruptions with equivalent recovery coverage.

**Pass when** injected stops at every durable boundary of move and restore survive a process restart. Include truncated JSONL, missing receipt, database/log disagreement, full disk and permission failure. Reconcile twice. Verify bytes, original paths, surviving keepers and unchanged unrelated files. Start with `tests/test_restore.py` and use subprocess termination tests in addition to simulated exceptions.
