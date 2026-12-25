# Chrome project bridge (experimental)

For desktop Google Chrome on macOS and Linux. This opt-in CLI path uses an existing
Chinese Flow project tab. It changes composer settings and selects project images
to read the displayed price. The native bridge defaults to inspection and quotes. The optional [storyboard preview](CHROME_STORYBOARD.md) adds PNG upload and original download controls when generation is enabled.
It does not change the default CLI or MCP execution path. Offline fixtures cover
the protocol and page logic. Live Chrome compatibility and risk outcomes are unverified.

## Agent entry point

After installing and connecting the bridge below, bind the intended project once.

```sh
gflow -p NAME web bind PROJECT_UUID
gflow web doctor
gflow web story-status PLAN --key KEY
```

Binding stores the local profile, project UUID and home in
`$GFLOW_HOME/web-target.json` (default `~/.gflow/web-target.json`).
Keep this file private. Binding never selects an account in Chrome or enables
generation. A different binding is refused. Before changing projects, reconcile
all outstanding work, archive the binding privately and bind the new project.
Keep the same home, plan and key to resume an existing board.

Use `gflow web` for [Agent operations](skills/flow-story/SKILL.md).
`gflow-web` is a compatibility alias installed by the same wheel. Replace any
older standalone launcher only after migrating its binding and verifying
`target_matches`. The legacy doctor field `version` describes the extension.
`package_version` describes gflow-py. Local readiness cannot establish account
health or permission to submit.

## Local setup

Use a trusted build of gflow-py that includes this feature. Replace NAME with
the local profile corresponding to the signed-in Google account. Verify the
account yourself. The bridge checks the local profile and project ID but cannot
verify which Google account is active. A risk pause or unreadable pause record blocks quotes. A quota-only pause
blocks rendering but permits this non-rendering estimate.

1. Run `gflow -p NAME extension install`. This writes a user-level Chrome native
   host registration and copies the bundled files under `GFLOW_HOME/chrome-quote`.
   It does not open Chrome. There is one registration per OS user for this Chrome installation.
2. In `chrome://extensions`, enable Developer mode, select **Load unpacked**
   and choose the printed **directory**. Pin **gflow-py · Flow Quote**.
3. Open the intended project, turn Flow Agent off and leave the composer empty.
   Select the requested model family and portrait framing. Keep the source
   thumbnails visible with unique names. Click the extension on that project.
4. Check the badge and run `gflow -p NAME extension doctor`. Both
   `installed` and `connected` should be true. The amber **Ⅱ** badge means the local bridge
   is connected but quotes are blocked. The host checks the local pause marker
   once a second while idle and before every page action during a quote.
   These checks stay local. A pause cancels the pending quote. It cannot undo
   a click already dispatched. Inspect partial selections before continuing. **ON** means the local check passed.
   **OFF** means disconnected. Hover over the icon for the reason. Check the
   reported `paused_reason` and `quote_enabled` before requesting a price.
   Doctor compares the connected project against the profile's saved project
   locally, without sending a command to the page. Check that `project_matches`
   is true before lifting a pause for that project. A null result means unverified.
   The JSON field `paused_reason` describes a local block. It cannot establish
   whether Google is currently challenging the account.
   Connecting never clears a pause. Keep the project tab active
   while the command runs. Do not edit the composer during a quote.

## Inspect the connected project

Run `gflow -p NAME --json extension inspect` on a connected, unpaused profile.
It reads the clicked project's UUID and up to 16 visible image names, without
clicking, uploading or changing the saved project. Duplicate names, ambiguous
thumbnails and truncated names are excluded. Treat the output as private.
Keep the target tiles visible in the gallery. When the picker has a search
field, the adapter fills it and requires one exact match. Only composer
thumbnails count. A refreshed URL is accepted only when the same gallery
image element still has the unique requested name and the current slot
matches its current source. The adapter pins each visible gallery media ID
when present and rejects changes, duplicates or conflicting slot IDs.
For the video end frame only, Flow can show a separate thumbnail URL.
This requires a unique gallery UUID and matching dimensions and RGBA bytes
on the already loaded thumbnails (up to 1024 per side). Unreadable pixels,
fully transparent images and a match indistinguishable from the start frame
stop this comparison. No image is fetched for comparison. Equal thumbnails
cannot prove that two full-resolution originals are identical.

Confirm the target before passing the returned project ID explicitly.
A mismatch with the saved project never redirects an existing quote.

## Read a price

Replace PROJECT with the UUID from the project URL and use exact existing names.
The following commands cover a portrait Nano Banana 3 still (2K, medium),
an Omni 1.2 Flash start frame and an Omni start/end pair (720p). All use x1.

```sh
gflow -p NAME --json web-quote PROJECT --extension --asset a.png --asset b.png
gflow -p NAME --json web-quote PROJECT --extension --asset a.png --duration 13
gflow -p NAME --json web-quote PROJECT --extension --asset a.png --asset b.png --duration 10
```

The result contains `source=flow_web_extension`, `estimated_credits` and
`submitted=false`. Prices come from the composer. Actual billing is untested.
The adapter checks ordered thumbnails and available gallery IDs. It reads visible seconds
after each slider step. If the slider does not respond, set the duration manually.
On success it clears its own temporary selections. Settings may remain changed.
On failure check the reported stage and inspect the draft for partial selections. A quote times out
after 26 seconds at the host. A timeout or disconnected CLI cancels that quote without
automatically starting another one. A new request requires a fresh action check. A visible risk challenge
stops the operation and a reported risk pauses the configured profile.
Do not retry or change accounts after a challenge.

## One clip in one command

```sh
gflow web budget --set 50
gflow web upload start.png
gflow web shoot --key KEY --asset NAME --duration 5 --credits 15 --output clip.mp4 --confirm < prompt.txt
gflow web accept --key KEY --sha256 HASH --confirm-watched
```

Flow gives no ID that ties a finished card or a download to one click. Watch the
saved clip and accept it. Until then no other shot can be submitted.

`shoot` needs the generation opt-in and a daily limit. It stops before the click if
the price differs from `--credits`, another result is pending or the limit would be
passed. After an interruption run the same command again. It resumes the same shot.
While it waits for the clip, another local `gflow web` command can use the page. A read-only
check waits up to 35 s for its turn. After that the command stops and asks you to
rerun it, which resumes the shot without another click.
Keep the project gallery in front until it finishes. Record credits spent by hand
with `gflow web budget --add N`, otherwise the local count is too low.

A retake can get the title of an older card. `shoot` then needs the media IDs from the
result list to find the new one. If the page shows none, it stops without claiming a clip.
Save that clip by hand in Flow and close the key with the
[reconciliation command](#experimental-single-shot-017-disabled-by-default) below. For
`fetch`, add `--media ID` from `gflow web results` when several cards share a title.
Whether Flow repeats titles for retakes has not been checked on the live page.

Uploads and generation clicks share the 30 s spacing (`GFLOW_MIN_MUTATION_INTERVAL`)
with every other guarded write under the same `GFLOW_HOME`. `upload` and `shoot` wait
for their turn before contacting the page, so a shot right after an upload starts
about half a minute later. `extension generate` does not wait. It is refused with
`next_action=wait` and `wait_seconds` in the details, and nothing is counted or recorded.

## Existing originals in Chrome (0.1.5)

Open an existing Chinese Flow editor and leave it unchanged. Click the toolbar
icon once to identify the current item. The down arrow means the selection is
armed. Wait at least 600 ms and click the icon again within 20 seconds to request
the original. A changed document, editor address, title or media type invalidates
the original selection. An expired selection requires fresh confirmation.

Only the download button's own menu and exactly one enabled **2K 原始大小 (2K)**
or **720p 原始尺寸** entry are accepted. GIF, remaster and upscale options are
excluded. This local toolbar gesture contacts the native host only to save a
challenge it saw. It does not clear a pause, or enable any CLI or MCP operation. If a challenge appears, stop.
A request is not a file receipt. Check Chrome downloads before doing anything
else. The extension does not read download history, infer a file from the newest
entry, or use an editor UUID as proof of a generation. It cannot determine
whether the editor contains unsaved edits. Use only an unchanged original.

## Experimental single shot (0.1.7, disabled by default)

Live submission is unverified. Use only after independent approval to spend credits.
Disconnect, run `gflow -p NAME extension upgrade --allow-generation`, reload in Chrome
and reconnect to the intended project. Check `generation_opt_in` in doctor.
**G** indicates that the launcher allows generation. A local risk or quota pause
still blocks generation. Any process running as this OS user can request a paid
click while connected. The CLI confirmation flag is not authentication.
Disconnect and repeat the upgrade **without** the flag, then reload to disable it.
The opt-in persists across reconnects until removed.

First obtain a web quote for the same project and assets. Review the active
account, exact source thumbnails and their order, prompt, duration and price.
Keep the same connection and pass the returned `quote_id` as QUOTE below.
Only the latest quote is usable. It expires after five minutes, disconnecting,
or starting one matching generation attempt. A new quote replaces it.
A quote without valid, distinct gallery IDs is informational only. The host
keeps the ordered IDs in memory and the page checks them again before selecting
each asset. A changed ID requires another quote and review. The quote does not
approve a prompt or establish the identity of the signed-in account.

Only then use this syntax with a UTF-8 prompt on stdin (up to 4096 bytes):

```text
gflow -p NAME extension generate PROJECT --key SHOT --asset FIRST [--asset SECOND] [--duration SECONDS] --quote-id QUOTE --expected-credits PRICE --max-credits CAP --confirm < prompt.txt
```

No duration selects a Nano Banana 3 reference image. A duration selects Omni
1.2 Flash with a start frame (3–15 seconds) or start/end frames (3–10 seconds).
Actual available durations depend on the page. Use the exact price even for zero.
The cap is per shot. It does not cap other clients or different shot keys.
The page must display the approved price. The bridge checks price and full
settings immediately before closing the panel. It waits for both the price
and model picker to disappear, then checks the visible settings summary,
ordered thumbnails, prompt and button readiness before requesting a permit.
It repeats these visible checks after authorization. Hidden settings cannot
be independently re-read while the panel is closed. Timeout stops the shot.
Gallery IDs identify the inputs within this Flow project. They cannot
prove the full-resolution contents of a slot that has no ID. The prompt goes to the page and may
be autosaved by Flow. A stop can leave a draft. Inspect it before editing.

**A zero exit code reports local state only.** Before granting a single click,
the host saves an uncertain attempt, budget reservation and project guard.
A positive `click_reported` only means the script reported dispatch. It proves
neither acceptance nor billing. A true `stopped_before_click` records an explicit abort after permission
and before invoking the button. It never releases the reservation or authorizes
another attempt. False means no such report was received.
A missing acknowledgement does not rule out a
charge. A disconnect cannot recall a permit already delivered to the document.
Never retry automatically, change keys or fall back to another executor.
Read `gflow -p NAME extension status PROJECT --key SHOT` locally even when paused.
The page watches visible risk alerts and dialogs for five seconds after the
click. Explicit warnings reported over a live connection pause the profile.
A late warning, disconnected page or different UI may escape detection.
Check Flow manually. No result is automatically attributed or downloaded.
If the project tab itself is sent to a Google block page, the extension cannot read
the new address. The bridge disconnects and a dispatched attempt stays blocked for
review, but no profile risk pause is saved. Treat an unexplained disconnect as a stop.
If the host stopped while preparing the project guard, a durable pre-permit
marker allows manual closure even if the guard was never written. A missing
guard after possible dispatch still blocks closure.
After manual review, archive with the local reconciliation command below using
the same explicit GFLOW_HOME. This keeps the estimate, releases the web project
guard and never reopens the key. Another key could incur another charge.

```text
python -m gflow._web_reconcile --profile NAME --project PROJECT --batch-key SHOT --revision REV --click-id ID --confirm-reviewed-keep-budget
```

## Permissions, upgrades and removal

The extension uses activeTab, scripting and nativeMessaging, plus a standing host
permission for `https://flow.google.com/*` only. It does not request cookie access
and does not open a TCP listener. The project bound with `gflow web bind` connects
when its page loads. The local host refuses automatic connections from any other
project. With the generation opt-in, local processes can then request paid clicks
without a toolbar click, so set `gflow web budget` first.
Local processes running as your OS user can request quotes while connected.
Click the icon to disconnect until the project page loads again. Navigation or closing the tab disconnects the bridge.
There is no fixed connection lifetime. While idle, the host checks local pause
state and expires cached quotes without sending requests to Flow. Closing Chrome,
reloading the page or losing the native port ends the connection. Reopen the bound project
or click the icon on another one, then obtain a fresh quote. There is no automatic fallback.
Omitting `--extension` uses the separate Playwright path.

After upgrading the Python package, disconnect, run `gflow -p NAME extension upgrade`
and reload the extension in Chrome. This replaces the bundled copies and launcher.
To remove, disconnect and remove the extension in Chrome. Check the registration
below points to your `GFLOW_HOME/chrome-quote/host` before removing that registration
and the dedicated `chrome-quote` folder. Keep your profiles and pause records.

- macOS — `~/Library/Application Support/Google/Chrome/NativeMessagingHosts/org.gflow.quote.json`
- Linux — `~/.config/google-chrome/NativeMessagingHosts/org.gflow.quote.json`

## Standalone composer diagnostic

Load only the source directory `extension/diagnostic` as an unpacked extension
for a temporary check. It has no native bridge or generation command. Keep the
ordinary extension disconnected. No profile resume is needed. Check the signed-in
account and project manually. Turn off Flow Agent, leave the Chinese composer
empty and click **Composer Check** once. Do not edit or navigate during the check.
A fixed two-line test string is inserted into the live editor and may be autosaved.
The only allowed button clicks are settings and clear prompt.

Read the toolbar title for the last result. `exact` means the text matched after
blur. `sync` records whether the price vanished in the same JavaScript turn as
the close click. `readySync` is the observed button state, never a submission.
In diagnostic 0.1.1, `waitMs` measures time to the first successful check of
panel closure and button readiness, including polling delay. **OK** means
the panel closed, the visible settings summary matched and cleanup finished.
A delayed close (`sync=false`) can pass. **STOP** or **ERR** requires
inspection. Never clear a draft that does not exactly match the diagnostic input.
Stop on a challenge. Restore your original mode and remove the temporary extension.

## Temporary three-scene check

Run `python scripts/scene_check/build.py NEW_DIR REF1 REF2 START END` from the checkout.
Use a new private directory outside the repo. The four exact local project image
names are embedded in that directory's worker. Never publish the generated package.
Add `--tail-only` for a single 10-second start/end check. Its toolbar
result reports `exact_pixels` if it used the pixel comparison successfully.
Load only NEW_DIR in Chrome. Disconnect the regular extension first.

Keep the same Chinese project active, its target tiles visible and its ordinary
composer empty with Agent off. Start with Nano Banana 3 and Omni 1.2 Flash
selected for their respective modes and portrait framing. Click Scene Check
once per scenario. The three toolbar numbers correspond to two references,
a 13-second start frame and a 10-second start/end pair. Inspect the toolbar
title for the displayed quote and cleanup status before each next click.
The build removes paid dispatch and native communication. It writes fixed
test text into Flow and changes composer settings. It cannot check local
pause records. Do not resume a profile to run it.

If STOP or ERR appears, check the stage and inspect the draft before any
further action. Stop on challenges. No automatic retry or cleanup on ambiguous
input. Restore prior settings and remove the temporary extension afterwards.
