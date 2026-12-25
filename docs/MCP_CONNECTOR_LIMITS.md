# Google Flow Remote HTTP MCP Connector — Verified Limits & Production Semantics

This reference documents all empirically verified payload limits, concurrency bounds, link conditions/TTLs, file retention windows, timeout/idempotency guarantees, and structured error codes for **`gflow-mcp --transport http`** (e.g. `https://<host>.<tailnet>.ts.net:8443/mcp`).

All numbers below are **exact enforced or empirically verified values** (never estimates), validated against Google Flow's upstream Boq/AiSandbox service (`flow.google.com`) and `gflow-mcp` boundary tests (`tests/test_production_hardening.py`).

---

## 1. Image & Video Upload Size, Format, and Reference Limits (`P0-1`, `P2-6`)

Remote VM callers can upload keyframes, reference images, and own 3–15s video footage **directly without human browser relay** using any of three paths:

| Upload Path | Max Size | Accepted Formats & Validation | Filename Limit | Notes |
| --- | --- | --- | --- | --- |
| `flow_upload_image(image_base64=..., file_name=...)` | **15 MiB** (`15,728,640` decoded bytes; ~20 MiB base64 text) | `image/png` (`.png`), `image/jpeg` (`.jpg`/`.jpeg`), `image/webp` (`.webp`) — **magic-byte enforced** (`\x89PNG\r\n\x1a\n`, `\xff\xd8\xff`, `RIFF....WEBP`) | **256 characters** | Accepts raw base64 or `data:image/...;base64,...`. Exceeding 15 MiB or non-PNG/JPEG/WebP magic bytes immediately returns `INVALID_INPUT`. |
| `flow_create_upload_link(kind="image")` -> `PUT` / `POST /files/ul/{token}?filename=...` | **20 MiB** (`20,971,520` raw bytes — exact Google Flow upstream image cap) | `image/png`, `image/jpeg`, `image/webp` — magic-byte + `Content-Type` enforced | **120 characters** (auto-sanitized) | Single-use HMAC-SHA256 URL (**TTL = 1,800s / 30 minutes**), zero base64 token overhead. `> 20,971,520` bytes returns HTTP `413`; unsupported format returns HTTP `415`; replay after commit returns HTTP `403`. |
| `flow_upload_image(image_url=...)` / `flow_upload_image(file_path=...)` | **20 MiB** (`20,971,520` bytes) | `image/png`, `image/jpeg`, `image/webp` — magic-byte enforced | **256 characters** | `image_url` fetches over HTTPS (SSRF-hardened in public HTTP mode); `file_path` is stdio-only. |
| `flow_upload_video(video_base64=..., file_name=...)` | **15 MiB** (`15,728,640` decoded bytes) | `video/mp4`, `video/quicktime`, `video/webm`, `video/x-m4v`, `video/3gpp`, `video/x-msvideo` — **magic-byte enforced** | **256 characters** | Uploads via Google Flow Scotty resumable endpoint (`/upload/v1/flow/upload/video/{project_id}`) and soft-waits for server transcoding. |
| `flow_create_upload_link(kind="video")` -> `PUT` / `POST /files/ul/{token}?filename=...` | **100 MiB** (`104,857,600` raw bytes — exact Google Flow upstream video cap) | `video/mp4`, `video/quicktime`, `video/webm`, `video/x-m4v`, `video/3gpp`, `video/x-msvideo` — magic-byte + `Content-Type` enforced | **120 characters** (auto-sanitized) | Single-use HMAC-SHA256 URL (**TTL = 1,800s / 30 minutes**). Supports optional `?trim_start=...&trim_end=...&wait=1`. `> 104,857,600` bytes returns HTTP `413`; unsupported format returns HTTP `415`. |
| `flow_upload_video(video_url=...)` / `flow_upload_video(file_path=...)` | **100 MiB** (`104,857,600` bytes) | `video/mp4`, `video/quicktime`, `video/webm`, `video/x-m4v`, `video/3gpp`, `video/x-msvideo` — magic-byte enforced | **256 characters** | `video_url` fetches over HTTPS (SSRF-hardened in public HTTP mode); `file_path` is stdio-only. |

### Per-Call Media & Reference Caps
- **Default Video Model (`flow_generate_video` / `flow_extend_video` / `flow_edit_video`)**: **`Omni 1.2 Flash`** (`model="omni"`, default; `macaron_cookie_*` family via standard production video RPCs, with `720p` and `_360p` variants) — supports integer durations **`3..15` seconds** (`default=4`) for Text-to-Video (`macaron_cookie_t2v_*`), Start-Frame (`macaron_cookie_i2v_*`), and Multi-Reference (`macaron_cookie_r2v_*`), **`3..10` seconds** for Start+End-Frame Interpolation (`macaron_cookie_i2v_fl_*`) and Extend (`macaron_cookie_extend_*`, `default=8`), and **`3..15` seconds** clip editing (`macaron_cookie_edit` / `macaron_cookie_edit_360p` via `jIps6`). Omni extension requires a recognized paid tier and an enabled key. Veo 3.1 supports generation at 8 seconds. Only Fast and Quality support extension among the Veo aliases.
- **`reference_media_ids` (`flow_generate_video` / `flow_extend_video` / `flow_edit_video`)**: Maximum **`3`** reference images per video call (`> 3` raises `INVALID_INPUT`).
- **`start_frame_media_id` + `end_frame_media_id`**: `1` start frame + optional `1` end frame (`end_frame_media_id` without `start_frame_media_id` raises `INVALID_INPUT`).
- **Batch `count` (`flow_generate_video` / `flow_edit_video` / `flow_generate_image`)**: **`1..4`** outputs per call (`< 1` or `> 4` raises `INVALID_INPUT`).

---

## 2. Project & Scene Builder Asset Limits (`P2-6`)

| Scope | Verified Limit / Behavior | Details |
| --- | --- | --- |
| **Assets per Project** (`flow_project_contents` / RPC `Zzl0ze`) | **No hard cap observed up to 500+ tiles** (`page_size=500` per RPC fetch; Google Flow frontend `MAX_GLOBAL_TOTAL_BYTES` in-memory upload batch cap = `52,428,800` bytes per single UI drag-drop) | Recommended operational practice for storyboarded short-film production: **1 project per episode/short (typically 20–150 keyframes + clips)** so `flow_project_contents` returns in a single sub-second RPC. |
| **Clips per Scene Builder Timeline** (`flow_scene_create` / `flow_scene_add_clips` / RPC `GoMJte`) | **No fixed protocol array cap**; Scene export (`GjQLTd` + `IxdSwd`) stitches ordered clips server-side | Empirically verified multi-clip timeline creation, trimming, reordering, and server-side MP4 stitching. Keep single exported timelines **<= 60 clips** so upstream `GjQLTd` stitching completes within the `300s` export poll window. |

---

## 3. Parallel Generation & HTTP File-Transfer Concurrency (`P2-6`)

### Catalog reads and account stops

Live `flow_preflight`, `flow_capabilities` and `flow_list_models` honor the same
profile risk pause and server cooldown as other scheduled requests. Risk and
quota signals from these lookups also stop subsequent generation. Check
`flow_scheduler_status` and follow the indicated wait or recovery action.
Use `offline=true` on the first two tools to review inputs locally. A valid
offline plan provides no account authorization and does not clear a pause.

For each resolved generation step, inspect `catalog_status` separately from
`cost_basis`. A loaded catalog must list the exact model key for the requested
media kind. Both `not_listed` and `disabled` fail preflight even without a budget.
`enabled` reflects a catalog flag only. Missing or conflicting flags give
`unknown`, as does offline planning. Non-generation steps use `not_applicable`.
A listed model without a quote gives `price_unknown` and fails a capped plan.
Direct image generation and video generation, extension, editing and upsampling
also check the resolved model before dispatch. The SDK caches the catalog for
up to five minutes. Explicit model listing refreshes it. A failed refresh
blocks dispatch until a successful read. A listed model with unclear flags
remains unverified. Use preflight for the complete plan and pass a credit cap
to the actual call to enforce a budget. Standalone and batch video generation both default to Omni
4s. Extensions default to Omni 8s.

### Caller-driven generation batches

The CLI can now read and advance the same named plan using the same profile,
home, project and batch key. Both transports lock the plan before mutation.
Use matching versions. A legacy CLI sidecar stays local to its manifest.
See the [CLI handoff guide](../README.md#named-plans-shared-by-the-cli-and-mcp).
A CLI poll can finish an MCP job. On the next MCP resume of that plan, the
server checks the job identity before releasing its local capacity. The CLI
does not open or edit the server's job store.

Use one server per home. Call `flow_preflight` before spending. Pass an explicit
`project_id`, a stable `batch_key` and 1–100 named `steps` to `flow_batch_submit`.
For example, these three steps animate a generated frame and create a separate poster.

```json
[
  {"step_id":"frame","op":"generate_image","prompt":"A paper boat on a lake"},
  {"step_id":"clip","op":"generate_video","start_frame":"$frame","prompt":"The boat drifts"},
  {"step_id":"poster","op":"generate_image","prompt":"A folded paper boat at sunset"}
]
```

- Submit advances only the first step. Repeating submit for the same plan reads
  the checkpoint. No background worker runs. Use `flow_batch_status(project_id,
  batch_key)` for local progress, including job and media IDs.
- Keep the original manifest. The server stores fingerprints and IDs in the
  profile's `batches/` directory, without prompts or signed URLs. Checkpoints
  remain until removed by the operator. Keep them with the corresponding jobs.
- Pass the same three arguments to `flow_batch_resume`. A running step gets one
  poll. A pending step may spend credits on one generation. Wait between polls
  and respect account pauses. Stop at completed, failed or uncertain. If a
  submission lacks a durable job, check project media before taking further
  action. A lost response never authorizes a new key. If the local job expires
  (7 days or 2,000 records), resume polls the retained media IDs directly.
- For a blocked step follow the recovery procedure below. Starting the entire
  plan under another key can regenerate and charge for every completed step.
- To revise a settled plan, supply edited steps and the current
  `expected_revision` to resume. Only unchanged completed steps are reused.
  A changed input invalidates its dependents. Use `flow_get_media` for fresh links.
- To stop future advances use `flow_batch_cancel(project_id, batch_key,
  expected_revision)`. It preserves the current job, assets and budget. Already
  submitted work can still finish and cost credits. If an advance is in progress,
  wait for it to settle and read status. While cancelled, duplicate submit and
  status are local. Call resume with the original steps to collect a running
  result once. No new step is dispatched. The batch remains cancelled even
  if the last output finishes. There is no background polling.
  To continue, use the same cancel tool with `reopen=true` and the latest
  revision. This only unlocks the batch. Resolve account pauses separately,
  then resume with the original manifest.
- Both generation ops accept `prompt`, `model`, `count`, `aspect_ratio` and `refs` (list).
  Images also accept `base_image`, videos accept `start_frame`, `end_frame`,
  `resolution` and `duration`. Video defaults match preflight (Omni, 4 seconds for generation, 8 for extension).
  References must be media UUIDs or earlier single-output images (`$step_id`
  or `$prev`). Uploads and local paths are excluded.
- For `frame_save`, `extend_video` and `edit_video`, set `video_media_id` to
  a UUID or a previous single video such as `$clip`. The server verifies the
  source against the project before use. Omit `count`. Frame saving accepts
  `at` in seconds (default 0), produces one reusable image and needs no
  prompt. A saved ID without a ready link is checkpointed before detail reads.
  Resume reads that ID without saving again. After three incomplete reads,
  an unverifiable result or a missing ID, inspect project media and use
  explicit resolution. A transient read error leaves the ID available for retry.
  Extension and editing require a prompt and support model, aspect_ratio,
  resolution and image refs. Set `model="omni"` and `duration` for Omni
  extension. Editing defaults to Omni and accepts `start_time_seconds`
  and `end_time_seconds`.
- `GFLOW_MAX_CREDITS` applies per call. Optionally set `max_credits` on the first
  `flow_batch_submit` for an immutable cumulative ceiling. The server refreshes
  catalog and tier before each new generation and refuses unknown or excessive
  estimates. Status reports `budget.estimated_committed` and per-attempt entries.
  These are conservative estimates, not observed charges. Failed, ambiguous
  and partially accepted attempts retain their full estimates across revisions.
  A confirmed pre-submit rejection releases its reservation. Uncapped or older
  batches stay uncapped. If blocked, inspect status before revising a pending
  step. Changing keys loses reuse and can duplicate charges.

### Resolve a blocked batch step

Read `flow_batch_status` and inspect project media before deciding. For a step
still marked `submitting`, try `flow_batch_resume` first to recover a recorded
job. Resolution is refused while the original submission is still in flight or
a durable job can be recovered. A missing record does not prove non-generation.

Only a confirmed failure of every requested output permits whole-step retry.
A mix of successful and failed outputs is `uncertain`. Inspect
`completed_media_ids` and `failed_media_ids` in the checkpoint. For example,
if one of two images succeeded, pass that image to `found` with
`accept_partial=true` to keep it without buying another pair. No replacement
is generated for the missing image. Do not use `missing` when a result exists.

A result already recorded by a different step cannot be adopted again.
If the media detail omits project ownership, the server checks the project's
media list once. If membership cannot be established the step stays blocked.

Call `flow_batch_resolve` with the same `project_id`, `batch_key`, current
`step_id`, `expected_revision` from status and one action.

| Action | When to use it | Effect |
| --- | --- | --- |
| `found` | Uncertain, partial or orphaned submission | Provide distinct `media_ids`. Each must match the project, ID and expected kind and be finished and downloadable. The caller verifies creative intent. For fewer outputs explicitly set `accept_partial=true`. |
| `missing` | Uncertain or orphaned submission, only after confirming nothing was produced | Return the step to pending with a fresh attempt. Never use this to replace an existing partial result without checking it. |
| `retry` | Confirmed failure | Return the failed step to pending with a fresh attempt. |

For example, after verifying that a missing response actually yielded the
expected frame, pass the following arguments to `flow_batch_resolve`.

```json
{"project_id":"PROJECT","batch_key":"lake","step_id":"frame","expected_revision":1,
 "action":"found","media_ids":["VERIFIED_FRAME_ID"]}
```

Resolution itself never submits. Use the returned revision and original
manifest for the next `flow_batch_resume`. A new attempt uses a different
idempotency key and may spend credits again. Dependent steps are invalidated,
independent completed outputs are kept, and a stale decision is rejected.
No action overrides the account pause or automatically clears an old job claim.
If the outcome is still unclear, leave the step blocked.

### Local MCP scheduler

One server coordinates its active profile. `GFLOW_MCP_MAX_PENDING_OUTPUTS` defaults
to **1** (positive integer). A request above the limit is rejected before submission. Images and videos share this conservative local pool.
The video concurrency observation below only covers video renders. It does not
establish a combined upstream limit. The local pool remains active when the
separate request token bucket is disabled.

- Generation, edit, extend and video upscale reserve the requested count before
  submission. Returned media IDs occupy slots until a poll observes a download or
  failure, or `GFLOW_MCP_PENDING_TTL_SECONDS` elapses without an observation
  (default 1800 seconds, independent of the two-hour job timeout). Image upscale,
  layer decomposition and scene export each occupy one slot during the call.
- Ambiguous submissions hold the full requested count until confirmed terminal
  or the same TTL expires. These slots are included in `pending_outputs` and
  listed separately in `uncertain_outputs` and `uncertain_job_ids`. Check project
  media before deciding what happened. Expiry does not release the idempotency key.
- For a failed poll on a submitted job, follow `reauth`, `retry_after` or `wait`
  as directed, then use `flow_poll_media` with the job ID or original key.
  A transient upstream read error after submission returns `wait`. Poll the same
  job later. Any retry advice applies only to polling. Do not resubmit.
- If full, check `flow_scheduler_status` for reserved and pending outputs and
  `pending_job_ids`. Poll those jobs with `flow_poll_media` after the suggested wait.
  Concurrent polls for the same set of IDs share one read. Each caller gets
  its own order and duplicates back, omitting missing IDs. Missing rows and
  previews do not release slots. There is no background polling, queue or automatic
  retry. Replays of an existing job never consume another slot.
- Upstream rate limits pause new writes and media polling for the
  HTTP `Retry-After` interval up to and including 24 hours. Missing, malformed or
  longer hints use a 30-second fallback. This never schedules a request.
  The error includes `retry_after_raw` (first 128 characters when provided).
  `upstream_retry_after_seconds` reports the parsed delay behind the active
  cooldown when available. Sleep for `retry_after_seconds`
  (at most 900 seconds), then recheck local status. The server enforces the full
  `cooldown_remaining_seconds`. Quota exhaustion blocks generation and renders.
  Risk challenges block all Flow writes (including preissued signed uploads)
  and MCP media polling. Local scheduler status stays available.
- These checks apply to new MCP admissions. Already admitted calls
  and unrelated reads are outside their scope. Reservations and timed cooldowns
  are process-local. Reconcile retained jobs after a restart before submitting work.

### CLI behavior while paused

The CLI checks the same profile markers before opening a write session. Risk
blocks Flow writes. Quota blocks renders, including scene export. Batch checks
the manifest before creating a project or uploading inputs, then checks again
before each pending step. This includes `--resume`. A quota pause blocks any
manifest containing a render step, even if that step might be skipped.
Read-only CLI commands and `batch --dry-run` remain available. MCP output
reservations and timed cooldowns apply only within the running MCP server.

### Operator recovery after a risk or quota stop

Risk and quota stops survive MCP restarts. Each signal is a separate
`mcp-risk.*.pause` or `mcp-quota.*.pause` marker under `GFLOW_HOME/profiles/<profile>/`.
A risk marker in any profile blocks all profiles under that `GFLOW_HOME`, because
two profiles can hold the same Google account. Quota markers stay per profile.
A copy named `mcp-risk.pause` or `mcp-quota.pause` lets processes on an older version see
the stop for that profile. Restart them after upgrading.
A marker notes when it was recorded and the public error code, if any.
If the profile directory refuses the marker, it is saved in `GFLOW_HOME` itself.
They never expire automatically. A risk stop takes precedence when both exist.

1. Inspect `flow_scheduler_status`. Stop automation and ask the operator to verify
   the account issue has been resolved. Never switch profiles to work around a stop.
2. On the MCP host, use the same `GFLOW_HOME` and profile as the server. After
   verifying recovery, the operator can run
   `gflow -p work mcp resume --reason risk --confirm` (replace `work` with the
   affected profile). Use `--reason quota` for a verified quota recovery.
   Run it for the profile named by `paused_by_profile` in `gflow --json mcp status`.
   A risk marker cannot be cleared for 24 hours after the last signal unless the
   operator adds `--before-cooldown`. Agents must never add it.
3. Check status again. Only markers for the selected reason are cleared. No restart, network
   call or automatic submission occurs. No MCP tool clears a pause.

If `pause_storage_error` is true, check profile directory access. Unreadable
state blocks writes and MCP polling. The scheduler reports
`paused_reason=PAUSE_STATE_UNREADABLE`. Both interfaces return `INTERNAL` with
`details.cause=PAUSE_STATE_UNREADABLE`. Check `GFLOW_HOME` and file permissions
before drawing conclusions about the account. A failed marker write leaves an in-memory stop
that cannot survive a restart. Resolve the account issue and restore storage access
before restarting in that case.

### Transport and upstream limits

| Layer | Concurrency Limit | Behavior When Exceeded |
| --- | --- | --- |
| **Signed HTTP Uploads (`/files/ul/{token}`)** | **`4` concurrent streams** (`_MAX_CONCURRENT_UPLOADS = 4`) | 5th simultaneous upload immediately receives **HTTP `429 Too Many Requests`** (JTI is rolled back so retrying the same upload link succeeds). |
| **Signed HTTP Downloads (`/files/dl/{token}`)** | **`4` concurrent streams** (`_MAX_CONCURRENT_DOWNLOADS = 4`) | 5th simultaneous download immediately receives **HTTP `429 Too Many Requests`** (`download_link` remains valid for its full 24h TTL). |
| **reCAPTCHA Enterprise Token Minting (`RecaptchaTokenProvider`)** | **Serialized (`1` mutex lock, ~0.25–0.45s per token)** | Concurrent `flow_upload_image` / `flow_generate_*` calls queue cleanly in-process without browser race conditions, then execute their Google Flow RPCs concurrently. |
| **Upstream Google Flow Parallel Video Generations** | **`4` concurrent active video renders per Google account** (`wait=False` or soft-wait; single-call batch `count` = `1..4`) | Submitting a 5th simultaneous active video render returns upstream `PUBLIC_ERROR_CONCURRENT_LIMIT_REACHED` (`51`), which `gflow-mcp` decodes from `PublicAitkError` and maps deterministically to `error_code = "RATE_LIMITED"` (`retriable = true`). |

---

## 4. Download Link Activation Condition, Auth Method, & TTL (`P0-2`, `P2-6`)

### Exact Condition When `download_link` Is Returned
- `download_link` (and `browser_url`) is **always returned** on `flow_generate_video`, `flow_generate_image`, `flow_extend_video`, `flow_edit_video`, `flow_upsample_video`, `flow_upload_image`, `flow_upload_video`, `flow_save_video_frame`, `flow_get_media`, `flow_poll_media`, `flow_project_contents`, and **`flow_scene_export_mp4`** whenever **`gflow-mcp` is started with `GFLOW_MCP_OAUTH_BASE_URL` or `GFLOW_MCP_PUBLIC_URL` set**.
- Because remote OAuth HTTP deployments (`https://<host>.<tailnet>.ts.net:8443/mcp`) always set `GFLOW_MCP_OAUTH_BASE_URL`, **HTTP file transfer is 100% active on all remote calls**. Callers can programmatically confirm this via `flow_account_usage()`, which returns:
  - `"file_transfer_active": true`
  - `"download_link_ttl_seconds": 86400`

### Scene changes and read failures

A scene write can succeed before refreshing the resulting timeline fails.
When the error includes `resubmit=false`, keep `project_id` and `scene_id`
from its details. Resolve any authentication, account pause or cooldown first.
Then call `flow_scene_get` to check the result. Repeating a create or add
operation can duplicate scenes or clips.

### Resumable Scene Builder export

Use one MCP writer per home. Inspect clip order and trims with `flow_scene_get`.
Choose one stable key per cut. Call `flow_scene_export_step` with the full
lowercase project UUID, scene ID, `idempotency_key` and `start=true` once.
This snapshots the current clip list and submits one render. A missing clip
media ID blocks the entire request. The key is claimed before dispatch.
The upstream handle stays in the private job store until the render settles.

- On `running` or `timed_out`, wait at least `retry_after_seconds`. Repeat
  the **same** arguments with `start=false` (the default) to poll once.
  The same procedure works after restart or a lost reply. Polling never
  starts a render. Respect any account pause or longer server cooldown.
- On `completed`, retain the job ID and checksum. Use `flow_inspect_export`
  to check the managed copy. With file transfer enabled the response
  includes a fresh download link. An MP4 container check alone cannot
  establish decode quality.
- Stop on `failed`, `uncertain` or a missing job. An interrupted start can
  leave a key claimed without a handle. Check the project and local outputs
  before deciding whether to start a new cut. Records are subject to job
  retention (7 days or 2,000 jobs). Never automatically replace a key.
- Use a new key for a deliberate timeline revision. Keeping a key keeps its
  original cut. The synchronous `flow_scene_export_mp4` is separate and
  cannot resume this operation.

### Offline checks for scene exports

Call `flow_inspect_export(job_id=...)` with the ID of a completed Scene Builder
export. The server requires a retained job with the server profile recorded and
an unexpired managed MP4 whose size and SHA-256 match that job. Exports created
before profile recording are ineligible. The check runs locally, independently
of any download link, and spends zero credits. It returns decode status, dimensions,
duration, audio presence, and sample indexes with `black_sample` and `still_samples`
review flags. Use `gflow inspect --frames-dir` on a downloaded copy to save PNG previews.

The MCP host needs FFmpeg and FFprobe 5.1+ and filesystem support for safe
directory-relative opens (macOS/Linux). The limit is 512 MiB per export and one
inspection at a time per server. If the tool is busy, retry the inspection after
the current one finishes. Missing, expired or altered files require a separate
operator decision about recovery.

### Authentication & Byte-Exact Integrity Verification
- **Authentication**: Capability-URL authentication via **HMAC-SHA256 signature** embedded in `/files/dl/{token}?download=1`. **No `Authorization` header, cookie, or Google login is needed** — any remote VM can fetch directly with `curl -fsSL "<download_link>" -o out.mp4` or `httpx.get(download_link)`.
- **Link Validity (TTL)**: **`86,400` seconds (24 hours)** by default (configurable via `GFLOW_MCP_DOWNLOAD_TTL_SECONDS`, minimum `60s`). Every response includes exact ISO-8601 expiration in `download_expires_at`.
- **Restart Survival**: The 32-byte HMAC signing key is persisted in `~/.gflow/filelink_secret.key` (`0600`), so issued 24-hour download links remain valid even if `gflow-mcp` restarts.
- **Expired / Tampered Link**: Returns **HTTP `403 Forbidden`**. For any project media item, calling `flow_get_media(media_id=...)` mints a brand-new 24-hour `download_link` on demand.
- **Byte-Exactness Verification**:
  - Every `/files/dl/{token}` HTTP `200` response includes `Content-Length`, `X-GFlow-Bytes` (exact byte count), and `X-GFlow-SHA256` (lowercase hex SHA-256).
  - `flow_scene_export_mp4` directly returns `file_size_bytes` and `sha256` in its tool JSON response.
  - `flow_get_media(media_id=..., include_checksum=True)` returns `file_size_bytes` and `sha256` in its tool JSON response.

---

## 5. Server-Side File & Metadata Retention Windows (`P2-6`)

| Artifact Type | Storage Location | Retention Period | Expiration Behavior |
| --- | --- | --- | --- |
| **Generated Images, Videos, Uploaded Keyframes, & Saved Frames** | Google Flow Cloud Project (`flow.google.com`) | **Persistent until project or asset is deleted** | Stored in Google Flow's cloud backend; `flow_get_media(media_id)` dynamically fetches a fresh upstream signed GCS URL and mints a new 24h `download_link` at any time. |
| **Scene Builder Exported MP4s (`flow_scene_export_mp4`)** | server host local disk `~/.gflow/exports/gflow_scene_*.mp4` | **7 days (`604,800` seconds)** | Automatically pruned by `prune_expired_exports()` on server startup and before each Scene export (`EXPORT_RETENTION_SECONDS = 604800`). Re-running `flow_scene_export_mp4(scene_id=...)` regenerates the MP4 if needed. |
| **Job & Idempotency Records (`job_id` / `idempotency_key`)** | server host local disk `~/.gflow/jobs.json` (`0600`) | **7 days (`604,800` seconds)**, up to `2,000` recent jobs | Deduplicates retries carrying the same `(op, idempotency_key)` and allows `flow_poll_media(job_id=...)` / `flow_poll_media(idempotency_key=...)` lookups across disconnects and server restarts. |
| **Single-Use Upload Link Metadata (`upload_id`)** | In-memory `JtiStore` | **30 minutes (`1,800` seconds)** | Pruned automatically after `exp` (`DEFAULT_UPLOAD_TTL_SECONDS = 1800`). |

---

## 6. Timeout Protection, `job_id`, & Idempotency (`P1-4`)

Run **one MCP server per `GFLOW_HOME`**, including local stdio servers. Each server keeps a private snapshot of `jobs.json`. Two writers can overwrite each other's records, even when they use different profiles. Separate homes have independent job histories. A second HTTP or stdio launcher exits before loading jobs, even with another profile or port. Stop old versions before upgrading. Share one HTTP service across clients. The OS releases the lock on exit, so leave `.mcp-server.lock` in place. Embedded servers using the default store acquire the lock during startup and hold it for their lifespan. Custom JobStore owners must provide their own exclusion. Use a local filesystem with reliable OS locks. This does not guarantee exactly-once submission across a crash.

- **Submission**. The server shields the task from caller cancellation with `asyncio.shield`. It writes the job record to `$GFLOW_HOME/jobs.json` (default `~/.gflow/jobs.json`, mode `0600`) after the generation submission returns or the scene export finishes. A crash or write failure can leave accepted work without a local record.
- **Polling**. Save `job_id` and call `flow_poll_media(job_id=...)` for progress. The soft wait for generation (`25s` default, `35s` maximum) applies to polling. A second limit stops generation polling at 50s including setup, pacing and submission. The response can contain a job ID and media IDs with empty items. Submission is never cancelled to meet this limit and may exceed a 60s client timeout. Supply a stable `idempotency_key` on the first call. After disconnect, poll by key before considering another submission.
- **Retries**. Use a unique `idempotency_key` per logical request. With the same operation and parameters, a matching in-flight or retained job returns the original `job_id` and `"idempotent_replay": true`. The store prunes records after 7 days or when it exceeds 2,000 jobs. If a submission fails with an unknown outcome (`next_action: "reconcile"` or `charged: "yes"`), the key stays claimed as an `"uncertain"` job: retries with that key return the same `reconcile` error instead of submitting again. Definite failures (`charged: "no"`, e.g. `RATE_LIMITED`, `INVALID_INPUT`) leave the key free for a retry.
- **Unknown outcome**. If the response was lost, poll by key. A missing record does not establish that the submission failed. Check `flow_project_contents` for generated media or the export destination for a finished file. If the outcome remains unclear, stop before resubmitting to avoid a second charge.


---

## 7. Google Session Auto-Renewal & Structured Error Codes (`P0-3`, `P1-5`)

### Automatic Session Renewal (`P0-3`)

Both features are off by default. The first section below applies only with
`GFLOW_KEEPALIVE=1`, the second only with `GFLOW_AUTO_RECOVER=1`. Even during
recovery, rotation requires `GFLOW_KEEPALIVE=1`. With recovery disabled,
expired auth stops the operation immediately. Inspect MCP settings locally
with `flow_scheduler_status`. See [session controls](../README.md#session-controls).

1. **Proactive Background Keepalive**: `gflow-mcp` runs a background task every **9 minutes (`540s`)** calling `POST https://accounts.google.com/RotateCookies` to refresh short-lived `__Secure-1PSIDTS` / `SIDCC` cookies atomically (`0600`).
2. **Reactive 3-Rung Self-Healing**: If a Google session expires while idle, `FlowClient` transparently attempts:
   - **Rung 1**: Reload `storage_state.json` (rotation only when enabled)
   - **Rung 2**: Sync fresher sibling `~/.notebooklm/profiles/<profile>/storage_state.json` (rotation only when enabled)
   - **Rung 3**: Open a visible browser using the persistent profile. No display means no browser recovery. A risk stop blocks automatic renewal and background keepalive.
3. **Fail-Fast Signal & Non-Destructive Empirical Verification**:
   - If all renewal rungs fail (e.g. Google account credentials revoked), tools fail immediately (typically `< 4s`) with `error_code = "AUTH_EXPIRED"` (`retriable = false`) and `error.details.relogin_command = "gflow login"`, instructing the operator to run `gflow login` on server host.
   - Live keepalive counters & timestamps (`last_rotation_succeeded_at`, `next_scheduled_rotation_at`, `rotation_attempt_count`, `rotation_success_count`) are exposed in `flow_account_usage().session_renewal`.
   - Remote callers can empirically trigger a live upstream `AUTH_EXPIRED` error at any time without disrupting the `default` session by calling `flow_account_usage(profile="expired-test")` (or `flow_project_list(profile="expired-test")`).

### Canonical Structured Error Envelope (`P1-5`)
Every tool failure returns an MCP error (`isError=True`) whose body is deterministic JSON:

```json
{
  "ok": false,
  "error_code": "QUOTA_EXCEEDED",
  "error": {
    "code": "QUOTA_EXCEEDED",
    "message": "Google Flow quota or AI credits exhausted (YhhmEf, PUBLIC_ERROR_USER_QUOTA_REACHED): ...",
    "retriable": false,
    "charged": "no",
    "next_action": "wait",
    "details": {
      "rpc_id": "YhhmEf",
      "upstream_code": 8,
      "public_error": "PUBLIC_ERROR_USER_QUOTA_REACHED",
      "public_error_code": 2
    }
  }
}
```

Every structured error includes `charged` (`"no" | "maybe" | "yes"`) and `next_action` (`"retry" | "retry_after" | "wait" | "reauth" | "fix_input" | "reconcile" | "none"`). Callers must reconcile against project media before re-running whenever `next_action == "reconcile"` or `charged != "no"`.

| `error_code` | `retriable` | Exact Client / HTTP / gRPC / `PublicAitkError` (`_.pta`) Triggers | Recommended Caller Action |
| --- | --- | --- | --- |
| `AUTH_EXPIRED` | `false` | Google `ServiceLogin` redirect, HTTP `401`/`403`, or Boq gRPC `16` (`UNAUTHENTICATED`) when recovery is disabled or exhausted | **Stop** pipeline immediately and notify operator to run `gflow login` on server host |
| `QUOTA_EXCEEDED` | `false` | Boq gRPC `8` (`RESOURCE_EXHAUSTED` non-rate), `PublicAitkError` codes `{2, 32, 34, 48, 57, 70, 71}` (`USER_QUOTA_REACHED`, `PER_MODEL_DAILY_QUOTA_REACHED*`, `WORKSPACE_ACCOUNT_QUOTA_REACHED`, `VERTEX_QUOTA_EXHAUSTED*`), or poll failure due to insufficient credits | **Stop** pipeline and notify operator to top up / check quota |
| `INVALID_INPUT` | `false` | Unknown/unsupported `model` (`flow_generate_video`, `flow_extend_video`, `flow_generate_image`, `flow_upsample_video`), invalid `aspect_ratio`/`resolution`/`duration_seconds`/`count`, missing `project_id`, bad base64, unsupported image magic bytes or size (`> 15 MiB` inline / `> 20 MiB` URL), HTTP `400`, Boq gRPC `3` (`INVALID_ARGUMENT`), or `PublicAitkError` safety/policy/input codes (`{1, 7, 8, 11, 12, 14..26, 29..31, 33, 36, 39..41, 43..47, 52, 53, 55, 56, 59..69, 73..75}`) | Fix model/parameters/prompt before retrying |
| `RISK_CHALLENGED` | `false` | `PublicAitkError` codes `{49, 50, 76}` (`PUBLIC_ERROR_UNUSUAL_ACTIVITY`, `PUBLIC_ERROR_UNUSUAL_ACTIVITY_TOO_MUCH_TRAFFIC`, `PUBLIC_ERROR_USER_BANNED`) or upstream unusual-activity block | Stop. Check local status and alert the operator. No automatic retry, expiry or profile switch. |
| `RATE_LIMITED` | `true` | HTTP `429`, Boq gRPC `8` (rate/concurrency), or `PublicAitkError` codes `{3, 4, 5, 9, 28, 51}` (`USER_REQUESTS_THROTTLED`, `HIGH_TRAFFIC`, `MODEL_OVERLOADED`, `CONCURRENT_LIMIT_REACHED` when `> 4` parallel video renders run) | Back off (`10–30s`) and retry (reuse the same `idempotency_key`) |
| `UPSTREAM_ERROR` | `true` | Network error, HTTP `5xx`, Boq gRPC `4`/`13`/`14`, or `PublicAitkError` codes `{0, 27, 35, 42, 54, 58, 72}` (`VIDEO_GENERATION_TIMED_OUT`, `SOMETHING_WENT_WRONG`, `APP_UNAVAILABLE`, `VERTEX_SERVICE_UNAVAILABLE`) | Retry after a short delay (reuse `idempotency_key` if generating) |
| `NOT_FOUND` | `false` | Nonexistent `project_id`, `scene_id`, `media_id`, `job_id`, `upload_id`, missing local `file_path`, HTTP `404`, or Boq gRPC `5` (`NOT_FOUND`) on entity lookup | **Stop** and verify identifier |

## Local usage reports

### Batch outcomes

Read `gflow --json stats --period week` or `flow_stats` locally. Generation attempts and workflows have different denominators.

- `workflows.cli` counts each execution after argument handling, including a resumed invocation. Dry runs are excluded. A returned command can skip work or use `wait=false`. A stopped command can have completed earlier steps. A started command with no final observation may have been interrupted.
- `workflows.mcp` includes named plans started or continued from either client and counts one logical plan per profile, project and batch key. Polls, retries, restarts and edits update that plan. Counts belong to the first observed day or week. The latest checkpoint can therefore change an earlier report. States include plans first seen mid-run. Both rates exclude those plans (`missing_start`) and are null without observed starts.
- Completion divides completed plans by observed starts, including cancelled, unresolved and active plans in the denominator. The unassisted proxy counts only completed plans still on revision 1. Explicit resolution, edits and cancellation advance the revision. Ordinary resume does not. A person can resume a plan and an agent can resolve one. The proxy cannot establish who intervened.
- Local storage adds a random CLI execution ID or a digest of the MCP plan identity and numeric flags, revision and state. No prompts, raw keys or project IDs are added. The first write upgrades the database. Old reports do not reconstruct historical workflows. The same 90-day retention and best-effort writer apply. Check for dropped or pending writes before interpreting a small sample.

### Attempt history

Use `flow_stats(period="day", offset=0)` or `gflow --json stats --period day`.
Reports are on demand, using the host's local calendar. Weeks start Monday.
Offsets 0–11 select the current or previous periods. Times in records are Unix
seconds. An authenticated connector can see its active profile's aggregates
and the latest 20 attempt summaries and 20 non-balance events.

- Each image/video generation, extension, edit, upscale or layer split entering
  the SDK counts once. Export, upload, offline planning and scheduler refusals
  are outside the generation count. Model names are allowlisted aliases or
  `custom`. Polls update the same attempt via hashed output IDs. Attempts are
  grouped by start time. Latency includes time until completion is observed.
  Completion rate counts completed / (completed + partial + failed + rejected). Running and uncertain attempts remain separate.
- `request_httpx_*` records Flow SDK sends (including redirect hops), rotation
  and verification. `request_browser_*` records explicit login, verification,
  navigation and guarded fetch attempts. Browser subresources, internal browser
  redirects, SDK-internal page scripts and external input URL imports are outside
  this trace. Only fixed categories and timestamps are added, never URLs, headers,
  prompts, payloads or account identifiers. `recent_events` shows the last 20
  non-balance events. History may be incomplete if stats are disabled or busy.
- `extension_*` events cover the Chrome extension path under the same fixed-category
  rule. The native host records them after the action, so an interrupted host can leave
  a permit without an ending. That is not evidence that nothing was clicked. Downloads
  started from the toolbar icon are not recorded. `GFLOW_STATS=0` in the calling
  process also covers the host for that request. Late risk reports have no caller and
  follow the environment Chrome started the host with.
- Events track retries, explicit resolutions, reuse, session recovery, cooldowns
  and pauses separately from attempt reasons. They can describe the same incident.
  Advice is historical. Consult current scheduler and job state before acting.
- Known estimates use dispatch-time catalog prices (highest tier quote when the
  tier is unknown), excluding rejected calls. Unknown estimates are counted
  separately. The net decrease is first minus last valid observed balance within
  the report. Difference subtracts estimates dispatched in that interval only.
  Missing samples or missing interval prices leave the difference null. Delayed
  charges, top-ups, account switches and other clients can all affect the result.
- The local-only `rpc_trace` table covers browser and httpx batchexecute
  calls. It uses a fresh random call ID per logical RPC, shared only with its
  authentication retry. Rows record time, transport, a known operation name
  (otherwise `other`), attempt number, phase, HTTP status and error codes.
  A `dispatch` marks a client attempt, not confirmed server receipt. A
  `recover` marks a recovery decision, not success. A second `dispatch`
  with the same call ID identifies a retry. Missing responses and interrupted
  writes can leave incomplete traces. Bootstrap, navigation and file transfers
  are outside this trace. The table is excluded from MCP reports.
- Storage is `profiles/<profile>/stats.sqlite3` under the gflow home. The first write and hourly maintenance on subsequent writes prune
  RPC traces older than 7 days and other entries older than 90 days. No prompts, filenames, signed links, raw media
  IDs, exception text or credentials are recorded here. Set `GFLOW_STATS=0`
  in each process to disable collection and reporting without erasing history.
  Status is `empty` without a database, `disabled` when opted out, `unavailable`
  on a failed read, otherwise `ok`. No automatic backfill or added Google calls.
  Interrupted processes or storage contention may leave gaps. Never use a report
  as permission to resubmit or as an invoice.

Writes use a bounded FIFO for each profile in each process and SQLite WAL across
processes. Generation waits up to 40 ms for the queued write, synchronous events
up to 5 ms. The CLI waits up to one second for the final batch observation
after the command returns or stops. A report can wait up to one second for the
first local commit and up to 50 ms for later writes. A worker can continue waiting on a database lock (2 s busy timeout).
A full queue (256 entries), persistent locks or storage errors can lose writes.
Pending work can also be lost if the process exits.

`pending_writes` is the local queue depth including the current write.
`dropped_writes` counts failed or rejected writes for this profile since the
reporting process started. These counters are independent of the report period.
Zero does not rule out gaps from another process or earlier runs. Historical
`running` rows describe the last observation. Always check current job state.

The local event history distinguishes session recovery from disk, rotation, sibling
profile and browser. Browser launch events record headed mode. Numeric risk events
are restricted to public codes 49, 50 and 76. The session recovery event alone
does not establish why an attempt failed. Use `flow_scheduler_status` to inspect
current local state. A local stop has no expiry and cannot establish provider status.
