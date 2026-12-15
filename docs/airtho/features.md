# Custom Features Added in This Fork

_Last updated: 2026-10-28. Verify file paths and line references against current code —
the codebase moves faster than this doc._

## 1. Farm Post-Processor Script Hook

- `script_processing` bool column on `print_queue` — per-queue-item toggle to run a farm
  post-processor script before FTP upload.
- `post_process_script` setting (a path on the server) — configured in
  Settings → Workflow → Farm Post-Processor Script.
- Script interface: receives the temp `.3mf` path + `plate_id` as args, modifies the
  file in-place, exits 0 on success.
- `farm_cooldown_temp` setting — global bed release temp, passed as the script's 3rd arg.
- Frontend checkbox "Run farm post-processor" in the Print modal's schedule options
  (`frontend/src/components/PrintModal/ScheduleOptions.tsx`).
- The concrete script used is `scripts/farm_process.py` — see item 2 below.

### 1a. Per-print farm post-processor options (added 2026-10-28, branch `feature/farm-postproc-options`)

- **Why:** cooldown temp / push / flex tuning was global-only (Settings) or hardcoded in
  the script, so trying a different value for one awkward part meant changing the farm.
- **UI:** when "Run farm post-processor" is checked the options panel is open by default
  (summary `35°C · F2000 · 3 flex` on the right of the checkbox collapses it): cooldown
  temp, push speed, push X centre (blank = auto), lane offset, bed flex cycles, flex speed,
  bed drop — all prefilled with the defaults, so the normal case is just clicking past. A green dot
  marks a customized item; "Reset to defaults" clears it. Works in create and edit mode.
- **Storage:** `print_queue.script_options` TEXT column (JSON), **sparse** — only fields
  that differ from the default are stored. Unset fields fall through at dispatch time, so
  an untouched item keeps following the Settings cooldown even if that changes later.
  Schema `FarmScriptOptions` in `schemas/print_queue.py` carries conservative ranges
  (cooldown 20–80°C, push 300–6000, lane 0–120, push X 10–246, flex 0–10 cycles,
  flex speed 60–1200, bed drop 1–46mm); out-of-range → 422.
- **Bed drop safety (added 2026-10-28):** `flex_drop` = mm the bed drops past the FarmLoop
  clip each flex cycle (default 20 → flex bottom Z224). The clip engages at `flex_z` Z204 and
  the bed bottoms out at Z256 (`BED_Z_FLOOR`). The script hard-caps the flex bottom at
  `FLEX_Z_SAFE_MAX` = Z250 (6mm clear of the floor) regardless of the requested drop, so
  46mm is the deepest drop it honours; the UI/API range matches that cap. If `flex_z` is
  ever recalibrated, the 46 limit in the schema and the UI field needs updating with it.
- **Dispatch:** `print_scheduler.py` passes the parsed dict to `apply_farm_post_process`
  (`services/farm_post_process.py`), which uses `cooldown_temp` in place of the setting
  and appends `--push-speed/--lane-offset/--push-x/--flex-cycles/--flex-speed/--flex-drop`
  for set keys.
- **Defaults live in two places:** the script's `main_inplace()` and
  `FARM_SCRIPT_DEFAULTS` in `frontend/src/components/PrintModal/types.ts` (display only).
  Change both together.
- **Not exposed on purpose:** `flex_z` — the FarmLoop clip's physical engage height is
  calibration, not per-print tuning. Lane-clear sweeps stay hardcoded at F2000
  (`push_speed` only sets the centre lane, as before). Bulk edit doesn't touch options.

## 1b. "Prefer Recently-Used Spool" Filament Preference

Commit `7a953506`, deployed 2026-06-12.

- **Why:** the farm runs non-BBL spools with no RFID, so AMS reports `remain=-1` and the
  existing upstream `prefer_lowest_filament` feature is a no-op for those slots. Goal:
  when multiple AMS slots hold a compatible filament, keep feeding the slot the printer
  last used, so one spool finishes before the next starts (instead of round-robin
  wasting partial spools).
- **Setting:** `prefer_recently_used_filament` bool (Settings → filament tracking, next
  to Prefer Lowest). A separate toggle; takes precedence over `prefer_lowest_filament`
  when both are on.
- **Signal used:** the printer's `PrinterState.last_loaded_tray` (falls back to
  `tray_now`) — this survives the unload→255 transition at print end and follows the AMS
  through a mid-print runout auto-fallback, so it reliably points at the spool
  physically in use. It resets on service restart, at which point behavior falls back to
  slot-position order until the first completion re-establishes it (no persistence
  across restarts by design — see the "reverted" note in 1c for why nothing more elaborate was added here either).
- **Backend:** `print_scheduler.py` — `_prefer_recent_sort_key`;
  `_match_filaments_to_slots` gained `prefer_recent`/`preferred_tray` params (applied at
  both sort call sites, including the `tray_info_idx` subset);
  `_compute_ams_mapping_for_printer` reads the setting + `last_loaded_tray`. **Key
  detail:** `check_queue` forces `needs_mapping=True` when the setting is on, at both
  dispatch sites, so a cached/baked mapping can't defeat it — non-RFID slots never
  validate as "empty," so the normal auto-remap path wouldn't otherwise fire.
- **Trade-off, explicit:** while this setting is on, a slot manually chosen in the Print
  modal and then queued gets overridden at dispatch time. This is intentional for the
  lights-out farm path; "Print Now" (immediate dispatch, not queued) is unaffected.
- **Frontend:** toggle in `SettingsPage.tsx` (i18n keys `preferRecentlyUsedFilament` /
  `...Desc` in `en.ts`), field in `api/client.ts`. Preview parity in
  `useFilamentMapping.ts` was deliberately **not** done — optional, since the farm/queue
  dispatch path is backend-authoritative and the preview is cosmetic.
- **Tests:** `TestPreferRecentlyUsedFilament` in `test_scheduler_ams_mapping.py` (7
  cases including auto-switch and precedence-over-`prefer_lowest`).
- Bundle at time of ship: `index-BDZcMu3C.js`.

## 1c. SD-Card HMS Auto-Clear

Added 2026-06-29, committed 2026-07-02 as `1afe3156`.

> **Moved 2026-11-19 (v1.3.1 sync)** into `_auto_clear_sdcard_faults()` in `main.py`,
> called before upstream's notified-fault bookkeeping. Upstream #3226/#3486 report a fault
> only once per 10 minutes and remember it across restarts, so clearing only "new" faults
> (the original placement below) would leave a repeat uncleared and the HMS dispatch gate
> closed. Throttled to one clear per printer per 30 s; now has tests
> (`test_sdcard_hms_auto_clear.py`). The rest of this entry is the original design record.

- **Why:** transient SD/MicroSD read/write HMS errors (especially `0500_C010`) spam a
  notification on every MQTT push and, worse, block the dispatch gate (any HMS at
  severity ≤2 counts as "not idle" in `_is_printer_idle`) until a human clicks "Clear
  HMS." On unattended farm hardware that's a stuck queue for no real reason — the fault
  is transient and self-clearing.
- **Rejected first draft — read this before proposing anything similar:** an earlier
  version of this feature added a whole parallel system: a scheduler state machine
  (`_recover_sdcard_for_printer` / `recover_sdcard_now`), a per-printer cooldown/lockout
  dict, a `force_reconnect` escalation path, a new `auto_recover_sdcard_errors` settings
  toggle plus frontend control, and an `HMSError.short_code` property. **Brendan
  rejected this outright** — the ask was to implement it the way BamBuddy already works,
  not bolt on new machinery. The entire draft was reverted via `git checkout`.
- **What actually shipped: a single ~28-line additive diff in `backend/app/main.py`,
  nothing else.** It mirrors the existing `_HMS_FAILURE_REASONS` /
  `_HMS_NOTIFICATION_SUPPRESS` module-level-set pattern that was already in the file:
  - A module-level set `_HMS_SDCARD_AUTO_CLEAR` (next to `_HMS_FAILURE_REASONS`, ~line
    412): `0500_C010`, `0500_402F`, `0500_800E`, `0500_8013`, `0300_800E`. Codes that
    need physical intervention (no card / full / write-protected) are deliberately
    excluded so those still notify a human.
  - Inside the **existing** HMS handler `on_printer_status_change`'s per-error loop,
    right after `short_code` is computed and before the description/suppress check: if
    `short_code in _HMS_SDCARD_AUTO_CLEAR`, call the **existing**
    `printer_manager.get_client(printer_id).clear_hms_errors()` once — guarded by a
    `sdcard_cleared` flag, since `clean_print_error` acknowledges the whole error list at
    once — then `continue` to skip the notification for that error.
- **Explicitly not added:** no reconnect logic, no settings toggle, no scheduler
  changes, no frontend changes, no new tests (the analogous
  `_HMS_NOTIFICATION_SUPPRESS` behavior has none either — consistency with existing
  test coverage, not an oversight). The existing `_notified_hms_errors` debounce
  naturally limits clears to once per newly-seen occurrence; clearing the error unblocks
  the dispatch gate on its own via the existing severity check.
- **Lesson, stated plainly for future work in this area:** match BamBuddy's existing
  patterns and architecture. Don't invent a parallel subsystem, extra hooks, or a new
  toggle unless specifically asked for one. Grep for the nearest existing analogous
  feature first.
- **Known pre-existing, unrelated test failures** as of this feature's development:
  `TestPrePrintFailureCompletion::test_initial_failed_does_not_trigger_completion` and
  `test_idle_to_failed_does_not_trigger_completion` in `test_bambu_mqtt.py`. These encode
  the *pre-Fix-1* "FAILED shouldn't trigger completion" expectation that Fix 1 (commit
  `71facf20`, see [`fixes.md`](fixes.md)) deliberately removed. If you see these failing,
  it's not this feature's fault — but also verify they haven't been fixed/removed since,
  rather than assuming this note is still accurate.

## 1d. Sequential-Wrap Spool Order + Cross-Restart Persistence

Extends 1b. Added 2026-07-09. Rides on the **same** `prefer_recently_used_filament`
toggle — no new setting (per the 1c lesson). Two changes:

- **True sequential-wrap order.** When the currently-drained spool depletes, the next
  slot is chosen by clockwise distance *to the right* of it, wrapping past the top slot
  back to the lowest — i.e. starting on spool 2 the order is **2 → 3 → 4 → 1**, not the
  old ascending-from-slot-1 fallback (which gave 2 → 1). The preferred slot itself still
  floats to the front (distance 0) so a spool is drained fully before moving on.
  - **Backend:** `PrintScheduler._prefer_recent_sort_key` now returns
    `((gtid - preferred_tray) % _AMS_SLOT_COUNT, slot_order)` when both are in the regular
    AMS range, else the old `(0 if is_preferred else 1, slot_order)` fallback.
  - **`_AMS_SLOT_COUNT = 4`** — assumes the farm's single 4-slot AMS. Slots outside 0–3
    (AMS-HT ≥128, external 254, multi-AMS) skip the wrap and use the plain fallback. If
    the farm ever runs multiple AMS units, this modulus needs revisiting.
- **Persistence across jobs *and* restarts.** The active spool is persisted so a fresh
  job resumes on it. New `printers.active_spool_tray` column (nullable int, global tray
  id). Mirrors the `awaiting_plate_clear` persistence path exactly:
  `printer_manager.set_active_spool_tray` (writes on change only) /
  `get_active_spool_tray` / `_persist_active_spool_tray` (via `run_with_retry`) /
  `load_active_spool_tray_from_db` (called from `main.py` startup next to
  `load_awaiting_plate_clear_from_db`). Migration: `ALTER TABLE printers ADD COLUMN
  active_spool_tray INTEGER` in `run_migrations`.
  - **Where it's captured:** primarily `main.on_printer_status_change` — every status
    push, if `state.last_loaded_tray` is a valid physical tray, calls
    `set_active_spool_tray` (which no-ops unless it changed). So a **mid-print AMS
    auto-switch** (runout fallback) updates the persisted pointer to whatever slot the AMS
    chose, promptly, not just at the next dispatch. `_compute_ams_mapping_for_printer`
    also persists the live tray at dispatch (belt-and-suspenders) and, when the live tray
    is unknown (idle/fresh after a restart), seeds `preferred_tray` from the persisted
    pointer instead. Together these fix the old "resets on service restart" caveat from 1b.
- **Design intent (per Brendan, 2026-07-09):** we deliberately do *not* try to control
  which slot the AMS switches to mid-print — that's the firmware's call and that's fine.
  The only requirement is that when the AMS *does* switch, our "last used spool" tracks
  what it chose. The per-push capture above is what satisfies that.
- **Known limitation (unchanged from 1b):** BamBuddy still only *chooses* spool order at
  **job-dispatch boundaries** (via the wrap sort key). The strict 2→3→4→1 order is a
  dispatch-time choice; a mid-print fallback slot is the AMS firmware's pick — we just
  follow and persist it. On all-identical non-RFID spools the firmware treats the slots as
  interchangeable, so mid-print hops won't follow "to the right" — by design, we don't care.
- **Tests:** `TestPreferRecentlyUsedFilament` (wrap-advances-right, wrap-top-to-first,
  full 2→3→4→1 cycle, holds-current-when-loaded) in `test_scheduler_ams_mapping.py`;
  `TestActiveSpoolTrayPersistence` (in-memory + DB round-trip + restart rehydrate) in
  `test_scheduler_clear_plate.py`.
- **Committed** 2026-07-09 as `67ee4773`. `prefer_recently_used_filament = true` on
  airtho-server (`/opt/bambuddy/data/bambuddy.db`); farm printers 3DP 2/3/4. If you're
  diagnosing spool-order behavior, confirm the `printers.active_spool_tray` column
  actually exists in the server DB (the migration runs on service start after deploy).

## 1e. Rescan Spools Between Prints

Added 2026-12-15 (commit `cadd90dfe`). The read signal is confirmed on one P1S; the
full rescan has **not yet run on a real printer**, see "Checked on hardware".

- **What it does:** after every print, re-reads the RFID tag of every occupied AMS slot, one
  at a time. The queue does not start another print on that printer until all of them have
  been read.
- **Setting:** `rescan_spools_between_prints` (Settings → Filament → Filament checks),
  **off by default**, applies to all printers.
- **How it holds the queue:** `printers.needs_spool_rescan`, persisted like
  `awaiting_plate_clear`. `main.py` raises it when a print starts and again when it ends
  (any outcome), whether or not the setting is on, so turning the setting on takes effect
  for printers that are already idle. `_is_printer_idle` returns False while it is up and
  the setting is on. Every Bambuddy print goes through that gate.
- **How it rescans:** `PrintScheduler._start_spool_rescans` runs every pass, including with
  an empty queue, and starts `services/spool_rescan.py` on a printer that could otherwise
  take a job. It waits for the plate-clear gate, HMS faults, uploads and the post-dispatch
  hold, and for `usage_tracker.is_completing`, because usage booking reads the same
  `remain` values a re-read refreshes.
- **What counts as read:** the printer reporting the read (`ams_status` main = 2, or a bit in
  `tray_reading_bits`) and then reporting it over. The `ams_get_rfid` acknowledgement is not
  enough; it comes before the AMS moves. A spool with no tag counts once the AMS has finished
  trying. `ams_status` resting at 768 (main 3, assist) is not a read.
- **Loaded filament is unloaded first.** The AMS cannot turn a loaded spool. The farm end
  G-code already unloads (`T255`); this covers cancelled prints, after the plate is confirmed
  clear. It heats the nozzle and moves the toolhead.
- **When it fails:** two attempts per slot, then the printer stays held, the waiting job shows
  `Spool rescan failed on <printer>: <slot>: <why>` and sends the normal "job waiting"
  notification. It tries again every 5 minutes. Turning the setting off releases the queue at
  the next scheduler pass. There is deliberately no "give up and print anyway" timeout: the
  request was to block until every spool is read.
- **Not covered:** prints started at the printer's screen or sent straight from Bambu Studio;
  Bambuddy cannot block those. An AMS that is drying refuses the read, so the queue waits for
  it (the farm's AMS units do not dry).
- **Checked on hardware:** one slot re-read on 3DP 2 (P1S, firmware 01.10.00.00, nothing
  loaded) on 2026-12-15. `tray_reading_bits` went to `8` (slot 4) 6.6 s after the command and
  back to `0` at 32.8 s; `ams_status` was never sent, so the bits are the only signal there.
  Meanwhile the slot's data went blank and `tray_now` briefly named slots 3 and 4 with nothing
  loaded. The messages are replayed in `test_sequence_recorded_from_a_p1s`. Not tried: several
  slots in a row, and unloading first. If a printer reports neither signal, its rescans fail
  with "the AMS did not start reading" and its queue stays held.
- **Does not refresh the remaining amount here:** `remain` was `-1` (not reported) before and
  after that re-read.
- **Tests:** `backend/tests/unit/test_spool_rescan.py`.

## 2. `scripts/farm_process.py` — Farm Loop End Sequence

Cherry-picked from `airthos/print-farm`, adds the farm's end-of-print loop sequence.

- **What it does:** strips the stock `MACHINE_END_GCODE_START` block and injects: a bed
  cooldown loop (`M190` at **35°C** — raised to 40°C on 2026-06-12 (commit `1d5d3c6c`),
  then reverted back to 35°C on 2026-07-02 (commit `910c5319`) after the farm reported the
  plates weren't cooling enough at 40°C to release cleanly; 40 iterations) → `M140 S0`
  (clears the bed setpoint so the UI shows 0°C, not a leftover 25°C) → a bed-flex sequence
  (Z204↔Z224, three cycles, now at a deliberately slow **300 mm/min** as of 2026-07-02 —
  was 600 mm/min, same as every other Z move in the script; slowing just the flex gives
  the plate more time to bend against the clip instead of snapping through, for a cleaner
  release — controlled by the `flex_speed` param / `--flex-speed` CLI flag) → a part
  push-off sweep across center/right/left lanes, all at **2000 mm/min** since 2026-06-12
  (commit `509f5e02` — the center lane used to run at a "slow" 300 mm/min and now matches
  the other lanes; controlled by the `push_speed` param / `--push-speed` CLI flag).
  Note: the "40" in the `M190` loop is the **iteration count**, not the temperature —
  the temperature is the separate `cooldown_temp` param.
- **Plate-aware:** reads/writes `Metadata/plate_{N}.gcode` and
  `Metadata/plate_{N}.gcode.md5` for the correct plate — see Fix 4 in
  [`fixes.md`](fixes.md) for why this needed a dedicated fix.
- **Call signature:** `farm_process.py <path_to_3mf> [plate_id] [cooldown_temp]
  [--push-speed N] [--lane-offset MM] [--push-x MM] [--flex-cycles N] [--flex-speed N]
  [--flex-drop MM]` —
  `plate_id` defaults to `1`, `cooldown_temp` to 35. The flags carry the per-print
  overrides from 1a; with none passed the output is identical to before.
- **Archive behavior:** BamBuddy's archive stores the **original, unmodified** library
  file. The farm script only ever runs on a temp copy that gets FTP'd to the printer.
  So the archive viewer showing unprocessed gcode is expected, not a bug — don't
  "fix" this without understanding why it's intentional (archives are meant to preserve
  the source-of-truth file).

## 3. Sentry Mode — Per-Job Camera Recording + Interval Snapshots

_Added 2026-07-02; playback rearchitected twice, current form landed 2026-07-09/10._

Two independent camera-logging features, both off by default, configured in
Settings → Sentry:

### 3a. Per-job recording
Records camera frames for each print job — from dispatch through completion plus a
configurable post-roll — rather than 24/7. Sessions are keyed 1:1 to `print_archives`
rows. Settings: `sentry_enabled`, `sentry_retention_days` (default 7), `sentry_pre_roll_minutes`
(default 1 — **best-effort only**, see limitation below), `sentry_post_roll_seconds`
(default 60).

**Architecture:**
- `backend/app/models/camera_recording.py` — `CameraRecordingSession` (one row per
  archive) + `CameraRecordingFrame` (frame index). Frames are packed into one
  `.framelog` file per session (`data/camera_recordings/{printer_id}/{archive_id}.framelog`,
  format `[4B length][8B ts_ms][JPEG bytes]`), not one file per frame — at farm scale
  that would be hundreds of thousands of files/week.
- `backend/app/services/camera_recorder.py` — subscribes to the printer's existing
  `MjpegBroadcaster` (`camera_fanout.py`) as a **pinned** subscriber, so it can never
  be evicted by an unrelated viewer's "stop camera" call, and live viewers can still
  use the camera while a recording is active (they share the same upstream connection).
  Runs a watchdog that closes the session (`status='orphaned'`) if the print never
  reaches `RUNNING` or the printer disconnects for too long — required so a pinned
  subscriber can never wedge camera access to a printer forever. Also retries with
  backoff (5s, up to ~5 min) if the camera upstream disconnects mid-print instead of
  giving up permanently — this was a real production bug (see Fix log below).
- Hooked into `on_print_start` (3 call sites), `on_print_running_observed`
  (restart-recovery), and `on_print_complete` in `main.py`, plus
  `reconcile_on_startup()` for backend restarts mid-print.
- `backend/app/services/camera_recording_purge.py` — retention sweeper, respects a
  per-session `keep_forever` flag.
- `backend/app/api/routes/camera_recordings.py` — per-recording: list / frames /
  frame-image / chunk-pack (`frames/pack/{chunk}`, see Playback architecture below) /
  thumbnail / download / keep-forever / delete; per-printer snapshots list + image;
  global: storage summary (per-printer breakdown, same shape as the general
  storage-usage endpoint the Settings UI uses) and clear-all.
- **Video export contract** (`camera_frame_pack.render_timelapse`, `230253fb`): the
  timelapse download is always **exactly 60s at 30fps (1800 frames) in the camera's
  native resolution**, whatever the print's length — a 24-minute job and a 209-hour
  session both export as the same one-minute clip. It replaced a fixed 100x speed
  multiplier at half res, which made export length unpredictable and pushed *every*
  frame through Pillow (unusable on a 277k-frame recording). Frames are sampled over
  **gap-capped elapsed time**, not ordinal position: capture is bursty (startup/leveling
  runs near 30fps, the print body is one frame every 1–2s), so ordinal sampling would
  hand the startup burst most of the minute. Recordings shorter than 1800 frames hold
  frames (hardlinked) rather than coming out short. Frames go to ffmpeg as their
  original bytes; only one whose dimensions differ from the first frame is resampled,
  because the `image2` demuxer needs a uniform size. Budget: ~40s render, ~40MB out at
  1280x720 (`preset medium`, `crf 23`). Playback chunks are still half-res — this
  changed the *download* only.

**Known limitation:** true pre-roll (frames from *before* the camera connection opens)
isn't physically possible without holding every printer's camera connection open 24/7,
which defeats the point of event-triggered recording — nothing is watching an idle
printer between jobs, so there's nothing to buffer from. `sentry_pre_roll_minutes` is
honored on a best-effort basis only (recording starts as early in the dispatch pipeline
as possible, not literally N minutes ahead).

### 3b. Interval snapshots
Independent, much simpler feature: captures one snapshot per active printer on a fixed
schedule (5/10/30/60 min, configurable), regardless of print state — a basic ambient
check-in even when nothing is printing. Settings: `sentry_interval_enabled`,
`sentry_interval_minutes` (default 30), `sentry_interval_retention_days` (default 30).
Storage is tiny by comparison — a few GB/month for the whole farm even at 5-minute
intervals — since it's sparse sampling, not continuous capture.

- `backend/app/models/camera_recording.py::CameraIntervalSnapshot` — one row + one
  JPEG file per snapshot (file count is never a concern at this sampling rate).
- `backend/app/services/camera_interval_capture.py` — polling loop; reuses
  `try_get_active_buffered_frame()`/`is_stream_active()` (the same pattern the
  existing manual-snapshot route uses) to avoid opening a second camera connection
  when a live viewer or the per-job recorder is already using it.
- Settings UI includes a live storage estimate (client-side calculation, not a real
  usage query) so the interval/retention tradeoff is visible before committing to it.

### Frontend
- Sidebar nav: "Sentry" (Radar icon; started life as a standalone "Cameras" page,
  `9e60f7ee`, renamed when recording landed). The page (`pages/CamerasPage.tsx`) is
  the per-printer timeline only; the live Grid view (`CameraGridTile.tsx`) was removed at
  the v1.3.1 sync in favour of upstream's Cam Wall, which the page links to. The timeline is
  (`components/camera-timeline/CameraTimelineView.tsx` — 24h rail with mini-previews,
  scrubbable job and standby clips, mini timeline, plate overlay, speeds up to 100x,
  per-frame snapshot download, timelapse download).
- Settings → Sentry shows recording storage as a per-printer breakdown against the
  server's total disk (`b373433d`).

### Playback architecture (third generation — read this before touching the player)
The player went through three architectures in one week (2026-07-02 → 07-09). Know why
the first two died before proposing anything resembling them:
1. **Per-frame JPEG `<img>` swap** (2026-07-02) — needed every frame preloaded into the
   browser HTTP cache to avoid flicker; fine for short prints, unworkable for
   multi-hour recordings (tens of thousands of individual fetches).
2. **All-intra HLS video** (2026-07-07/08, `256ecdd1` … `9ba6f274`) — ffmpeg-transcoded
   segments. A long fix chain (per-segment PTS resets, CSP `worker-src` for hls.js,
   hls.js `Infinity` config breakage, buffer-window hangs) never made it reliable: any
   segment failure or PTS gap froze playback "buffered-but-frozen" indefinitely.
3. **Chunked image-sequence player** (current, `f61eb3b3`, 2026-07-09) — the timeline
   draws half-res JPEGs on a `<canvas>`, fetched in fixed 50-frame chunks from
   `.../frames/pack/{chunk}` (`backend/app/services/camera_frame_pack.py`), keeping a
   bounded buffer window near the playhead. Chunks are packed lazily from the existing
   framelog on first request and disk-cached — no pre-encode, no migration for old
   recordings, and no codec buffer that can stall. Chunk membership is by ordinal
   position ordered by `seq` (not by seq value), matching the client's frame-array
   index so seq gaps can't desync the two. `CHUNK_FRAMES = 50` in the backend must
   match the frontend player's constant.

### Fixes applied post-launch (for the historical record)
1. **Settings not persisting** — the Settings page's debounced auto-save uses a
   hardcoded field list for both change-detection and the save payload; the `sentry_*`
   fields were never added to either, so toggling the switch updated local UI state
   only and was silently discarded on refresh.
2. **Frames returning 401** — two separate causes, both now fixed: (a) the frame-image
   endpoint required full session auth but loads via `<img src>`, which can't send
   `Authorization` headers — switched to the same stream-token scheme the live camera
   view uses; (b) a **global auth middleware** in `main.py` blocks every `/api/*`
   request unless the path matches an allowlist (`PUBLIC_API_PATTERNS`) — the existing
   camera stream/snapshot routes are on it, the new frame/snapshot-image routes weren't.
   Added narrow patterns (`/frames/`, `/snapshots/`) — deliberately not the broader
   `/recordings/`, which would have also exempted the keep-forever/delete endpoints
   from real permission checks.
3. **Recording captured ~12 frames then went dark for the rest of a 37-minute print** —
   the pump exited silently and permanently on the first camera disconnect (caused by a
   backend restart during deploy), while the session stayed marked "active" until the
   print naturally completed. Root-caused live against production logs/DB. Fixed with
   the reconnect-with-backoff logic described above.
4. **`reconcile_on_startup()` UNIQUE-constraint crash** — it called `start_session()`
   without `resume_row=`, which tried to `INSERT` a `CameraRecordingSession` row that
   already existed. Caught by a dedicated regression test before it hit production.
5. **Recent prints missing from the detail timeline (2026-10-28)** — every print from
   early October on was drawn on the wrong printer, weeks in the past. `print_archives.id`
   isn't `AUTOINCREMENT`, so hard-deleting the newest archive hands its id to the next
   one; `delete_archive` never removed the recording (its `ondelete=CASCADE` is inert —
   SQLite FKs are off), and `start_session`'s revive-a-leftover-row path (meant for a
   watchdog-killed earlier attempt at the *same* job) picked up the deleted job's row and
   appended the new print to it, keeping the old `printer_id`/`started_at`. Fix:
   `ArchiveService.delete_archive` now purges the recording via
   `camera_recording_purge_service.delete_one`, and `start_session` only revives a row on
   the same printer that started after the archive row was created — otherwise it purges
   it and starts fresh. One-off repair (run with the service stopped): sessions 248–251
   (archives 435–438) lost the deleted jobs' frames, had seqs renumbered from 0 and
   printer/started_at corrected; framelog bytes were left in place (offsets unchanged,
   retention reclaims them). Five recordings whose archives no longer existed were
   deleted. Considered and rejected: migrating `print_archives` to `AUTOINCREMENT` —
   a SQLite table rebuild of the busiest table for a problem fixed at both ends anyway.
   Not fixed: several queue items can share one archive (reprints — archive 434 had
   seven across three printers), and they still share one recording.

The 2026-07-06 → 07-10 fix chain after this list is recorded in the commit log rather
than itemized here — notably the recording-resume/orphaning cluster (`ce331fdd`,
`8d4938e3`, `53c876ce`, `ab23979f`, `3c6bd380`), the inflated-duration and
orphaned-mislabeling corrections (`2c361722`), and the entire HLS detour (see Playback
architecture above). `git log --oneline -- backend/app/services/camera_*` is the
authoritative list.
