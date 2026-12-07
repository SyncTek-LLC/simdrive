# Changelog
<!--
 Audience note: this file is the canonical changelog and is rendered to the
 public marketing site (simdrive.dev/changelog/) and PyPI. Write entries for
 end users.

 A sanitizer (sanitizeForPublic in the simdrive-site repo's
 scripts/apply-release.mjs and a mirrored copy in the engine's
.github/workflows/dispatch-downstream-on-release.yml) strips internal
 context — initiative IDs, internal paths, internal codenames, customer
 identifiers — on the way to the rendered site. The sanitizer is a
 BACKSTOP, not a license: prefer to write the entry for users; let the
 filter catch what slips through.
-->

## [Unreleased]

### Fixed
- A running MCP server now picks up new simdrive code without `/mcp`. When the
  code on disk changes (a new commit in an editable install, or a newer
  installed version), the server finishes its reply, waits until no call is in
  flight, no recording is open and no session was used in the last 10 minutes,
  and exits. Your MCP client starts it again on the next call. Open sessions
  end with the old server; call `session_start` again. Set
  `SIMDRIVE_NO_AUTO_RESTART=1` to keep the old warning-only behaviour.

## [1.0.0b15] — 2026-11-30

Upgrade note: pool simulators must have unique names, and only one simdrive
process can hold a simulator at a time (`udid_leased`). Secret redaction is on
by default; recordings with typed secrets need `SIMDRIVE_REPLAY_SECRET_<KEY>`
at replay. New tool: `relaunch` (42 tools).

### Added: one simdrive session per simulator across processes

- `session_start` takes a lease file `~/.simdrive/locks/<UDID>.lock` (pid, pid
  start time, session id, device name and OS) before it boots or launches
  anything, and fails with `udid_leased` while another live simdrive process
  holds it. A lease whose process has exited, or whose pid now belongs to a
  different process, is taken over. `session_end` releases it.
- When the harness simulator pool has a live lock on the UDID, only the
  session that claimed it (same `CLAUDE_CODE_SESSION_ID` or
  `HARNESS_SESSION_ID`, or a descendant of the claiming process) may start a
  session; others get `udid_held_by_harness`. With no session id to compare,
  the start is allowed and `harness_lock.status` says `unverified`.
- The accessibility routing check now counts sessions in other simdrive
  processes through their leases.

### Fixed: a tap that cannot be placed is an error

- `tap` returns `tap_point_unavailable` instead of `ok: true` when its point
  cannot be computed: a point off the screenshot, a device screen size that
  cannot be read or is zero, no usable Simulator window, or (real devices) a
  pixel-to-point scale WDA cannot report. Replay taps fail the same way.
- `tap` now reports the point it actually sent in `screen_x`/`screen_y`, with
  `coordinate_space` (`device_points` or `mac_screen_points`), instead of
  `(0, 0)`.
- On real devices, `swipe` and the other gestures still fall back to scale
  1.0 when WDA cannot report the window size; `tap` no longer does.

### Added: launch arguments, environment, defaults seed, and `relaunch`

- `session_start` takes `launch_args` (array), `env` (object; passed to the app
  as `SIMCTL_CHILD_<NAME>`) and `seed` (NSUserDefaults written before launch,
  every key verified on disk, else `seed_unverified` and no launch).
  Simulator only.
- New tool `relaunch`: terminates and relaunches the session's app, with new
  `launch_args`/`env`/`seed` or the previous ones, verifies the launch and
  clears cached marks.
- Each launch is appended to `launches` in `session.json` with its pid,
  arguments, environment (secret-looking names masked), seed and launch
  verification.

### Changed: type_text checks its own result

- When host accessibility reports that no text field has focus, `type_text`
  returns `no_keyboard_focus` before sending anything, instead of
  `dispatch_succeeded: true`. `require_focus=false` turns the check off.
- A value for a secure field (or any `secret=true` value) is pasted with
  Cmd-V instead of keyed one character at a time, and the simulator pasteboard
  is cleared afterwards, also when the paste fails.
- `length_check` reports the character count accessibility reads back from the
  field. A short count in a secure field returns `ok: false` with
  `typed_length_mismatch`; in a plain field it is reported only, because
  autocorrect can change the length.

### Added: secret redaction, on by default

- Every simulator screenshot is captured to a private temporary folder, secure
  text fields are painted black, and only then is the PNG written to the
  session or recording. When host accessibility cannot classify the screen,
  OCR bullet runs are masked instead and the `redaction` block in `observe`
  says so.
- A value typed into a secure field, typed with `secret=true`, or typed into a
  field that cannot be classified is stored as `<REDACTED:length=N>` in
  `actions.jsonl` and in recordings. Replay fills it from
  `SIMDRIVE_REPLAY_SECRET_<KEY>` and fails when that is not set.
- A tap on a Show/Reveal control next to a secure field is refused with
  `reveal_refused` unless `allow_reveal=true`.
- `SIMDRIVE_DISABLE_REDACTION=1` turns redaction off and prints a warning.

### Added: a complete session record

- `session_start` writes `session.json` in the session folder: UDID, device,
  OS, bundle id, launch arguments and environment, the launch-verification
  result, the simdrive version and git commit, the sha256 of the installed app
  executable and of `<App>.debug.dylib` when present, and the start time. The
  response includes its path as `session_json`. `session_end` adds `ended_at`.
- `actions.jsonl` now also gets rows for `observe`, `logs`, `app_defaults`
  (keys only), `set_app_defaults` (values under secret-looking keys masked),
  `dismiss_sheet` and `session_end`.
- A failed write to `actions.jsonl` or `session.json` is no longer ignored.
  The next response for that session carries
  `session_record: {degraded: true, errors: [...]}`.

### Fixed: accessibility reads the right simulator when several are booted

- Host accessibility now binds to a simulator by its exact device name and OS
  version. Two booted simulators of the same model and OS work side by side
  when their names differ; pool simulators must have unique names (see
  README, "Several simulators on one Mac").
- When two booted simulators share a name and OS, accessibility calls refuse
  with an ambiguity error instead of reading or acting on whichever window
  came first, and `observe` falls back to OCR.
- `pyobjc-framework-ApplicationServices` is now a declared dependency. A
  fresh `pip install simdrive` did not include it, so host accessibility was
  unavailable and `observe` used OCR only.
- `observe` keeps accessibility marks when other sessions drive differently
  named simulators. Before, any second simulator session switched every
  session to OCR.

### Fixed: taps and typing work with Xcode 27

- Xcode 27 moved SimulatorKit into `Contents/SharedFrameworks`. The bundled
  input helper linked it from the old folder, so it failed to start and every
  tap, key and button press on a simulator failed. The helper now loads
  SimulatorKit at runtime from either location.
- The helper now uses the Xcode chosen by `DEVELOPER_DIR` or `xcode-select`
  instead of always using `/Applications/Xcode.app`.

### Fixed: replay reports a mid-run crash as a crash

- A crash partway through a replay now halts with `crash_detected`, even
  when the next step's screen check would otherwise have reported it as
  `drift` first. Previously the crash check ran only after the last step,
  so a crash at step 10 of 15 was reported as a screen mismatch at step 11
  and the crash report was never looked for. The result now names the step
  the crash followed (`crash_after_step`) and keeps the reason the replay
  would otherwise have given (`halt_reason_before_crash_check`).
- The simulator writes a crash report 15 to 40 seconds after the app dies.
  When a replay has failed and the app is no longer running, replay now
  waits for that report (up to 60 s) instead of checking once and finding
  nothing. Crash reports that are still being written are skipped. If the app is gone and no report arrives, the result is
  `app_exited`.
- Crash entries from the `crashes` tool now include `captured_at`, the time
  of the crash itself rather than the time the report was written.
- The crash check is now proven against a real crash: the bundled TestKit
  demo app crashes on the N-th tap when launched with
  `SIMDRIVE_CRASH_ON_TAP=N`, and a live test replays a 15-step recording
  into a crash at step 10. Real devices are not covered: replay looks for
  crash reports on the Mac, and a device's reports stay on the device.

### Fixed: `final_expect` tells an OCR misread from a real failure

- When an expected string is missing, replay reads the screen a second time
  and passes if either read contains it, the same two-read approach the
  recorded starting-state check uses.
- A string that is still missing gets a verdict: `final_expect_failed` when
  nothing close was read (high confidence when the accessibility tree was
  checked), or `final_expect_ocr_uncertain` when the text recognizer read
  something almost identical, such as "JAMES PATERSON" for
  "JAMES PATTERSON". Both still fail the run. The new `final_expect` block in
  the result lists, for each string, the nearest text read, its similarity
  and recognizer confidence, and the screenshot of every read. The
  `simdrive replay` CLI prints the same evidence.

### Security: dependency updates

- Pillow 13.0.0 (was 12.3.0), mcp 1.30.0 (was 1.28.1; includes the fix for
  CVE-2026-59951), certifi 2026.11.20 and dnspython 2.9.2. The Pillow and mcp
  minimum versions are raised so a fresh install cannot resolve the older
  releases.

## [1.0.0b14] — 2026-09-20

This release closes the biggest correctness gap in `version()`'s drift check,
clears two more dependency CVEs, and ships two larger features: AX-primary
perception (accessibility data as the primary source for `observe`, with OCR
kept as a permanent fallback) and a set of replay evidence upgrades, including
a headless CLI so a recording can be validated without a token-billed agent
session.

### Fixed: `version()` could report "current" while 8 commits behind

- `version()` compared two reads of the same installed package metadata
  against each other, so an editable install (`pip install -e .`, how every
  agent on this machine runs simdrive) reported `drift: false` no matter how
  far the working tree had drifted from `origin/main`. Measured live: a
  checkout 8 commits behind main, never bumped, reported no drift the entire
  time it was driving every iOS repo on the machine.
- `version()` now reads the editable install's source tree (via PEP 610's
  `direct_url.json`) and checks it against git directly: current sha, working
  tree cleanliness, and commits behind `origin/main`. It reports one of three
  states, never collapsed into each other: behind by N commits, current and
  verified, or could not be determined (with a reason: no origin remote, no
  `origin/main` ref, not a git checkout, and so on). The undetermined state is
  never reported as "current."

### Security: `anyio` CVEs cleared, `mcp` and `Pillow` pins tightened

- Bumped `anyio` 4.13.0 to 4.14.2, clearing CVE-2026-64847 and
  CVE-2026-63374.
- `mcp` and `Pillow` were already upgraded in the lockfile by a prior
  release, but `pyproject.toml` still carried open-ended lower bounds, so a
  fresh install or lockfile regeneration could silently re-resolve an older,
  vulnerable version. Both now carry upper bounds that pin the fix in place.

### Changed: retired commercial language removed from the PyPI listing

- The package description on PyPI still carried a speed claim and other
  metadata left over from when simdrive was sold commercially. Removed, now
  that the product has been retired as a commercial offering.

### Added: `tap` and `type_text` verify their own effect by default

- `tap` and `type_text` now default `verify_change` to true and return the
  result nested under `post_state` (marks, whether the screen changed, the
  SSIM delta, and the screenshot path), instead of requiring a caller to ask
  for verification and handle a flatter, collision-prone response shape.
- `tap_and_wait_keyboard` is now a thin wrapper over `tap`, so a scripted
  ten-step journey that previously needed 21 MCP tool calls now needs 11.

### Added: `observe`'s undocumented parameters are now declared

- `compact`, `confidence_floor`, and `mark_limit` were implemented and
  tested but missing from `observe`'s MCP schema, so no agent could discover
  them without reading source. All three are now declared.
- A general schema-to-handler sync guard was added so this class of gap gets
  caught automatically going forward. It already found three real gaps on
  its first run (the ones listed above).

### Added: `Mark` gains `source`, `role`, and `enabled`

- Every mark now reports whether it came from OCR or accessibility data
  (`source`), its accessibility role where known, and whether it is enabled.
- `english_like` (whether a mark's text reads as dictionary English) is now
  its own field instead of being folded into `confidence`, so an
  accessibility-backed mark can report high confidence even when its text
  does not look like a dictionary word.

### Added: AX-primary perception for `observe`, with OCR as a permanent fallback

- `observe` now reads the macOS accessibility tree for the simulator's own
  UI elements as its primary source, giving marks a real role, enabled
  state, and control rectangle instead of an OCR-guessed text box. OCR
  remains a permanent, visible fallback, not a one-time bridge: every
  observation reports which method produced it (`resolution_method`), and
  replay output now shows the method used per step.
- **Known limits:** this requires an actual on-screen Simulator window.
  Headless runs and multi-simulator setups stay on OCR. A later run in the
  same live acceptance session hit real staleness in the host's
  accessibility data; the fallback correctly dropped to OCR and reported
  why, rather than failing silently.

### Added: replay now checks more than a screenshot diff

- `final_expect`: a recording can assert specific text is present in the
  final screen, closing a gap where a small, meaningful on-screen change
  (a countdown-chip-sized difference, measured at the time) scored above
  the similarity threshold and was not caught.
- Crash cross-check: replay now checks for a crash produced during the run
  itself, not only at launch, and reports a distinct halt reason
  (`crash_detected`) so an operator can tell "the app crashed" from "the
  outcome changed" without reading logs. Crash-to-app attribution was
  tightened from a substring match to an exact bundle-id match, so a crash
  in a share extension no longer gets attributed to its host app.
- `simdrive replay <name> --json`: a headless CLI subcommand that runs a
  recording and prints a pass or fail result with a matching exit code, so a
  recording can be validated in a script or CI job without an agent session
  billing tokens for it.
- **Known limits:** `final_expect` cannot yet distinguish a genuine failure
  from an OCR misread of text that is actually present. The crash
  cross-check is tested against a mocked crash report, not a real crash
  produced live during a run.

## [1.0.0b13] — 2026-08-27

This release ships two security fixes — a license privilege-escalation fix and
HIGH-severity dependency CVE bumps — plus a replay correctness fix and the
product's commercial retirement. **PyPI has been stuck at 1.0.0b8 since
2026-05-27** (tags for b9–b12 were built but never pushed); this is the first
tag pushed since then, so it carries everything from b9–b13 forward, most
importantly the two security fixes below.

### Security — dev-trial license forgery could grant unlimited enterprise access

- **Privilege-escalation fix.** The dev signing key ships inside the
  distributed package (it has to — `simdrive trial start --offline-dev`
  self-issues offline trials at runtime), which makes a dev-key *signature*
  forgeable and not a trust boundary on its own. The validator previously
  checked only `subject == "dev-trial"` and then trusted `tier` / `seats` /
  `expires_at` straight from the (attacker-controlled) payload: anyone who
  unpacked the wheel could sign a payload claiming
  `tier="enterprise", seats=999, expires_at=<far future>` and get unlimited
  access. Confirmed pre-fix by probe. The validator now hard-rejects any
  dev-key license that isn't a genuine trial — tier must be `"trial"`, seats
  capped at the trial max, expiry within 30 days of now — independent of what
  the forged signature claims. Prod-key licensing was never affected.
- **Follow-up hardening:** seats must now be a genuine positive int (a forged
  float, string, bool, `None`, or non-positive value is rejected instead of
  silently coerced), and a structural guard demotes `signed_by_prod` to
  `False` whenever the selected verify key is the dev key, so the trial clamp
  always runs even if the dev key were ever mistakenly added to the trusted
  set. 18 new tests; 110 license tests green.
- **Residual, by-design risk:** the offline-dev path still lets a user mint
  unlimited 14-day *trials* — but each is capped to trial entitlements, never
  a paid tier.

### Security — HIGH-severity `mcp` / `pillow` CVEs cleared

- Bumped `mcp` 1.27.1 → 1.28.1 (fixes CVE-2026-52870, CVE-2026-52869,
  CVE-2026-59950) and `pillow` 12.2.0 → 12.3.0 (fixes PYSEC-2026-2253/2254/
  2255/2257/3451 and others) — 24 HIGH `pip-audit` findings, cleared with only
  the two pins moved (no transitive changes). The MCP low-level server API
  used here is unchanged across 1.27→1.28, so no code changes were required.
  `pip-audit --strict` now reports no known vulnerabilities.

### Fixed — `replay` now verifies what a recording actually did, not just what it walked past

- Previously `replay` compared each step's PRE-state and reported `ok` once
  the final action dispatched, without ever checking the result — a
  recording whose payload was its last step passed unconditionally even when
  that action was silently swallowed. (Caught on a real capture: a two-step
  sleep-timer recording reported `ok=true` at SSIM 0.995 while the menu tap
  had done nothing and no timer was armed.) `replay` now asserts the final
  live screen against the step's recorded POST-state (`final_state`, halting
  with `halt_reason="outcome_drift"` on a mismatch), waits out the recorded
  settle time before capturing that post-state, and — opt-in via
  `replay_policy.retry_noop_taps: true` — can retry a tap whose recorded
  effect is missing on an unchanged screen. State contracts are now built
  from the intersection of two observations to filter OCR jitter on
  unchanged screens. Known boundary: outcome checking inherits SSIM's blind
  spot for small on-screen indicators (a full-screen change is caught; a
  countdown-chip-sized change may not be).

### Changed — SimDrive retired as a commercial product

- Per Chairman decision (2026-08-26), SimDrive is no longer sold. It stays
  installed and usable with no license or account required. Removed the
  trial/license/paywall install flow and the pricing table from both
  READMEs, and removed false CI-replay cost claims ("zero AI cost on
  replay") — there is no standalone replay CLI entry point, so replay
  cannot run in CI without an agent session and its token cost. Also
  corrected a stale tool-count claim (32 → 36) across the READMEs,
  `pyproject.toml`, `llms.txt`, and the MCP tool-surface doc.

### Fixed — every MCP tool call was still blocked by a live paywall gate

- The "no license or account required" claim above was not yet true when
  this section was first written. `check_entitlement()` raised
  `LicenseError [license_not_found]` on any install with no
  `~/.simdrive/license.json` on disk — i.e. **every genuine fresh
  install** — blocking all MCP tool calls, `session_start` included. The
  error text advertised `simdrive trial start` and a `pricing_url`
  pointing at a page that now says the product isn't for sale.
- Fixed under INIT-2026-610 (#182): the no-license path now returns a
  free, unlimited entitlement instead of raising, and the remaining
  license-error paths (a present-but-malformed or expired license) no
  longer advertise a trial signup or the pricing page either.
- **Why it survived this long:** the test suite auto-issues a session
  dev-trial license at module load, so no existing test ever exercised the
  no-license path a real installer hits — every gated-tool test ran with a
  license already on disk, the one condition a fresh install never has. A
  regression test using the existing `no_license` opt-out (calls a real
  MCP tool with no `license.json` present) now covers it; confirmed red
  before the fix, green after.

### Fixed — false "Maestro-compatible YAML" claim removed from both READMEs

- Both `README.md` and `simdrive/README.md` claimed SimDrive "parses the
  shorthand natively" (`tapOn`, `inputText`, `assertVisible`,
  `assertNotVisible`, `waitFor`) and that "native SimDrive syntax and
  Maestro shortcuts coexist in the same file." **This was false for the
  shipping package.** That shorthand parser exists only in the retired
  `src/specterqa/` tree, which `[tool.setuptools.packages.find] where =
  ["src"]` in `simdrive/pyproject.toml` excludes from the published wheel
  (it resolves to `simdrive/src`). The shipped `replay` tool
  (`simdrive/src/simdrive/server.py::tool_replay`) takes a session ID and a
  recording name and replays `action`-keyed YAML+PNG bundles captured by
  `record_start`/`record_stop` — it does not parse Maestro-style YAML
  files. The section is removed, not softened, from both READMEs.

### Fixed — stale/false pre-rebrand claims across agent-discovery, registry, and example surfaces

- **`.well-known/agent.json`** (a live sales/discovery surface) still
  identified the server as "SpecterQA iOS" v11.3.0 with a 19-tool count and
  a full Trial/Indie/Pro/Team/Enterprise pricing block, plus capabilities
  (parallel CI execution, network inspection) the shipped package has never
  had. Corrected identity, version, and tool count; removed the pricing
  block entirely; capabilities now list only what's verified present in
  `simdrive/src/simdrive/` (simulator testing, deterministic replay,
  SSIM-based visual regression, crash detection).
- **`server.json`** (the MCP registry manifest): tool count and version
  were both stale; corrected to match the shipped surface and this release.
- **`examples/github-actions/specterqa-ci.yml`** described a CI workflow —
  install command, CLI flags, a parallel replay runner — none of which
  exist in the shipped package, and carried a leaked internal license
  string in its env block. Deleted outright; there is no CI entry point to
  document, and a fabricated example is worse than none.
- **`examples/0{1,2,3,4}-*.yaml`** all claimed a Maestro-shorthand replay
  format and a CLI command that doesn't exist. Confirmed the shipped
  `replay` engine reads only `action`-keyed recordings produced by
  `record_start`/`record_stop`, and no CLI subcommand named `replay` exists
  at all — these files were not loadable by the shipped package under any
  command name. Deleted, rather than reworded, since there is nothing valid
  to correct their headers to.
- **`.claude/mcp.json`** carried a leaked internal license-bypass
  environment variable, functionally inert against the shipped package
  (its retired implementation lived only in `src/specterqa/`) but never
  something that belongs tracked in a public repo. Removed; the example
  config now just wires up the real `simdrive` command.
- **Stale rename-in-progress notes**, in `README.md` and `llms.txt`, said
  the GitHub repository rename to `simdrive` was "in process" / "pending."
  It's complete — corrected to present tense, and a dead link to the old
  repo was fixed to point at the current one.
- **Dead pre-rebrand marketing/GTM drafts** (`simdrive/docs/marketing/*.md`,
  `simdrive/docs/gtm/onboarding_emails.md`, `docs/troubleshooting.md`) still
  carried the old product/package name, stale tool counts, an MIT-license
  claim (shipped license is Elastic-2.0), links to the pre-rename repo, and
  in one case a description of a paid Cloud beta that was never shipped.
  None of these were ever the canonical copy. Stubbed as SUPERSEDED,
  consistent with how the equivalent GTM drafts were already handled under
  INIT-2026-605 — kept as historical scaffolding, not cited or served.
- **`scripts/verify_no_commercial_claims.py`** (the takedown's own audit)
  never scanned any of the surfaces above — its file-set only covered
  READMEs, llms.txt, and a couple of docs directories. Extended it to also
  scan `.well-known/`, repo-root `server.json`, `.claude/mcp.json`,
  everything under `examples/`, and `simdrive/docs/marketing/`; added
  pricing-tier-field and stale-`specterqa`-reference patterns so a live
  pricing block or dead install instruction can't hide in an unscanned
  path again.

### Added — release-feed publishing pipeline (operator tooling)

- **`scripts/make_releases_feed.py`** — the tooling that publishes simdrive's
  signed `releases.json`: generate the feed from a release tag, validate it
  against the shared cross-product schema, sign it offline (the signing key
  never enters CI), and dogfood the staged feed through the exact verify code
  shipped clients run. A CI self-test proves the whole produce → sign →
  verify → tamper-reject loop on every PR using a throwaway key.

### Changed — update-check hardening

- A feed whose detached signature is **missing** is now refused outright
  (fail-closed), exactly like a bad signature — previously it was treated as
  a network hiccup and skipped.
- A correctly-signed feed for a **different product** is now ignored: only a
  feed with `"product": "simdrive"` can produce a simdrive upgrade advisory.

### Added — signed update-check (advisory only, no telemetry)

- **`simdrive update-check`** pulls a signed, pull-based release feed
  (`releases.json` + detached Ed25519 signature), verifies it locally, and
  prints an advisory if a newer version exists. It **never auto-installs** and
  sends **no user data** — the request carries nothing identifying. An
  unverifiable feed is refused (fail-closed); a network error is a silent skip
  (fail-open). Obeys the single `HEKA_TELEMETRY=off` kill-switch and
  `HEKA_OFFLINE=1`. Every real call is logged to
  `~/.heka/calls.jsonl` so you can audit what left the machine.

### Changed — telemetry is now opt-in by default (privacy)

- **Source-attribution telemetry is OFF unless you explicitly opt in.**
  Previously `simdrive trial start` could POST a hashed email + version + OS
  family to the attribution endpoint by default. It now sends **nothing**
  unless you opt in — per run with `--track`, or durably with `track = true`
  in `~/.simdrive/telemetry.toml`. Your trial always works locally either way.
- **One kill-switch.** Setting `HEKA_TELEMETRY=off` (or `0`/`false`/`no`)
  severs every telemetry path — it overrides even an explicit opt-in.
- **Local-first crash sink.** Unhandled crashes are now recorded to
  `~/.heka/crashes/*.json` capturing only the crash *shape* (exception class,
  stack frames as basenames, version, OS) — no messages, paths, or PII — and
  never sent anywhere. Disable with `HEKA_CRASH_SINK_DISABLED=1`.
### Added — motion capture: measure animation instead of guessing at it

Three new tools answer questions a pair of screenshots never could — does this
flicker, does the skeleton ever resolve, is the morph smooth, is the app alive.
They return **numbers, not frames**: a hundred screenshots is an unreadable
payload, so you get a per-frame delta series, a count of perceptually distinct
states, transitions, when motion settled, and one saved image per state.

- **`capture_motion(duration_ms, fps, roi)`** records the screen with
  `simctl io recordVideo`, decodes it, and returns the quantified series. Pass
  an `roi` — a whole-screen delta mostly measures the status-bar clock —
  or `mask_regions` to blank noisy rectangles, the same concept `replay` uses.
- **`detect_flicker(roi, duration_ms)`** decides whether a region is
  *oscillating* rather than merely changing. Few states visited many times is a
  flicker; a wizard stepping through screens is not, however many transitions
  it makes. Returns the verdict, the transition count, and the cycle period.
- **`liveness_probe(seconds)`** injects a touch and reports whether the UI
  changed at all, with the app's CPU% alongside so a spin (frozen at high CPU)
  reads differently from a deadlock (frozen at idle).

Frame decoding uses ffmpeg when present (`brew install ffmpeg`). Without it,
capture falls back to polling screenshots at roughly 1 fps and says so in
`effective_fps` and `warnings`; `detect_flicker` refuses a verdict it cannot
support rather than guessing from too few samples. This is a separate channel
from `replay` — recording and drift semantics are unchanged.

### Added — `app_defaults` / `set_app_defaults`: read app settings that are actually true

`xcrun simctl spawn <udid> defaults read <bundle> <key>` does not read your
app's settings. A simulator keeps two plists per domain: the app's sandboxed
one, which `NSUserDefaults` uses, and a device-wide one, which a
simctl-spawned `defaults` uses. They never sync — so a value your app wrote is
invisible to that command, and a value that command wrote is invisible to your
app. Read a toggle back after setting it that way and you see your own write
echoed out of a file the app has never opened, which is a very convincing way
to conclude that a working setting is broken.

- **`app_defaults(bundle_id?, keys?)`** parses the app's own container plist
  from disk. Missing plist returns an empty result with an explanation rather
  than an error. Dates come back as ISO-8601 and Data as tagged base64, so real
  preference files survive intact. Keys found *only* in the device-wide domain
  are reported separately — that is the trap, named.
- **`set_app_defaults(values, bundle_id?)`** writes into the domain the app
  really reads, then confirms each value by re-reading the plist. Anything it
  cannot confirm is reported as unverified rather than claimed as written.

### Added — `logs` can finally see `.info` and `.debug`

`log show` hides `.info` and `.debug` records unless asked for them, and most
apps narrate at `.info` — so an app's own logging was invisible to the tool
built to read it. `logs` now takes `level` (`default` | `info` | `debug`,
defaulting to `info`) and `last`, the capture window. `lines` slices *after*
capture, so widening `last` — not `lines` — is how you reach back past the
previous fixed 30-second horizon to a defect you noticed a minute ago.
`debug` is a firehose; choose it deliberately.

### Fixed — `observe` confidence bands no longer flag legible on-screen text as `low`

- **The english-likeness fence now uses the host dictionary, not a ~370-word
  seed.** `observe` clamps a mark's `confidence`/`confidence_band` down when its
  text fails a dictionary check — the fence that catches stylized-cover
  gibberish OCR'd as plausible fake words. But the built-in wordlist was tiny
  and hand-maintained, so everyday UI copy that simply wasn't in it —
  "Discard", "Download", "Sending your ticket", "Support will reply within 1
  business day." — was mislabeled `low` at a perfect OCR score. A band that
  flags correct reads as low-quality is one agents learn to ignore. simdrive now
  unions the system word list (`/usr/share/dict/words`, ~235k words on macOS and
  most Linux) with the curated seed, so real words pass and only genuine
  gibberish stays `low`. Hosts without a system list fall back to the seed
  unchanged — no hard dependency.
- **Typographic punctuation no longer trips the charset gate.** Sentences using
  an em-dash, ellipsis, or curly apostrophe — "I haven't seen exactly that
  before —", "OK — let's start fresh.", "Looking into this…" — were rejected
  before the dictionary check ever ran and clamped to `low`. Those characters
  are real text; the fence now accepts them while still rejecting OCR-noise
  symbols. Gibberish separated by an em-dash still lands `low`.

## [1.0.0b12] — 2026-06-23

### Fixed — host-AX `set_text` / `perform_accessibility_action` now reach app content on iOS 26

- **Restored the iOS content-group position-probe.** On iOS 26 the Simulator
  collapses the whole app UI into a single opaque accessibility group that
  reports no children, so the host-AX tree-walk used by `set_text` and
  `perform_accessibility_action` saw nothing inside the app — text fields (e.g.
  a "Go to Page" alert) and custom-action carriers were reported as "not
  found". simdrive now resolves that content group via an aspect-ratio
  heuristic and, when the group is opaque, an `AXUIElementCopyElementAtPosition`
  position-probe at the device window's centre — the same iOS-26-compatible
  approach the engine shipped before. When the plain window walk finds nothing,
  both tools now search the resolved content-group subtree before giving up.
- Non-iOS-26 paths are unchanged: when the plain window walk already finds the
  field or action, the content-group fallback is never consulted.
- **Boundary note:** Readium/WKWebView reader *web-content* actions (e.g.
  "Read summary") remain unreachable from host-AX — web-content accessibility is
  not bridged to the macOS AX tree on the simulator. The probe surfaces the
  reader's native chrome actions ("Move next/previous"); for web-content a11y,
  use the on-device XCTest backend. The host-AX bridge also requires on-device
  accessibility to be active in the simulator.

## [1.0.0b11] — 2026-06-23

### Fixed — MCP auto-restart no longer breaks the stdio session

- **Auto-restart is disabled while serving as an MCP server.** When the running
  server detected it was older than the wheel on disk, it used to re-exec itself
  to pick up the new code. Under an MCP stdio client (Claude Code, etc.) that
  re-exec desynced the transport — every following tool call failed with
  `MCP error -32602: Invalid request parameters`, unrecoverable without a `/mcp`
  reconnect. simdrive now detects MCP-server mode and **does not restart**;
  instead it returns a clear, actionable warning telling you to reconnect your
  MCP client (or restart the session) to load the new version. The safe
  self-restart behaviour is preserved for non-MCP (embedded/CLI) callers.
- **`SIMDRIVE_NO_AUTO_RESTART` is now documented** (README + the drift warning
  text): set it for MCP-driver sessions to suppress the version-drift
  auto-restart everywhere.

### Improved — clearer diagnostics at the host-AX boundary

- **`perform_accessibility_action`** now hints at the cause when *zero* custom
  actions are found anywhere in the target window: if you're driving a
  Readium/WKWebView reader, web-content accessibility is not bridged to host-AX
  on the simulator — use the on-device XCTest backend for web-content a11y. The
  hint is only added when the window genuinely has no custom actions (not when a
  specific named action is simply absent).
- **`set_text`** now documents its backend boundary: it commits **UIKit** fields
  (including `UIAlertController` prompts), but does **not** reliably commit a
  SwiftUI `SecureField`/`TextField` bound to `@State` — the field may display the
  text while `@State` stays empty. For SwiftUI `@State`-bound fields, tap the
  field and use `type_text` / HID keystrokes instead.

## [1.0.0b10] — 2026-06-22

### Added — text entry into alert fields + accessibility journeys

- **`set_text`** — set a text field's value directly via the host Accessibility
  API, for fields that `type_text` (synthesized keystrokes) can't reach — most
  importantly **`UIAlertController` prompts** (e.g. a "Go to Page" dialog). The
  value propagates to the field's binding, so the app receives it. Targets the
  field by `identifier`/`label`, or defaults to the alert's field. Simulator-only.
- **Journeys** can now use the accessibility tools: a `perform_accessibility_action`
  step and an **`announcement_heard`** success criterion, so an end-to-end
  VoiceOver flow (drive → invoke a custom action → assert the spoken announcement)
  is expressible as a journey.

## [1.0.0b9] — 2026-06-22

### Added — accessibility automation (custom actions + VoiceOver announcements)

Two new tools let you drive and assert the accessibility surface that taps and
OCR can't reach — useful for testing VoiceOver/rotor flows (page turns,
"Read summary", toolbar toggles, and the announcements they trigger):

- **`perform_accessibility_action`** — fire a `UIAccessibilityCustomAction` by
  name (e.g. "Read summary", "Next page"). These are normally reachable only via
  the VoiceOver rotor. simdrive finds the action's owning element automatically
  (it often sits on a deep, unlabelled view) or you can scope with an
  `identifier`/`label`.
- **`get_announcements`** — capture the spoken `UIAccessibility` announcements an
  app posts (invisible to screenshots/OCR). Pair with the action tool — read the
  clock, perform the action, then assert the announced text.

Simulator-only (uses the macOS host Accessibility API; requires Accessibility
permission for the host process). The target simulator's window is raised
automatically so it works with several simulators booted.

## [1.0.0b8] — 2026-05-26

### Added

- **MCP registry metadata** (`server.json` + README discovery tag) for Anthropic / Smithery / awesome-mcp-servers ingestion. The `<!-- mcp-name: io.github.SyncTek-LLC/simdrive -->` HTML comment at the top of `README.md` (root) and `simdrive/README.md` lets the official MCP registry verify the package; `server.json` at the repo root declares the canonical metadata (name, version, repo, license, runtime, packages, transport=stdio, runtimeHint=uvx) per the [MCP registry schema](https://github.com/modelcontextprotocol/registry).
- **`simdrive trial start --source <channel>`** — opt-in marketing-attribution flag. The CLI sends one POST to `https://api.simdrive.dev/trial` with `{hashed_email, source, ts, package_version, os}`. **Raw email never leaves the machine** — only SHA-256(email.lower().strip()) is transmitted. Omitting the flag records the trial as `"direct"`.
- **`simdrive trial start --no-track`** — explicit per-invocation opt-out. Skips the network call; trial license still generates locally. Persistent opt-out: create `~/.simdrive/telemetry.toml` containing `track = false` (or set `SIMDRIVE_TELEMETRY_OFF=1`) to disable source-tracking permanently for that user.

### Notes

- Source-tracking sends only `{hashed_email, source, ts, package_version, os}`. Raw email never leaves the machine; the OS field is the coarse family (`darwin` / `linux` / `other`), not a fingerprint. Worker `/trial` endpoint at api.simdrive.dev/trial.
- Network failure is non-fatal: the trial license still installs locally and the CLI prints a single `"telemetry skipped"` notice.
- License-issuance behaviour, JWT shape, and paywall enforcement are unchanged from b7.

---

## [1.0.0b7] — 2026-05-26

### Fixed

- **NOTICE file: declare correct Elastic-2.0 license** (was incorrectly stating MIT). The wheel and sdist `NOTICE` previously read "Licensed under the MIT License" — contradicting the root `LICENSE` (Elastic License 2.0), `pyproject.toml` (`license = "Elastic-2.0"`), and all public-facing license messaging. NOTICE now correctly states ELv2 with a link to the canonical license URL. Third-party MIT attribution (Facebook idb / FBSimulatorIndigoHID) is preserved unchanged. No code change, no runtime impact.

---

## [1.0.0b6] — 2026-05-26

Tightens the version-pin diagnostic surface so consumer monorepos can enforce a pinned simdrive release without scraping stderr.

### Added — `simdrive version` / `simdrive doctor` subcommands

- **`simdrive version [--json] [--required-version VERSION]`** — promoted from the bare `--version` flag into a proper subcommand. `--json` emits `{"version", "package"}` (plus `required` + `satisfies_required` when a pin is supplied) for clean parsing in CI gates. `--required-version` exits **3** on mismatch with a side-by-side installed-vs-required diagnostic and the exact `pip install 'simdrive==<version>'` command to align. Docs link surfaces in the error too.
- **`simdrive doctor [--json] [--required-version VERSION]`** — direct CLI wrapper around `diagnostics.doctor`. Returns the same checks the MCP `doctor` tool returns; `--json` emits `{ok, version, package, checks}` for monorepo `make ios-smoke`-style gates that want one command for "is my env ready AND is the right simdrive installed". Exit 1 on check failure, exit 3 on version mismatch (mismatch dominates check failures — a wrong simdrive can produce spurious failures).
- **Legacy `simdrive --version` still works** and now transparently delegates to the new handler, so `simdrive --version --json` and `simdrive --version --required-version X` work via the short-flag spelling too.

### Why

CI gates that pin a specific simdrive version need a parseable signal when the installed version drifts. Previously the diagnostic was opaque enough that operators had to dig through stderr to figure out which version was actually loaded. Now the error tells the operator the exact `pip install` command to run, and consumer scripts can parse `simdrive version --json` instead of scraping output.

---

## [1.0.0b5] — 2026-05-22

18-finding fix wave from the b4 dogfood report.

### Highlights
- MCP server now self-restarts on disk-version drift (F#1)
- session_start detects launch-crash and returns crash report path (F#2)
- Ambiguous text-targets and stale text refs now surface alternates + fuzzy suggestions (F#5, F#6)
- SSIM compute auto-masks iOS status bar; recordings auto-include device-class masks (F#14, F#15)
- `verify_change: true` on tap returns screen_changed + ssim_delta (F#8)
- apps populates version from CFBundleShortVersionString (F#3)
- migrate-recording gains --all and --missing-contract flags (F#17)
- Plus 10 polish items: logs raw mode, perf windowed sampling, list_replays filter, lint categorization, OCR alternates, confidence-band relabel, recording text dedup, type_text tap_first persistence, observe(annotate=False) marks

---

## [Unreleased]

### Fixed — MCP host friction (F#1)

- **MCP server now self-restarts on version drift** instead of just warning. Pre-fix, after `pip install -U simdrive`, every tool call returned a `_simdrive_warning` telling the user to restart Claude Code by hand to pick up the new code — heavy friction during a beta-train sprint. Post-fix, the drift handler still returns the in-flight tool result (with `_simdrive_warning` + a new `_simdrive_action: "restarted"` field), then schedules an `os.execv` re-exec of the simdrive CLI on a 100 ms background timer. The next tool call lands on the freshly loaded code, same PID, MCP stdio transport intact.
- **Opt-out via `SIMDRIVE_NO_AUTO_RESTART=1`** (also accepts `true`, `yes`, `on`). When set, the warning is still attached but no re-exec is scheduled and no `_simdrive_action` field is added — preserves legacy warn-only behaviour for debug / pinned-version users.
- Drift-warning text updated to mention the new behaviour: `"Auto-restarting to pick up disk version X.Y.Z."`
- New `tests/test_mcp_drift_self_restart.py` — 8 unit tests covering sync + async dispatch, opt-out, no-drift no-op, single-fire latch, and warning-text content.
- Conftest autouse fixture neutralizes the real `os.execv` for the whole test suite so pre-existing drift tests can't accidentally replace the pytest process.

## [1.0.0b4] — 2026-05-22

**Reliability + dogfood-fix release.** Addresses the four bugs early adopters surfaced against the b3 dogfood (F-B3-007, F-B3-009, F-B3-010, F-B3-011) and hardens the build harness so this class of regression cannot ship again. No breaking API changes.

### Fixed — install path (F-B3-007, blocker)

- **Fresh `pip install simdrive` was broken on b2 and b3.** Any `simdrive.*` import raised `ModuleNotFoundError: No module named 'fastapi'`. Root cause: the Wave 2 quota wire-up (PR #125) made `simdrive.server` import `simdrive.cloud.middleware.quotas`, which had a top-level `from fastapi import …`. `fastapi` lives in the `[cloud]` extra, not the core install. **Fix:** `fastapi`, `simdrive.cloud.auth`, and `simdrive.cloud.db.*` imports moved inside the server-side factory functions (`make_usage_checker`, `make_quota_gate`) that actually need them. The client surface (`check_local_quota`, `LocalQuotaSnapshot`) now imports only stdlib + `simdrive.cloud.errors`.

### Fixed — recording integrity (F-B3-009, F-B3-010)

- **`clear_field` calls were not recorded.** A session running N actions including a `clear_field` produced a recording with N-1 steps; the clear was silently absent on replay. Pre-fix, `tool_clear_field` only emitted to the audit log, not the recorder. **Fix:** both device and sim branches now call `_record_act_step("clear_field",...)` with proper pre/post screenshots. Failed clears (HID dispatch error) are NOT recorded — a lying step is worse than a missing one.

- **`tap_and_wait_keyboard` was serialized as bare `tap`.** The composite delegates to `tool_tap` internally, which recorded itself as `action: tap` in `recording.yaml`. Replays lost the keyboard-wait semantic and tapped-then-immediately-acted. **Fix:** new `Recorder.upgrade_step_action(step_id, new_action)` method; the composite tool calls it after `tool_tap` returns so the persisted step carries the right action name.

### Fixed — launch verification (F#2)

- **`session_start` now verifies the launched app actually reached foreground before returning `state: "active"`.** Pre-fix, an app that crashed within ~500 ms of launch (missing entitlement, signing mismatch) yielded `state: "active"` and the agent burned multiple blind tap/type roundtrips before discovering the crash via separate `app_state` and `crashes` calls. **Fix:** when `app_bundle_id` is provided and `verify_launch=True` (default), `session_start` polls `app_state` (sim) / `app_state_device` (device) after launch. If two consecutive polls show `not-running`, returns `state: "launched_then_exited"` with `crash_report_path` (most recent `.ips` for the bundle, sim only) and a `recovery:` hint on the FIRST response.
- **Settle budget bumped to 3000 ms (10 × 300 ms), env-tunable via `SIMDRIVE_VERIFY_LAUNCH_BUDGET_MS`** (clamped to [500, 15000] ms). Default chosen to cover real SwiftUI cold-start + first-launch onboarding; the previous 1500 ms produced false `launched_then_exited` verdicts on legitimately slow cold-starts.
- **Two-consecutive-not-running rule for crash declaration.** `app_state` is a presence-based heuristic over `launchctl list`; a single transient `not-running` (launchctl flake) can no longer trip the verdict. Per-poll exceptions are caught and retried — never propagated. Crash-report file-system flush race handled with a 250 ms retry on `list_crashes`.
- **Device path: graceful fallback.** When `app_state_device` can't query devicectl's process list (no DDI, older Xcode), the response falls back to `state: "active"` with a `verification_available: False` warning rather than mis-declaring a crash.
- **Schema consistency.** `crash_report_path` and `recovery` keys are now ALWAYS present on the `session_start` response (None on success) so MCP clients can assume the schema.
- **Opt-out.** Pass `verify_launch=False` to preserve the legacy fire-and-forget behaviour.

### Fixed — response disambiguation (F-B3-011)

- **`type_text` returned `keyboard_visible: false` when the type actually succeeded.** An early-adopter instant-search field auto-commits and dismisses the keyboard on the first keystroke. By the time the post-type observe ran, the keyboard chrome was gone — the heuristic false-negatived. Agents using `keyboard_visible` as a retry signal would double-type. **Fix:** when `dispatch_succeeded=true` and `keyboard_visible=false`, the response now includes a `keyboard_visible_reason` string explaining the auto-collapse scenario and stating explicitly: "Treat dispatch_succeeded as ground truth; do NOT retry on this signal."

### Hardened — build harness (so this never happens again)

- **Fixed the smoke-test masking bug** that let b2/b3 through. `specterqa-ios-publish.yml`'s "Fresh-venv install smoke test" used `simdrive --version || python -c "import simdrive; …"`. The fallback ran `__init__.py` (bare-package, just sets `__version__`) — works fine even when `import simdrive.server` is broken. The OR-fallback masked the real failure. **Fix:** rebuilt as three explicit checks with no fallback — CLI version, full `simdrive.server` import, tool registry shape.

- **New `cleanroom-install.yml` workflow runs on every PR.** Installs `simdrive` core-only (no `[dev]`/`[cloud]`/`[claude]` extras) in a fresh venv, then verifies CLI works + `simdrive.server` imports + tool registry intact + `fastapi`/`anthropic` did NOT get pulled in. If red, do not merge.

- **New `tests/test_no_fastapi_in_client_path.py`** — 5 regression-guard tests that mask `fastapi` in a subprocess `sys.modules` and verify every client-side import target still works. Subprocess isolation was necessary; in-process masking leaks wiped modules to every test that follows.

- **New `docs/RELEASE_CHECKLIST.md`** codifies pre-merge, pre-publish, manual, and post-publish gates. The b3 incidents are listed as concrete post-mortems so future releases see the failures, not just the abstract policies.

### Tests added

- 6 new tests in `tests/test_b4_dogfood_fixes.py` — one per fix above + happy-path counterpart
- 5 new tests in `tests/test_no_fastapi_in_client_path.py` (regression guard)
- Total non-live test count: 1514 → **1525**

### Upgrade note

If you installed `1.0.0b2` or `1.0.0b3` from PyPI you likely hit one or more of these bugs. Upgrade with `pip install --upgrade simdrive==1.0.0b4`. b2 and b3 will be yanked from PyPI; existing pinned installs keep working, but new installations will pick up b4 by default.

---

## [1.0.0b3] — 2026-05-22

**Agent-experience polish sprint.** Five PRs landing token-efficiency knobs, atomic composite tools, response-shape echoes, an onboarding command, and a cross-session perf cache. No breaking API changes; all additions are backward compatible. Tool count: 32 → **33**.

### Added — onboarding

- **`simdrive demo` CLI subcommand** — 30-second sanity check that boots an iPhone simulator, opens Settings, runs a single `observe`, and prints a structured summary. Closes the biggest onboarding gap between `pip install simdrive` and the agent-driven flow. New module `src/simdrive/_demo.py`; 13 tests.

### Added — atomic / composite tools

- **`tap_and_wait_keyboard`** (new MCP tool, brings count to 33) — atomic composite of `tap` + `_KEYBOARD_SETTLE_SEC` sleep + `observe`. Use to focus a text field and confirm the keyboard appeared *before* sending keystrokes via `type_text`. Saves the agent ~2 round-trips vs chaining manually. Returns the tap response augmented with a `post_state` key containing the post-tap observation.
- **`tool_tap` — `tapped_mark` response field** — when a tap resolves via mark / stable_id / text, the response now echoes the matched mark's `stable_id` and `text`. Mirrors what `type_text` already does with `focused_field`; agents can log the same audit trail across input tools.
- **`tool_tap` + `tool_swipe` — `settle_ms` optional param** — when > 0, sleep that many ms after the action before returning. Useful for animations and scroll-settle.
- **`tool_dismiss_sheet` — `direction` param** — `"down"` (default — drags top to bottom; dismisses iOS sheets) or `"up"` (drags bottom to top; dismisses ascending modals). Response includes the resolved direction.

### Added — token efficiency on `observe`

Four new params on `observe.observe` and `tool_observe`, all backward compatible with defaults preserving legacy shape:

- **`compact: bool`** — return slim mark dict (6 keys: `id`, `stable_id`, `text`, `center`, `bbox`, `confidence_band`) instead of the full ~9-key diagnostic shape. New `Mark.to_compact_dict` method.
- **`confidence_floor: "low" | "med" | "high"`** — drop marks below the floor. Most common agent use: `"high"` filters out OCR misreads.
- **`mark_limit: int`** — cap to top-N marks (sorted by band desc, then area desc).
- **`capture_observability: bool`** — append `_observability` array with per-mark band-derivation breadcrumbs (`raw_confidence`, `clamped_confidence`, `dictionary_check`). Default off.

On a typical 50-mark dense screen, `compact=True, confidence_floor="high"` reduces mark token cost from ~1,250 to ~150–300 (**4–8× reduction**). The annotated PNG on disk preserves every detected mark, and `Session.last_marks` stores the unfiltered set so the resolver is undegraded.

### Added — `tool_list_devices` compact mode

- **`compact: bool` arg** — slims per-device entries to `{udid, name, state, hid_supported}` and drops top-level diagnostic fields (`libimobiledevice_ready`, `missing_tools`, `hid_note`). Useful when the agent only needs to pick a device.

### Changed — perf

- **Cross-session scale cache** — module-level `_SCALE_CACHE_BY_UDID` short-circuits the WDA `window_size_points` round-trip when a new session attaches to a device we've talked to before. Pixel/point ratio is a stable physical property of the hardware; per-Session caching alone wasted ~50–150ms on every session start. Fallback scale=1.0 (transient WDA failure) populates only the Session cache, never the module cache — so a flaky moment can't poison future sessions.

### Changed — agent-facing docs

- **`server.py` module docstring** — adds two new sections: **"Agent workflow patterns"** with runnable chain snippets (find-and-tap, fill-text-field, reset-search, token-efficient observe, pick-real-device), and **"Magic the agent gets for free"** documenting implicit behaviors (coord conversion on device, auto-record during recording sessions, `last_marks` invariance under observe filters).

### Tests + CI

- **+56 new tests across 5 PRs** (1458 → **1514 passing**). Hot-path coverage aggregate: **92.30%** (well above the 90% CI gate).
- New test files: `test_composite_tools.py` (10 tests), `test_demo_cli.py` (13 tests), `test_observe_compact.py` (28 tests, sim + device branch). Plus additions to `test_list_devices_hid_flags.py` (+2), `test_a11_device_input.py` (+2).
- Tool-count pin tests updated 32 → 33 in `test_unit.py` and `test_paywall_gates.py`.
- Autouse `_clear_module_caches` fixture in `tests/conftest.py` resets module-level caches between tests so the new cross-session scale cache can't leak across tests using mock UDIDs.

### Backwards compatibility

- All new params default to `False` / `None` — existing callers see identical behavior and response shapes.
- `tool_observe` legacy payload preserved when no new params are passed.
- `tool_list_devices({})` (no args) returns the legacy 8-field-per-device shape.
- New `tap_and_wait_keyboard` is purely additive; no existing tool changed signature.

---

## [1.0.0b2] — 2026-05-20

**Production-readiness hardening sprint.** Closes the daylight between b1 (first publishable beta) and customer-grade reliability. Focused on the three surfaces where racy I/O meets real simulators — HID dispatch, WDA bridge, and recording integrity — plus key rotation and defense-in-depth quota enforcement. No new MCP tools; no public-API breaks. Existing licenses validate unchanged.

### Added — resilience primitives

- **`simdrive._wait` polling helper** — `wait_until(predicate, timeout, …)` and async `await_until(...)` for condition-based waits. Sync + async variants, exponential backoff, structured `WaitTimeoutError` with a description so timeouts are diagnosable.
- **Typed HID/keyboard/focus errors** — new `HIDUnavailableError`, `KeyboardNotReadyError`, `FocusNotReadyError`, `WaitTimeoutError` subclasses of `SimdriveError`. Existing `hid_unavailable` factory preserved for backward compat.
- **`wda_recovery_exhausted` error** — surfaces from `WdaClient` when exponential-backoff retries hit `max_transport_attempts` (default 3). Includes the full attempt history for diagnostics.

### Added — license & cloud paranoia

- **Multi-key license validator** — `TRUSTED_PUBLIC_KEYS: list[tuple[str, str]]` enables key rotation without forcing a client upgrade for existing licenses. Payloads carry an optional `key_id` field; legacy payloads route to the first trusted key. New `KeyRotationError` when an unknown key id appears.
- **Trial clock-skew gate** — `assert_trial_clock_trustworthy` refuses to grant the 7-day offline grace window if the system clock moved backwards >6h or forward >30d from `last_known_server_time`. Forces a fresh cloud check instead of silently granting access on a tampered or wildly-drifted clock.
- **Cloud privacy scrub** — `cloud/privacy.py:scrub_body` masks sensitive fields (`email`, `license_key`, `token`, `signature`, `bearer`) before logging or storing any HTTP response body. Wired into `cloud/auth.py`.
- **Defense-in-depth local quota check** — every MCP tool dispatch now runs `check_local_quota(tool_name, session)` before the handler body. Cheap, network-free; reads the session-local snapshot from the auth/refresh bootstrap. Cloud-side `make_quota_gate` remains the authoritative enforcer.

### Changed — WDA bridge

- **Per-phase `httpx.Timeout`** on the WDA HTTP client lifecycle (connect=5s, read=caller, write=10s, pool=5s). Session-level hangs no longer block forever.
- **Exponential backoff on transport errors** — `WdaClient(max_transport_attempts=3)` retries `httpx.TransportError` with backoff 0.2s → 5s ×1.6. Structured logs per attempt (attempt #, trigger code, action, outcome). Backward-compatible default; existing tests pin `max_transport_attempts=1` where they assert the legacy `wda_unreachable` code.
- **Tightened Code 41 detection** — regex `Code[= ]41(?!\d)` rejects false positives like `Code=410`. Previously a permissive `Code[= ]41` could trigger entitlement-revoke recovery on unrelated 410 Gone responses.
- **Body-truncation + scrub in error logs** — WDA error bodies are now capped at 256 chars in logs; bodies from `/wda/typing` and `/wda/keys` are scrubbed entirely (no user input leaks into observability output).

### Changed — recording integrity

- **No more partial steps** — `Recorder.add_step` drops the step and emits a `recorder.dropped_step_partial_capture` WARNING when either pre- or post-action screenshot fails (None / missing / zero-byte all count as failure). Return type widened to `Optional[int]`.
- **Drift detection hysteresis** — replay drift halt now requires **2 consecutive sub-threshold SSIM frames** before stopping, defeating false positives from a single noisy frame under sim load. DEBUG-level `replay.ssim_compare` event logged on every comparison for diagnosability.

### Changed — server.py hygiene

- **Surface HID failures** — `tool_type_text(clear_first=True)` no longer silently swallows `hid_inject.chord` / `act.press_key` failures. They now raise `HIDUnavailableError` / `KeyboardNotReadyError` so the agent sees the real cause instead of typing into an unfocused field. `tool_clear_field` keeps its `cleared=False` fallback for caller branching but logs the cause at WARNING.
- **Schema enforcement** — vestigial `getattr(s, "pixel_per_point_scale", None) or 1.0` and `getattr(s, "target", "simulator")` fallbacks removed in favor of direct attribute access. The `Session` dataclass already declares both fields with defaults; the getattr fallbacks were noise.
- **Named sleep constants** — five `time.sleep(0.6)` / `0.5` / `0.2` magic numbers in `server.py` and five 0.15s / 0.05s rate-limit sleeps in `act.py` promoted to module-level constants (`_KEYBOARD_SETTLE_SEC`, `_FOCUS_SETTLE_SEC`, `_ALERT_DISMISS_INTERVAL_SEC`, `_WINDOW_ACTIVATE_SETTLE_SEC`, `_PASTEBOARD_SETTLE_SEC`) with comments documenting which race each value defeats.

### Tests + CI

- **+359 new tests** across the sprint, total **1308 passing** (was 949 at sprint start). Distribution: Wave 1 wait_until/HID errors 26, Wave 1 WDA resilience 16, Wave 1 recorder integrity 8, Wave 1 license+cloud 46, Wave 2 integration 6, Wave 3 chaos 7, Wave 3 coverage push 250.
- **Coverage 76% → 82% overall** with hot-path modules at 85–100%: `sim.py` 100%, `act.py` 100%, `session.py` 100%, `observe.py` 97%, `device.py` 94%, `wda/client.py` 85%, `recorder.py` 85%. `server.py` 67% → 70% (full 80% would require running the MCP server in tests — deferred).
- **CI ratchet floor raised 65% → 80%** in `.github/workflows/simdrive-ci.yml`. Climb-to-85 plan documented in `simdrive/docs/COVERAGE_RATCHET.md`.
- **Sprint structure** — six hardening branches merged via no-ff into `hardening/-prod-readiness`: `wait-until-helper`, `wda-resilience`, `recorder-integrity`, `license-cloud-paranoia`, `chaos-test`, `coverage-gate`, plus integrated Wave 2 work directly on the trunk.

### Backwards compatibility

- Existing licenses (no `key_id` field) validate against `TRUSTED_PUBLIC_KEYS[0]` unchanged.
- `verify_key=` parameter on `validate_license` preserved with identical semantics when `trusted_keys=` is not also passed.
- `WdaClient(host, port)` ctor unchanged; new `max_transport_attempts=3` is a keyword default.
- `Recorder.add_step` return type widened (`int` → `Optional[int]`); the one in-tree caller in `server.py` already guarded for `None`.
- No MCP tool schema changes. The 32-tool surface is unchanged.

---

## [1.0.0b1] — 2026-05-18

**First beta release.** Trial+paywall model live; bug-reproduction positioning. Six months of alpha development consolidated into a publishable, monetizable beta.

### Added — Business model

- **14-day free trial** — `simdrive trial start --email you@example.com` issues an Ed25519-signed local license valid for 14 days, full Pro feature access. Email+machine SHA-256 de-dupe prevents infinite re-trials.
- **License authentication** — `simdrive auth <license-key>` redeems a signed production license. Writes to `~/.simdrive/license.json`, validates against the embedded public key.
- **Paywall enforcement on every MCP tool** — all 32 MCP tools now gate on `check_entitlement`. Trial users get full access; after trial expiry, `LicenseError` is raised with a structured `license_required` envelope containing `pricing_url`, `auth_command_hint`, and `trial_command_hint` so the MCP client (Claude Code, Cursor, Continue) surfaces a copy-pasteable recovery path to the user.

### Added — Positioning

- README, PyPI description, and `llms.txt` rewritten around the bug-reproduction use case: "Reproduce and validate iOS bugs in 60 seconds with Claude." Supporting capabilities (record/replay, journey runner, real device, perf baselines) get co-equal real estate.
- `simdrive/docs/HERO_DEMO_SCRIPT.md` — 60-second hero demo storyboard (Linear ticket → Claude drives sim → captures failure → engineer fixes → validates) ready for recording.

### Added — Release engineering

- New publish workflow: triggers on `simdrive-v*` tag pattern (was `specterqa-ios-v*`), gates on version-match + CHANGELOG-head + non-live pytest + fresh-venv install smoke, publishes via PyPI Trusted Publisher (OIDC, no static token).
- Production license-signing keypair rotated. Public key embedded in client; private key Fernet-encrypted in vault and bound to the simdrive-license-api Cloudflare Worker for license issuance on checkout-provider webhook events.

### Changed

- Test suite: added autouse dev-trial fixture (`simdrive/tests/conftest.py`) so paywall-gated tools work in CI without manual setup. 949 tests passing, 74.77% coverage on hot-path modules.
- CI: simdrive-ci runs the full non-live test suite with a 65% coverage ratchet floor; per-module climb-to-80 plan in `simdrive/docs/COVERAGE_RATCHET.md`.
- Security baseline: pinned `requirements.lock`, `pip-audit --strict`, CodeQL Python, gitleaks all on every PR.

### Removed

- "no API key required" framing in README/PyPI/llms.txt (contradicted the trial+paywall model).

## [1.0.0a13] — 2026-05-14

Ships the deferred a12 item: **record/replay parity on real device.** Sim
target had record_start / record_stop / replay / validate_replay / list_replays;
device target was explicitly stubbed (`recorder.py` line ~288: "Device: not
implemented"). a13 closes that gap with full parity, plus a per-target state
contract so replays refuse to run on the wrong device or OS major.

### Added — Device record/replay

**Recording on device**
- `record_start` on `target=device` sessions binds a recorder that intercepts
 every act tool call (tap/swipe/type_text/press_key/dismiss_sheet/clear_field)
 with a WDA screenshot via `s.wda_client.screenshot_any` and a marks count
 via `annotate_device_screenshot`. Screenshots live under
 `~/.simdrive/recordings/<name>/screenshots/<step_id>.png` (same layout as sim).
- `record_stop` writes `recording.yaml` with the same schema as sim plus a
 device-specific `requires.device` block: `{udid, device_name, os_version, os_major}`.
- `Recorder.write_partial` persists `recording.yaml.partial` if a mid-record
 step raises — preserves debug context across crashes.

**Replay on device**
- `replay <name>` against a device session: verifies the state contract first,
 then per-step takes a live WDA screenshot + observe, SSIM-compares against
 recorded screenshot, marks-count-compares against recorded marks_count, and
 only then dispatches the recorded action.
- SSIM threshold for device: **0.80** (sim stays at 0.85). Rationale: real
 device screenshots have hardware compositing jitter and anti-aliasing
 variance that sim doesn't; 0.80 still halts loudly on meaningful drift
 (the dogfood "23 blind taps at SSIM 0.014" failure mode fails by 57× margin).
- Marks-count drift halt: when `live_marks > 0` AND `live_marks / recorded_marks
 < 0.50`, halt with `marks_count_drift` in `drift_events`. The `> 0` guard
 prevents false-positives when observe annotation is unavailable (test envs).

**State contract enforcement**

| Field | Mismatch behavior |
|-------|-------------------|
| `requires.target` | **halt** (`replay_state_contract_failed`) |
| `requires.device.udid` | **halt** |
| `requires.device.os_major` | **halt** |
| `requires.device.os_version` (minor diff) | **warn** only, replay proceeds |
| `requires.device.device_name` | **warn** only (user may rename device) |
| `requires.app.bundle_id` | **halt** |

Closes the "23 blind taps at SSIM 0.014" failure mode — replays refuse to run
when the precondition isn't met (per `reference_simdrive_state_contract_request.md`).

### Changed — Tool schema markers

Seven tools flip from `(sim only)` → `(sim + device)`:
- `record_start`, `record_stop`, `replay`
- `validate_replay`, `list_replays`
- `lint_recordings`, `migrate_recording`

### New error codes

- `replay_drift_detected` — step `error` when SSIM < threshold or marks-count
 ratio drops below the floor.
- `replay_state_contract_failed` — listed in `reasons` when udid / os_major /
 target / bundle_id mismatch before step 1.
- `marks_count_drift` — appears in `drift_events.kind`.

### Deferred to a14

- `cross_device_state_matches` journey criterion still scope-cut. The
 comparison API across two device-state snapshots isn't yet defined.

### Source

 Recording shape is a strict superset of a12 — pre-a13 sim
recordings still load via `RequiresBlock.from_dict` (forward-compatible).
20 new regression tests; 851 pass on the merged suite.

---

## [1.0.0a12] — 2026-05-14

Closes every item from the 2026-05-14 early adopters device-dogfood feedback —
five P0/P1 driver-path bugs and seven polish items. a12 turns the device
target into a first-class peer of the sim target.

### Fixed — Critical / High

**F-007 — `tap(stable_id=...)` on device no longer raises `AttributeError`**
Sim path emitted `Mark` dataclass instances; device path emitted dicts; the
resolver used attribute access (`m.stable_id`) which crashed on dicts. a12
canonicalises marks to `dict` end-to-end (sim path calls `.to_dict` at every
write site) and the resolver uses a `_mark_attr` helper that handles both
shapes for safety. `tap(stable_id=)`, `tap(text=)`, `tap(mark=)`, and
`tap(stable_id_loose=)` all work uniformly on sim AND device.

**F-008 — observe coord-space invariant pinned to pixels on device**
The dogfood reported point/pixel flipping between consecutive observes on the
same screen. Root cause: `_ensure_screenshot_dims` on device sessions called
`observe.observe` (sim Vision OCR path, unscaled points), then a subsequent
`tool_observe` returned pixel-scaled marks from `annotate_device_screenshot` —
two different coord spaces stored in the same session. `_ensure_screenshot_dims`
and the type_text post-observe now route through `tool_observe(target=s.target)`
so device sessions always go through the WDA `/screenshot` + pixel-scaling
path. Coord-space contract is documented at module level in `observe.py` and
`som_device.py`. Out-of-bounds marks (negative coords from system overlays
like `AdditionalDimmingOverlay`) are filtered with a debug log rather than
asserted, surfaced during a real device live validation.

**WDA Code 41 auto-recovery — mid-session entitlement loss**
If XCTDaemonErrorDomain returns `Code=41` or `Code 41` during any WDA call,
simdrive now logs a warning, calls `bootstrap.bootstrap_device(udid,..., rebuild=True)`,
reloads the registry, updates the WDA client's host/port/session, and retries
the original request once. `SIMDRIVE_NO_AUTO_REBUILD=1` opts out. Per-call
retry counter `_recovery_attempt: int` prevents infinite loops.

**F-010 — orphan-session 404 auto re-acquire**
If WDA returns HTTP 404 on a `/session/<id>/...` path (an out-of-band script
called `POST /session` or `DELETE /session/<id>`), simdrive now calls
`open_session(self._last_bundle_id)` to acquire a fresh session id and retries
the original request once. Same per-call counter; same env opt-out.

**F-009 — `type_text` on device routes through WDA, never simctl**
Surfaced during code-tracing: `tool_type_text` device branch was correct, but
helpers it called (`_ensure_screenshot_dims`, `_record_act_step`, and two
explicit `observe.observe` calls) defaulted to `target="simulator"` and
hit `simctl spawn <real-udid> screenshot` → "Invalid device". Four call
sites now pass `target=s.target` (or route through `tool_observe` for
device). Guard `assert s.target == "simulator"` added before every `act.*`
helper so a future device-leak fails loud instead of with a cryptic simctl error.

### Fixed — Medium / Low + new capabilities

**Per-target log-filter API (`predicate_kind`)**
`tool_logs` now accepts `predicate_kind: Literal["nspredicate", "regex", "substring"]`
defaulting to `"nspredicate"`. Sim NSPredicate routes to native `log show`;
device NSPredicate downgrades to substring with a WARNING log; regex and
substring kinds are explicit post-capture filters that work on both targets.
Closes the dogfood report that `processImagePath CONTAINS "customer-codename"` returned
zero lines on device.

**Tool-schema per-target parity markers**
Every MCP tool description now starts with `(sim only)`, `(device only)`, or
`(sim + device)` so an agent reading `tools/list` knows BEFORE calling
which target the tool supports. Twenty tools audited. `dismiss_sheet` is now
`(sim + device)` (a12 ships the device path). Record/replay/perf tools are
explicitly `(sim only)` until a13 record/replay-on-device lands.

**`SIMDRIVE_HTTP_DEBUG=1` verbose mode**
Set the env var to log every WDA HTTP call at INFO: method, path, request
body (truncated 2 KB), response status, response body (truncated 2 KB).
Module attr and env var both checked per call so monkeypatching from tests
and live env both work.

**`apps` includes `CFBundleVersion` as `build`**
`mcp__simdrive__apps` items now include `build` alongside `version`, matching
`xcrun devicectl device info apps` shape. Saves a round-trip when the agent
needs to identify a specific TestFlight build.

**`session_start(replace_existing=True)`**
Atomically end any existing session for the same UDID and start a fresh one
in a single round-trip. Without the flag, a UDID collision raises
`session_already_active` with the existing session id in the error details
(used to silently overwrite — now loud).

**`dismiss_sheet` on device via WDA swipe-down**
The "v0.2 coming" error is gone. Device branch performs the same 20% →
70% screen-height swipe-down as sim, routed through WDA with F-006 scale
conversion. Identical agent UX across both targets.

**devicectl "No provider was found" warning filter**
The cosmetic `No provider was found for this descriptor` line is stripped
from devicectl stderr when `returncode == 0`. Real failures still emit the
full stderr (the warning may be diagnostically relevant when the command
also failed).

### Deferred to a13

- Recording/replay-on-device — substantial standalone initiative.
- Cross-device-state-matches journey criterion — flagged at journey/criteria.py
 with `NotImplementedError` for now.

### Source

 Files: `simdrive/src/simdrive/server.py`, `som.py`,
`observe.py`, `device.py`, `diagnostics.py`, `session.py`,
`simdrive/src/simdrive/wda/client.py`, `wda/som_device.py`, `wda/bootstrap.py`,
`wda/errors.py`, plus 12 new test files under `simdrive/tests/test_a12_*.py`.
Total 64 new regression tests; 831 pass on the merged suite.

---

## [1.0.0a11] — 2026-05-13

Closes six findings from the 1.0.0a10 device-dogfood feedback (early adopters,
a real device iPhone 17 Pro Max, iOS 26.4.2). a10's headline — "zero-config real-device
bootstrap" — gets to actually drive the device end-to-end in a11.

### Fixed — Critical / High

**F-005 — device input verbs are no longer broken**
After a successful `session_start(target="device")` in a10, every `tap` / `swipe` /
`type_text` / `press_key` / `observe` / `clear_field` call returned `wda_session_not_open`.
Root cause: each tool built a fresh `WdaClient` per call via `_wda_client_for(udid)`
instead of reusing the session-stored client that holds the open WDA HTTP session id.
Each tool now prefers `s.wda_client` and falls back to `_wda_client_for` only when no
session client exists. The whole `target=device` MCP input surface is unblocked.

**F-006 — WDA inputs now receive logical points, not pixel coords**
SimDrive's screenshot pipeline emits pixel coords (1320×2868 on Pro Max); WDA's
`/wda/tap` expects logical points (440×956). On 3× devices taps were silently absorbed
2680 px below the target. New `WdaClient.window_size_points` is called once per
session and cached; `Session.pixel_per_point_scale` holds the px/pt ratio. Every device
input tool divides its coords by the scale before calling WDA. Simulator sessions
fast-path to scale=1.0 with no network call. HTTP errors on `/window/size` default to
scale=1.0 with a warning so tools never raise from coord conversion.

**F-002 — `observe(target=device, annotate=true)` finally returns marks**
The marks-list deferral from a8 is closed. New `simdrive/wda/som_device.py` walks the
XCUI accessibility tree from `GET /session/<sid>/source`, filters to leaf-ish text-bearing
elements (excludes Application / Window / >70% screen-area containers, invisible nodes,
zero-area, out-of-screen, empty-text, and parent duplicates), and emits marks in the
exact 9-key shape sim produces: `id`, `stable_id`, `stable_id_loose`, `bbox`, `center`,
`text`, `confidence`, `raw_confidence`, `confidence_band`. `stable_id` uses the same
blake2b 20px / 60px bucketing as the sim OCR path so cross-target recordings are
comparable. WDA `/source` failures (HTTP error, malformed XML, empty tree) return
`marks=` with a warning — never raise.

### Fixed — Medium / Low

**F-003 — `tool_logs` on device wired to `idevicesyslog`**
The device branch of `tool_logs` was silently-empty in a10 (returning `lines: 0`
even when the target app was logging). It now invokes `idevicesyslog -u <udid>` and
streams stdout into a bounded, time-capped buffer (default 5s timeout, N-line cap).
Predicates filter post-capture as Python substring matches. If `idevicesyslog` is
missing from PATH, the tool returns a structured `device_logs_unavailable` error
with `brew install libimobiledevice` in the message instead of a generic exception.
`TimeoutExpired` no longer drops partial output — the stdout buffer is drained
before the process is killed.

**F-004 — bootstrap smoke now catches UI Automation entitlement off**
After the existing `GET /status` check, bootstrap now also `POST /session` against
`com.apple.Preferences` to verify XCTDaemon authorization is actually granted. If
the response contains `XCTDaemonErrorDomain Code 41` (or `Code=41`), bootstrap
raises the new `wda_ui_automation_disabled` error with the exact `Settings → Developer →
Enable UI Automation` remedy plus a note that iOS pins this entitlement at runner
launch (toggling it requires re-running bootstrap-device). On success the probe session
is DELETE'd immediately so we don't leak. Non-41 HTTP errors warn but don't fail
bootstrap.

**F-001 — `__version__` constant resolves dynamically**
The a10 wheel shipped with `__version__ = "1.0.0a9"` hardcoded — every tool response
carried a misleading `_simdrive_warning: drift detected, restart...` even on a clean
install. `simdrive/__init__.py` now reads via `importlib.metadata.version("simdrive")`
with a `PackageNotFoundError` fallback to `"0.0.0+local"`. The manual-bump-`__init__`
step is removed from every future release.

### Source

 Files changed: new
`simdrive/wda/som_device.py`; `simdrive/wda/client.py` (new `source`, `window_size_points`),
`simdrive/wda/bootstrap.py` (Code 41 smoke probe), `simdrive/wda/errors.py`
(`wda_ui_automation_disabled`), `simdrive/server.py` (every device-branch input tool
+ corrected hid flag derivation), `simdrive/session.py` (`pixel_per_point_scale`),
`simdrive/device.py` (`get_log_tail` rewrite), `simdrive/__init__.py` (dynamic version),
`simdrive/pyproject.toml` (version bump). 39 new regression tests added; 795 total
pass after merge.

---

## [1.0.0a10] — 2026-05-13

### Added — Zero-config real-device bootstrap

**Auto-detect team ID (`auto_detect_team_id`)**
`bootstrap-device` no longer requires `--team-id`. A new `auto_detect_team_id -> str | None`
function in `wda/bootstrap.py` queries `security find-identity -p codesigning -v` for Apple
Development certificates. If exactly one unique team ID appears, it is used automatically with a
`[simdrive] Auto-detected team: <TEAM>` log line. If multiple teams are found, a clear error lists
them and instructs the user to pass `--team-id <one of: A, B>`. Fallback to
`defaults read com.apple.dt.Xcode DVTDeveloperAccountManagerAppleIDLists` for older Xcode
installations with no keychain certs. The `--team-id` CLI flag is now optional.

**Per-team WDA bundle ID rewrite (`patch_wda_bundle_id`)**
Apple's auto-provisioning rejects the hardcoded `com.facebook.WebDriverAgentRunner.xctrunner`
bundle ID because Facebook already owns that prefix under their team. Before each build,
`patch_wda_bundle_id(source_dir, team_id)` rewrites every `PRODUCT_BUNDLE_IDENTIFIER` line
in `WebDriverAgent.xcodeproj/project.pbxproj` to `co.synctek.simdrive.wda.<team_lower>`.
The rewrite is idempotent (safe to run twice), narrow (only `PRODUCT_BUNDLE_IDENTIFIER` lines
are touched), and the scheme/PRODUCT_NAME remain "WebDriverAgentRunner" so xcodebuild's
scheme resolution is unaffected. The new bundle ID is persisted to the registry JSON.
`build_wda` now returns `(derived_data_path, bundle_id)` instead of just `derived_data_path`.
`install_wda` accepts an explicit `bundle_id` and uninstalls both the new and legacy Facebook IDs.

**Accurate `list_devices` HID flags**
`tool_list_devices` in `server.py` now sets `hid_supported=True` for each device that has a
WDA registry entry (`~/.simdrive/wda/<udid>.json`), and `False` otherwise. The `hid_note`
field is updated to accurate guidance: "run `simdrive bootstrap-device` once per device".
`session_start` and `list_devices` tool descriptions no longer mention a "v0.2 roadmap" —
the feature is implemented and live.

### Fixed — Xcode 16+ account check (B1+ relax)

`verify_xcode_account_for_team` strict B1 check was a false-negative on Xcode 16+:
`DVTDeveloperAccountManagerAppleIDLists` no longer stores `teamID = "..."` bindings
inline — newer Xcode caches team membership in keychain / IDEPersistentSettings.
Surfaced during the 2026-05-12 a real device dogfood: user was signed into the team's
Admin account and held the matching cert, yet bootstrap rejected with
"Xcode is not signed in for team X". When the strict check misses, we now confirm
any Apple-ID account is signed in (`identifier = "..."` probe), log the deferral,
and let `xcodebuild -allowProvisioningUpdates` own the final team verification.
The strict path remains primary for older Xcodes.

### Source

 Files changed: `wda/bootstrap.py` (new functions
`auto_detect_team_id`, `_wda_bundle_id_for_team`, `patch_wda_bundle_id`,
`_xcode_account_output_has_any_account`; updated `build_wda`, `install_wda`,
`bootstrap_device`, `verify_xcode_account_for_team`), `server.py` (`tool_list_devices`,
two schema description strings), `pyproject.toml` (version bump).

---

## [1.0.0a7] — 2026-05-05

### Added

- **Pre-flight Xcode account detection.** `bootstrap-device` now checks whether Xcode is signed in to an Apple ID for the supplied `--team-id` before invoking xcodebuild. When ~/Library/MobileDevice/Provisioning Profiles/ is empty, raises `wda_xcode_account_not_authenticated` with a 5-step recovery message (Xcode → Settings → Accounts → +). Replaces xcodebuild's terse "No Account for Team" error with actionable guidance.

### Improved

- **WDA port discovery timeout extended from 15s to 60s.** First-launch xcodebuild test-without-building can take 30s+ on real devices; 15s was too aggressive.
- **Locked-device detection.** When xcodebuild reports "Unlock \<device\> to Continue", bootstrap now raises `wda_device_locked` with explicit recovery steps (unlock + optionally extend Auto-Lock) instead of the generic `wda_port_discovery_timeout`.

### Fixed — WDA real-device bootstrap (6 bugs)

All 6 bugs identified in the live-validation report are resolved in `simdrive/wda/bootstrap.py`:

**Bug 1 — `resolve_signing_identity` now filters by team_id before raising ambiguity.**
When multiple "Apple Development" certificates exist in the keychain and `--team-id` is supplied,
the function now filters to the matching certificate before raising `wda_signing_ambiguous`.
This handles the common case of two Apple Development certs (one per team/machine).

**Bug 2 — Hardware UDID vs CoreDevice UUID separation.**
`bootstrap_device` now resolves the hardware UDID separately via
`xcrun devicectl device info details --json-output - | hardwareProperties.udid`.
The CoreDevice pairing UUID is used only for `devicectl` commands;
the hardware UDID is used for `xcodebuild -destination id=...`.
On iOS 17+ these are different identifiers for the same device.

**Bug 3 — Correct `CODE_SIGN_IDENTITY` form for automatic signing.**
`build_wda` now uses the generic form (`CODE_SIGN_IDENTITY="Apple Development"`,
`CODE_SIGN_STYLE=Automatic`, `DEVELOPMENT_TEAM=<team-id>`) plus `-allowProvisioningUpdates`
instead of the full certificate string, which conflicted with the WDA project's
automatic signing setting.

**Bug 4 — `-Wreserved-identifier` compile errors suppressed.**
WDA v9.9.0's `PrivateHeaders/XCTest/CDStructures.h` and `XCTestCase.h` use `_XCT*`
identifiers that fail under clang's `-Weverything` with `-Wreserved-identifier=error`
in Xcode 16. Fixed by passing `OTHER_CFLAGS="-Wno-reserved-identifier"` to xcodebuild.

**Bugs 5+6 — WDA launched via `xcodebuild test-without-building` (not devicectl).**
`devicectl device console` does not exist in Xcode 16. `devicectl device process launch`
crashes WDA immediately (it's an XCTest bundle, not a plain app).
The correct mechanism is `xcodebuild test-without-building -xctestrun <path> -destination id=<hw-udid>`.
WDA announces `ServerURLHere->http://<ip>:<port><-ServerURLHere` to xcodebuild's stdout
within ~5 seconds. The `_SERVER_URL_RE` regex now captures both host (group 1) and port (group 2).
The device's WiFi IP (not `localhost`) is persisted to the registry as both `host` and `ip`.
The registry schema is extended with `ip`, `hardware_udid`, and `coredevice_uuid` fields.

### Changed — MCP surface: `tool_load_journey` replaces `run_journey`

**`run_journey` removed from MCP `_TOOLS` registry.**
The `tool_run_journey` function stays in the codebase (used by `simdrive run` / `simdrive ci`
standalone CLIs), but is no longer registered as an MCP tool. Reason: `sampling/createMessage`
is not implemented by Claude Code or most MCP clients, making `run_journey` unusable as an
MCP tool on the dominant host. The 1.0.0a4 claim "no API key needed via MCP" was false
for most deployments.

**`load_journey` added to MCP `_TOOLS` registry.**
Returns parsed YAML journey data (goals, success_criteria, budget, target, persona) so the
agent in the MCP host can drive the interaction loop using existing primitives
(`observe`, `tap`, `type_text`, `swipe`, etc.) — no LLM call inside simdrive,
no API key needed, no MCP sampling required. This makes the 1.0.0a4 agent-first claim
actually true on every MCP client.

The agent-first workflow is now:
1. `load_journey` → get journey goals + success_criteria + budget
2. `session_start` → start a simulator or device session
3. `observe` → see the current screen
4. `tap` / `type_text` / `swipe` → interact with the app
5. Repeat until success criteria are met

### Fixed — Packaging

`wda/PINNED_SHA.txt` is now declared in `[tool.setuptools.package-data]`.
Without this entry, `pip install simdrive` excluded the file from the wheel and
`simdrive bootstrap-device` raised `FileNotFoundError` when reading the pinned WDA SHA.

### Tests

New and updated tests covering all 6 WDA bugs plus the architectural change:

- `test_wda_bootstrap.py` — 10 new tests: `test_resolve_signing_identity_filters_by_team_id`,
 `test_bootstrap_resolves_hardware_udid_via_devicectl`, `test_resolve_hardware_udid_falls_back_*`,
 `test_build_wda_uses_correct_signing_flags`, `test_launch_uses_xcodebuild_test_without_building`,
 `test_port_discovery_parses_serverurlhere_from_xcodebuild_stdout`,
 `test_server_url_regex_captures_host_and_port` (group 1=host, group 2=port).
 Updated existing regex tests for new 2-group capture.
- `test_mcp_path_no_anthropic.py` — 2 new tests: `test_run_journey_not_in_mcp_tools`,
 `test_load_journey_in_mcp_tools`.
- `test_packaging_deps.py` — 2 new tests: `test_pinned_sha_in_package_data`,
 `test_no_path_file_data_undeclared`.
- `tests/test_tool_load_journey.py` (NEW) — 6 tests: happy path, with persona, field completeness,
 missing path, bad path, and `test_load_journey_no_anthropic_import`.

### Source

 First release with WDA real-device bootstrap correctly implemented.
536 unit tests pass; 0 failures.

---

## [1.0.0a6] — 2026-05-04

### Documentation
- **README front-door rewrite.** First 200 lines now lead with: one-line summary, 30-second `--offline-dev` quickstart, agent-first MCP framing, key differentiators. The "what is this" question now answers itself in the first scroll.
- **Known limitations + workarounds section.** Documents four behaviors observed in the 1.0.0a2 dogfood: `type_text` first-character drop (workaround: `tap_first`), SSIM threshold advisory vs `structural_checks` (the actual regression gate), `dismiss_sheet` system-sheets-only limitation (workaround: `swipe` for SwiftUI half-sheets), `set_appearance` respring caveat.
- **`docs/LIMITATIONS.md` extended** with full detail on all four dogfood-observed limitations.
- **Migration note** (`docs/MIGRATION.md`) for users landing from `specterqa-ios` references: tool name mapping, PyPI history, new 1.0 additions.

### Packaging / metadata
- PyPI `description`, `keywords`, and `classifiers` audited for **agent-discoverability**. The agent-first MCP framing now surfaces in package metadata so MCP clients scanning for "iOS automation" can find simdrive.
- Added keywords: `automation`, `xcuitest`, `appium-alternative`, `ai-testing`, `sampling`, `xcode`.
- Added classifier: `Topic :: System :: Testing`.
- Updated `description` to lead with "MCP-native iOS simulator + real-device automation. Agent-first" framing.

### Added
- `tests/test_readme_quickstart.py` — regression test pinning quickstart commands' presence in README first 100 lines, and absence of stale/misleading strings.

### Source
 Closes the polish loop after 1.0.0a3 (dogfood fixes), 1.0.0a4 (MCP sampling), 1.0.0a5 (httpx defensive pin).

---

## [1.0.0a5] — 2026-05-04

### Fixed (defensive)
- **Pin `httpx<1.0` to defend against `mcp` ecosystem pre-release leak.** The published `mcp==1.27.0` declares `httpx>=0.27.1` with no upper bound. `pip install --pre simdrive` would resolve to `httpx 1.0.dev3` (a real pre-release on PyPI) which breaks `httpx-sse` and the MCP transport layer. Caught by release pipeline pre-publish smoke for 1.0.0a4. Pin removable once upstream `mcp` adds its own upper bound.

### Added
- Regression test `tests/test_packaging_deps.py::test_httpx_pinned_below_1_0` so this defensive pin can't be silently removed.

### Source
 Defensive follow-up to 1.0.0a4 from release pipeline's smoke.

---

## [1.0.0a4] — 2026-05-04

### Changed (BREAKING for direct journey-runner consumers)
- **`run_journey` is now `async`** and **`LLMClient.call` is now `async`**. Direct API consumers must `await run_journey(...)` (or wrap with `asyncio.run(...)`). The standalone `simdrive run` and `simdrive ci` CLIs handle this internally — no user-visible change for CLI users.
- **`ClaudeLLMClient.call` is now `async`** and wraps the blocking Anthropic SDK call in `asyncio.to_thread(...)`.

### Added
- **`MCPSamplingLLMClient`** (`simdrive.journey.mcp_sampling_client`) — new LLM client that delegates to the connected MCP client via `session.create_message(...)`. simdrive's MCP `tool_run_journey` now uses this — **no `ANTHROPIC_API_KEY` required when called via MCP** (Claude Code, Cline, or any sampling-capable MCP client supplies its own LLM and credentials).
- **`SimdriveError(code="mcp_sampling_unavailable")`** raised when `tool_run_journey` is invoked outside an MCP context (e.g. an MCP client that doesn't support sampling). Recovery hint points to `simdrive run` standalone CLI.

### Fixed
- **MCP flow no longer requires an Anthropic API key.** All 31 MCP tools, including `run_journey`, work with `pip install simdrive` (no extras) when the driving agent supports MCP sampling. Per maintainer directive 2026-05-04.

### Packaging
- `anthropic>=0.30` confirmed in `[project.optional-dependencies]` only. `pip install simdrive` (no extras) works for MCP. `pip install simdrive[claude]` adds the Anthropic SDK for the standalone `simdrive run` / `simdrive ci` CLI paths.

### Source
 Architectural follow-up to 1.0.0a3 — agent-first per maintainer directive.

---

## [1.0.0a3] — 2026-05-04

### Fixed
- **`run_journey` license gate (P0):** Wired `simdrive trial` and `simdrive license` subcommands into the CLI dispatcher (previously `cmd_trial_start` was defined but unreachable). Added `--offline-dev` flag (and `SIMDRIVE_OFFLINE_DEV=1` env var) that issues a 14-day Ed25519-signed local dev license without contacting `cloud.simdrive.dev`. Cloud unreachable now raises a clear `LicenseError(code="cloud_unreachable")` with a recovery hint pointing to `--offline-dev`. Dogfooders are no longer blocked when cloud infra is offline.
- **`version` drift false positive (P1):** `_disk_version` was reading `importlib.metadata.version("specterqa-ios")` (old wheel name from before the rename) and triggering `_simdrive_warning` on every tool response. Changed to `simdrive`. The drift detector now compares apples to apples.
- **`tool_run_journey` contract divergence (P1):** `LicenseError` now inherits from `SimdriveError`, so the MCP server's existing exception wrapper catches it and returns a proper `{ok: false, error: {code, message, details}}` envelope instead of wrapping it as a generic `internal` error. Direct-Python and MCP callers now see the same shape.
- **Stale rename strings (P2):** Swept `ios_observe` → `observe`, `ios_start_session` → `start_session`, `ios_devices` → `devices`, `ios_stop_recording` → `stop_recording`, `ios_start_recording` → `start_recording`, `ios_list_replays` → `list_replays` across error recovery messages. Replaced `_HELP_TEXT` banner `"specterqa-ios — SpecterQA for iOS MCP server. (codename: simdrive)"` with `"simdrive — MCP-native iOS simulator driver"`. `--version` now prints `simdrive <version>`. Module docstrings drop the "(Internal codename: simdrive.)" framing.

### Added
- **`simdrive trial start`** subcommand: `simdrive trial start --email <e> [--offline-dev] [--license-path <p>]`
- **`simdrive license show`** / **`simdrive license path`** subcommands.
- **`SIMDRIVE_OFFLINE_DEV=1`** env var for sandboxed/CI use.
- **Dev Ed25519 keypair** embedded in package (`license/public_key.py:DEV_VERIFY_KEY_HEX` + `DEV_SIGNING_KEY_HEX`). Validator only accepts dev-key-signed licenses with `subject == "dev-trial"` — dev key cannot self-issue prod licenses.

### Source

---

## [1.0.0a2] — 2026-05-02 (alpha — post-WDA cleanup + audit-driven fixes)

### Fixed
- **P1: `run_ci` call-arg mismatch in `server.py`** — API drift from cycle 1 integration; runtime error when CI journey endpoint hit
- **P1: missing test deps in [dev]** — `anthropic`, `fastapi`, `sqlalchemy`, `hypothesis`, `moto[s3]`, `pytest-cov` were used in tests but not declared; `pip install simdrive[dev]` now collects all tests
- **5 asserts in `journey/criteria.py`** converted to explicit `raise ValueError` (asserts get stripped under `PYTHONOPTIMIZE`)
- **105 ruff F401/E501 errors** auto-fixed across `simdrive/src/`, `simdrive/tests/`, `scripts/`
- **Stray `print` calls** in `server.py` converted to logger calls
- License metadata aligned to Elastic-2.0: pyproject.toml previously
 declared `license = "MIT"` but `simdrive/LICENSE` was MIT and root
 `LICENSE` was Elastic-2.0 — three files in three states. Standardized
 on Elastic License 2.0 across pyproject, simdrive/LICENSE, and root
 LICENSE. SimDrive 1.0 ships as a commercial product: free for
 personal/internal use, prohibits offering as a competing managed
 service. (LapsApp at repo root remains separately MIT-licensed.)

### Added
- `Python 3.13` classifier in `pyproject.toml`

### Security
- pip CVE-2026-3219 — upgrade venv pip to 26.1

---

## [1.0.0a1] — 2026-05-02 (alpha — SimDrive 1.0 first alpha)

This is the first alpha of the **SimDrive 1.0** line. It supersedes the
former `specterqa-ios` 16.x line: PyPI distribution name reverted to
`simdrive` (matching the public brand) and Python import path is now
`from simdrive.X import Y`. **Migration for existing installs:**
`pip uninstall specterqa-ios && pip install simdrive`.

### Added — Journey runner + license + cloud foundation (Cycle 1)
- **`run_journey` MCP tool + `simdrive run` / `simdrive ci` CLI** — agent loop with persona + journey YAML, budget enforcement, faked or real `LLMClient` (Anthropic SDK wrapper at `simdrive.journey.claude_client`)
- **License system** — Ed25519-signed offline-verifiable keys with 7-day grace, `simdrive trial start`, `simdrive license activate`, `simdrive license status`
- **Cloud private API skeleton** — FastAPI app with `/v1/trials`, `/v1/licenses/{activate,status}`, `/v1/recordings`, R2Stub storage

### Added — LapsApp dogfood platform (Cycle 1+2+3)
- New `LapsApp/` Xcode project at repo root: 12 feature areas (Settings, Light/Dark, Crash-Trigger, Search, OAuth-mocked, WebView reader, Activities infinite-scroll, Forms async-validation, Sheets+modals, PerfStress 1000-row, Offline mode toggle, Multi-app launcher), 5 primary tabs, 98 Swift tests
- 20-journey YAML corpus + 3 personas under `LapsApp/.simdrive/`

### Added — Cloud production-ready (Cycle 2)
- **Real R2 storage** — boto3-backed `R2Client` (env-driven), R2Stub fallback for local dev
- **Per-tier monthly run quotas** — Solo 50 / Pro 250 / Team 1000; `POST /v1/runs/increment` enforces with 429+`Retry-After`
- **`GET /v1/licenses/usage`** — returns runs_used / runs_limit / percent_used / period dates
- **`GET /health`** for Railway healthcheck
- **Auth hardening** — expired/tampered/missing-bearer rejection paths tested; per-route required-tier gates
- **Railway deploy config** — `simdrive/cloud_deploy/{Procfile, railway.toml,.env.example, README.md}`

### Added — Production hardening (Cycle 3)
- **Observability package** `simdrive.observability.{logger, metrics, tracing}` — `SIMDRIVE_DEBUG=1` toggles JSON-shaped logs; counters + histograms (`journey_runs_total`, `tap_latency_ms`, `observe_latency_ms`, `claude_call_cost_usd`); span-context tracing
- **Perf benchmark suite** at `simdrive/tests/perf/` with 2× regression CI gate; baselines committed
- **Edge-case coverage** for runner, validator, recordings boundaries
- **`Recovery:` line audit** — every error constructor across `errors.py` and per-package modules carries a copyable next-step
- **Docs** — `OBSERVABILITY.md`, `PERFORMANCE.md`, `RECOVERY.md`

### Added — Production credentials
- **Production Ed25519 license-signing public key** injected (private key held in maintainer's secure storage; configured as `SIMDRIVE_LICENSE_PRIVATE_KEY` env var on the Railway license server)

### Fixed
- `recordings.py` DELETE 204 + response-model `AssertionError` at router init (introduced and fixed in Cycle 2+3)
- `pydantic`, `email-validator`, `pynacl` declared as runtime deps (were missing from previous pyproject)
- Stale repo-root `pyproject.toml` removed (named the package `specterqa-ios@16.0.0a5` and shadowed the canonical `simdrive/pyproject.toml`)

### Changed
- Public brand and PyPI distribution name: `specterqa-ios` → `simdrive`
- Python import path: `from specterqa_ios.X` → `from simdrive.X`
- Major version reset to `1.0.0a1` to match the SimDrive 1.0 launch trajectory (the 17.x line was never published to PyPI)
- 5-tab navigation in LapsApp (Home / Activities / Search / Blog / Settings) — avoids the iOS TabView "More" overflow

### Test totals at this alpha
- Python: ~488 tests pass + 3 perf benchmarks with 2× regression gates
- Swift (LapsApp): 95 unit + 3 UI = 98 tests pass on iPhone 16e iOS 26.2
- Smoke: `scripts/smoke_journey_cycle1.py` exits 0 plain and with `SIMDRIVE_DEBUG=1`

### Pending for 1.0.0 (next alphas)
- Real-device input via WebDriverAgent (full parity scope; in-flight)
- Stripe webhook signature verification on `/v1/licenses/activate`
- Cycle 4 dogfood-to-perfection (5 passes including customer re-validation)

## 0.3.0a3 — 2026-05-01

Dogfood fixes from an early adopter's v0.3.0a2 run. One HIGH-severity issue (type_text was reporting wrong focus signal under HID), plus four quality-of-life additions and a docs starter set.

### Fixed
- **`type_text` reports `injection_method` and `dispatch_succeeded`.** Soft-keyboard heuristic was the wrong signal under HID dispatch — the keystrokes always land but the keyboard isn't drawn. New fields are reliable; the legacy `keyboard_visible` and `focused_field` stay for cliclick-path debugging.
- **OCR confidence is dictionary-gated.** Stylized covers used to OCR as "Sary of the Canadan liothest" with confidence 1.0. New `confidence_band` ("high" / "medium" / "low") and a clamped legacy `confidence` field flag misreads even when the OCR engine reports high internal confidence. Existing `raw_confidence` exposes the unclamped score.
- **Stale-MCP detection.** When the loaded simdrive version differs from the version on disk (after a `pip install --upgrade` without restarting), every tool response carries `_simdrive_warning` flagging the drift.

### Added
- **`version` MCP tool.** Zero-arg → `{version, loaded_at, disk_version, drift}`. No more guessing whether the running server matches the on-disk package.
- **`clear_field` MCP tool + `type_text(clear_first: true)` flag.** Sends Cmd-A then delete via HID. Replaces the five-press_key idiom for clearing search fields.
- **Icon-glyph semantic-name aliases.** `find_by_text(marks, "search")` now matches the magnifying-glass OCR-misread "Q/". Initial whitelist covers search, back, forward, settings, menu, close, add.
- **`docs/LIMITATIONS.md` and `docs/BEST_PRACTICES.md`.** First-pass docs covering the documentation-only items from an early adopter's dogfood: Dynamic Island modals, xctrace ceiling, MFA hard-wall, HID + debounce-window rule, text-resolution rapid-cycle fallback.

## 0.3.0a2 — 2026-05-01

Closes the two partials from the v0.2.0a2 maintainer feedback round.

### Added
- **`list_devices` reports `last_seen` and `unavailable_reason`.** Each real-device entry now carries `last_seen` (ISO-8601 from `devicectl`'s `lastConnectionDate`, when present) and `unavailable_reason` — a composed one-line diagnosis from `pairingState` / `tunnelState` / `transportType` / `developerModeStatus`. No more guessing why a device shows `state: unavailable`.
- **`recording.yaml` captures `app_version`.** `recorder.finalize` calls a new `sim.get_app_version(udid, bundle_id)` helper that pulls `CFBundleShortVersionString` (or `CFBundleVersion` fallback) out of `simctl listapps`. Replays now carry the exact app version they were recorded against — diagnosing "passed yesterday, fails today" against a newer build is one field away.

## 0.3.0a1 — 2026-04-30

SpecterQA parity sprint, round 1. simdrive grows from 13 to 27 MCP tools, closing the major capability gaps that kept an early adopter's full SpecterQA migration from being a clean cut. Headline: native performance monitoring on simulators, no XCTest required.

### Added — performance monitoring
- **`perf`** — CPU%, memory RSS, thread count for the active app. simctl + ps-based; no XCTest bridge needed.
- **`perf_baseline`** — capture a labeled baseline; stored per-session for compare.
- **`perf_compare`** — diff a current snapshot against a baseline; reports per-axis delta and severity (`high` / `medium` / `low`).
- **`memory`** — detailed memory breakdown (footprint, dirty, swapped, clean) via the macOS `footprint` tool; reports `available: false` gracefully if the binary is missing.

### Added — diagnostics
- **`doctor`** — environment readiness check: Xcode CLT, simctl, runtimes, booted devices, native HID helper presence.
- **`app_state`** — foreground / background / suspended / not-running for the session app.
- **`apps`** — list installed apps on a sim (bundle id, name, version, path).
- **`crashes`** — `.ips` crash report retrieval from `~/Library/Logs/DiagnosticReports`, filterable by session-start time and bundle id.

### Added — robustness
- **`dismiss_first_launch_alerts`** — taps Allow/Don't Allow on permission alerts. Includes the 1-in-4 alert-race fix from the v0.1 dogfood backlog: re-observes 200 ms post-tap and retries once if the alert text persists.
- **`pre_grant_permissions`** — pre-grant location / camera / photos / etc. via `simctl privacy grant` before launch.
- **`set_appearance`** — toggle the simulator into light or dark mode.
- **`dismiss_sheet`** — dismiss a sheet/modal by swiping down 50 % of screen height.
- **`list_replays`** — list saved replay recordings with metadata (steps, created_at, simdrive_version, tags).
- **`validate_replay`** — structural validation of a recording YAML without executing it.

### Deferred
- `network` — large port (CFNetwork log parsing + nettop merge); needs its own sprint.
- `accessibility_audit`, `webview_elements` — XCTest-only; do not fit simdrive's vision-first model.
- `app_relaunch` — iOS 26.3 teardown recovery is fragile; deferred to a stability-focused cut.

## 0.2.0a2 — 2026-04-30

early adopter v0.2.0a1 dogfood feedback round. simdrive is now an early adopter's canonical iOS sim driver (SpecterQA archived). Three rough edges patched plus a maintainer-feedback follow-up: SSIM region masking, stable_id_loose, step_id correlation, list_devices HID truth, richer recording metadata, CLI flags, and richer replay halt context.

### Fixed
- **Recordings serialize `stable_id` alongside pixel coords.** Replays now prefer stable_id resolution against the live observe and fall back to the recorded pixel only when the stable_id can't be found in the current screen. Previous behavior: layout shifts of even one pixel would silently tap the wrong place.
- **`observe(annotate=false)` no longer wipes the mark cache.** Subsequent `tap text=` / `mark=` / `stable_id=` calls now resolve against the most recent annotated observe, instead of failing with "no marks available."

### Added
- **`type_text` response now includes `keyboard_visible` and `focused_field`.** Removes the need to follow every type_text with an extra `observe` to verify focus. `focused_field` carries the `stable_id` of the `tap_first` target when one was supplied.
- **SSIM region masking via `mask_regions` on `replay` + `ssim_masks` in `recording.yaml`.** Blank rectangles in both screenshots before the similarity compute so the iOS status-bar clock (and any other dynamic chrome) stops dragging same-screen SSIM into the 0.6s. Accepts `[x, y, w, h]` tuples or `{x, y, w, h, label?}` dicts. YAML field is consulted only when the caller passes nothing.
- **`Mark.stable_id_loose` companion.** 60px bucket (3× the tight 20px) tolerates the >3px layout shifts that re-bucket the tight `stable_id`. Surfaced on `Mark.to_dict`, accepted by `tap`, persisted alongside `stable_id` in recordings, and tried by replay when tight resolution misses before falling through to pixel coords.
- **`step_id` returned by act tools while recording.** `tap` / `swipe` / `type_text` / `press_key` responses include the recorder step index when a recording is active (omitted otherwise) so callers can correlate live actions with the recording's step list.
- **`list_devices` reports `hid_supported` + `hid_note`.** Each device entry now carries `hid_supported: false` (real-device input still routes through WDA, which is on the v0.3 roadmap), and the response carries a top-level `hid_note` string explaining what to use instead. No more guessing whether tap will work.
- **Richer recording metadata.** `recording.yaml` now captures `simdrive_version`, `created_by_session`, `screenshot_size_pixels`, and a `tags: ` list. `record_start({tags: [...]})` lets callers pin free-form tags into the recording.
- **`simdrive --version` / `--help`.** The CLI no longer launches an MCP server when invoked with a flag — `--version` / `-V` prints `simdrive <version>`, `--help` / `-h` prints a one-screen usage blurb.
- **Replay halt context.** `replay` returns now include `halt_reason` (`"drift"` | `"execute_error"` | `null`), `threshold` (the value passed in), and `steps_planned` (total steps in the recording) on every response so callers can render a useful halt message without re-loading the YAML.

## 0.2.0a1 — 2026-04-29

First slice of real-device support. **Observe + logs + app lifecycle** work against connected iPhones and iPads. Touch input still requires WebDriverAgent (v0.2.x roadmap; see `docs/REAL_DEVICE_FEASIBILITY.md`).

### Added
- **`target` parameter on `session_start`**: `"simulator"` (default) or `"device"` to attach to a paired iPhone/iPad by UDID.
- **`list_devices` MCP tool** — enumerates all paired real devices via `xcrun devicectl`. Returns udid, name, model, transport, state.
- **`device.py` backend module** — `idevicescreenshot` for screenshots, `idevicesyslog` for logs, `xcrun devicectl device install/process launch/process signal` for app lifecycle.
- **`device_input_unavailable` error code** — clear, actionable error for tap/swipe/type_text/press_key on real-device sessions, pointing at the v0.2 WDA roadmap.

### Requirements (real device)
- macOS with Xcode (provides `devicectl`)
- `brew install libimobiledevice` (provides `idevicescreenshot`, `idevicesyslog`)
- Device paired with this Mac via Xcode (one-time)
- Developer Disk Image mounted on the device — error message names the exact `ideviceimagemounter` command if missing

## 0.1.0a2 — 2026-04-29

dogfood feedback round 1 (a user regression workload).

### Fixed
- **`type_text` now correctly uppercases** — sends the Shift HID modifier for `A-Z` and shifted symbols (`!@#$%^&*_+{}|:"<>?~`). Previous behavior typed `"TESTLIB"` as `"testlib"`. Credentialed flows (basic auth, SAML, OIDC) now work.
- `swipe` warns when the end y-coordinate falls in the iOS home-indicator zone (bottom ~80px). Saves an accidental "exit to home screen" gesture.

### Added
- **Sidecar JSON per observation** — every screenshot now writes `<screenshot>.json` next to the PNG with the full structured observation (marks, bounds, captured_at, logs). A session directory is now a complete artifact for downstream test infrastructure; no need to capture MCP responses by hand.
- **`actions.jsonl` per session** — every tap / swipe / type_text / press_key call appends to `<session_workdir>/actions.jsonl`. Replay-ready without `record_start`.
- **`Mark.stable_id`** — short hash of `(text + bucketed-position)`. Survives mark-id reshuffling between observes. New tap form: `tap({stable_id: "abc123"})`.

### Investigation notes (not changed)
- A "candidate-build app exits on `< Back` tap" log signature (`Failed to create a bundle instance representing '...Tests.xctest'`) is iOS looking up a host-app test bundle, not anything simdrive ships. simdrive does not run XCTest. Likely a candidate-side regression in scene-lifecycle teardown.
- The 1-in-4 first-launch-alert miss is being investigated — likely a SpringBoard PID-handoff race during permission-alert ownership transition.

## 0.1.0a1 — 2026-04-27

Initial alpha. simdrive is a fresh package, born from the ashes of `specterqa-ios` after a hard pivot away from XCTest.

### What's in
- 12-tool MCP surface: lifecycle (3) + observe (1) + act (4) + record/replay (3) + logs (1)
- **Real UITouch input**: bundled native helper (`simdrive-input`) drives the simulator through CoreSimulator's HID port. Triggers UITextField first-responder (synthetic mouse events do not on iOS 26). Background dispatch — your foreground app keeps focus.
- **Set-of-Mark observe**: every observe returns the screenshot plus an annotated copy with numbered red boxes drawn over each detected text region. The agent never has to compute pixels.
- **Hybrid tap targets**: `tap` (and `swipe` endpoints, `type_text` `tap_first`) accept `{x, y}` coords, `{mark: <id>}` from the latest observe, or `{text: "..."}` matched against detected text.
- Screenshot capture, log tail (with NSPredicate filter), app launch
- YAML+PNG recording format with drift-aware replay (SSIM)
- 22 unit tests + comprehensive live E2E harness against TestKitApp

### Known limitations
- macOS only; Simulator only. Real-device support is post-v0.1.

### Hard breaks from `specterqa-ios`
- Different package name (`pip install simdrive`)
- No Swift runner, no XCTest, no accessibility-tree selectors
- No HTTP daemon — pure subprocess + AppleScript
- Recording format is incompatible with v16
