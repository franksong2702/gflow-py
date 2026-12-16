# Reviewed production plans (v0.12.0 preview)

Use `gflow web production ACTION PLAN --key KEY` on the bound desktop. This
is opt-in. Legacy storyboards and their keys keep their existing commands.
Never migrate a pending or partly paid job by starting a new production plan.
Use one operator, one profile, one project, the same file path and key throughout.
Work only where the platform allows it. Do not retry unknown outcomes.

## Two-shot example

Replace the placeholder project UUID and reference name. References are exact,
unique, existing gallery names. Each frame uses one or two references with Nano
Banana 3, portrait 2K. Each Omni 1.2 Flash clip uses one approved start frame
or a start and end frame in that order, 9:16, 720p, one output. Use 3–15 whole
seconds for one frame and 3–10 for two, subject to the signed-in account.

```json
{
  "schema": "gflow.production/1",
  "project_id": "10000000-0000-4000-8000-000000000001",
  "frames": [
    {"id":"pose","references":["puppy.png"],"prompt":"Puppy beside a blue ball near the sofa.","review":"producer"}
  ],
  "shots": [
    {"id":"reach","frames":["pose"],"seconds":5,"prompt":"The fingers close around the stationary ball before it moves.","review":"producer"},
    {"id":"smile","frames":["pose"],"seconds":3,"prompt":"The puppy looks up and smiles.","review":"agent"}
  ]
}
```

The plan is immutable once preparation starts. Local checkpoints contain creative
inputs, review notes and media identifiers. Keep them private along with originals.
Use unique step IDs and a private project directory. Do not move the plan or
edit archived files. Never put account secrets into prompts or review notes.

## Operator sequence

Start with `status` and use the returned `--revision N` on every other action.
Repeat the status check after any interruption. Each command takes the action,
plan file, and same key. The actions below are individual decisions, never a loop.

1. Confirm the intended profile, project, enabled bridge and selected activity
   tab with `gflow web doctor`, `inspect` and `story-ready`. Stop at any warning,
   missing permission, unknown result or billing discrepancy.
2. After permission for visible tracking tags, `quote --tag-prompts` reads
   image prices and pins gallery identities. The tag enters the model prompt.
   Review every prompt, reference, model, duration, destination and price.
3. At `await_approval`, show the producer the offer items, prompt text (including
   any revision), frame versions, commitments, remaining cost and total. Compare
   `prompt_sha256` with the UTF-8 creative text before the tracking suffix.
   Only after explicit approval record
   `authorize --reviewer producer --note TEXT --confirm DIGEST --max-credits TOTAL`.
   Use `offer.approval` and `offer.total`. This records the decision without spending.
   Never sign on the producer's behalf. Read the new revision.
   At `ready`, `run --step ID --confirm DIGEST --max-credits TOTAL`
   uses the current offer and submits at most one step. Even a free quote needs
   approval. It checks the price and attachments again. A digest records parameters,
   not a human identity. Do not invent approval or assume that permission carries
   over to a new quote.
4. At `archive`, independently match the image to the project, submitted tag (see `attempts[].tracking_tag`),
   click and original. Download the original through the permitted UI, then use
   `archive --step ID --original FILE --click-id CLICK --media-id UUID --confirm-original`.
   The program checks the receipt, PNG/JPEG format, aspect and hash and keeps a
   versioned copy. The operator attests to the file-to-result association. Do not
   guess by filename, order or similarity. Keep the billing tab connected.
5. Inspect the actual image or clip. Use `approve --step ID --reviewer producer --note TEXT`
   only after the producer approves. An agent may record its own visual review with
   `--reviewer agent` only for agent-designated steps. The role is an attestation,
   not authenticated identity. A successful file check never counts as visual approval.
6. Once all images pass, `quote --tag-prompts --allow-upload` prepares only
   unapproved clips. This uploads approved PNGs, converting a JPEG to a PNG
   reference locally while retaining the original. Obtain permission first.
   Authorize the new video offer before running it. Each `run` stops for review after one clip.
7. For a failed contact or continuity check, use
   `retake --step reach --reviewer producer --note TEXT --prompt-file revised.txt`.
   This only changes the local plan state. Requote and approve the new total
   before the next run. Replacing a frame invalidates only its dependent clips.
   To choose an earlier archived image, finish reviewing the current take first,
   then use `select --step pose --take 1 --reviewer producer --note TEXT`.
8. At `ready_to_export`, use `export --output NEW.mp4`. Inspect the final cut
   and audio. Export uses approved versions in plan order without new generation.

## Costs and handoff

`approvals` records each approved ceiling and its predecessor. `initial_total`
stays null until every step has a first price. `initial_prices` records the first price for each quoted step. `committed`
includes all attempted takes, including rejected or superseded takes and unresolved
reservations. `matched` counts matched debits. `retake_committed` is included in
the committed amount. The exact ceiling covers commitments plus pending work
in the current stage. Video prices are unknown before approved frames exist.
A zero quote is recorded separately and cannot prove a balance change.

At `stop`, do not run or change keys. If paused or challenged, leave the job
stopped. Never void a possibly submitted take. If the browser disconnected, inspect `recovery`
and independently verify the project, tag, click and original. Only after the
producer confirms the exact result may you use the archive command from step 4
with the additional flags `--reviewer producer --note TEXT` for that image or
clip. `manual_media` marks this attestation. If the host did not record a media ID,
the program cannot independently prove which file belongs to the click.
An ambiguous association must stay stopped. A paid recovered take still needs
billing reconciliation. No recovery action authorizes another submission.

For a verified file with `state=reconcile`, only after independent review of
the actual debit use `reconcile --step ID --activity FILE`. Use the
JSON fields `schema` (`gflow.activity-recovery/1`), `shot` (always 1 in the
single-take child), `sha256` (verified original) and `observation`. Include
`from` and `until` enclosing dispatch and debit, integer balances `before` and
`after`, and `entries` containing exactly one object with `time`, `category`
(`Google Flow`) and negative integer `amount` in the observation. Times are epoch
milliseconds with the debit at whole-second precision.
Never construct observations from estimates. No new generation occurs.

## Interrupted before submission

Only after the producer has independently confirmed no submission and no debit,
on the same intact desktop profile, use
`void --step ID --reviewer producer --note TEXT --confirm-no-charge`.
This is limited to a request with no child record or guard, a durable
`before_permit` checkpoint, or an explicit `stopped_before_click` acknowledgement.
An unacknowledged permit alone is ambiguous and blocks release. Missing files
after deleting or moving state are never proof of non-submission. The old
request key is closed under the host locks. A later request requires a fresh
quote and approval. After proven non-submission the host asks the worker to
clear this take's matching baseline locally, without reading either web page.
If `billing_reset_required` is true, or after manual reconciliation without
automatic settlement, the extension may still hold a baseline.
Reselecting the activity tab alone cannot replace it. Only after resolving the
previous outcome and verifying no other work is pending, disconnect and reconnect
the extension on the same project, then select the same activity tab and check
readiness. Never disconnect to bypass a challenge or unresolved charge.

## Two-shot trial criteria

Keep this preview off the paid path until explicitly approved. Check the frame
original first, then watch the first clip for hand contact before ball motion.
Reject one take, inspect the revised offer and confirm the first debit remains
in commitments. After a new decision, check that the second shot starts only
after the replacement passes. Resume from status with a different agent on
the same installation. Verify both approved originals, all debits including
the rejected take, and the order and audio of the exported cut.
