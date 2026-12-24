# Chrome storyboard preview · unreleased agent handoff

Offline development build. The extension and the native host must match. The
existing CLI batch and MCP tools still use their own execution paths. Never
retry a failed web shot through another transport or a new plan key.

Use one active, empty Chinese Flow project tab with Omni 1.2 Flash selected.
The opt-in generation launcher also allows trusted local processes to send PNGs
and request original downloads. Chrome permissions are unchanged. Only use this
mode on a trusted computer. Leave it disabled for normal inspection.

Read the [portable handoff skill](skills/flow-story/SKILL.md) first. Use only
where platform authorization has been established. Local access is not proof
of platform permission. Stop on account issues or any uncertain action.

## Plan and approvals

Use a JSON object with project_id and steps. Each upload has op upload_image,
a unique step_id and a path to a PNG up to 12 MiB. Reference earlier uploads
as $step_id. Files are relative to the plan unless absolute. Use separate
existing output directories and new output filenames. A video step looks like

```json
{
  "op": "generate_video", "step_id": "first", "model": "omni",
  "aspect": "9:16", "resolution": "720p", "duration": 6, "count": 1,
  "start_frame": "$a", "end_frame": "$b", "prompt": "Example motion",
  "download": true, "wait": true, "output": "first.mp4"
}
```

Omit end_frame for a start-only shot. Use distinct prompts. All inputs,
ordered frames, prompts, durations, destinations and prices are fixed per key.

1. Run `gflow -p NAME --json extension storyboard plan.json --key KEY` for
   local validation. No browser operations occur. Existing outputs are counted,
   never adopted implicitly. Do not replay completed legacy plans.
2. With permission to upload, add `--prepare`. This sends referenced PNGs
   through Chrome, assigns content-derived names, and reads each web price
   without clicking Generate. Originals can contain private metadata.
   The default preserves the supplied prompt. **Automatic matching requires
   explicit approval to add `--tag-prompts` at preparation time.** This appends
   a visible random line such as `[Shot ID: …]` to each prompt and may influence
   the generated content. Do not copy those tagged prompts to another session.
3. Review prices, tracking mode and total. After separate approval to spend,
   use the same base command with `--confirm APPROVAL --max-credits CAP`
   instead of preparation flags. Each shot requires an unchanged fresh
   browser price and ordered gallery IDs. The CLI advances at most one shot per invocation.
   Stop at `verify_billing`. Before authorizing the next shot, supply a local
   `--activity FILE` with independent observations in chronological order. The CLI checks the amounts against the
   frozen quote. It cannot authenticate billing evidence. The cap stays fixed.
   A displayed price is an estimate, not a receipt of the actual charge.

## Recovery and evidence

A matching prompt alone yields a candidate only. In tagged mode a unique new
pending card with the exact tagged prompt and stable ID during the five-second
window permits tracking. This is UI evidence, not a provider-signed receipt.
Missing or ambiguous evidence stops the board. A stale permit never authorizes
a replacement click. Keep the plan, source files, profile and checkpoints.

Automatic download requires a unique result card, a scoped 720p original menu,
and a new MP4 containing the exact media UUID in its filename in ~/Downloads
(or GFLOW_CHROME_DOWNLOADS). Install FFmpeg and ffprobe before execution.
The CLI verifies portrait 720 by 1280, duration and SHA-256 before publishing
without overwrite. Keep original downloads for recovery. To retry an interrupted
file transfer, add `--retry-files` to preparation or approved resume. File recovery cannot start a fresh generation.

If the browser omits IDs or uses a different filename, review the project,
shot and original manually. For an existing attempt only, use

```sh
gflow -p NAME --json extension story-review plan.json --key KEY --shot 1 \
  --click-id ATTEMPT_UUID --media-id VERIFIED_MEDIA_UUID \
  --original /path/to/reviewed.mp4 --confirm-reviewed
```

The shot number starts at one. Read click_id from the error or from
`extension status PROJECT --key SHOT_KEY`. This local operation relies on
the operator for project and content identity. It validates the attempt,
original and output path, preserves the reservation and never contacts Flow.
Use a separate source file. An unverified candidate is insufficient for approval.
Stop on a challenge and inspect the saved state. Do not change profiles.

Live compatibility remains unverified, especially upload input handling,
gallery visibility, exact card labels, stable UUIDs and original filenames.
Offline tests exercise a four-input, six-shot plan with durations 6/4/3/4/3/3,
including interruption after dispatch of the fifth shot.

## Extension 0.2.1 preview

For a previously uploaded PNG, add `gallery_id` to its upload step. Use the
reviewed image UUID and the original basename. All such names must match
exactly one visible gallery tile each. A mismatch stops preparation before
upload. The approved plan binds both local content and the reviewed IDs.
New files require a unique image input or a clearly labelled file drop region
that accepts the drag. Unsupported layouts stop without submitting a prompt.
To add one image outside a storyboard run `gflow web upload FILE`. The error
names the step. After `upload_wait` inspect the gallery before trying again.

The editor address identifies an edit page. It is distinct from a media UUID.
For a dispatched tagged shot without a receipt, inspect the editor and match
the complete expanded prompt before requesting its original. Never infer the
media UUID from a page UUID. When a media ID is known, a Chrome filename can
also be matched by exact normalized title plus its eight-digit media prefix.
Missing or ambiguous evidence requires review.

The separate scripts/originals_check package uses activeTab and scripting.
It accepts a local allowlist of project URL and editor UUID SHA-256 digests,
visible titles and image names. No credentials or prompts belong in that file.
The badge counts browser requests. Verify each new download separately with
verify.py against previously approved originals before treating it as a match.

The user supplying gallery_id must check the image contents. The visible
filename and UUID do not prove byte equality with a local file. A missing
receipt blocks automatic gallery search even when the prompt was tagged.


## Whole-board billing and recovery

Only `story-produce` with `--approve-all`, a tagged plan, the approval digest,
a new MP4 destination and the exact total can advance the entire plan.
Select the original project's Google One activity tab with the toolbar action,
then return to the project. The tab must show the Chinese first page. The
extension reads the baseline and refreshes once after each verified file.
Balances stay in the worker session. A single matching debit, unchanged
history and matching balance delta are required. Never infer a receipt from
a balance change. See the portable skill for operation and recovery.

For manual inspection, `story-check` can compare independent local observations
without submitting. Supply JSON with schema `gflow.activity/1` and observations
in order. Each observation contains from and until (epoch milliseconds),
before and after (integer balance), and entries (one object with time in epoch
milliseconds, category Google Flow, and negative integer amount). Supply only
observed data. If the timestamp or attribution is unclear, stop.

### Recover one interrupted full-board activity check

If a file was verified but its debit was not, generation stays stopped.
Only a non-null `recovery_shot` from `gflow web story-status PLAN --key KEY`
allows this local procedure. After independent human verification and approval,
run `gflow web story-check PLAN --key KEY --activity FILE` with a private
JSON object containing exactly these fields.

- `schema` is `gflow.activity-recovery/1`.
- `shot` is the one-based recovery shot number.
- `sha256` is the verified original's hash from that shot.
- `observation` is one observation in the format above. The entry time is
  epoch milliseconds at whole-second precision. Use actual observed balances
  and a window containing the dispatch and debit. Do not infer missing values.

Stop if the amount, attribution or account state is unclear. This operation
only records local evidence. Check status again for `manual_debit` on that
shot. Reconfirm the selected activity tab and project before any separately
authorized continuation with the same plan, key, approval, cap and output.
Never retry a submission to repair billing.
