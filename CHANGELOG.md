# Changelog

All notable changes to gflow-py are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). Before 1.0, minor versions may contain
breaking changes; they are always listed under **Changed** with a migration note.

Every PR adds a line under `## [Unreleased]`. To release, see [RELEASING.md](RELEASING.md).

## [Unreleased]

### Changed

- **Migration:** a risk pause in one local profile now blocks every profile under
  the same `GFLOW_HOME`, since two profiles can hold one Google account. Separate
  accounts that must stay independent need separate `GFLOW_HOME` directories.
  Quota pauses stay per profile.
- **Migration:** `gflow mcp resume --reason risk --confirm` is refused for 24 hours
  after the last risk signal. The operator can add `--before-cooldown`. Agents must not.
- The 30 s gap between guarded write turns is now stored on disk and shared by separate
  CLI, SDK and MCP processes. Before this, every new process skipped it. A turn is
  taken right before sending. A browser that stalls afterwards can still send late.
- Chrome extension uploads and generation clicks now take turns with those writes (#168).
  `web upload`, `web shoot`, storyboards and productions wait before contacting the page.
  A click whose turn is not free is refused before its permit, with no shot record, project
  lock or daily budget entry. The caller's `GFLOW_MIN_MUTATION_INTERVAL` applies.
- **Migration:** restart every running `gflow-mcp` and extension host after upgrading.
  An older process sees a stop only for its own profile.
- `gflow --json mcp status` names the paused profile and the remaining cooldown.

### Added

- `gflow stats`, `--diagnostic` and `flow_stats` now include the Chrome extension path
  (#169): quotes, uploads, click permits and how each ended, original downloads and risk
  signals with the page step. Guarded writes carry a `transport`, and time since the
  previous write counts both paths. Fixed categories only, and `GFLOW_STATS=0` still disables it.
- `gflow web upload FILE` adds one PNG to the bound project's gallery and prints the
  image name to use with `gflow web quote --asset`. It submits no prompt. Repeating
  the same file returns the existing image. Requires the generation opt-in.
- `gflow web shoot` runs one approved clip from quote to saved file. It submits once,
  waits, matches the full prompt in the clip's editor and saves the 720p original.
  Rerunning the same command resumes and never clicks again. Flow gives no ID that ties
  a clip to a click, so the next shot stays locked until `gflow web accept` confirms
  that the saved clip was watched. `gflow web fetch` and
  `gflow web results` do the free parts on their own.
- `gflow web budget --set N` caps extension credits per local day across the whole
  `GFLOW_HOME`. Credits are counted before the click and unclear submissions stay counted.
  **Migration:** every paid extension click now needs this limit, including existing
  storyboard and production commands. Raising it needs `--operator-raise`.

- Flow Quote now holds a standing permission for `https://flow.google.com/*` only.
  The project bound with `gflow web bind` connects by itself when its page loads,
  including with the generation opt-in. Other projects still need a toolbar click.
  A manual disconnect lasts until the project page loads again. A background tab is
  refused without dropping the connection.

### Fixed

- The extension host now waits up to 2 s for its queued local stats before it exits. Chrome ends
  the host when the page disconnects, which could drop the last events on a slow first write.
- `gflow web shoot` recognises a new clip whose card title already exists in the project,
  such as a retake with the same prompt (#170). It compares the media IDs in the result
  list and opens that exact card. If the page shows no ID to tell the cards apart, it stops
  after two checks and says so instead of waiting about 12 minutes. `gflow web fetch --media`
  picks one of several cards with the same title. Flow Quote is now 0.2.5. Upgrade the
  extension and reload it in Chrome.
- A `gflow web shoot` poll that meets another local `gflow web` command now waits up to
  35 s instead of ending the run with a reconcile error (#171). If the page is still taken,
  the error names the other command and says to wait and rerun. Page, budget and extension
  setup locks no longer talk about a batch. Quotes, uploads, downloads and clicks still fail at once.
- Account and identity checks shown by Flow now save a risk pause. A challenge seen
  after the connection closed is no longer lost.
- Flow Quote 0.2.4 recognises Flow's current drop area (「拖放媒体文件」), so image
  upload no longer stops on projects without a file input. Upgrade the extension
  and reload it in Chrome.
- Extension failures name the step that stopped. Upload problems and refused requests
  were reported as "Quote blocked", which reads like an account pause.
- Google traffic block pages (`/sorry` redirects and captcha error pages) now cause a
  saved risk pause. They were reported as `AUTH_EXPIRED` or `RATE_LIMITED`, so
  automation could continue. A block after any guarded write except an image
  upload reports `charged=maybe`, including extend, edit and upscale. Browser network
  events also catch blocks that page script cannot see.
- If a risk marker cannot be saved, the running process still stops all Flow requests.
- A risk signal now outranks quota and login failures reported in the same response.
- Video upload uses the `Retry-After` header of the response that was rate limited.

## [0.12.0] - 2026-12-16

### Upgrade notes

- Use the bundled `gflow web` CLI and Flow Quote 0.2.3 together. Finish or
  reconcile pending work before disconnecting. Reload the unpacked extension
  after upgrading. Plain extension upgrades disable generation by default.
- Keep existing storyboard keys on their original commands. For new projects,
  see the [reviewed production guide](https://github.com/franksong2702/gflow-py/blob/v0.12.0/docs/PRODUCTION.md).
  This preview was tested offline. Image originals and producer decisions
  require independent verification. A quote alone never authorizes spending.

### Production and recovery

- Add opt-in `gflow web production` for versioned frame selection, shot review,
  cumulative budget approval, interrupted take recovery and local export.
  Existing storyboard checkpoints stay on their original commands.
- Flow Quote 0.2.3 clears only the matching local billing baseline after
  a proven non-submission. Upgrade the native host and reload the extension
  together when no work is pending. No permissions have changed.

- Allow local reconciliation of one verified storyboard shot after an interrupted activity check. Recovery never submits a shot.

- Bundle the project-bound Chrome commands as `gflow web`, with `gflow-web`
  as a compatibility entry point. Existing standalone users should migrate
  their private binding using [the setup guide](docs/CHROME_EXTENSION.md).
  Both commands share the same local checkpoints and budget reservations.

- Chrome storyboard preview defaults to one shot per invocation. Migrate by
  reading local `extension story-status` first and supplying independently
  verified observations for prior shots. Stop on a missing receipt,
  changed price, repeated original, account warning or uncertain submission.

### Chrome workflow changes during development

- Flow Quote 0.2.2 adds explicit whole-board approval, opt-in Google One activity comparison and offline MP4 assembly.

- Remove the Chrome bridge’s 15-minute connection limit. Quotes still expire after five minutes and each generation still needs explicit approval.

- Check visible gallery IDs and allow a separate video end-frame thumbnail URL only after exact local pixel comparison. Scene Check 0.2.1 can isolate the start/end pair.

- Search the Flow picker by image name, scope selected thumbnails to the composer and verify refreshed gallery sources in order. Add a standalone three-scene check with no submission command.

- Wait for Flow settings to close before reserving a Chrome shot. Recheck the visible summary and draft before dispatch. Composer Check 0.1.1 measures delayed closure without submitting.

- Read rich prompts by paragraph and add a standalone, non-submitting Chrome composer diagnostic under `extension/diagnostic`.

- Chrome extension 0.1.7 requires a single-use `--quote-id` from the same connection, checks ordered gallery IDs, watches for delayed risk warnings for five seconds and supports manual closure of interrupted pre-permit records. It adds an opt-in single shot with a checked page price, durable reservation and local status. Manual reconciliation is required. Disconnect before upgrading. Plain upgrade disables generation.

- Verify portrait JPEG and PNG originals and preserve their detected format on download recovery.

- Chrome extension 0.1.5 adds two-click original download requests for existing 2K image and 720p video editors. No new permissions or native commands. Reload the extension after upgrading.

- Exercise three portrait shots in isolated Chrome with the extension controls. Recover a journaled click receipt or interrupted download without resubmitting.

- Chrome quote extension 0.1.4 sends an explicit image or video type instead of relying on a null duration. Parameter, agent, draft and attachment failures now have separate diagnostics. Reload the extension after upgrading.

- Chrome quote extension 0.1.3 adds `extension inspect` for the connected project's visible image names. It handles icon labels and transient previews and reports which verification step stopped. Reload the unpacked extension after upgrading.

- Check the saved project against the connected tab locally with `extension doctor` before resuming. Human-readable pause messages distinguish local protection from live Google status.

- The Chrome extension shows a compact amber Ⅱ badge while quotes are paused. Hover for the reason.

- Chrome quote bridge 0.1.2 checks the local risk pause before each page action and cancels interrupted quotes without closing the project connection. Reload the unpacked extension after upgrading.

- Chrome quote bridge 0.1.1 keeps local diagnostics available during a profile pause. The badge and doctor distinguish a blocked quote from a disconnected host. Reload the unpacked extension after upgrading.

- Add an optional [unpacked Chrome extension](docs/CHROME_EXTENSION.md) for CLI `web-quote --extension`. It reads the connected project’s displayed estimate without launching a separate browser or submitting generation.

- Experimental `gflow web-quote` reads the Chinese Flow composer’s displayed credit estimate for a portrait still or Omni frame clip. It never submits. Requires existing project images and a signed-in Chrome profile.
- Offline web experiment now exercises Nano Banana 3 reference stills and portrait Omni start-only and start/end clips through local browser controls. No live routing change.

- Batch image and video steps can pin an online preflight quote with `expected_quote`. File plans check pinned shots before new uploads and resolve relative upload paths from the manifest directory. Use absolute paths for older plans that relied on a different working directory.
- A risk challenge returned by an image or video generation request now preserves the budget reservation and requires reconciliation before resubmission. Clearing the profile pause alone no longer reopens that shot.

## [0.11.2] - 2026-12-14

### Added

- Local seven-day RPC diagnostics distinguish browser submissions, HTTP reads and authentication retries without recording payloads or making extra requests. Disabled by `GFLOW_STATS=0` (#119).

### Fixed

- Stop and persist the profile pause on explicit risk codes even when a browser or HTTP batch RPC returns an HTTP error, before authentication recovery. Recognize both numeric codes and structured ErrorInfo names (#119).
- Keep raw batch RPC response bodies and unrecognized error reasons out of CLI and MCP error payloads (#119).
- Omit raw generation and upload responses, polling error text, signed download URLs and browser exception messages from affected errors (#119).

### Changed

- Clients handling uncertain submissions should use `details.cause`, `details.rpc_id` and `next_action`. The free-text `details.cause_message` and browser launch `details.profile_dir` fields have been removed for privacy. Reconcile unknown outcomes before resubmitting.

## [0.11.1] - 2026-12-14

### Fixed

- #119: Check risk pauses before CLI and MCP session startup and before subsequent requests. Persist risk signals from reads and signed downloads as well as writes. A paused profile can still inspect local status, offline plans and saved exports.

### Changed

- If a direct generation was submitted and polling fails, keep its media or workflow IDs. Treat billing as uncertain unless confirmed charged. Reconcile after clearance before any resubmission.
- Browser token acquisition propagates structured Flow errors immediately without reopening the browser.
- During a risk pause, login, online reads, polling and remote downloads must wait for operator clearance. Already dispatched requests may finish. Quota-only pauses still allow reads.

## [0.11.0] - 2026-12-14

### Fixed

- Reject invalid Omni and Veo durations in file batches before earlier steps spend credits. Resume can still poll previously submitted work and reuse matching completed results.

- #130: Distinguish requested native image size from available controls in focused planning. Keep explicit 1K and 2K requests unquoted when no selector is available.
- #130: Catch unsupported short Lite clips and conflicting duration fields before earlier CLI batch writes. Withhold quotes and refuse dispatch when catalog durations conflict with the 8-second Lite layout.

### Changed

- #152: Omni Extend requires a recognized subscription and an unambiguously enabled key even for short clips. Offline plans remain conditional.

- #151: Generate at native video sizes only. Request higher resolutions via a separate upscale. Reject unverified or conflicting raw generation keys and disclose aliases sharing a key in comparisons.

- #150: Video edits and video upscales no longer treat an unverified catalog scalar as a clip total. Capped submissions and stale edit quotes stop before mutation. Uncapped calls remain available.

## [0.10.0] - 2026-12-14

### Added

- #119: Identify new guarded image uploads and count image and video upload attempts separately from generation in local stats and diagnostics. Older events keep their original classification.
- #130: Compare documented modes, per-output and total estimates, confirmed price ranks and single-step budget alternatives in focused capabilities, preflight and CLI JSON dry runs.

### Changed

- #130: A fallback or conflicting tier price can still inform estimates but no longer produces a quote ID. Refresh the chosen model and verify its tier price. For ambiguous video image inputs, specify `start_frame` or `refs`. File batches check this before spending and preserve reusable results.

## [0.9.0] - 2026-12-14

### Added

- #143: CLI `batch-status` and `batch-resolve` inspect and reconcile the first blocked render without generating. CLI and MCP share result verification and failure classification. CLI writers lock the checkpoint and stop before later steps on an incomplete render.
- #143: Named CLI plans share MCP checkpoints, cumulative budgets, cancellation and revision checks. Each resume advances at most one step. Standalone CLI runs require no MCP installation.

### Changed

- #143 migration: Upgrade both clients together before alternating. Keep legacy manifests without `batch_key` and retain their sidecars. File renders now save media IDs before polling. Top-level `max_credits` is enforced across attempts. Existing unpriced history cannot retroactively adopt a cap.

### Fixed

- #143: Quote every requested CLI video edit output. Preserve the original extension source field and keep the reservation when a submission error requires reconciliation.
- #142: Handle transient SQLite contention during local stats setup, including the first WAL probe. Never replay a write callback or generation. Report failure categories in contention test assertions.

## [0.8.5] - 2026-12-13

### Added

- #119: `gflow stats --diagnostic` and `flow_stats(diagnostic=True)` show recent guarded writes with relative session context, linked outcomes and expected quote checks. Local only, no additional Flow requests.

### Migration note

- #134 (shipped in v0.8.3): Omni video editing on a verified paid plan prefers the standard edit model when available, with an entry fallback. This can change the credit cost. Refresh the account preflight quote and set a credit cap before submitting.

### Fixed

- Wait for queued SQLite writes in tests that assert final stats. Runtime wait limits and lock handling are unchanged.

## [0.8.4] - 2026-12-13

### Added

- Compare model options for the same shot in `flow_capabilities` and `flow_preflight`. Direct MCP generation, extension and single-output edits can pass `expected_quote` to reject changed or unavailable quotes before submission (#130).
- Local guarded-write history with session update, verification, recovery and scheduling context in JSON stats and flow_stats (#119).

## [0.8.3] - 2026-12-13

### Changed

- Check Omni video duration against account tier before input uploads and rendering (#133). **Migration** — use 3–10s for free or unverified plans. Longer generations and edit windows require verified paid access (up to 15s). Only the verified service/paygate combination is recognized, so some paid plans may still be limited to 10s. Extension and paired frames retain the 10s cap. Offline preflight flags conditional requests with `requires_paid_plan`.
- CLI, SDK and batches now default to Omni 1.2 Flash instead of Fast, matching MCP (#131). New videos default to 4 seconds (previously 8), extensions to 8 seconds. **Migration** — pricing depends on the model, duration, resolution, output count and plan. The new default may cost more or less. Re-run `flow_preflight` with the account catalog and set a credit cap. To request the previous behavior, specify `--model fast --duration 8` or `{"model":"fast","duration":8}` where available. Review unfinished plans before resuming.
- From 2026-12-22 00:00 UTC, reject new Nano Banana Pro generation offline and block upscaling of images generated by Pro. Upscaling reads the source details once in-session. Other models and images without a model key retain normal budget checks. **Migration** — select an available image model explicitly. Existing results can still be queried and downloaded.

### Fixed

- CLI batches check each retired step before any new submission. Only matching completed results are reused, even when a checkpoint already exists.

## [0.8.2] - 2026-12-12

### Changed

- File-based CLI batches now save progress and reuse matching results by default (#120). **Migration** — keep the private `<manifest>.state.json` or configure `state_file` in a writable location. Use `--no-resume` only for a deliberate fresh run that may spend credits again. Stdin needs `state_file` for persistence. New upload records store IDs and a fingerprint instead of full media metadata. Legacy video uploads with unverified trim settings require reconciliation.
- Session rotation and automatic repair now default to off (#119). Expired sessions stop with `AUTH_EXPIRED` without auth replay. **Migration** — set `GFLOW_KEEPALIVE=1` and `GFLOW_AUTO_RECOVER=1` in each relevant process to opt back into both. Ordinary Flow HTTP requests remain possible with both off.

### Fixed

- Invalid nested checkpoint records now stop with `reconcile` before creating projects or submitting work (#120).
- Generation tools stop waiting for polls at 50s including pacing and submission, returning the saved job for later polling. Submission itself can take longer. SDK poll intervals below 1s now start at 1s and back off (#121).
- With recovery disabled, MCP picks up a replacement login file on the next session call without restarting or replaying the failed operation (#119).

### Added

- Local session policy in CLI and MCP status, plus profile-local transport events in stats. Set `GFLOW_STATS=0` to disable collection (#119).

## [0.8.1] - 2026-12-12

### Changed

- Only one MCP server may own a `GFLOW_HOME` across HTTP and stdio. Stop older versions before upgrading and connect multiple clients to one server (#35).
- MCP now allows one pending output by default. Set `GFLOW_MCP_MAX_PENDING_OUTPUTS` explicitly for larger requests. Guarded writes default to 30 s plus up to 5 s jitter per session (`GFLOW_MIN_MUTATION_INTERVAL`). Automatic polling backs off from 10 s to 30 s. Faster settings increase throttling and challenge risk (#121, item 3).

### Fixed

- CLI batch resume saves all returned IDs before download and stops on interrupted submissions (#120). Keep the sidecar from the first run. File existence alone no longer skips generation. Changed inputs or projects may spend credits. Reconcile legacy or uncertain results before a fresh submission.

## [0.8.0] - 2026-12-12

### Added

- Compare Flow Agent and Gemini API project continuity, billing and reliability evidence (#114).
- Separate CLI batch executions and MCP plan completion, including explicit resolutions and incomplete observations, in local usage reports (#113).

### Fixed

- Allow the first report to wait briefly for initialization and the CLI to flush its final batch observation before exit.
- Bound RPC and upload authentication retries, honor bootstrap throttling and defer background renewal during active session work (#111, #112).
- Persist CLI risk challenges across CLI and MCP, stop background renewal while risk-paused, and preserve the upstream error even if marker storage fails (#108).
- Count rejected attempts in completion rates. Inspect local stops with `gflow mcp status`. Local history now distinguishes recovery paths, headed browser launches and public risk codes (#109).

### Changed

- Browser work now requires a visible desktop. Remove `--headless`, `GFLOW_HEADED=0` and SDK `headless_recaptcha=True`. There is no headless fallback. Offline preflight and reports remain available without a display (#109).

## [0.7.1] - 2026-12-12

### Fixed

- Concurrent CLI and MCP stats writes now queue per profile and use SQLite WAL to reduce missing attempts and stale running results. Reports warn about pending or dropped writes known to this process. A locked database does not hold generation open for the SQLite retry window (#105).

## [0.7.0] - 2026-12-12

### Added

- Inspect local generation outcomes, failure and recovery events, observed latency and credit estimates with `gflow --json stats --period week` or `flow_stats`. Reports use existing balance samples and never contact Google (#100, #101, #102).

### Changed

- CLI, MCP and SDK now keep best-effort SQLite usage history per profile by default. Set `GFLOW_STATS=0` in each process to opt out. No migration or backfill is required. Net balance movement can include unrelated activity and is never assigned to a single job.

## [0.6.0] - 2026-12-12

Plan a multi-shot batch with a credit ceiling, reuse named assets across shots,
then resume an interrupted scene export and inspect the result locally.

### Added

- Set a cumulative estimated credit ceiling on an MCP batch. Reservations survive retries, revisions and restarts. Uncertain submissions keep their reservation (#67).
- Cancel or reopen batches, save frames, extend clips and edit video steps. Cancelled batches can collect in-flight results on resume without dispatching new work (#68, #97).
- Bind verified image and video IDs to local names scoped to a profile and project with `flow_asset_bind` and `flow_asset_lookup` (#82).
- Start a cut once with `flow_scene_export_step(start=true)`. Poll the same key with `start=false` after the indicated delay. A poll never starts a render (#80).
- Check media offline with `gflow inspect` and inspect retained exports via `flow_inspect_export(job_id)`. Install FFmpeg and FFprobe for decoding, audio checks, representative frames and black or still frame warnings. CI now runs the media tests with both binaries (#74, #81).
- Document Flow capability gaps, validate Nano Banana 3 reference counts and surface Pro retirement guidance (#75, #88).

### Changed

- **Model selection.** Image generation and video generation, extension, editing and upsampling require a successful catalog read and a listed key. Missing or explicitly disabled keys stop before submission, including calls without a cap. The client reuses a catalog for up to five minutes. Run `gflow --json capabilities --account` and preflight the exact mode and duration before migrating older manifests. Choose a listed model explicitly if Fast or Quality is absent. Batch video defaults to Fast 8s while standalone MCP video defaults to Omni 4s. A catalog flag alone cannot verify access (#92, #94).
- **Image manifests.** Remove `resolution`, `native_resolution` and `style_preset` from image generation steps. Unsupported values now fail validation. Supply references as a list. Video resolution is unchanged (#88).
- **Batch budgets.** Set `max_credits` on the first `flow_batch_submit` to opt in. Existing batches cannot add, change or remove a cap. Resume with the original batch key. To use a different budget, reconcile outstanding jobs first and plan only unfinished work under a new key. Replaying completed steps may spend credits again. Estimates cannot guarantee final billing (#67).

### Fixed

- Honor account stops in online planning, catalog reads and scene metadata lookups. Preserve the scene ID when a refresh after a write fails (#86, #90).
- Use the same account tier to price and build a video edit. Handle duplicate prices conservatively and reject unverifiable capped requests (#94).
- Record saved frame IDs before detail reads. Resume reads the saved ID without another save. After three incomplete reads or an unverifiable result, check project media and resolve explicitly (#97).

## [0.5.0] - 2026-12-12

Run named image and video steps under one stable batch key. Check progress
locally and resume one step at a time after interruptions. Keep the original
manifest and use one MCP server per `GFLOW_HOME`.

### Added

- `flow_batch_resolve` verifies recovered assets or explicitly reopens a blocked step without replaying the batch (#71).
- Caller-driven `flow_batch_submit` and `flow_batch_resume` for image and video generation (#66).
- Profile-scoped batch checkpoints and read-only MCP `flow_batch_status` (#65).

### Recovery and limits

- Mixed outcomes retain successful media IDs. Use `found` with `accept_partial=true`
  after inspecting the outputs. Only confirmed total failure permits whole-step retry.
- Verify recovered assets against the project, kind, readiness and count. Missing
  ownership triggers a read-only project membership check. Reject IDs already
  used by another step. Resume by saved media IDs if the local job was pruned.
- Resolution never generates. A subsequent resume may spend credits. The credit
  guard applies per invocation. Cumulative budgets (#67), cancellation and
  additional operation types (#68) remain follow-ups.

## [0.4.0] - 2026-12-12

Two new MCP tools complement the existing `flow_preflight` workflow.
Use `flow_capabilities` to choose a model and `flow_scheduler_status` to
check capacity before submitting. Review the profile pause behavior below
before upgrading an unattended workflow.

### Added

- MCP persists risk and quota pauses by profile until explicit operator recovery
  with `gflow mcp resume`. Concurrent polls share a read across ID permutations.
- MCP generation now reserves output capacity, shares concurrent media polls and
  honors upstream cooldowns and account stops. Risk pauses cover all Flow writes.
  Check `flow_scheduler_status` locally for uncertain jobs and remaining cooldown.
  Pending reservations expire after 30 minutes by default.
- MCP advises polling the existing job after transient read failures. Invalid
  or over-24-hour cooldown hints fall back to 30 seconds with diagnostics.
- `gflow doctor --mcp-hosts`: offline check that the public MCP origins
  (`GFLOW_MCP_OAUTH_BASE_URL`, `GFLOW_MCP_PUBLIC_URL`) are allowed by FastMCP's Host
  allowlist (`FASTMCP_HTTP_ALLOWED_HOSTS`), which otherwise answers `421 Misdirected
  Request` behind Funnel or a reverse proxy. Exits 0 when matched (or when FastMCP < 4.0,
  which has no Host guard), 2 otherwise. Plain `gflow doctor` reports it as an advisory (#55).
- `gflow capabilities` and MCP `flow_capabilities` (#57) compare documented generation
  modes and client validation offline, with an optional read-only account catalog lookup.

### Changed

- README remote-MCP example: drop `GFLOW_MCP_ALLOW_EXTERNAL_BIND=1` (the listener stays on
  loopback, so it isn't needed) and set `FASTMCP_HTTP_ALLOWED_HOSTS`. If you copied the old
  example, remove that variable: with auth configured it also turned off gflow's own Host
  guard (#55).

### Fixed

- CLI writes now honor profile risk pauses. Quota pauses block renders, including
  scene exports and batch plans with generation steps. Read-only commands and
  `batch --dry-run` stay available. Unreadable pause state blocks writes and
  reports `PAUSE_STATE_UNREADABLE` separately from Google account flags (#63).

## [0.3.0] - 2026-12-11

Reliability release for agents: no silent input loss, no double submissions after an
unknown outcome, and previews never reported as finished results. **Contains breaking
changes to video inputs**; see *Changed*.

### Added

- **Preflight planning** (#40, P1): `gflow batch plan.json --dry-run` and the MCP tool
  `flow_preflight(steps=[...])` check every step and price it from Flow's model catalog
  without uploading, opening a browser, submitting or spending credits. Reports per-step
  errors (with field and fix), the resolved mode and model key, `estimated_credits` with its
  basis, unknown prices, and a budget status (`GFLOW_MAX_CREDITS`, or `max_credits` on the MCP tool).
  `--offline` skips the read-only catalog lookup.
### Changed

- The SDK, `gflow batch` and preflight now share one request validator (`gflow._validate`),
  so planning and submitting can't disagree. As a result, batch `count` must be an integer
  1–4 (a decimal string such as `"2"` still works; `2.0` and `true` are rejected), and SDK
  `count=True` is no longer treated as 1.
- **Breaking (video): unsupported inputs are now rejected instead of silently dropped** (#47).
  - Veo aliases (`fast`, `quality`, `lite`) only accept the default `duration_seconds=8`.
    A 4 or 6 s request used to be sent as 8 s without warning. *Migration:* omit the
    duration, or use `model="omni"` for 3–10 s (frames / extend) or 3–15 s clips. This is a
    client restriction: Google lists 4/6/8 s for Lite, but the request mapping isn't verified yet.
  - Veo Lite extension is rejected, because Google lists "Extend videos" as unsupported
    for Veo 3.1 Lite. *Migration:* extend with `model="omni"`.
  - Start/end frames and reference images can't be combined (references used to be
    dropped silently), and an end frame requires a start frame.
  - MCP `flow_generate_video`: when `duration_seconds` is omitted it now defaults to 4 s on
    Omni and 8 s on Veo (it was 4 s for every model).
  - Batch: `duration` must be a positive integer; `0`, `null` and fractional values are
    errors instead of falling back to 8.
- Submissions whose response is lost after dispatch are no longer re-sent automatically.
  They fail with `charged: "maybe"`, `next_action: "reconcile"` (exit code 8); check the
  project's media before submitting again (#46).

### Fixed

- Polling: a thumbnail or preview no longer counts as a finished result. `download_url` is
  only set for completed media (videos need the video URL), so jobs aren't reported
  `completed` and previews aren't downloaded as final outputs. MCP waits for every requested
  ID (#45).
- Polling: auth, quota, rate-limit and risk errors from the per-item detail request stop
  the poll immediately instead of being reported as "running"; each ID is fetched at most
  once per poll round (#45).
- Polling: a transient network error or 5xx on the per-item detail request no longer aborts
  a wait; the item counts as not ready that round. Stop signals still propagate.
- Outcome-unknown submission errors now include `details.rpc_id` and `details.cause_message`
  for reconciling and debugging.
- MCP: a submission that failed with an unknown outcome (`next_action: "reconcile"` or
  `charged: "yes"`) no longer frees its `idempotency_key`. Retrying with the same key used to
  submit the paid request again; it now returns the same `reconcile` error, and
  `flow_poll_media` reports the job as `"uncertain"`. Use a new key after reconciling (#48).
- MCP: `flow_poll_media(idempotency_key=...)` matches the key exactly and rejects a key used
  by several operations, instead of matching by suffix or picking one at random (#37).
- CLI and batch: `-n 2 -d -o shot.png` keeps every result (`shot.png`, `shot_2.png`, ...)
  instead of overwriting one file, and `batch --resume` only skips a step whose full
  output set exists (#38).

### Documentation

- MCP: single-writer limit per `GFLOW_HOME`, and how to check an uncertain submission (#39).

## [0.2.1] - 2026-12-11

First release published to PyPI (`pip install gflow-py`).

### Added

- Published to PyPI through GitHub Actions Trusted Publishing; README install uses PyPI.

### Fixed

- The MCP resources `gflow://docs/connector` and `gflow://docs/limits` returned the
  fallback server instructions in every installed copy, because `docs/` was not in the
  wheel. The docs are now bundled.
- Video upload crashed with `FrozenInstanceError` whenever Flow's response lacked the
  clip's duration or dimensions (`gflow upload-video`, MCP `flow_upload_video`) (#28).
- `gflow image-layers --download` crashed with `AttributeError`; added
  `FlowClient.download_url()` (#28).
- `build_generate_video_req(count=0)` now raises `ValidationError` instead of
  `UnboundLocalError` (#28).

### Internal

- CI type-checks `src/` with basedpyright, at zero errors (#28).
- `FlowClient` is assembled from per-area mixins in `gflow._client` (account, projects,
  media, image, video, scene); `client.py` drops from 1711 to 167 lines. Public API
  unchanged (#26).
- Secret scanning (gitleaks) on every PR, `pip-audit` of the lockfile on dependency
  changes and nightly, and Dependabot for GitHub Actions and `uv.lock`.

## [0.2.0] - 2026-12-11

First tagged release. It covers everything merged since the initial `0.1.0` code drop.

### Changed

- **Breaking: CLI exit codes are now stable per error type** (#20). Before, every
  failure exited `2`. Now: `INVALID_INPUT`=2, `AUTH_EXPIRED`=3, `QUOTA_EXCEEDED`=4,
  `RATE_LIMITED`=5, `RISK_CHALLENGED`=6, `NOT_FOUND`=7, `UPSTREAM_ERROR`=8,
  unexpected errors=1, Ctrl-C=130. *Migration:* scripts that checked `== 2` for "any
  failure" should check `!= 0`, or branch on the specific codes (see README).
- With `--json`, unexpected exceptions now print a structured `INTERNAL` error instead of
  a traceback; set `GFLOW_DEBUG=1` for the traceback (#20).
- Dependency upper bounds: `fastmcp<5`, `mcp<3`, `playwright<1.66`, `patchright<1.66`,
  `httpx<1`, `starlette<2`, `click<9` (#21).
- `gflow login` defaults to system Chrome (Passkey / Touch ID) with Chromium fallback
  and a 60 s navigation timeout (#12), and desktop hosts default to headed Chrome with
  a `--headless` override.
- Nano Banana 3 (`BELUGA_THINKING_MED`) is the default image model (#10).

### Added

- `gflow-py` command, an alias of `gflow` that doesn't collide with ffroliva/gflow-cli's
  `gflow`; `gflow doctor` now reports `gflow_command_conflict` when another package
  owns `gflow` on `PATH` (#19).
- Release workflow: tag `vX.Y.Z` to build, verify and publish a GitHub release (#19).
- Model catalog with per-tier credit costs and retirement dates (`HTrJv`), async image
  polling, sync 2K/4K image upscale (`SPrCad`), image layer decomposition (`b7qELb`),
  optional patchright engine, and `charged` / `next_action` on structured errors.
- Profile lease lock, silent-Chromium-downgrade guard, MCP generation rate limiter and
  `--max-credits` / `GFLOW_MAX_CREDITS` budget guard.
- `gflow batch --resume` and single-session batch manifests with `$step_id` chaining
  (#4, #7); `--headed` / `GFLOW_HEADED=1` and a persistent browser profile (#13).
- Omni 1.2 extend duration (3–10 s) and own-footage video upload and edit (#3).
- Nightly checks: Flow RPC-ID drift and changelog watch; dependency resolution from
  pyproject ranges without the lockfile (#21).

### Fixed

- `gflow upscale-image` and `gflow image-layers` crashed with `NameError` when `-o` was
  omitted (#15).
- 9:16 portrait pipeline and remote HTTP MCP hardening (#1); keepalive 401 circuit
  breaker and async `RISK_CHALLENGED` classification (#6); reCAPTCHA browser error
  wrapping and trailing CLI flags (#8); several reCAPTCHA / auth cookie and CSP fixes.

### Internal

- CI on every PR: pyflakes, a shrink-only size/complexity gate, and pytest on
  Python 3.11–3.13 (#15, #25).
- Split `cli/main.py`, `_proto.py` and `mcp/server.py` into feature modules with no
  behaviour change (#22, #23, #24).

[Unreleased]: https://github.com/franksong2702/gflow-py/compare/v0.12.0...HEAD
[0.12.0]: https://github.com/franksong2702/gflow-py/compare/v0.11.2...v0.12.0
[0.11.2]: https://github.com/franksong2702/gflow-py/compare/v0.11.1...v0.11.2
[0.11.1]: https://github.com/franksong2702/gflow-py/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/franksong2702/gflow-py/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/franksong2702/gflow-py/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/franksong2702/gflow-py/compare/v0.8.5...v0.9.0
[0.8.5]: https://github.com/franksong2702/gflow-py/compare/v0.8.4...v0.8.5
[0.8.4]: https://github.com/franksong2702/gflow-py/compare/v0.8.3...v0.8.4
[0.8.3]: https://github.com/franksong2702/gflow-py/compare/v0.8.2...v0.8.3
[0.8.2]: https://github.com/franksong2702/gflow-py/compare/v0.8.1...v0.8.2
[0.8.1]: https://github.com/franksong2702/gflow-py/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/franksong2702/gflow-py/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/franksong2702/gflow-py/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/franksong2702/gflow-py/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/franksong2702/gflow-py/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/franksong2702/gflow-py/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/franksong2702/gflow-py/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/franksong2702/gflow-py/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/franksong2702/gflow-py/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/franksong2702/gflow-py/releases/tag/v0.2.0
