---
name: gflow
description: >-
  Drive Google Flow (flow.google.com) via the gflow CLI and MCP tools to manage
  AI filmmaking projects, check credits, generate Nano Banana images, generate
  Veo 3.1 / Omni 1.2 videos (text-to-video, start-frame, start+end frame
  interpolation, multi-reference character consistency, 3-10s video extension,
  own-footage video upload and conversational 3-15s video editing, 1080p/4K
  upscaling), and assemble/export multi-shot timelines in Scene Builder.
---

# Google Flow (`gflow`) Agent Skill

For `gflow.production/1` plans, start with `gflow web production status PLAN --key KEY`
and follow `flow-story/PRODUCTION.md`. Keep the original key. Stop for producer
decisions and fresh budget approval after any retake. Never sign on the producer's behalf.

For a Chrome-bound project, use **`gflow web`** exclusively. The compatibility
name `gflow-web` runs the same commands. Read `gflow web story-status PLAN --key KEY`
first for an existing board. Follow the bundled `flow-story` guide. Stop on a
warning, uncertain submission or unverified charge. Never fall back to ordinary
CLI or MCP generation. Readiness and estimates do not authorize spending.

For other projects, use `gflow` (or the `gflow-mcp` MCP tools when mounted) whenever the user wants to create images, cinematic video shots, multi-shot storyboards, character-consistent clips, or Scene Builder timelines using their Google Flow subscription (`flow.google.com`).

For usage or troubleshooting, start with `gflow --json stats --period day` or
`flow_stats(period="week", offset=0)`. This profile-local read needs no session.
Offset 1 selects the previous period. Check status and advice, then consult
`flow_scheduler_status` for current stops. History is best effort. Missing records
never authorize a retry. A null credit difference is unknown. Never attribute
net balance movement to one job or make a paid call to fill missing data.

For a local diagnostic summary after a generation, use `flow_stats(diagnostic=True)`
or `gflow stats --diagnostic`. Check status and pending/dropped writes. Summarize
only linked outcomes and relative session events. Treat `upload_attempts` as
period counts. An `upload_image` write does not confirm upload success. Null means unknown. Never infer
a cause or retry from this report. Review before sharing and never auto-post.

Since v0.8.5, inspect `workflows.cli` for command exits and `workflows.mcp` for
plan outcomes. A returned CLI command may still have pending media. Check
`missing_start` and pending or dropped writes. The unassisted proxy cannot
identify who resumed a plan. Keep the original batch key across restarts.

Run one MCP server per `GFLOW_HOME`. Share one HTTP server across clients.
Default MCP capacity is one pending output. Use count 1 unless the operator
has explicitly configured more capacity. Allow 30–35 seconds between guarded
writes in one session and respect polling backoff. Do not speed up retries. Generation polling stops at 50s including submission.
Submission can take longer. Use a stable idempotency key from the first call and
poll by key after a timeout. Empty items with a running job do not justify resubmission.

For a shared CLI/MCP plan, keep the same home, profile, project_id, batch_key
and named steps. Use `gflow batch MANIFEST` once, then `batch-status` and
`batch --resume` for one action at a time. Use `--expected-revision N` with
resume only for approved edits. `batch-cancel MANIFEST --expected-revision N`
stops future submissions. Reopening needs `--reopen` and never generates.
Only MCP can check its own interrupted submission against the job store.
Respect cooldowns across clients. Use the original entry point if versions differ.
Set an optional cumulative `max_credits` at creation. It cannot be raised later.

File batches without batch_key automatically save and resume. Keep the private sidecar. Use
`state_file` for stdin. Avoid `--no-resume` unless explicitly asked to rerun. Checkpoints
are scoped to the profile, project and effective inputs. Changing them can
spend credits. If a submission is uncertain, check existing media first.
Never delete a checkpoint or force a fresh run to bypass a stop.
Read `gflow batch-status MANIFEST` locally. For the current blocked step only,
use `gflow batch-resolve MANIFEST --step STEP --expected-revision REV --action found --media-id ID`
to verify existing results. Repeat IDs in order. Accept fewer only with explicit
consent and `--accept-partial`. Use `missing` only after confirming no work exists,
or `retry` for a fully failed step. Neither accepts IDs. A later `batch --resume`
may spend credits. Preserve the original profile, project and manifest. Never
convert an existing sidecar to a named plan by adding a key.

## 1. Session, Profiles & Project Context

Always verify authentication and set or pass a project before generating assets:

```bash
gflow status                           # Active profile & current project context
gflow --json usage                     # Live credits & account JSON: total_credits, subscription_credits, renews_at
gflow list                             # List existing Flow projects
gflow media --limit 20                 # List recent media assets in active project
gflow create "Story v1"                # Create & pin a new project (pass --no-use in scripts)
gflow use <project_id_prefix>          # Pin active project so subsequent commands omit -P

# Multi-account profile management (isolated storage_state.json + browser_profile + project context per profile)
gflow profile list                     # List configured profiles (* marks active)
gflow --profile work login --fresh     # Add a separate Google account (--browser auto prefers system Chrome w/ macOS Passkey)
gflow profile switch work              # Switch global default profile (restart running gflow-mcp to apply)
gflow --profile work --json usage      # Target a specific profile without changing global default
```

Use `--json` and pass `--profile <name>` and `-P <project_id>` explicitly. Browser operations require a visible desktop session. Do not set `--headless` or `GFLOW_HEADED=0`. The window may stay in the background. Use `gflow create "..." --no-use` for concurrent workflows.

> **Runtime Footprint & Anti-Automation Boundaries (Important)**:
> - **Local Browser Overhead & Persistent Profile Reuse**: Read-only queries (`status`, `usage`, `list`, `media`) normally use HTTP but session recovery may open a visible browser, while mutations (`upload`, `generate`, `extend`, `edit`) launch a local Chromium/Chrome page to mint Enterprise reCAPTCHA tokens (`~300–600 MB` RAM). By default, `gflow` reuses each profile's persistent `browser_profile/` directory (set `GFLOW_PERSISTENT_PROFILE=0` to force an ephemeral context). It is **not** zero-local-compute.
> - **Never Loop One-Shot CLI Mutations**: Spawning repeated `gflow` subprocesses in a tight shell/Python loop cold-boots a new browser context each time and rapidly triggers Google's `PUBLIC_ERROR_UNUSUAL_ACTIVITY` (`RISK_CHALLENGED`). Always prefer mounted `gflow-mcp` tools, a single `FlowClient` Python session, multi-file `gflow upload`, or `gflow batch <manifest.json>`.
> - **Batch safety**. Reuse existing media and retain progress. Stop on risk, rate or quota signals. Never rotate accounts to continue a blocked task.
> - **Session policy**. Rotation and automatic recovery default to off. Check `flow_scheduler_status` for MCP or `gflow --json mcp status` for CLI settings. On `AUTH_EXPIRED`, stop and notify the operator. Disabling both features still allows ordinary httpx reads. Never change the operator’s settings to retry.
> - **Risk recovery**. Check `gflow --profile <name> --json mcp status` or `flow_scheduler_status` locally. Never run a test generation, schedule retries, or clear a risk pause automatically. A local pause has no expiry. If a submitted request stops during polling, retain media_ids or workflow_ids for reconciliation after clearance. Never resubmit on a polling failure. While risk-paused, use only local status, statistics, and offline planning. Login, account reads, polling and remote downloads require operator clearance first. Report the original public code and completed steps, then wait for operator review. Reconcile existing results before resuming.

## 2. Image Generation, Multi-Upload & Single-Session Batching (Nano Banana)

Generate character sheets, keyframes, or start/end frames first for multi-shot consistency:

```bash
# Text-to-Image (models: 3 [Nano Banana 3, default, up to 14 refs], 2.1 [Beluga], lite [Nano Banana 2 Lite]; avoid legacy 'pro' retiring Dec 22, 2026)
gflow generate image "Pixar-style golden puppy wearing a tiny security cap" \
  --model 3 --aspect 9:16 --download

# Upload one or multiple reference photos in a single warm browser session
gflow upload ./puppy_front.png ./puppy_side.png
gflow generate image "Same puppy holding a megaphone on a wooden crate" \
  --ref <media_id_or_local_path> --base-image <optional_prev_frame_id> --aspect 9:16 --download

# From 2026-12-22 UTC only Pro-generated images are blocked. Upscale to 2K (0 Veo credits) or 4K (`SPrCad`, MCP: `flow_upsample_image`)
gflow upscale-image <image_media_id> --scale 2k -o ./shot_2k.jpg

# Decompose an image into background + transparent RGBA foreground PNG layers (`b7qELb`, 0 Veo credits, MCP: `flow_decompose_image_layers`)
gflow image-layers <image_media_id> --download -o ./layers

# Check live models with per-tier credit costs and upstream retirement dates (`HTrJv`)
gflow models

# Execute multi-step uploads + chained keyframes/videos in ONE warm browser session (or '-' for stdin)
# (-P overrides manifest 'project_id'; --resume reuses matching checkpointed IDs, including without downloads)
gflow --profile <name> --json batch --resume -P <project_id> ./storyboard_steps.json
```

### `gflow batch` Manifest Schema (`$step_id` / `$prev` Chaining)

**Choose a mode.** Use `flow_capabilities(kind="video")` or `gflow --json capabilities --kind image` offline. Follow `implemented` limits when they differ from `documented`. If account evidence is needed, request `offline=false` or `--account` once. Note the defaults differ on purpose: `flow_capabilities` is offline unless asked, while `flow_preflight` reads the catalog unless `offline=true`, because exact prices need it. `documented.supported: null` means the dated documentation snapshot does not state it (see `note`), not that it is unsupported. Check the relevant duration in mixed catalog results. An enabled family alone cannot confirm access or output quality. Avoid test renders for discovery.

**Check the exact model.** For online plans inspect each step's `catalog_status`. Stop on `not_listed` or `disabled`. Check account capabilities for the requested mode and duration before proposing another model. Never silently substitute a different model. Treat `unknown` as unverified. A listed model may still lack a quote (`price_unknown`). Keep the budget guard in place.

**Native image size.** Nano Banana 3 uses the service default. If a specific native size is required, stop when `native_resolution_selector` is false. Never substitute an upscale or remove the size without approval.

**Compare like for like.** Ask whether an ambiguous image is a start frame or an ingredient. Use `start_frame` or `refs` accordingly. In `steps[].options`, compare `price_rank` (1 is cheapest) and `plan_budget_status`. Null rank means no confirmed price. Each plan estimate substitutes one step only. Preserve explicit choices. Preflight the final plan again after any changes.

**Confirm the quote.** Compare `steps[].options` in `flow_preflight` or pass one manifest `step` to `flow_capabilities`. Keep the exact duration when proposing a different model. Never switch silently. Video edits and video upscales have no confirmed price. A credit cap blocks them even if the catalog scalar is zero. Never remove a cap to proceed. For direct MCP generation or extension, check online preflight, budget and the selected step's `quote_id`. If missing, stop and verify. Pass it as `expected_quote` alongside the cap and idempotency key. A new submission refreshes the quote. Stop on changes and obtain confirmation. For a storyboard, show the catalog estimate per shot and the total. After approval, copy each selected image or video generation step's quote_id into that step as expected_quote and retain the cumulative max_credits. Reuse same-project input IDs and the original plan on resume. If challenged, stop. After the user clears the pause, reconcile uncertain shots before continuing. Never start a fresh plan to retry them.

**Keep estimates aligned.** Set the same model, duration, aspect, resolution, count and references in planning and execution. For example, preflight a video with `model="omni", duration=4` and pass `model="omni", duration_seconds=4` to `flow_generate_video`. Omitting both fields selects Omni 4s for generation and Omni 8s for extension across all entry points. If a catalog check fails before submission (`charged="no"`), correct the input or refresh the catalog. For an uncertain outcome, check the original job before any new submission.

**Plan before you spend.** Run `gflow batch plan.json --dry-run` (CLI) or call `flow_preflight(steps=[...])` (MCP) first. It checks every step with the same validators the real run uses, resolves model keys, and prices each step from Flow's model catalog, **without uploading, opening a browser, submitting or spending credits**. Each step reports `ok`, `errors` (with the field and a fix), `warnings` and `estimated_credits` (`cost_basis`: `catalog`, `no_generation`, `price_unknown`, `unknown`). With a budget (`GFLOW_MAX_CREDITS` for the CLI, `max_credits` for MCP), `budget.status` is `within_budget`, `over_budget`, or `unverifiable` when any price is unknown. Fix every error and decide about unknown prices before the real run. Add `--offline` to skip the catalog lookup (costs are then unknown). The CLI exits `2` when the plan has problems.

Each step can declare `"step_id"` and later steps reference `"$<step_id>"` or `"$prev"` in `base_image`, `start_frame`, `end_frame`, `refs`, or `video_media_id`:

```json
{
  "project_id": "<project_uuid>",
  "steps": [
    { "op": "upload_image", "step_id": "master_1", "path": "./char_front.jpg" },
    {
      "op": "generate_image", "step_id": "kf1", "model": "3", "aspect": "9:16",
      "count": 1, "refs": ["$master_1"], "prompt": "Opening keyframe...",
      "download": true, "output": "./out/kf1.jpg", "wait": true
    },
    {
      "op": "generate_image", "step_id": "kf2", "model": "3", "aspect": "9:16",
      "count": 1, "refs": ["$kf1", "$master_1"], "prompt": "Next keyframe in same room...",
      "download": true, "output": "./out/kf2.jpg", "wait": true
    },
    {
      "op": "generate_video", "step_id": "seg1", "model": "omni", "aspect": "9:16",
      "resolution": "720p", "duration": 5, "count": 1,
      "start_frame": "$kf1", "end_frame": "$kf2", "prompt": "Smooth motion...",
      "download": true, "output": "./out/seg1.mp4", "wait": true
    }
  ]
}
```

## 3. Video Generation & Advanced Shot Control (Veo 3.1 & Omni 1.2 Flash)

Choose either reference images or frame inputs. An end frame requires a start frame. For custom durations use `omni`. The current client only accepts the default duration (8) for Veo aliases. Veo Lite cannot extend clips. For Lite, compare `client_seconds` with the requested duration. Never lengthen a shot or change models without approval.

`gflow generate video` selects a generation mode from the inputs. **Model tip**: `--model omni` (**Omni 1.2 Flash**) natively supports **Start+End Frame Interpolation** (`16:9` and `9:16`) with flexible integer durations **`3..10s`** (ideal for tight 5s multi-shot shorts, whereas Veo 3.1 `fast`/`quality` are fixed at 8s), plus 3–10s single-shot/edit clips (up to 15s on a verified paid plan). Check `requires_paid_plan` with online preflight before long clips. *Empirical benchmark*: a 15s short built via one `gflow batch` (2 uploads + 4 Nano Banana 3 9:16 keyframes + 3 × 5s Omni 1.2 720p start+end clips) completes in **~2 minutes** and costs **`~45 credits`** with zero local/cloud GPU usage.

```bash
# 1) Text-to-Video (models: fast, quality, lite, omni [Omni 1.2 Flash])
gflow generate video "Cinematic tracking shot of a puppy patrolling a sunlit hallway" \
  --model fast --aspect 16:9 --download

# 2) First-Frame Image-to-Video (accepts media_id OR local file path)
gflow generate video "Puppy takes three waddling steps forward, locked camera" \
  --start-frame <media_id_or_path> --model omni --duration 4 --aspect 9:16 --download

# 3) First + Last Frame Transition (Start + End Frame Interpolation; omni supports 3..10s, quality/fast are 8s)
gflow generate video "Smooth camera push-in as puppy falls asleep on the bed" \
  --start-frame <start_id_or_path> --end-frame <end_id_or_path> \
  --model omni --duration 5 --aspect 9:16 --download

# 4) Multi-Reference Ingredients-to-Video (up to 3 character/prop/scene references)
gflow generate video "The puppy plays with the yellow duck in the living room" \
  --ref <puppy_id> --ref <duck_id> --model fast --aspect 16:9 --download

# 5) Extract a Video Frame (e.g. last frame of Shot 1 to anchor Shot 2)
gflow frame-save <video_media_id> --at 3.8

# 6) Extend an Existing Video Clip (3..10s continuation on Omni 1.2 Flash; 8s default)
gflow extend <video_media_id> "Camera pans up to reveal confetti falling" \
  --model omni --duration 10 --aspect 9:16 --download

# 7) Upload & Conversationally Edit Your Own 3-15s Video Footage (Omni 1.2 Flash)
gflow upload-video ./clip.mp4
gflow edit <video_media_id_or_local_path> "Change lighting to moody golden hour sunset, slow dolly in" \
  --model omni --download

# 8) Upscale Video to 1080p or 4K
gflow upsample <video_media_id> --target 1080p --download
```

## 4. Scene Builder (Multi-Shot Timeline & Stitched MP4 Export)

For recurring characters or settings, bind a verified image or video with
`flow_asset_bind(project_id, name, media_id, kind)` once. Resolve it later with
`flow_asset_lookup(project_id, name)` in the same profile. Keep the returned
UUID in the manifest across restarts. Replacing a binding requires its latest
revision and does not edit existing manifests.

Assemble multiple generated clips into a storyboard timeline, trim/reorder them, and render a single stitched MP4:

```bash
gflow scene list
gflow scene create "Final Cut 18s" --aspect 9:16 --clip <media_or_workflow_id_1> --clip <id_2>
gflow scene add <scene_id> <media_or_workflow_id_3> --start 0.0 --end 3.5
gflow scene trim <scene_id> --index 0 --start 0.2 --end 3.8
gflow scene reorder <scene_id> --from-index 2 --to-index 1
gflow scene export <scene_id> -o ./final_cut.mp4
```

For resumable export use `flow_scene_export_step` with the full project UUID,
scene ID and a stable idempotency key per cut. Set `start=true` once. After a
restart or lost response, use the same key with `start=false`. Wait for the
returned retry interval between polls. Stop on uncertain, failed or missing
jobs and reconcile before requesting another render.

For a completed MCP Scene Builder export, pass its returned `job_id` to
`flow_inspect_export` for local decode, dimensions, duration, audio and black/still
frame flags. Treat the flags as review cues and preserve the original export.
The check spends zero credits. If the server no longer has a verified copy, ask
the operator to decide how to recover it. For local PNG previews, download the
export and run `gflow inspect ./final_cut.mp4 --frames-dir ./review`.

## 5. Remote HTTP MCP Production Semantics (`gflow-mcp --transport http`)

When driving `gflow-mcp` from a remote VM or `claude.ai` custom connector:

- **Direct Keyframe & Own-Footage Upload (No Human Relay)**: Call `flow_upload_image(image_base64="<base64>", file_name="shot01.png")` (max `15 MiB` decoded `PNG`/`JPEG`/`WebP`) or `PUT` raw bytes to `flow_create_upload_link(kind="image")` (`20 MiB` max, `30m` TTL) for frames/references. For own 3–15s video editing, call `flow_upload_video(video_base64=...)` (`15 MiB` max) or `PUT` raw MP4/MOV/WebM bytes to `flow_create_upload_link(kind="video")` (`100 MiB` max, `30m` TTL), then call `flow_edit_video(video_media_id=..., prompt=...)`.
- **Direct Finished Asset Download**: Generated items and `flow_scene_export_mp4` return unauthenticated HMAC-signed `download_link` URLs (`24h` / `86,400s` TTL) plus `file_size_bytes` & `sha256` (`X-GFlow-Bytes`, `X-GFlow-SHA256` headers). Scene exports have a 7-day retention period.
- **Stop a batch** with `flow_batch_cancel` and the current revision. Existing jobs can still cost credits. While cancelled, call `flow_batch_resume` with the original steps to collect one pending result without starting another step. Status alone never polls. Set `reopen=true` to unlock without submitting, then resume separately. Account pauses remain in force.
- **Video dependencies**. Use `video_media_id` with a UUID or earlier single video for `frame_save` (optional `at` in seconds), `extend_video` or `edit_video`. Omit count. A saved frame can feed the next shot. Resume a running frame to fetch its saved ID. For uncertain outcomes check the project before resolving, without repeating the save.
- **MCP generation batches**. Preflight named image/video steps, then call `flow_batch_submit` once with the exact project ID, stable batch key and manifest. Keep the manifest. `flow_batch_status` only reads local state. `flow_batch_resume` with the same steps polls one running job or submits one pending step and may spend credits. On uncertainty or failure, read status and inspect project media. Use `flow_batch_resolve` with the current step and revision. Choose `found` with verified media IDs, `missing` only after confirming no result, or `retry` for a failed step. For mixed results, inspect `completed_media_ids` and use `found` with `accept_partial=true` only when fewer outputs are acceptable. If unsure, stop. Resolution never generates. The next resume can spend credits. Keep the same batch key. Respect cooldowns. Set optional `max_credits` on the first submit for a cumulative estimated cap across attempts and edits. Check `budget.estimated_committed`. Per-call limits also apply.
- **MCP scheduling**. Check `flow_scheduler_status` locally. If capacity is full, poll existing jobs by ID after the suggested wait. After `retry_after_seconds`, check local status again. Wait for `cooldown_remaining_seconds` to reach zero before contacting Flow. Reconcile `uncertain_job_ids` against project media. On `RISK_CHALLENGED` or `QUOTA_EXCEEDED`, stop and notify the operator. These pauses survive restarts and apply to CLI writes as well. For `PAUSE_STATE_UNREADABLE`, ask the operator to check `GFLOW_HOME` permissions. Only the operator should clear them after verification. A polling error with a job ID means the submission already happened. Resume that job, never regenerate it.
- **Timeouts and retries**. Use one MCP server per `GFLOW_HOME`. Pass a unique `idempotency_key` for each generation or export and reuse it for identical retries. The server can reuse in-flight or retained jobs (7 days, up to 2,000 jobs). Poll `flow_poll_media(job_id=...)` for progress. If you lose the response, poll by key and inspect project media or the export destination. Stop if the outcome is uncertain. Another submission could spend credits again. After a `reconcile` error the key stays claimed: repeating the call with it returns the same `reconcile` error, and polling it returns `status: "uncertain"`, so nothing is resubmitted. Once you have checked project media, use a **new** `idempotency_key` if the work is really missing.
- **Structured Error Codes (`charged` & `next_action`)**: Every tool and CLI `--json` error includes `error_code`, `error.retriable`, `error.charged` (`no | maybe | yes`), and `error.next_action` (`retry | retry_after | wait | reauth | fix_input | reconcile | none`). **Never blindly retry when `next_action == "reconcile"` or `charged != "no"`** — inspect the project (`gflow media` / `flow_project_contents`) first to avoid double-billing credits. Canonical codes: `AUTH_EXPIRED` (`reauth`), `QUOTA_EXCEEDED` (`wait`), `RISK_CHALLENGED` (`wait` — **stop immediately**, never auto-retry), `INVALID_INPUT` (`fix_input`, including `CreditCapExceededError` when `--max-credits` / `max_credits` / `GFLOW_MAX_CREDITS` blocks an over-budget call pre-flight), `RATE_LIMITED` (`retry_after` with same `idempotency_key`, including `ProfileLockedError` when another process holds `browser_profile` and local MCP token-bucket throttling `GFLOW_MCP_RATE_LIMIT_CAPACITY`/`GFLOW_MCP_RATE_LIMIT_REFILL_SECONDS`), `UPSTREAM_ERROR` (`retry` / `reconcile`), `NOT_FOUND` (`fix_input`).
- **CLI Exit Codes** (stable; branch on these instead of parsing text):

| Exit | `error_code` | Meaning / what to do |
|---|---|---|
| `0` | – | Success |
| `1` | `INTERNAL` | Unexpected bug; `--json` still prints a structured error. Re-run with `GFLOW_DEBUG=1` for a traceback |
| `2` | `INVALID_INPUT` | Bad arguments/manifest, or `--max-credits` cap hit — fix input |
| `3` | `AUTH_EXPIRED` | Re-run `gflow login` |
| `4` | `QUOTA_EXCEEDED` | Out of credits — wait for renewal |
| `5` | `RATE_LIMITED` | Back off and retry (also profile lock held by another process) |
| `6` | `RISK_CHALLENGED` | **Stop. Do not retry.** |
| `7` | `NOT_FOUND` | Wrong project / media / scene ID |
| `8` | `UPSTREAM_ERROR` | Flow RPC or generation failed — check `charged` / `next_action` before retrying |
| `130` | – | Interrupted (Ctrl-C) |

- **Browser Safety Guards**: Mutations acquire a cross-process `fcntl.flock` lease on `browser_profile` (`GFLOW_LEASE_WAIT_SECONDS` to wait instead of failing fast) and refuse silent downgrade from system Chrome to bundled Chromium unless `GFLOW_ALLOW_BUNDLED_CHROMIUM=1` is explicitly set.
