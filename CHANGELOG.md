# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `sdr-sweeper ism` runs rtl_433 for a set time, on one frequency or hopping across several, and stores every decoded packet. It picks a wider sample rate automatically for 868/915 MHz devices.
- `sdr-sweeper sweep` runs one rtl_power pass and stores every bin. It then marks runs of bins that stand above the local noise floor as signals and tags each with its likely US frequency allocation.
- `sdr-sweeper report` lists capture runs, the devices rtl_433 has decoded, the strongest signals from the latest sweep and a count of signals per band.
- A SQLite store at `data/sdr.db`, overridable with `--db` or `SDR_SWEEPER_DB`. It has `runs`, `ism_events`, `sweep_bins` and `signals` tables, plus a `devices` view that rolls packets up per physical device.
- A US band-plan lookup that picks the narrowest match. Its results are approximate hints, not identifications.
- Clear failure records when no dongle is attached or a tool is missing. rtl_433's own error log is captured, since it hides errors when printing JSON.
- Tests that need no radio: parsers, signal detection, band lookup, a store and report round trip, and graceful failures.
- A README section on using the CLI.

### Changed

- `data/` is git-ignored, because captures can be large and can reveal location.
- Ruff now ignores `COM812`, which conflicts with the formatter, and test files skip `S101`, `PLR2004`, `INP001` and `D103`.
