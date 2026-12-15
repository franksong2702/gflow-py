# Chrome project quotes (experimental)

For desktop Google Chrome on macOS and Linux. This opt-in CLI path uses an existing
Chinese Flow project tab. It changes composer settings and selects project images
to read the displayed price. The native bridge has no generation, upload or download command.
It does not change the default CLI or MCP execution path. Offline fixtures cover
the protocol and page logic. Live Chrome compatibility and risk outcomes are unverified.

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
A virtualized picker may show fewer items than the gallery. Pick names visible
in both. Confirm the target before passing the returned project ID explicitly.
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
The adapter checks ordered thumbnails, not media IDs. It reads visible seconds
after each slider step. If the slider does not respond, set the duration manually.
On success it clears its own temporary selections. Settings may remain changed.
On failure check the reported stage and inspect the draft for partial selections. A quote times out
after 22 seconds. A timeout or disconnected CLI cancels that quote without
automatically starting another one. A new request requires a fresh action check. A visible risk challenge
stops the operation and a reported risk pauses the configured profile.
Do not retry or change accounts after a challenge.

## Existing originals in Chrome (0.1.5)

Open an existing Chinese Flow editor and leave it unchanged. Click the toolbar
icon once to identify the current item. The down arrow means the selection is
armed. Wait at least 600 ms and click the icon again within 20 seconds to request
the original. A changed document, editor address, title or media type invalidates
the original selection. An expired selection requires fresh confirmation.

Only the download button's own menu and exactly one enabled **2K 原始大小 (2K)**
or **720p 原始尺寸** entry are accepted. GIF, remaster and upscale options are
excluded. This local toolbar gesture does not invoke the native host, clear
a pause, or enable any CLI or MCP operation. If a challenge appears, stop.
A request is not a file receipt. Check Chrome downloads before doing anything
else. The extension does not read download history, infer a file from the newest
entry, or use an editor UUID as proof of a generation. It cannot determine
whether the editor contains unsaved edits. Use only an unchanged original.

## Permissions, upgrades and removal

The extension uses activeTab, scripting and nativeMessaging. It targets the clicked
project document, does not request cookie access and does not open a TCP listener.
Local processes running as your OS user can request quotes while connected.
Click again to disconnect. Navigation or closing the tab disconnects the bridge.
It stops accepting new requests after 15 minutes. There is no automatic fallback.
Omitting `--extension` uses the separate Playwright path.

After upgrading the Python package, disconnect, run `gflow -p NAME extension upgrade`
and reload the extension in Chrome. This replaces the bundled copies and launcher.
To remove, disconnect and remove the extension in Chrome. Check the registration
below points to your `GFLOW_HOME/chrome-quote/host` before removing that registration
and the dedicated `chrome-quote` folder. Keep your profiles and pause records.

- macOS — `~/Library/Application Support/Google/Chrome/NativeMessagingHosts/org.gflow.quote.json`
- Linux — `~/.config/google-chrome/NativeMessagingHosts/org.gflow.quote.json`
