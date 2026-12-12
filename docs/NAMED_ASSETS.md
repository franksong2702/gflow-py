# Named assets in MCP

Use an exact local name to reuse one completed Flow image or video in the same
MCP server profile and project. These bindings are independent of Flow gallery
names and character presets.

1. Call `flow_asset_bind` with the full Flow `project_id`, a local `name`, the full
   `media_id`, and `kind` set to `image` or `video`. Names are case-sensitive and
   1–64 characters long. Start with a Unicode letter or number. Dots, underscores
   and hyphens are also allowed after the first character. Names use NFC
   normalization. For example, `主角-正面` and `hero.front` are valid names.
2. Call `flow_asset_lookup` with the same project UUID and name. Use the returned
   `media_id` as an ordinary UUID in existing tools or batch inputs. Use an image
   UUID in `refs` or `start_frame`, or a video UUID in `video_media_id` for an
   extension, edit, or frame save. Keep the resolved UUID in a batch manifest when
   resuming it. To use a replacement asset in a batch, submit a normal revision.
3. To replace a binding, include its current `revision` as `expected_revision` on
   `flow_asset_bind`. First bindings start at revision 1. Binding the same media
   again without `expected_revision` returns the existing revision. Conflicts
   require a fresh lookup before retrying.

Both tools read upstream to verify the media ID, kind, readiness, downloadable
output, and project membership. A missing project ID in the media response
triggers a project contents lookup. Lookup fails when verification fails,
including when the source asset is no longer available. That error includes the
binding revision in `error.details.revision` so a caller can explicitly replace it.
A verification response describes the asset at the time of the call. Both tools submit zero generations.

The server profile is fixed when it starts. The store is local to
`$GFLOW_HOME/profiles/<profile>/named_assets.sqlite3` (`GFLOW_HOME` defaults to
`~/.gflow`). SQLite serializes revisions to a binding. The stored fields are the
profile name, project UUID, name, media UUID, kind, and revision. Both tools return
those binding fields after successful verification.
