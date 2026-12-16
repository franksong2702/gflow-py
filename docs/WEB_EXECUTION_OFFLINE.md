# Web execution experiment

The private driver exercises one named portrait shot with one output, existing
project inputs and an explicit credit cap. It supports a Nano Banana 3 still,
an Omni 1.2 Flash start frame or an Omni start/end pair. The separate opt-in [Chrome single shot](CHROME_EXTENSION.md) never treats
the synthetic receipt protocol as proof of a real result. Default CLI and MCP
routing are unchanged.

## Run the isolated extension test

With desktop Chrome and the browser and dev extras installed, run
`GFLOW_TEST_EXTENSION_DOM=1 python -m pytest -q tests/test_extension_page.py`.
The Python 3.12 CI job runs this suite separately. Use a disposable browser context
with no saved state. Playwright hosts an offline about:blank document and captures
local downloads. The network route aborts requests. No Flow login is required.

The driver runs the extension's quote controls with a private JavaScript callback.
Only the offline harness provides that callback. The installed worker passes a
single JSON argument and never loads offline.js. A draft can be submitted once
after a durable reservation matching the plan, project, attempt and displayed
cost. If the approved price or cap rejects the shot before reservation, the
driver removes only its own unchanged inputs. It leaves other edits alone.
A pause stops all further page actions, including cleanup. Check the draft
manually before continuing. A process interruption after reservation can require
review even when the click may never have occurred.

The fixture supplies ordered input IDs, a synchronous click receipt, a result
card with an independent checksum, and an embedded original link. These are
test contracts. Real Flow support for each remains unverified. The tests use
inert bytes and replace only the codec probe on successful downloads. Do not
infer real download formats, billing, recovery or account safety from this test.

## Ownership and recovery

The CLI and MCP named batch entry points hold the same plan lock and use the
same checkpoint. Tests inject a WebDriver at the driver factory. A second lock
serializes web advances for a profile. Adapters must defer browser access until
after pause checks. They must recheck the project, inputs, controls and final
total before clicking. Page pricing is subject to the batch and per-call caps.

| Durable state | Permitted next action |
| --- | --- |
| No record | Check project guard, prepare, verify quote, persist reservation, intent and guard, then click once |
| uncertain / reconcile | Only explicit resume may restore a valid journaled receipt. Otherwise hold the reservation and never resubmit |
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

The extension adapter saves a validated receipt in the project guard before
releasing the page handle. On explicit resume, a matching guard can repair a
missing checkpoint ID without any browser action. A legacy guard contains only
the two owner fields and cannot supply an ID. Missing, invalid, conflicting or
late evidence never authorizes another click. A crash before the journal write
still requires manual reconciliation. Closing a recoverable attempt requires
resuming the receipt first.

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
