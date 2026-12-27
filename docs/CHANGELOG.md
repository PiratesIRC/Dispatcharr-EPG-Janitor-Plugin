# Changelog

What changed in each version, described by what you will notice rather
than by which functions moved.

Versions use a `1.26.{DDD}{HHMM}` string: day-of-year plus 24-hour local time.
The [Releases page](https://github.com/PiratesIRC/Dispatcharr-EPG-Janitor-Plugin/releases)
carries the downloadable archive for each.

## 1.26.3611438 (2026-12-27)

### Added

- **Auto-fill Guide ID Sources also gives US local stations a guide.** A channel such as `US: NBC 5 Cincinnati (WLWT)` gets the guide entry `WLWT-DT` when the callsign in brackets, the provider's guide ID and the entry all name the same station, and the network in the channel name is the one the plugin's station list gives for it. A CW channel that carries an NBC station's ID is left alone.
- **A Canadian callsign in brackets no longer blocks a guide ID match.** `CA: CTV Toronto (CFTO)` now matches the entry `CTV Toronto`.

### Fixed

- **A damaged guide file no longer stops Apply Pinned EPG.** A corrupt compressed file or one with an unknown text encoding is named in a warning and skipped, and the other sources are still used. A programme with an impossible date is skipped on its own.

## 1.26.3602026 (2026-12-26)

### Added

- **Pinned EPG can also match by the provider's guide ID.** A new setting, Auto-fill Guide ID Sources, names EPG sources, usually the guide your M3U provider supplies. A pinned channel that got no guide by name gets the entry with its own guide ID, but only when the names agree too, any country code on the channel or the entry agrees with the ID, and the entry lists programmes in the next 24 hours. Empty, the default, keeps this off.

### Removed

- **The plugin no longer reports usage.** It sends no work totals and no random install id anywhere, and the setting for it is gone. Counts kept in files on your own machine stay.

## 1.26.3322055 (2026-11-28)

### Added

- **Pinned EPG can fill a guide on its own for channels the map does not name.** Two new settings in the Pinned EPG rules section: Auto-fill Guide Sources (the EPG sources to take a guide from; empty keeps the auto-fill off) and Auto-fill May Replace Dummy Source ID (the dummy guide the auto channel sync sets). A channel gets a guide only when exactly one entry in those sources has the same name after tags are removed, comes from a source whose name carries the channel's country code, has no Pacific or West marker the channel lacks, and lists programmes in the next 24 hours. HD and SD twins are used only when they list the same programmes. Any other case leaves the channel as it was.
- **A channel on another dummy guide is never changed.** It is named in one warning per run, so a guide managed by another plugin stays as it is.
- **Country codes and quality words written before a channel name are read the same as the plain name** by the auto-fill: `CA TSN1`, `UK FHD  ITV1` and `UKUHD:` match like `TSN1`, `ITV1` and `UK:`.

### Changed

- **Apply Pinned EPG runs one at a time.** A second apply that starts while one is running does nothing and says so.
- **Apply Pinned EPG no longer asks Dispatcharr to re-read programmes a guide entry already has.**
- **Pinned rules read a channel the way the channel list shows it.** A channel override's name and group are used, and a channel whose override sets its guide is never changed.

## 1.26.3302104 (2026-11-26)

### Changed

- **The plugin's private state files are written owner-only.** This covers the last scan's results, the match tally, the usage id and the migration record. This release answers the Plugin Hub storage audit, Dispatcharr/Plugins#618.
- **The user guide says when the old files can be deleted.** Delete the old `/data` files once `migrated.json` lists no failures and no old file has changed since its recorded time. The guide now states both conditions.

### Fixed

- **A copy that failed once is caught up in the same run.** If the first copy of the match tally fails, the next count adds its lines to the new file without waiting for a restart. Each old line is counted once.
- **A scan whose worker died no longer blocks new scans until the next restart.** Both progress files now follow one 15-minute freshness rule, so a stale record stops blocking scans on its own.
- **Scans started by this release show in workers still on the previous release.** During the rollout the progress record is written to the old file as well. A failed write to the old file is logged once and never stops a scan.

## 1.26.3301738 (2026-11-26)

### Added

- **Pinned EPG rules keep a fixed guide on channels that an M3U refresh resets.** A new Pinned EPG rules section takes the channel groups to cover, the M3U accounts whose refresh should trigger it, and a JSON map of channel name to guide. After each refresh of a pinned account the plugin re-applies the map to the channels in the pinned groups. Names match exactly once a leading rank number, a country prefix, quality tags and `(A)` style tags are removed; there is no fuzzy scoring. A guide is never cleared, and a map entry whose guide is missing or ambiguous leaves its channel unchanged and is reported.
- **Two new actions.** Preview Pinned EPG (blue) writes a CSV of what the map would change and changes nothing. Apply Pinned EPG (orange) makes the changes and also runs on its own after an M3U refresh; a refresh of an account that is not pinned is ignored.

### Changed

- **On Dispatcharr 0.34 the plugin keeps its private files in its own data directory** (`/data/plugins/_data/<plugin id>/`): the last scan's results, the match tally behind the EPGs Matched badge and the anonymous usage id. The scan progress file sits beside that directory, so every worker reads the same record. On Dispatcharr 0.33 nothing moves.
- **On first start the old files are copied, not moved.** `/data/epg_janitor_results.json`, `/data/epg_janitor_match_counts.jsonl` and `/data/plugin_stats/epg-janitor/` are copied into the data directory, and each copy is recorded in `migrated.json`. No old file is deleted, renamed or edited, and no file already in the data directory is overwritten. The usage id carries over unchanged, so the install is counted once. Delete the old files by hand once `migrated.json` lists no failures.
- **CSV exports stay where they were**, in `/data/exports/`, and the Auto-Match preview stays at `/data/epg_automatch_preview.csv`.

## 1.26.3262133 (2026-11-22)

### Changed

- **The five scan actions report their real result on Dispatcharr 0.34.** Scan Missing EPG, Preview Auto-Match, Apply Auto-Match and both Scan & Heal actions now run as Dispatcharr tasks, so the task banner turns green or red with the plugin's own message when the scan ends, and the plugin page's Tasks list shows the percentage while it runs. A Plugins page reload waits until a running scan finishes. On Dispatcharr 0.33 a long scan still continues in the background after ten seconds.
- **Report and CSV file names use Dispatcharr's time zone** instead of UTC.

## 1.26.3251831 (2026-11-21)

### Changed

- **On Dispatcharr 0.34 and later the settings form is drawn in collapsible sections.** The groups you rarely open (channel databases, normalization, aliases, the watchdog, housekeeping and usage counts) start closed. Dispatcharr 0.33 and earlier show the same flat form as before.
- **Seven text settings become pick lists or a table on 0.34.** Channel Profile Names, Channel Groups, Ignore Groups, EPG Sources to Match, Heal Fallback EPG Sources and the watchdog's excluded sources are now lists you pick from, and Custom Channel Aliases is a table with one row per channel. Your saved values carry over and are already selected. The group and source lists offer every current name, one pattern per name prefix (for example `US:*` for `US: ABC` and `guru-*` for `guru-US`), and any pattern you saved before, such as `*UK*`. A list is read when the plugin loads, so a group or source added later appears after you press the refresh control on the Plugins page.
- **The Plugin Hub copy of this release needs Dispatcharr 0.34.0 or later**, because the new form needs the version 1 plugin manifest. Dispatcharr 0.33 and earlier cannot install it from the Hub.

### Fixed

- **The Heal Fallback EPG Sources help text now describes what the setting does.** It said an empty value limits heal to each channel's current EPG source. An empty value actually uses EPG Sources to Match, and every active source when that is empty too. It also did not say that the setting accepts `*` and `?` wildcards, which it always has.

## 1.26.2971931 (2026-10-24)

### Fixed

- **Installs added through the Plugin Hub or by importing the release zip now read their own settings in the background.** Dispatcharr names a plugin's stored settings after the folder it is installed in, and since Dispatcharr 0.23.0 its Hub installer and zip importer turn the hyphen in that folder name into an underscore. The plugin looked its settings up under the hyphenated name, so on those installs the scheduled EPG Freshness Watchdog ran with its default settings, ignoring your excluded sources and staleness threshold, and Share anonymous usage counts never sent anything. The plugin now uses the name of the folder it is actually installed in. Installs copied in by hand were not affected.

## 1.26.2971048 (2026-10-24)

### Fixed

- **Channels assigned by Apply Auto-Match or Scan & Heal now show their guide right away.** Before this release the plugin saved the new assignment but never asked Dispatcharr to load programmes for it, so the channel stayed empty in the guide until that EPG source's next scheduled refresh, which can be hours or days later. The plugin now queues the same programme load that Dispatcharr runs when you assign a guide by hand. On a large source each channel can take a minute or two to fill in.

## 1.26.2901817 (2026-10-17)

### Fixed

- **Auto-match and heal no longer pause the rest of Dispatcharr while they prepare.** Before matching, both actions prepare every EPG name once, and that step never paused for other work: on an installation with about 23,000 EPG names it held the Dispatcharr worker for over a second, so other requests and streams served by that worker waited. It now pauses every 500 names, so the worker keeps serving. Match results are unchanged.

### Changed

- The release archive now carries signed build provenance. Check a downloaded copy with `gh attestation verify EPG-Janitor.zip -R PiratesIRC/Dispatcharr-EPG-Janitor-Plugin --signer-workflow PiratesIRC/Dispatcharr-EPG-Janitor-Plugin/.github/workflows/ci.yml`. 

## 1.26.2832018 (2026-10-10)

### Added

- **Anonymous usage counts.** A new setting, Share anonymous usage counts, in its own section at the end of the settings and on by default, sends this plugin's EPGs Matched total (guide assignments written to channels) and a random install id to the plugin author's counter at plugin-stats.dpas.workers.dev, so the README badges count every install, not only the author's. It sends when an action or a scheduled run finishes, at most once an hour after a successful send, or ten minutes after the last successful send when a run has just assigned guides. No names, channels, guide sources, URLs or settings are sent. Untick it to stop; this install's figures are deleted from the server the next time an action runs. Installs upgraded to this version start sending on their next action unless the setting is unticked. The scheduled EPG Freshness Watchdog report takes effect after the next Celery worker restart. Details: README, Anonymous usage counts.

### Changed

- The user guide now names this one HTTPS request of the plugin's own; it previously said the plugin had no network code. The README badges read the plugin-stats counter.

## 1.26.2481223 - 5 September 2026

- **The plugin now keeps a running count of the guide assignments it writes.**
  Apply Auto-Match and Apply Heal each append one line to
  `/data/epg_janitor_match_counts.jsonl` recording how many assignments
  Dispatcharr confirmed, taken from the batch result rather than from what the
  matcher proposed. A preview writes nothing and records nothing. The line is
  written from a finally block, so an apply that fails afterwards still records
  what it did, and a failure to write the count is logged and ignored rather
  than turning a completed run into a reported error.
- **Nothing identifying is written to that file.** It holds a timestamp, one
  fixed action name and a whole number. No channel name, no group, no EPG
  source, no address. The total is intended to be published as a badge on the
  project page, so a test pins the set of keys the record may contain.
- **A script publishes the total.** `scripts/update_epgs_matched_badge.py` adds
  up the tally inside the container and writes a Shields.io endpoint document to
  a GitHub Gist that the badge points at, with a PowerShell wrapper for a
  scheduled refresh. Its opening number is reconstructed by counting rows in the
  CSV exports already on disk, which is an estimate rather than a measurement,
  because those files record what a run decided rather than what Dispatcharr
  confirmed. The record carrying it says so in its own action field, and
  everything counted afterwards is measured.

## 1.26.2481205 - 5 September 2026

- **The Suffix Bad EPG button is now red and its confirmation says why.** It was
  orange, and the colour key introduced in 1.26.2481115 states that orange
  removes no guide assignment. That was wrong for this button: when the setting
  Also Remove EPG When Adding Suffix is on, the action removes the EPG
  assignment from every channel it renames. A button colour cannot change with a
  setting, so it now carries the worst consequence it can have, and the
  confirmation prompt names the removal. Every one of the fifteen actions was
  checked for the same problem by reading which ones write a cleared assignment;
  this was the only one.
- **The line in each CSV export naming the channel databases now reports what
  the run used.** It was built with a more forgiving reading of the setting than
  the run itself performs, and it walked every stored setting rather than the
  databases that ship. So it could name a database the run never loaded, could
  keep naming a country whose file had been removed, and did not report a
  database left at its default. The run and the report now share one function
  that decides this.
- **The export preamble now reports the custom channel alias table.** A custom
  alias replaces the built-in list for that channel name and can by itself
  explain a surprising row in the export the preamble heads, and it was not
  mentioned. It reports how many alias keys were in play.
- **Which settings the export preamble reports is no longer a hand-written
  list.** It is taken from the settings the form declares, minus the watchdog
  ones, which govern a background job that writes no export. A setting added in
  future is therefore reported automatically instead of being silently absent
  until somebody remembers it.
- **An unreadable export retention value is now logged.** A value that cannot be
  read as a whole number switches the cleanup off, exactly as a deliberate 0
  does, and nothing distinguished the two. A number field round-tripping as
  "7.0" is enough to trigger it.
- **The Clear Exports button and the age-based cleanup now agree, by
  construction, on which files belong to this plugin.** Each decided separately
  before, so a change to the naming had to be made twice.

## 1.26.2481115 - 5 September 2026

- **A new setting, Delete CSV Exports Older Than (Days).** After each export,
  this plugin's own exports in `/data/exports/` older than that many days are
  deleted. It is off by default, at `0`, so nothing is removed unless you ask
  for it. That directory is shared with other Dispatcharr plugins, so only files
  named `epg_janitor_*.csv` are ever considered; the file a run has just written
  is never deleted, and at least one file always survives, so a small number
  cannot empty the directory. A failure to tidy up never turns a successful
  export into a reported error. The Clear Exports button is unchanged and still
  deletes every export regardless of age.
- **The settings form is divided into sections, and the twelve channel-database
  toggles now sit under a heading of their own.** They used to be rendered above
  every heading, so the form opened with twelve unlabelled country checkboxes
  and the Quick Start panel sat below them. Every section body now says what the
  section governs plus one thing the field labels do not. No setting changed its
  stored id, so saved values are unaffected. The five watchdog settings lost the
  redundant `Watchdog:` prefix from their labels.
- **Button colour now tells you the consequence.** Red can remove a guide
  assignment you rely on and always asks for confirmation, orange writes data or
  clears state but removes no assignment, green runs an operation that writes no
  channel data, and blue only reads. Two buttons were previously the opposite of
  this: Apply Auto-Match was green although it overwrites an existing assignment
  above the confidence threshold, and Clear Exports was red although it deletes
  only export files. Remove EPG from Hidden Channels is now red like the three
  other actions that remove EPG assignments.
- **Every CSV export now opens with a preamble that says what the file is and
  what the run did.** Two of the four exports previously had no preamble at all.
  It now names the report, tells you the commented lines are a description of
  the run rather than data, states the counts the run produced before listing
  the settings it used, and records which channel databases were enabled.
  Settings read as Yes and No rather than as Python `True` and the string
  `true`, a setting left at its default reports the value the run actually used
  instead of `(not set)`, the confidence thresholds say what the number means,
  and every setting is named exactly as the form names it. The whole preamble is
  plain ASCII, because a spreadsheet opening a CSV under a different codepage
  turns anything else into unreadable characters.
- **Two report lines that were wrong are corrected.** The Scan and Heal report
  counted every replacement candidate under a heading saying how many were
  written, including the ones below the confidence threshold that Scan and Heal
  deliberately does not write. The Auto-Match report claimed assignments had
  been written while the file is in fact produced before they are applied, and
  counted a smaller set of rows than the apply step uses; it now reports how many
  the run is about to apply and says where the confirmed number is recorded.
- **A setting typed one entry per line no longer breaks the export.** Channel
  groups, profiles and EPG sources may be entered separated by newlines as well
  as commas, and such a value was written into the preamble unchanged, so its
  continuation lines carried no comment marker and a spreadsheet read them as
  data.
- **The user guide has been corrected against the plugin.** It named five
  watchdog settings and one button under names that do not exist, quoted a log
  line the plugin does not emit, and did not document the export retention
  setting.

## 1.26.2281111 - 16 August 2026

- **Channel names with a bracketed group in the middle now match correctly.**
  This is the same defect that 1.26.2241232 fixed for quality tags, in a second
  place that was missed. Removing a bracketed group such as `(Southern
  California)` or `(TEN)` removed the spaces around it too, so `Big Ten Network
  (Southern California) Alternate` became `Big 10 NetworkAlternate` and
  `Penthouse (TEN) On Demand` became `PenthouseOn Demand`. Two words glued
  together match nothing, and a single-word custom ignore tag could not reach a
  glued word either. Bracketed groups are now replaced with a space. Measured
  against every channel and guide name on a live installation: 101 of 25,231
  names normalise differently, every one of them a name that was previously
  glued, and no name loses or gains any text.
- **Failures are now visible instead of looking like success.** Every action
  that could fail returned its explanation in the field Dispatcharr renders as a
  green notice that closes itself after four seconds, and set nothing in the
  field it renders as a persistent red one. Forty such returns now populate
  both, so a failed run leaves a message on screen.
- **The help text under five settings was wrong or incomplete**, because it had
  been edited in the published manifest rather than in the code that Dispatcharr
  actually reads. Most visibly, the note explaining that leaving **EPG Sources
  to Match** empty will match foreign-country guides had never been shown to
  anyone. The two are now identical, and a test keeps them that way.

## 1.26.2241232 - 12 August 2026

- **Channel names with a quality tag in the middle now match correctly. This is
  the change that 1.26.2241113 said it made and did not.** Stripping a tag such
  as `FHD` or `[HD]` removed the spaces around it too, so `SKY NEWS FHD rec`
  became `SKY NEWSrec` and `CNN [HD] USA` became `CNNUSA`. Two words glued
  together match nothing, and a glued word could not be reached by a custom
  ignore tag either, so that setting appeared to do nothing on exactly the names
  the gluing had damaged. Tags are now replaced with a space. Measured against
  the shipped channel databases: 134 of 43,469 names normalise differently, all
  of them names that were previously glued.

## 1.26.2241113 - 12 August 2026

- **A new optional job keeps your guide from running dry: the EPG Freshness
  Watchdog.** Every few hours it checks each active EPG source and, if one is in
  error or its guide is about to run out, it re-triggers Dispatcharr's own
  refresh and writes what it did to System Events. It never edits channels and
  it is **off by default**. Five settings control it, under a new "EPG Freshness
  Watchdog" section: turn it on, how often it checks (6 hours), how close to
  running out a source has to be before it acts (12 hours), source IDs it must
  never touch, and whether to log successful repairs as well as failures. There
  is also a "Run EPG Watchdog Now" button if you would rather not wait for the
  schedule. After enabling it, click Validate Settings once to arm the schedule.

- **Every licensed US television station now anchors a match.** The allowlist
  that decides whether a callsign-shaped token is a real station used to be
  built only from the names inside the shipped channel databases, which covered
  2857 callsigns. It now also reads a shipped list of every callsign the FCC
  licenses, 3037 of them. The 397 stations that only the FCC knew about could
  not reach high confidence before and now can. Callsign-shaped English words
  such as `KILN` and `WHIP` are still rejected, and real stations whose callsign
  is an English word, such as `KING` and `WAVE`, are still accepted.

- **This version claimed to fix quality tags in the middle of a channel name. It
  did not.** The change was made in a component shared with the sibling plugins,
  but EPG Janitor keeps its own copy of the function in question, so the shared
  fix never ran here. Names such as `SKY NEWS FHD rec` still normalised to
  `SKY NEWSrec` in this version. It is genuinely fixed in 1.26.2241232 above.
  The entry is left here rather than deleted, because this version was released
  and published with the claim in it.

- **The front page is shorter and there is a proper user guide.** The README had
  grown into both an introduction and a full reference. The reference half now
  lives in `docs/USER-GUIDE.md`, which also covers the watchdog and the callsign
  allowlist, and this changelog is published alongside it.

## 1.26.1930615 - 12 July 2026

- **Invisible Unicode characters no longer break matching.** Zero-width
  formatting characters embedded in a channel name are stripped before
  comparison, so a name that looked identical but would not match now does.

## 1.26.1791309 - 28 June 2026

- **Rebrand and abbreviation aliases.** Common channel rebrands and
  abbreviations now resolve to their current EPG names: `FXM` to FX Movie
  Channel, `HBO2` to HBO Hits, `HBO Zone` to HBO Movies, `HBO Signature` to HBO
  Drama, `EPIX` to MGM+, `DIY` to Magnolia, `MoreMax` to Cinemax Hits.
- **Shared matcher core.** The fuzzy-matching primitives moved into a single
  shared component used across the sibling plugins, ending the drift between
  them. This is an internal change: matching behaviour is frozen by tests that
  fail if any result moves.

## 1.26.1711049, 1.26.1711217, 1.26.1711237 - 20 June 2026

Three release builds on one day. Packaging and version-consistency fixes; no
behaviour change.

## 1.26.1660712 - 15 June 2026

Matcher accuracy and coverage.

- **`CALLSIGN (NETWORK)` anchoring.** US over-the-air affiliates now match
  against feeds that name stations `KGTV (ABC)` or `WPLG-DT (CBS)`, the format
  used by sources such as jesmann-US.
- **Three-letter and word-shaped callsigns.** Grandfathered three-letter
  callsigns in parentheses (`(WWL)`, `(WJZ)`, `(KYW)`, `(WRC)`) and real
  word-shaped callsigns (`(KING)`, `(WAVE)`) now anchor to their `CALLSIGN-DT`
  EPG entries instead of being missed. This closed a gap that had left
  major-market affiliates in New Orleans, Baltimore, Philadelphia, Washington DC
  and Seattle unmatched.
- **Sibling-channel precision.** Numbered, time-shifted and ordinal siblings no
  longer cross-match: `Fox Sports 1` against `Fox Sports 2`, `BBC One` against
  `BBC Two`, `ITV2` against `ITV2 +1`.
- **Corrected similarity scoring.** The Levenshtein ratio now matches the
  standard definition, removing inflated scores that had let near-identical
  siblings slip past the threshold. The optional `rapidfuzz` library, when
  present, accelerates this by 20 to 50 times without changing any score.
- **Smarter name normalization.** Number words fold to digits (`BBC Three`
  equals `BBC 3`), CamelCase splits (`DangerTV` becomes `Danger TV`), dotted
  compounds split (`JusticeCentral.TV`), while radio frequencies such as `97.2`
  are preserved. Fixes a case where `USA Network` was over-stripped to
  `Network`. Streaming-platform source tags (Pluto, Tubi, Roku and similar) are
  stripped for matching.
- **Box-bar delimiters and non-ASCII names.** Names using Unicode box-bar
  prefixes, the `UK┃Discovery` and `US│ESPN` style used by some IPTV bouquets,
  have that prefix stripped for matching. Names in Cyrillic, CJK and Arabic are
  preserved through normalization instead of being blanked out, while the `+`
  brand marker in Discovery+ and Disney+ is kept.
- **Norway channel database** added.

## 1.26.1420824 - 22 May 2026

- **Adaptive action execution.** A long-running job no longer holds the browser
  request open. Fast jobs still return their result directly; slow ones continue
  in the background and report progress through the Status / Results action.
- Verified against Dispatcharr v0.25.

## 1.26.1021323, 1.26.1021336, 1.26.1021352 - 12 April 2026

The 1.26.0 rewrite.

- **New fuzzy matching pipeline** with an alias table, ported from the Lineuparr
  plugin: alias lookup, then exact, then substring, then token-sort comparison,
  with thresholds that tighten for short names.
- **EPG matching overhaul** combining that pipeline with weighted structural
  scoring over callsign, state, city and network.
- **Dispatcharr v0.20.0 interface**: section dividers, help text, placeholders,
  textarea inputs for multi-value fields, and colour-coded action buttons with
  confirmation dialogs.
- **Performance cache** for normalized names.
- Added a licence and the plugin metadata required for submission to the
  official Dispatcharr Plugins repository.

## 0.7.0a - 9 March 2026

Compatibility with the Dispatcharr 0.2x series.

## 0.6.1 - 17 December 2025

## 0.6.0 - 13 November 2025

Token caching for API access.

## 0.5 - 9 November 2025

Fixed the groups validation endpoint.

## 0.4 - 6 November 2025

**Scan & Heal** added: find channels whose EPG assignment has no program data
and replace it with a working alternative.

## 0.3 - 24 October 2025

## 0.2, 0.2.1 - 29 September 2025

## 0.1 - 23 September 2025

Initial release.
