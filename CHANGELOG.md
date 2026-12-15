# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Capture CLI:**
  - `sdr-sweeper ism` runs rtl_433 for a set time, on one frequency or hopping across several, and stores every decoded packet. It picks a wider sample rate automatically for 868/915 MHz devices.
  - `sdr-sweeper sweep` runs one wideband pass, stores every bin, then marks runs of bins that stand above the local noise floor as signals and tags each with its likely US frequency allocation.
  - `sdr-sweeper report` lists capture runs, decoded devices, saved observations, the strongest signals from the latest sweep and a count of signals per band.
- **Sweep engines:** soapy_power is the default. It uses Welch averaging, requests a 25% edge crop and applies constant detrending. `--engine rtl_power` supports coarse settings that leave Soapy fewer than two usable bins. Both use rtl_power-format CSV with engine-specific timestamp handling.
- **SQLite store** at `data/sdr.db`, overridable with `--db` or `SDR_SWEEPER_DB`. It has `runs`, `ism_events`, `sweep_bins`, `signals` and `observations` tables, plus a `devices` view that rolls packets up per physical device. Raw CSVs and tool logs go to `raw/` next to the database.
- **MCP server** (`sdr-sweeper mcp`) that gives Claude the store:
  - `schema`, `query` (one read-only statement, 10 s limit) and `report`.
  - `capture_ism` and `capture_sweep`.
  - `record_observations`, which saves findings from other tools such as AetherLink aircraft, ships, pagers and ISM devices, keyed by a stable identity, so they join the same history.
  - `identify` and `update_sigidwiki`.
- **Signal Identification Wiki lookups:**
  - `sdr-sweeper sigid-update` downloads the wiki's signal list into `sigidwiki.json` beside the database. Updates replace the git-ignored cache atomically after all pages arrive.
  - `sdr-sweeper identify <freq>` and `report` list candidates with source links. Nearby listed frequencies come first, followed by range-only entries, narrowest first. Bandwidth-based tolerance is capped at 10 MHz.
- A US band-plan lookup that picks the narrowest match. Band tags and wiki candidates are hints, not identifications.
- Clear failure records when no dongle is attached or a tool is missing:
  - Notes quote the tool's error lines rather than its usage text.
  - rtl_433's own log is captured, since it hides errors when printing JSON.
  - Programs are found in Homebrew and `~/.local/bin` even when `PATH` is minimal.
- Tests that need no radio: parsers for both engines' output, signal detection, band and wiki matching, wiki download pagination, the read-only query guard, observations, the MCP tool list, the CLI, and graceful failures.
- README sections on installing the radio programs, using the CLI and registering the MCP server.

### Changed

- `data/` is git-ignored, because captures can be large and can reveal location.
- Ruff now ignores `COM812`, which conflicts with the formatter, and test files skip `S101`, `PLR2004`, `INP001` and `D103`.
- New dependency: `mcp` (the official MCP Python SDK).

### Fixed

- Preserve UTC timestamps from Soapy sweeps across host timezones.
- Restrict MCP queries to survey reads, run blocking tools in workers, and upgrade older stores at startup.
- Commit observation imports atomically and release the receiver when a capture is interrupted.
- Limit MCP queries to 1 MiB per SQLite value or encoded record, 100 result columns, 64 KiB of SQL, 16 arguments per function call, expression depth 32, 16 compound `SELECT` terms, 1024-byte `LIKE`/`GLOB` patterns, 4 concurrent executions, and 16 MiB of UTF-8 text and raw blobs before JSON encoding. Preload stored schemas before applying caller limits, disable binary JSON array/object constructors and aggregates, and require SQLite 3.55 or newer for text JSON aggregates.
- Reject observation imports atomically when an encoded observation or run record exceeds the import limit, accounting for metadata and notes.
