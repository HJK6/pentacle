# Lead disposition and close

An open, live lead or nexus attends its assigned item and any item explicitly
granted at spawn or attached by the operator. The current front desk attends
its explicit working assignment. Parentage, inherited tags and planning or
review roles alone confer no implementation attendance. The daemon uses these
facts for front desk commissions, voluntary departures and `work unattended`.

Each grant records the authenticated caller at issue, never a request field:
`operator`, the bound `desk`, the item's current `lane_lead`, the commissioning
`parent` at spawn, the `scheduler`, or `self`, `peer` and `unauthenticated`.
Each grant also records `grantee_role`, the seat's role when it was issued. An
attach rechecks the grantor and the seat's role and generation inside the same
write and refuses `work_grant_changed` if either moved. A true handoff, whether
implicit or naming a subset of its predecessor's items, carries each held grant
with its original grantor, class and role and adds `carried_from` and
`carried_generation`. Context-only tags still become `handoff_inherited`, and
omitted items stay with the predecessor as its debt. Release accountability
(`release_ids`) counts only a lead's or nexus's independently granted items that
were issued to a lead or nexus role. It never counts a self-attachment, a peer
attach, an inherited tag, a later role change, or a classed grant without its
role. A legacy spawn grant counts as `legacy_spawn` only while no post-hoc role
change is recorded. A planner certifies nothing. A handoff records a durable
transfer for that exact predecessor generation in `v2_release_transfers`, so
the predecessor never certifies the carried item again, even after the successor
closes or hands off.

One rule decides whether a seat generation's grant confers release: it reads
the seat's recorded role history and the durable transfers, and it is applied
the same way at certification, handoff, native resume and regrant. A handoff or
resume carries every held grant, so follow-up and owed debt move, but a grant
its source generation could not release arrives with `release_withheld` naming
why. A resume judges the prior generation before the reopen retires its role
history, so resuming never restores a denied or handed-off right. An authorized
attach to a lead whose existing grant confers no release replaces it with a
fresh commission under the same in-write recheck. A spawn decides each fresh
commission's grantor class and each carried release right on the writer, and
the transaction that records the spawn intent decides them again; a change in
between refuses the spawn as `spec_source_changed`. That recheck covers only the
decisions this spawn makes: a handoff's carried rights against its actual
source, and a native resume's rights against the resumed seat's own prior
generation, never a grant's historical `carried_from` hop. A schedule records the
classes it was admitted with, but its execution decides them again from the
owner's authority at that time.

## Release results and close requests

A done report may add `details.release`, one entry per item: `spec_id`,
`outcome` (`ready`, `reviewed`, `deployed`, `accepted` or `withdrawn`),
`candidate`, up to 20 `evidence` references (at least one for `accepted`) and,
for `deployed`, the reporting lead's own `installed` readback references. A `withdrawn` entry names the
deployment or acceptance it supersedes in `withdraws`. The report writer refuses
`report_release_duplicate`, `report_release_invalid` or
`report_release_unauthorized` unless the reporting seat's verified current
generation is the item's accountable lead. Items the section does not name are
untouched. A QA verdict or generic done report records no release.

The accountable lead then runs `agent-orch work certify <spec> --report <id>
--operation completed|deprecated|tracked|handed_off --expected-spec <rev>
--expected-summary <rev>`. Completion needs a deployed or accepted outcome.
A `completed` or `deprecated` request citing a deployment or acceptance that a
later report withdrew is refused when issued (`work_release_withdrawn`) and when
the publisher rechecks it (cause `withdrawn`). A drop can cite the withdrawal
report itself, or an unshipped item's own reviewed result.
The daemon stores the generation-bound request and returns its ID for the
publisher's `closure.certification`. The publisher reader re-reads it with
`work certification`, which recomputes current authority on every call.

Any deployment not withdrawn keeps an item shipped; a later acceptance does not
hide it. A shipped item that is not yet `completed` or `deprecated` appears in
`work owed --json` under `shipped_pending_closure`, in the lane digest and as the
`shipped_pending_closure` condition of active item tracking, keyed by the
shipment's report, until a terminal observation or an accountable lead's
withdrawal. The entry names the
current accountable lead as recipient, else the item's lane lead, else the
front desk. An unknown observation keeps the entry. Each entry's `closure_held`
says why its reminder waits, or is null. A valid expected wait holds the
reminder. When the wait is due or ends early, the review for that occurrence is
delivered first, and then the closure reminder resumes. Tracking and the lane
digest skip a held entry. When item tracking is not active, nothing sends that
review, so the lane digest resumes the reminder as soon as the wait stops holding. `work seats` adds the
item's latest verified `release` state for the publisher's reasoned-drop check.

An ordinary close, including an approved manager close, checks the target
generation and every item that would lose attendance. A final live owner of
fresh `in_progress` work receives `work_last_owner` before termination. The
same check runs when an assignment change, detachment or demotion removes the
last owner. The response includes each item, the expected seat generation and
commands to assign a live successor or pause execution with the observed
publisher revisions. Choose the disposition that describes the actual work.
After an approved close is refused, retry the original intent with the same
request ID to reuse its ruling.
A `reap_fenced` refusal with `fence_cause: working` means the seat is still working,
not that an idle seat failed to close. Retry the same close once it is idle.

Missing reports and planner obligations remain warnings. Uncertain source or
seat observations admit the action and retain a cause for recovery. Confirmed
death and offline retirement keep custody. Query `work unattended --json` for
fresh in-progress items lacking an owner. Unverifiable items appear in the
omitted population. The latest fallback observation per item and gate lives in
`v2_work_attendance_causes` with its stream, generation, role and timestamp.

Each item a lead or nexus attends, and each planner assignment, starts a
disposition episode in the work index. An ended episode retains unresolved debt for that generation and its
parent or current front desk. A fresh settled disposition or a live effective
successor clears debt. A subsequent active revision invalidates an earlier
disposition.

`agent-orch work owed --json` reads the persisted population. The lane digest
includes totals, per-repo counts, the oldest eight entries, unknown count and
query command. Nonempty debt recurs after prior delivery. Pending digests keep
their retries. A fresh empty population returns to change-only delivery after
one clearing update. Child report-ready notices include
`owes_disposition_on_close`.

When the item continues in progress under a live seat, choose the ended
assignment's ID from `agent-orch work owed --json` and run
`agent-orch work resolve-owed <owed_id> --under <stream_id>`. The entry's
current custodian, bound lane lead, or front desk can record this disposition.
Name a live seat assigned to the item or its bound lead. The receipt identifies
the ended occurrence, continuing seat and recording actor. The item keeps its
in-progress status. A later ended assignment can produce an owed entry of its own.
