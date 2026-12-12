# Changelog

All notable changes to gflow-py are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). Before 1.0, minor versions may contain
breaking changes; they are always listed under **Changed** with a migration note.

Every PR adds a line under `## [Unreleased]`. To release, see [RELEASING.md](RELEASING.md).

## [Unreleased]
- Run FFmpeg and FFprobe media tests in all CI Python jobs (#74, #80, #81).
- Honor account stops in scene and media lookups. Keep the scene ID when a post-write refresh fails (#86).
- Start a Scene Builder export once and recover it after restart with `flow_scene_export_step` (#80).
- `flow_inspect_export(job_id)` verifies and checks retained Scene Builder MP4s offline, with profile ownership and black/still frame flags (#81).
- `gflow inspect` checks downloaded images and videos offline, reports decode and audio status, and offers representative PNG frames and black/still review flags (#74).
- Compare Flow features with v0.5.0 support and identify gaps requiring account verification (#75).
- Validate Nano Banana 3 reference counts and surface Pro retirement guidance. Image manifests now reject unsupported native resolution and style controls before starting work (#88).

- Optional cumulative estimated credit cap for MCP batches, including retries and revisions (#67).
- Stop or reopen batches locally and chain video frame saves, extensions and edits (#68).
- Bind and look up verified image and video UUIDs by local name within one MCP profile and Flow project (#82).
- Respect account stops in online planning and model discovery. Offline checks remain available (#90).
- Reject unlisted and disabled model keys in online CLI and MCP preflight, separately from missing prices (#92).
- Check direct generation against the account catalog, honor the edit tier before quoting and reject unsafe price estimates (#94).
- Let cancelled batches collect in-flight results and checkpoint frame IDs before detail reads (#97).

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

[Unreleased]: https://github.com/franksong2702/gflow-py/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/franksong2702/gflow-py/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/franksong2702/gflow-py/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/franksong2702/gflow-py/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/franksong2702/gflow-py/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/franksong2702/gflow-py/releases/tag/v0.2.0
