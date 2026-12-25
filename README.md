# gflow-py

Unofficial Agent-native **Python SDK**, **CLI (`gflow`)**, **Dual-Mode MCP Server (`gflow-mcp`)**, and **Agent Skill** for **[Google Flow](https://flow.google.com/)** — modeled directly after [`notebooklm-py`](https://github.com/teng-lin/notebooklm-py).

Turn Google Flow's web creative studio (**Veo 3.1**, **Omni 1.2 Flash**, **Nano Banana 3 / Pro / 2.1**, and **Scene Builder**) into programmable Python APIs, shell commands, local IDE tools, and remote `claude.ai` connectors.

---

## One package, two execution paths

Install **gflow-py** once. It contains the Python SDK, the `gflow` CLI
(also `gflow-py`), the `gflow-mcp` server, Agent instructions and the
experimental **Flow Quote** Chrome extension.

For a project bound to a Chrome tab, use **`gflow web`**. Existing
`gflow-web` scripts call the same commands and share progress. Start with
[setup and binding](docs/CHROME_EXTENSION.md), then follow the
[storyboard handoff guide](docs/skills/flow-story/SKILL.md).
For a new project requiring keyframe selection, review stops and retakes, see
[reviewed production plans](docs/PRODUCTION.md) (offline-tested preview).
`gflow web doctor` reports the package and extension versions separately.
Regular CLI and MCP generation use a different execution path. Never switch
paths to retry a stopped or uncertain submission.

## Features

[Experimental Chrome extension](docs/CHROME_EXTENSION.md) — check portrait shot prices in an existing Flow project tab. Manual setup. Generation is disabled by default. A single approved shot requires a fresh extension quote and explicit opt-in. See the [offline-tested Chrome storyboard preview](docs/CHROME_STORYBOARD.md) for sequential portrait videos.

See [automation options and reliability targets](docs/AUTOMATION.md) for project continuity, billing and verification limits.

- **Hybrid Zero-API-Key Architecture**:
  - **Pure `httpx` (`batchexecute` JSPB RPCs)** for instant (~50ms) project management, live credit checks, model discovery, status polling, media downloads, frame capture, and Scene Builder timeline editing/stitching.
  - **On-demand headed Playwright Enterprise reCAPTCHA** invoked *only* on mutations that require `grecaptcha.enterprise.execute` (`UPLOAD_IMAGE`, `IMAGE_GENERATION`, `VIDEO_GENERATION`), with built-in polite mutation pacing (`GFLOW_MIN_MUTATION_INTERVAL`) and single-session `gflow upload <img1> <img2> ...` / `gflow batch <manifest.json>` execution to avoid cold-browser storms. *(Note: intended for interactive and low-frequency agent workflows, not 24×7 high-frequency unattended batch pipelines.)*
- **Full Google Flow Studio Coverage**:
  - **Account & Models**: Live AI credits & renewal timestamp (`gflow usage`), full video/image model catalog (`gflow models`).
  - **Projects**: `list`, `create`, `rename`, `delete`, `use` (active project context), and `media` inspection.
  - **Nano Banana Image Generation**: **Nano Banana 3** (`BELUGA_THINKING_MED`, default, up to 14 references), Nano Banana 2.1 (`BELUGA`), Nano Banana 2 Lite (`HARBOR_SEAL`), and Nano Banana Pro (`GEM_PIX_2`) with multi-reference character/style consistency and base-image editing.
  - **Veo 3.1 & Omni 1.2 Video Generation**:
    - Text-to-Video (`YhhmEf` / `IJhj9c`)
    - Start-Frame Image-to-Video (`eb1hJf`)
    - **Start + End Frame Interpolation** (`nprQif` on Veo 3.1 `8s`, and `macaron_cookie_i2v_fl_{duration}s` on **Omni 1.2 Flash** supporting flexible **`3..10s`** integer durations in both `16:9` and `9:16`)
    - **Multi-Reference Ingredients-to-Video (R2V)** (`MZZa6b`)
    - **Video Extend** (`fZytfe`, configurable `3..10s` on Omni 1.2 Flash), **Own-Footage Video Upload & Conversational Edit** (Scotty `/upload/v1/flow/upload/video/{project_id}` + `jIps6`, 3–15s clips), & **1080p / 4K Upsample** (`p0UkFb`)
    - **Video Frame Extraction** (`fdJi4e` — capture any timestamp as a reusable image `media_id`)
  - **Multi-Account Profiles**: Isolated `storage_state.json` and project context per account (`gflow profile list`, `gflow profile switch <name>`, `gflow -p <name> login --fresh`, `gflow-mcp --profile <name>`).
  - **Scene Builder**: Create multi-clip timelines, append/insert clips, reorder, trim in/out timestamps, remove clips, and render/stitch continuous **MP4 exports** (`GjQLTd` + `IxdSwd`).
- **Dual-Mode MCP Server (`gflow-mcp`)**:
  - **`stdio`** (default) for Antigravity, Claude Code, Claude Desktop, Cursor, and Codex.
  - **`http`** with built-in **Self-Hosted Single-Password OAuth 2.1**, `MultiAuth` static bearer support, DNS-rebinding `Host` guard, and **HMAC-signed `/files/dl/{token}` & `/files/ul/{token}`** out-of-band media streaming & browser image upload links for **`claude.ai` Custom Connectors** over Tailscale Funnel or Cloudflare Tunnel.
- **One-Command Agent Skill & MCP Installer**:
  - `gflow skill install` installs `SKILL.md` for Antigravity, Claude Code, Codex, and Cursor.
  - `gflow mcp install` registers `gflow-mcp` in your local IDE MCP config.

---

## Installation

### Option A: Install from PyPI (recommended)

```bash
uv tool install --python 3.12 "gflow-py[browser,mcp]"
uvx playwright install chromium

# or try it without installing:
uvx --from "gflow-py[browser,mcp]" gflow --help
```

Upgrade with `uv tool upgrade gflow-py`. With pip: `pip install "gflow-py[browser,mcp]" && python -m playwright install chromium`.

### Option A2: Install directly from GitHub (tracks `main`, or pin a tag)

```bash
# Install CLI + browser reCAPTCHA runtime + MCP server into an isolated uv tool env:
uv tool install --python 3.12 "gflow-py[browser,mcp] @ git+https://github.com/franksong2702/gflow-py.git"

# Install Chromium once (use `uvx` so it works even if `playwright` is not on your global PATH):
uvx playwright install chromium
```

> **Pin a release** instead of tracking `main`: append `@v0.2.0` (see [CHANGELOG.md](https://github.com/franksong2702/gflow-py/blob/main/CHANGELOG.md)) to the git URL, e.g. `"gflow-py[browser,mcp] @ git+https://github.com/franksong2702/gflow-py.git@v0.2.0"`.
>
> **Also using [ffroliva/gflow-cli](https://github.com/ffroliva/gflow-cli)?** It installs a `gflow` command too, and whichever package was installed last owns it. gflow-py also installs **`gflow-py`**, an identical alias that never collides; `gflow doctor` warns (`gflow_command_conflict`) when `gflow` on your PATH isn't gflow-py.

### Option B: Editable install from a local clone (for development)

```bash
git clone https://github.com/franksong2702/gflow-py.git && cd gflow-py
uv tool install --python 3.12 --editable ".[browser,mcp]"
uvx playwright install chromium
```

*(Using `pip` in a virtualenv instead of `uv`? Run `pip install "gflow-py[browser,mcp] @ git+https://github.com/franksong2702/gflow-py.git" && python -m playwright install chromium`.)*

### Upgrading an Existing Installation

```bash
# If installed directly from GitHub via uv tool:
uv tool install --force --python 3.12 "gflow-py[browser,mcp] @ git+https://github.com/franksong2702/gflow-py.git"

# If installed in editable mode from a local clone:
git pull --ff-only origin main

# Always refresh installed Agent Skills after upgrading:
gflow skill install --target all
```

> **Agent First-Time Onboarding Checklist (Read This First)**:
> 1. **Complete one-time human sign-in**: Run `gflow login` on a machine with a desktop browser (defaults to `--browser auto`: prefers system **Google Chrome** so macOS iCloud Passkey / Touch ID works out of the box, with automatic fallback to Playwright Chromium and a 60s navigation timeout; or reuse `~/.notebooklm` via `gflow login --from-notebooklm`).
> 2. **Verify network, proxy & credits**: Ensure your shell can reach `https://flow.google.com` (export `HTTPS_PROXY` if behind a proxy), then run `gflow doctor && gflow usage --json`.
> 3. **Load the full Agent Skill**: Run `gflow skill install --target all` (or read [`src/gflow/skill/SKILL.md`](https://github.com/franksong2702/gflow-py/blob/main/src/gflow/skill/SKILL.md) directly) and optionally register local MCP via `gflow mcp install --target antigravity` (`antigravity`, `claude-desktop`, or `cursor`).
> 4. **Use single-session batching & safe models**: Always use default Nano Banana 3 (`--model 3`, not the retiring `pro` alias), bundle multi-step workflows into `gflow batch --resume` or mounted `gflow-mcp` tools, and **stop immediately without retrying** on `error_code == "RISK_CHALLENGED"`.

---

## Quickstart

### 1. Authenticate with Google Flow

```bash
# Launch interactive browser login (defaults to --browser auto: system Chrome w/ macOS Passkey -> Chromium fallback):
gflow login

# OR reuse an existing notebooklm-py Google login session instantly:
gflow login --from-notebooklm

# Verify authentication, live credits, and XSRF/reCAPTCHA bootstrap:
gflow doctor
gflow --json usage   # returns total_credits, subscription_credits, renews_at

# Multi-account profiles (isolated login & project state per profile):
gflow -p work login --fresh
gflow profile list
gflow profile switch work
gflow -p work --json usage
```

### 2. Manage Projects & Generate Assets via CLI

```bash
# List projects or create & activate a new one (use --no-use in scripts to avoid changing global state)
gflow list
gflow create "Cyberpunk Short Film" --use

# Generate a Nano Banana 3 keyframe image (default model='3')
gflow generate image "Neon-lit rainy alley in Neo-Tokyo, anamorphic 35mm" --aspect 16:9 -d -o start.jpg

# Upscale an image to 2K or 4K (Pro-generated images excluded from 2026-12-22 UTC)
gflow upscale-image <image_media_id> --scale 2k -o start_2k.jpg

# Split an image into background + transparent RGBA foreground PNG layers (0 Veo credits, paid Google AI plan)
gflow image-layers <image_media_id> --download -o ./layers

# Inspect live models with per-tier credit costs and upstream retirement dates (from HTrJv)
gflow models

# Generate an 8s Veo 3.1 video starting from an image or media_id
gflow generate video "Camera dollies forward through steam as neon signs flicker" \
  --model fast --start-frame start.jpg --wait -d -o shot1.mp4

# Extract the final frame at 7.8s to chain Shot 2 seamlessly
gflow frame-save <shot1_media_id> --at 7.8

# Start + End frame interpolation (Omni 1.2 Flash supports 3..10s integer durations; Veo 3.1 is 8s)
gflow generate video "Smooth whip-pan transition from alley to rooftop skyline" \
  --model omni --duration 5 --start-frame <frame_a_id> --end-frame <frame_b_id> --wait

# Extend an existing clip up to 10s with Omni 1.2 Flash
gflow extend <shot1_media_id> "Camera pans up to reveal rooftop fireworks" \
  --model omni --duration 10 --wait -d -o shot1_ext.mp4

# Upload your own 3-15s footage and edit lighting/camera conversationally
gflow upload-video ./my_footage.mp4
gflow edit ./my_footage.mp4 "Shift lighting to warm golden hour sunset, smooth slow push-in" \
  --model omni --wait -d -o my_footage_edited.mp4

# Upsample a clip to 1080p or 4K
gflow upsample <shot1_media_id> --target 1080p --wait -d -o shot1_1080p.mp4

# Assemble & export a multi-clip stitched MP4 in Scene Builder
gflow scene create "Main Cut" --aspect 16:9 --clip <shot1_media_id> --clip <shot2_media_id>
gflow scene trim <scene_id> --index 0 --start 0.5 --end 7.5
gflow scene reorder <scene_id> --from-index 1 --to-index 0
gflow scene export <scene_id> -o final_cut.mp4
```

For generation, editing, extension and upsampling, use `-d` to download. With `-n 3 -d -o shot.jpg`, the first result uses `shot.jpg` and the others use `shot_2.jpg` and `shot_3.jpg`. Pass an existing directory for automatic media names. JSON results include each downloaded item's `saved_path`.

Use `--json` for machine-readable output and `--profile` and `--project` to select the intended context. Browser operations require a desktop session. Remove `--headless` and `GFLOW_HEADED=0`. You can leave the visible browser window in the background. Offline reports and offline preflight need no display. Use `--max-credits` to limit estimated spend.

Use `flow_scheduler_status` to check pending jobs, capacity and cooldown locally.
Images and videos share a conservative local pool of four outputs by default.
Risk and quota pauses survive restart and require operator recovery. CLI writes
also honor these pauses, including `batch --resume`. Use `batch --dry-run --offline` for planning during a risk stop.
During a risk pause, the CLI and MCP block new Flow requests, including login,
account reads, online planning, polling, and signed media downloads. Calls
already in flight may finish. Local status, statistics, offline planning and
previously exported local files remain available. A quota pause alone still
allows reads. After operator review, clear the risk pause before logging in.

**Pacing from v0.8.1.** MCP defaults to one pending output across images and videos
(`GFLOW_MCP_MAX_PENDING_OUTPUTS=1`). Requests for multiple outputs need an explicit
higher limit. Guarded writes from any local CLI, SDK, MCP or Chrome extension process under the same
`GFLOW_HOME` take turns, with a 30 s minimum gap between turns
plus 0–5 s jitter (`GFLOW_MIN_MUTATION_INTERVAL=30`). A new process also waits for the previous one. Turns are taken right before sending, so a stalled browser can still send later than its turn. An interval of 0 turns this off, and a
`RecaptchaTokenProvider` built without a profile only spaces its own writes.
Automatic polling waits 10 s between the first checks, then 15 s, 22.5 s and at most
30 s by default, shortened by the remaining wait budget. One-shot status checks stay
immediate. Increasing concurrency or shortening delays increases throttling and
challenge risk. Extension image uploads and generation clicks take the same turns. Commands wait
before contacting the page. If the slot is taken when the page asks for its permit,
the click is refused with nothing charged and `next_action=wait`. Spacing has not been shown to prevent risk challenges.
See [scheduling and recovery](docs/MCP_CONNECTOR_LIMITS.md#local-mcp-scheduler)
for `GFLOW_MCP_MAX_PENDING_OUTPUTS` and account stop behavior.

> **Automated Protocol & Changelog Monitoring**: `.github/workflows/flow-watch.yml` runs daily with zero cookies and zero credits (`scripts/ci/rpc_drift.py` verifies all Boq RPC IDs against `flow.google.com`'s public JS bundles, and `scripts/ci/flow_changelog_watch.py` opens one deduplicated issue per new Flow changelog entry).

#### Inspect downloaded files offline

```bash
gflow inspect ./shot.jpg
gflow inspect ./clip.mp4 --json --frames-dir ./clip-review
```

Install FFmpeg (5.1 or newer) and put both `ffmpeg` and `ffprobe` on your PATH.
Pass a local file, such as the `saved_path` from a download. The command
recognizes PNG, JPEG, WebP and common video containers (MP4, MOV, M4V, 3GP,
WebM, Matroska and AVI) by content. It checks that the primary visual stream
and any audio tracks decode, and reports rotation-adjusted pixel dimensions,
video duration when available, and whether an audio track is present. An
audio track can contain silence.

The report lists the first, middle and last decoded frames (one for a still
image). `--frames-dir` writes PNG previews up to 320 pixels along the longest
edge into a new directory. `black_sample` means at least 98% of a sampled
frame had luma at or below 16/255. `still_samples` means the mean absolute RGB
difference between each pair of neighboring samples was at most 2/255.
Review these flags in context. They cover the sampled frames and exit 0 on
successful inspection. Unsupported, unreadable or undecodable media exits 2.
Inspection limits the primary frame to 40 megapixels and each subprocess to
30 seconds. It uses no Flow account and spends zero credits.

### 3. Batch execution and safe recovery

#### Named plans shared by the CLI and MCP

To continue the same plan across both clients, upgrade both ends together and
use the same `GFLOW_HOME`, profile, project ID and `batch_key`. A named plan uses
the existing MCP checkpoint format. The CLI runs the SDK directly and needs
neither FastMCP nor a second server. Keep the original manifest private.

```json
{
  "project_id": "PROJECT_ID",
  "batch_key": "lake-01",
  "max_credits": 10,
  "steps": [
    {"step_id": "frame", "op": "generate_image", "prompt": "A paper boat on a lake"},
    {"step_id": "clip", "op": "generate_video", "start_frame": "$frame", "prompt": "The boat drifts"}
  ]
}
```

The example cap is illustrative. Check a current quote before spending.
`gflow batch shots.json --dry-run --offline` validates the plan without a session.
Use the [MCP step schema](docs/MCP_CONNECTOR_LIMITS.md#caller-driven-generation-batches)
with 1–100 named steps, Flow media UUIDs or references to prior single outputs.
Use file batches for uploads, local paths, downloads and project creation.

| CLI | MCP | Effect |
| --- | --- | --- |
| `gflow batch shots.json` | `flow_batch_submit` | Submit once. A duplicate returns local status. |
| `gflow batch-status shots.json` | `flow_batch_status` | Inspect the checkpoint without contacting Flow. |
| `gflow batch --resume shots.json` | `flow_batch_resume` | Poll existing work or advance one pending step. May spend credits. |
| `gflow batch-resolve shots.json …` | `flow_batch_resolve` | Reconcile only the current blocked step. |
| `gflow batch-cancel shots.json --expected-revision N` | `flow_batch_cancel` | Prevent future submissions. Add `--reopen` to allow a later resume. |

Read `status`, `current_step` and `revision` before advancing. A running plan needs
another resume after the normal polling interval. Cancellation permits collecting
existing work. To revise inputs, use `--resume --expected-revision N` with the
current revision. An interrupted MCP submission with no saved media IDs must
be checked through MCP, which owns the job store. Never start a fresh plan to
recover uncertain work. The plan lock protects one checkpoint. Process-local
scheduler limits and cooldowns still belong to their original process.

An optional top-level integer `max_credits` sets an immutable cumulative estimate
cap for either format at creation. A reservation is saved before dispatch.
Revisions, retries and uncertain outcomes retain prior commitments. Only proven
uncharged rejections release a reservation. Unknown prices block capped work.
`GFLOW_MAX_CREDITS` still limits individual calls. Estimates do not prove charges.

#### File batches with local inputs and downloads

File batches now save and resume by default. Keep `<manifest>.state.json` private
and out of version control. It contains profile, project and media identifiers.
Use `state_file` for a different writable location. Stdin without `state_file`
has no durable progress. Dry runs do not read or write checkpoints.

`--no-resume` deliberately reruns the plan and writes fresh checkpoints for
executed steps. It can spend credits again. A manifest can set `resume: false`
or a step can opt out via `skip_existing: false`. Check existing results first. Older video uploads lack trim metadata and require
reconciliation before reuse.

Matching profile, project and inputs reuse all completed media IDs, including steps without downloads. Missing downloads are recovered by ID. Edited inputs or a different scope may cost credits even if an old output file exists. A legacy render row without a fingerprint, an interrupted SDK wait or an incomplete result requires reconciliation. Inspect the checkpoint before deciding whether any work is missing. The CLI holds an exclusive lock while running or resolving the same checkpoint. Do not remove the lock file.

#### Resolve an interrupted CLI batch

Keep the original manifest, working directory, profile and project override. First run
`gflow batch-status shots.json`. This local JSON report shows the first incomplete
step. For a blocked render, copy its `current_step` and opaque `revision`. Review
the project media. Choose exactly one action, for example:

```bash
gflow batch-resolve shots.json --step shot2 --expected-revision "$REV" --action found --media-id "$ID"
```

- `found` only reads Flow to verify completed, downloadable media of the right kind and project. Repeat `--media-id` in output order. Use `--accept-partial` only if fewer outputs are acceptable.
- `missing` explicitly confirms that no result exists for an uncertain submission. Never use this while the outcome is unclear. Recorded successes prevent this action.
- `retry` reopens a step with a complete set of failed outputs.

Resolution does not generate or download anything. Read status again after a stale revision or interruption.
Only run `gflow batch --resume shots.json` when ready to spend credits on remaining work.
Keep reuse enabled on completed steps. A step with `skip_existing: false` explicitly opts out.
A legacy checkpoint with no trustworthy input fingerprint or an unknown project cannot establish a verified match.
Existing files without `batch_key` retain their sidecar and sequential behavior.
Keep the original manifest and state file together. Do not add a key to convert
a running file batch or remove a key from a named plan. A sidecar next to a
named manifest blocks execution. A file batch now saves pending IDs before
waiting. Resume polls those IDs without a new submission. An unverified old
frame save requires manual review. A capped stdin plan needs `state_file`.

See the [Flow capability audit](docs/FLOW_CAPABILITIES.md) for documented features, implementation gaps and checks still needed. Nano Banana 3 accepts up to 14 reference images per request. In image steps
pass `refs` as a list. Omit `resolution`, `native_resolution` and `style_preset`
from `generate_image` manifests. These fields previously had no effect and
now fail validation before generation. Native image size and style presets
have no client selector yet. Upscaling is a separate operation. Preflight
warns about Nano Banana Pro retirement in advance. From 2026-12-22 00:00 UTC,
offline preflight and new generation reject Pro aliases and `GEM_PIX_2`, even
with a stale catalog. Select another model explicitly. Existing media remain
readable and downloadable. From that cutoff, an upscale first reads the original
image details in the session. Only images generated by Pro (`GEM_PIX_2`) are
blocked. Other models and uploads without a model key keep the usual budget checks.

CLI, SDK, MCP and batch generation default to Omni 4s, with Omni 8s for extensions.
Explicit Veo requests still default to 8s. Previously the CLI, SDK and batches
defaulted to Fast 8s. Costs can change. Check `flow_preflight` with an account
catalog and use a credit cap, or specify `--model fast --duration 8` if available.

[Omni plan limits](https://support.google.com/flow/answer/16352836?hl=en) apply to text,
start-frame, reference video and edit spans. Free accounts can use 3–10s.
Paid accounts can use up to 15s when the model supports it. Extension and
first+last frame generation remain limited to 10s. Offline preflight marks
11–15s with `requires_paid_plan`. Use online preflight to check the account.
Unknown tiers cannot submit clips over 10s. A catalog listing alone cannot
confirm the subscription. The adapter recognizes the service/paygate pair (1, 2)
observed alongside a selectable 15s Omni duration in the Pro UI. Service
tier alone determines catalog pricing, not subscription status. Other paid
plans may be limited to 10s until their identifiers are verified. These
internal identifiers are undocumented and the UI check did not submit a render.

Discover supported modes before picking a model. Run `gflow --json capabilities --kind video` or call `flow_capabilities(kind="video")` for an offline comparison. Use `image` for image aliases. The [Google Flow model matrix](https://support.google.com/flow/answer/16352836?hl=en) is a dated snapshot. For example, Veo Lite lists 4, 6 and 8 seconds for text generation, while this client accepts only 8.

Add `--account` (MCP `offline=false`) to read the model catalog once. Each row separates `documented`, `implemented`, `account` and `live_verified`. Catalog status reflects family flags for the resolved 16:9 keys at 720p for video. A mixed result groups durations under `seconds_by_status`. Missing entries and unknown flags do not establish access. No sample generation is performed, so `live_verified` stays null.

For one shot, pass a manifest `step` to `flow_capabilities`. This returns a focused
preflight report. For example, use `{"op":"generate_video","prompt":"Morning light","duration":8,"aspect_ratio":"9:16","refs":["frame-id"]}`.
Both this report and MCP `flow_preflight` include `steps[].options`. Each option
preserves duration, aspect, resolution and references. If you change aliases,
pass the displayed duration explicitly. `compatible` covers model constraints.
It does not establish availability or validate the whole plan. `quotable` needs
an enabled catalog key, a known service tier and a price. Online comparison
reads the catalog and credits once each. Offline costs stay unknown. The matrix
lists client resolution inputs, which do not guarantee native output dimensions.

For example, ask whether the input image is a starting frame (`start_frame`)
or an ingredient (`refs`). At 6 seconds the Lite documentation snapshot lists
frame support and excludes ingredients. This client cannot submit either Lite
request at that duration. Lite options show `client_seconds` separately from
`documented.seconds`. If the same Lite key lists both 8 and 6 seconds,
the client blocks new submissions for that key, even at 8 seconds.

File and named batches check the catalog at dispatch. Earlier steps can spend
credits before a later catalog conflict surfaces. Before starting a new batch,
run `gflow batch plan.json --dry-run` or `flow_preflight(steps=steps)` on the
whole plan with account access. Stop on a catalog error or failed check.
Offline checks catch unsupported durations but cannot see catalog conflicts.
A preflight reads a snapshot and cannot guarantee later availability.

Each option reports the requested mode, documented
limits, and validation errors separately.

For Nano Banana 3, `native_resolution_selector=false` means that generation
uses the service default. Neither an enabled key nor a zero price confirms
a native pixel size. Do not substitute an upscale for native 2K.

Omni Extend requires subscription evidence even at 3–10 seconds. Check
`extension_eligibility` on the preflight step. Only `confirmed` permits a new
extension. `ineligible` indicates a missing or disabled key, and `unknown`
includes unmapped tiers, conflicting flags and offline discovery. This uses
the existing recognized paid tier pair, with no account probes during offline planning.

Use 720p for Veo and 720p or a matching 360p key for Omni. Request
1080p or 4K separately via video upscale. Use a supported alias when a raw
video generation key has no verified mode and duration. Model comparisons disclose
`same_key_as` when aliases resolve to the same underlying request.

Video edits and video upscales have duration-dependent tariffs. The catalog
scalar alone cannot verify the billing unit, applicable span or overage.
These operations have no confirmed quote and stop under a credit cap, even
when the scalar is zero. A pending unpriced edit blocks a capped batch before
earlier submissions. Existing results can still be recovered. Uncapped calls may incur charges.

Pass `max_credits` with a focused step or plan. CLI JSON batch dry runs also
include options. Use `credits_per_output` and `estimated_credits` (all outputs).
`price_rank` starts at 1 for the cheapest confirmed tier price and ties share
a rank. Unknown or conflicting tier prices have no rank or quote ID. A
conservative estimate can still inform the budget guard. `plan_estimated_credits`
and `plan_budget_status` replace just this step, keeping other choices fixed.
If confirmed costs alone exceed the cap, the plan is over budget even when the full total is unknown. Follow `next_action`
and recheck the entire plan after choosing alternatives. No model is switched
automatically. Online reports include `catalog_read_at` when the catalog was read.

For direct MCP image/video generation and extension, run
online preflight on your selected step. Check the overall budget and pass
`steps[0].quote_id` as `expected_quote` together with `max_credits` and a stable
`idempotency_key`. A new submission rechecks the catalog and credits before
dispatch. A mismatch, lost availability or unknown price stops the call.
Reconfirm the new selection before submitting. Existing jobs remain reusable.
This optional comparison covers the resolved key, mode, count, price, framing,
resolution, timing and reference count. It excludes prompt text, media IDs,
seed and account identifiers. It cannot lock a provider price. Budget checks apply independently of `expected_quote`.

For storyboards, show each shot's catalog estimate and the total. Copy each approved
`quote_id` into **that step** as `expected_quote` on `generate_image` and
`generate_video`. Keep the cumulative `max_credits` too. The engine checks each
pinned shot before dispatch. CLI file plans also check remaining pinned shots before
the first new explicit upload. Relative upload paths resolve from the plan directory.
Changing a quote alone does not invalidate a completed shot or restart a running job.

If generation returns a risk challenge, stop. Billing is uncertain. After the account
pause is cleared, inspect `batch-status` before resuming. For a verified existing
result, use `batch-resolve --action found` with the step, current revision and media
ID. Confirm the result belongs to that shot yourself. Never start a new plan to retry it.

Check and price the plan first with `gflow batch plan.json --dry-run` (MCP: `flow_preflight`). It validates every step and estimates credits from Flow's model catalog without uploading or submitting anything, and exits `2` if a step would fail.

For multi-shot storyboards, bundle uploads, chained keyframes, and start+end videos into **one warm browser session** via `gflow batch` (supports `"$step_id"` and `"$prev"` variable substitution in `base_image`, `start_frame`, `end_frame`, `refs`, and `video_media_id`, or `-` for stdin):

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
      "count": 1, "refs": ["$kf1", "$master_1"], "prompt": "Closing keyframe...",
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

```bash
# -P overrides manifest 'project_id'; --resume reuses matching checkpointed media IDs
gflow --profile work --json batch --resume -P <project_uuid> ./storyboard_steps.json

# Browser operations always use a visible desktop window.
gflow --profile work --headed --json batch --resume -P <project_uuid> ./storyboard_steps.json
```

**Production Tips & Troubleshooting `RISK_CHALLENGED` (Verified in Multi-Episode Runs)**:
- **Benchmark**: A 15s multi-shot short (2 uploads + 4 Nano Banana 3 `9:16` keyframes + 3 × 5s Omni 1.2 `720p` start+end clips) in one `gflow batch` completes in **~2 minutes** and consumes **`~45 credits`** with zero GPU usage. For single-take 10s/15s clips, Nano Banana 3 keyframes cost `0` video credits and a 10s Omni 1.2 `720p` single-take costs `~40 credits`.
- **Cache Reference IDs Per Profile**: Upload recurring character/style reference sheets **once per `(profile, project_id)`** and save their returned `media_id`s locally; subsequent `gflow batch` runs can pass those `media_id`s directly in `refs`, cutting a single-take episode down to **2 mutations** (`generate_image` + `generate_video`) and substantially lowering anti-automation risk.
- **Risk stops**. Stop automated calls. Inspect `gflow --profile work --json mcp status` or `flow_scheduler_status` offline. A risk pause in any local profile stops every profile under the same gflow home, survives restart and never clears itself. A quota pause stays with its profile. Keep separate accounts separate. Never move a rejected job to another profile.
- **Operator review**. Follow [Google Flow help](https://support.google.com/flow/answer/16353333?hl=en) for unusual activity. A suggested wait does not confirm recovery. For a suspension, follow the provider's account review process. After confirming the issue is resolved, the operator can clear only the local marker with `gflow --profile work mcp resume --reason risk --confirm`. The command is refused for 24 hours after the last risk signal. Only the operator may add `--before-cooldown`, never an agent. Clearing it submits nothing. Check existing results before continuing manually.

---

## Offline usage reports

```bash
gflow stats                             # today
gflow stats --diagnostic                # redacted JSON for recent guarded writes
gflow --json stats --period week        # this week, starting Monday
gflow --json stats --period day --offset 1   # yesterday
```

The JSON report includes `guarded_writes` (newest 20 in the period). It derives
the last observed session update, successful HTTP verification, recovery route
and prior write age from retained profile events across day boundaries.
`recovery_within_600s` describes the preceding ten minutes. A verification
alone does not update storage. `mcp_keepalive_scheduled` describes the submitting
MCP process at dispatch. CLI, legacy and missing observations are null.
History is best effort and cannot prove that an account is safe to use.

For #119, use `flow_stats(diagnostic=True)` or `gflow stats --diagnostic`.
Both read only local history and return up to 20 guarded writes in the selected
period, newest first. Review before sharing. The report omits dates, identifiers,
prompts, balances, model keys and URLs. Session ages and write spacing describe
the profile, not necessarily one job. Scheduled keepalive does not prove a renewal.
An exact match to the final guarded dispatch adds the attempt outcome, reason,
SDK call duration (excluding later polls) and whether MCP checked an expected quote.
New guarded image uploads carry `operation=upload_image`. Video uploads use a
separate transport. Both reports include period-wide `upload_attempts` counts
for image dispatches and video upload starts, independent of the 20-write limit.
These counts do not establish success or increase generation totals. Old events
remain unclassified. Null means unknown, including ambiguous matches.
Each guarded write names its `transport`, `browser` for the SDK path or `extension`.
Write ages count both paths. `extension_events` lists the newest 20 extension
observations: quote requested, upload sent, click permitted, reported, stopped before
the click or uncertain, original requested, and risk signals with the page step that saw
them (`worker` or `host` when they arrived outside a step). Extension clicks do not
enter the attempt, completion or credit totals.
Pending and dropped counts cover only this process. Missing history never justifies resubmission.

For the full report the MCP call is `flow_stats(period="week", offset=0)`. No session or extra balance check is needed. The local profile database stores sanitized metadata by default. Set `GFLOW_STATS=0` in each process to disable it. See [report semantics and privacy](docs/MCP_CONNECTOR_LIMITS.md#local-usage-reports) before interpreting credits.

### Session controls

Both controls default to **0**. Set them separately in the CLI environment and
in the MCP service environment before startup. Changing your shell does not
change a running service. With automatic recovery off, the next MCP session call
picks up a new login file for the same profile without restarting the service.
The failed operation is never replayed automatically. Neither setting clears an account pause.

| Variable | 0 (default) | 1 |
|---|---|---|
| `GFLOW_KEEPALIVE` | No background task or `RotateCookies`, even during recovery | Allow rotation and the MCP background task (first check on startup, then roughly every 9 minutes) |
| `GFLOW_AUTO_RECOVER` | Stop on expired auth without repair or auth replay | Allow bounded session recovery, which can open a visible browser. `GFLOW_DISABLE_AUTO_RENEW=1` still vetoes it |

**Migration from v0.8.1**. Set both to `1` to opt back into both behaviors.
With both at `0`, ordinary bootstrap, catalog reads, polling and downloads can
still use httpx. This configuration cannot isolate browser-only traffic.

Inspect `gflow --json mcp status` for the CLI process and `flow_scheduler_status`
for MCP. Both are local. In `gflow --json stats`, look for `request_httpx_*`
and `request_browser_*` in `events` and `recent_events`. These are best-effort
Flow request attempts. They do not prove receipt, success or billing. See
[coverage and privacy](docs/MCP_CONNECTOR_LIMITS.md#local-usage-reports).


## Python SDK Usage

```python
import asyncio
from gflow import FlowClient

async def main():
    async with FlowClient.from_storage() as client:
        credits = await client.get_credits()
        print(f"Remaining Flow credits: {credits.total_credits}")

        project = await client.create_project("SDK Demo")
        images = await client.generate_image(
            project.id,
            "Minimalist sunlit ceramic studio, architectural photography",
            model="3",
            aspect_ratio="16:9",
        )
        videos = await client.generate_video(
            project.id,
            "Slow orbital camera movement around the potter's wheel, natural morning light",
            model="fast",
            start_frame=images[0].id,
            wait=True,
        )
        saved = await client.download_media(videos[0], "studio_shot.mp4")
        print(f"Saved MP4 to {saved}")

asyncio.run(main())
```

The image example uses Nano Banana 3. The legacy `pro` image alias selects Nano Banana Pro, which [Google Flow retires on December 22, 2026](https://support.google.com/flow/answer/16352836?hl=en). For saved image recipes that explicitly use `pro`, switch to `3`.

---

## Agent Integration (Antigravity / Claude Code / `claude.ai`)

### Install Agent Skill & Local `stdio` MCP

**One server per `GFLOW_HOME`.** A second HTTP or stdio launcher exits before loading jobs, even with another profile or port. Stop old versions before upgrading. Share one HTTP service across clients. The OS releases the lock on exit, so leave `.mcp-server.lock` in place.

```bash
gflow skill install --target all
gflow mcp install --target antigravity
```

### Expose Remote HTTP MCP for `claude.ai` via Tailscale Funnel

`gflow-mcp` defaults to port **`9421`** so it can run side-by-side with `notebooklm-mcp` (`9420`). When running both on the same machine with Tailscale Funnel, expose `gflow-mcp` on Tailscale Funnel's secondary HTTPS port **`8443`**:

```bash
# 1. Expose localhost:9421 on Tailscale Funnel HTTPS port 8443
/Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --bg --https=8443 9421

# 2. Launch gflow-mcp with self-hosted single-password OAuth 2.1
export GFLOW_MCP_OAUTH_PASSWORD="$(openssl rand -base64 18)"
export GFLOW_MCP_OAUTH_BASE_URL="https://<your-device>.<tailnet>.ts.net:8443"
export FASTMCP_HTTP_ALLOWED_HOSTS='["<your-device>.<tailnet>.ts.net"]'
gflow doctor --mcp-hosts

gflow-mcp --transport http --host 127.0.0.1 --port 9421
```

Replace both hostname placeholders with the same public DNS name. Keep the listener on loopback. If you already have an allowlist, append the public name to it. See [diagnosing HTTP 421 behind a proxy](docs/CONNECTOR.md#diagnosing-http-421-behind-a-proxy) for service environments and checks after an upgrade.

Then in **`claude.ai` (or any remote MCP client) -> Settings -> Connectors -> Add custom connector**:
- **Remote MCP Server URL**: `https://<your-device>.<tailnet>.ts.net:8443/mcp`
- Authorize in the browser popup using your `GFLOW_MCP_OAUTH_PASSWORD`.
- **Direct Remote Image Upload (`P0-1`)**: Remote VM agents can pass `image_base64` directly to `flow_upload_image` (up to **15 MiB** decoded `PNG`/`JPEG`/`WebP`), or `PUT` raw binary bytes to `flow_create_upload_link` (up to **20 MiB** / `20,971,520` bytes, 30m TTL) with zero human relay, receiving a `media_id` for `start_frame_media_id` / `end_frame_media_id` / `reference_media_ids`.
- **Direct Remote Asset Retrieval (`P0-2`)**: Generated images/videos and Scene Builder stitched MP4 exports (`flow_scene_export_mp4`) return **24-hour (`86,400s`)** HMAC-signed HTTPS `download_link` URLs with `file_size_bytes` / `sha256` (`X-GFlow-Bytes` & `X-GFlow-SHA256` headers) for unauthenticated byte-exact VM downloads.
- **Session Auto-Renewal (`P0-3`), Timeout/Idempotency (`P1-4`), Structured Errors (`P1-5`), & Verified Limits (`P2-6`)**:
  - Background renewal and session recovery are opt-in. See [session controls](#session-controls).
  - Generation polling has a soft limit of `25s` by default (`35s` max). Generation polling also stops at 50s including pacing and submission. Submission can take longer. Pass a stable `idempotency_key` before the first call and poll by key after disconnects. SDK polling intervals below 1s are raised to 1s.
  - **Run one MCP server per `GFLOW_HOME`**. Retries with the same operation, parameters and `idempotency_key` can reuse an in-flight or retained job (7-day retention, 2,000 jobs). Concurrent writers can overwrite job records. If a submission may have reached Flow, [check its outcome before retrying](docs/MCP_CONNECTOR_LIMITS.md).
  - Canonical JSON `error_code` values: `AUTH_EXPIRED`, `QUOTA_EXCEEDED`, `INVALID_INPUT`, `RATE_LIMITED`, `RISK_CHALLENGED` (non-retriable stop on `PUBLIC_ERROR_UNUSUAL_ACTIVITY`), `UPSTREAM_ERROR`, `NOT_FOUND`.
  - Full empirical limits & retention reference: [`docs/MCP_CONNECTOR_LIMITS.md`](https://github.com/franksong2702/gflow-py/blob/main/docs/MCP_CONNECTOR_LIMITS.md).

---

## CLI Exit Codes

The values are stable, so scripts and agents can branch on `$?` without parsing output. Each one follows the error's `error_code`:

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

---

## Development & Tests

```bash
pytest -q
```

CI also runs a shrink-only size/complexity gate (`scripts/ci/check_size.py`): files under `src/` may not exceed 800 lines and functions may not exceed McCabe complexity 10, except for the legacy entries in `scripts/ci/size_baseline.json`, which may shrink but never grow. After splitting or simplifying something, run `python scripts/ci/check_size.py --update` to lock in the improvement.

### Experimental web quote (Chinese Flow interface)

Run one command per shot with the exact names of existing project images.
This opens the selected gflow profile in headed Chrome, changes composer selections,
reads the displayed total, clears its temporary image selections if the composer
still matches, then closes its own browser. It never enters a prompt, uploads
media or clicks Generate. Flow may remember settings or a partial selection after
an interruption. Use an empty
composer with Flow Agent off, the requested model already selected, and portrait
image framing. A paused or busy profile must stay stopped.

```sh
gflow --json web-quote "$PROJECT" --asset first.png --asset second.png
gflow --json web-quote "$PROJECT" --duration 13 --asset first.png
gflow --json web-quote "$PROJECT" --duration 10 --asset first.png --asset last.png
```

The first command checks Nano Banana 3 at 2K, medium thinking. Video commands
check Omni 1.2 Flash at 720p. All use 9:16 and one output. Read
`estimated_credits` from `source=flow_web`. Treat zero as a valid price.
Stop on an error or a disagreement with the approved estimate. Never substitute
a per-second price or treat this as an SDK quote ID. The check samples visible
prices and cannot guarantee final billing. Thumbnail and label matches do not
prove media UUIDs. Web submission, receipt binding and downloads remain local
fixture tests. Existing CLI and MCP generation routes are unchanged.
