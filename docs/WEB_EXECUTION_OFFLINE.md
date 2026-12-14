# Web execution experiment

The private web driver supports offline testing of one named Omni start/end video
step (9:16, 720p, 10 seconds, one output, existing media UUIDs, explicit credit
cap). There is no live adapter, public switch, account access or default routing
change. Do not point this fixture at a live site.

## Ownership and recovery

The CLI and MCP named batch entry points hold the same plan lock and use the
same checkpoint. Tests inject a WebDriver at the driver factory. A second lock
serializes web advances for a profile. Adapters must defer browser access until
after pause checks. They must recheck the project, inputs, controls and final
total before clicking. Page pricing is subject to the batch and per-call caps.

| Durable state | Permitted next action |
| --- | --- |
| No record | Check project guard, prepare, verify quote, persist reservation, intent and guard, then click once |
| uncertain / reconcile | Local status only. Hold reservation even if no card is visible |
| running / awaiting_result | Check only the receipt-bound result. Explicit pending waits. Missing or conflicting evidence stops |
| running / download_pending | Download only the bound output or verify an already published file |
| completed / verified | On explicit resume verify the file. Recover a missing file from the same ID and compare its checksum |
| failed / file_conflict | Keep the existing file untouched. Move the conflict aside, then explicitly resume the same output |
| running / inspect_pending | Recheck the cached file digest and inspect locally. Only download again if missing |
| failed / invalid_artifact | Bound bytes have the wrong type, dimensions or duration. Stop downloading |
| failed / closed_by_operator | Terminal archive. No replay or refund |

The adapter must return one direct receipt for the specific click. A local
attempt identifier only correlates calls. It cannot prove server ownership.
The test fixture supplies a synthetic acknowledgment on the submit control.
A standalone result card, a global notification, a matching price, or a
balance observation cannot establish ownership. In this fixture the bound result supplies
an independent SHA-256 digest via its embedded original link before download.
The driver verifies the downloaded MP4 and compares its bytes to that digest
before publication with a no-overwrite hard link. A live site may lack such
evidence. Never substitute the hash of the first file received as the reference.

The SDK cannot resume or resolve a web checkpoint. The web path cannot convert
a legacy batch. Before invoking the click adapter, the engine writes a guard
containing the plan identity and attempt ID. New named batch starts in that
profile and project check the guard even if the key changes. Cancel and reopen
retain the guard and budget. Only verified completion or explicit local closure of the owning
attempt can clear the guard. If interrupted after completion, explicitly resuming that
completed attempt rechecks the file and finishes cleanup. Unrelated projects
remain independent. This relies on intact shared local storage. It cannot
control independently started SDK operations, other installations or already
running plans. There is no automatic retry or fallback. Unresolved attempts block
new named batches until reviewed.

## Manual reconciliation in an isolated experiment

Read the current batch status and review the attempt and possible charge independently.
If evidence is insufficient, keep the hold. Closing lets a **new key** submit again,
which could duplicate a charge. Use only after deciding to abandon this attempt.
There is no result adoption, refund, new click, SDK call or account access.
The original key stays terminal and retains the full estimate and recorded IDs.
This private maintenance command requires an explicit experiment GFLOW_HOME.

```sh
GFLOW_HOME=/path/to/isolated/experiment python -m gflow._web_reconcile \
  --profile PROFILE --project PROJECT --batch-key KEY --revision REVISION \
  --click-id CLICK_ID --confirm-reviewed-keep-budget
```

Only reconcile, invalid_artifact and inspect_pending are eligible. Reopen a
cancelled plan first. An inspection failure keeps the partial file for local
diagnosis, including after closure. The command locks the plan and profile,
checks the exact guard owner and saves the archive before releasing the guard.
After interruption, reread status and repeat with the new revision only if the
same guard remains. A missing or foreign guard cannot be released by the command.

If completion reports `guard_warning=restore_project_guard`, the file remains
verified. Restore the original guard from trusted local evidence and retry
the owning operation. Do not delete or reconstruct a guard from a guess.
File fsync errors propagate. Directory sync is best effort only on filesystems
reporting EINVAL or ENOTSUP for that operation.

Preparation errors report no charge. A pre-click pause after the checkpoint
also reports no charge but conservatively retains the reservation. Once control
passes to the click adapter a failure may have cost credits. A saved step quote
is used to reconstruct that attempt. File verification never establishes billing.

## Offline verification

With the development, MCP and browser extras installed, run the tests from
the repository root in a network-disabled environment with temporary HOME
and GFLOW_HOME. The opt-in test requires desktop Chrome, FFmpeg and ffprobe.

```sh
python -m pytest -q tests/test_web_batch.py
GFLOW_TEST_LOCAL_BROWSER=1 python -m pytest -q -s tests/test_web_browser.py
```

The browser test uses an ephemeral offline context, blocked page requests and
local HTML with synthetic videos. The CLI/MCP handoff test uses a fake adapter
and rejects SDK creation. The subprocess tests exercise exit points and file
locks, not loss of the disk or power failure. Browser compatibility, real
receipt availability, billing and risk classification are unverified.
