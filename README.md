## How it works

The V3 only sees about 2.4 MHz at a time. Sweep tools retune hop by hop across the range, average the power in each frequency bin over an integration interval, and write one row per hop. Stack the full sweeps over time and you have a 2D array: frequency on one axis, time on the other, power as intensity.

## 1. Hardware and placement

- **Antenna:** the dipole kit that came with the V3 is fine for a first test. For a full 25 MHz–1.7 GHz portrait, a discone is the standard wideband choice. Mount it outside, as high as you can, and away from the house's switching power supplies.
- **Your elevation cuts both ways.** You'll hear a lot, but strong FM broadcast signals can overload the tuner and paint fake intermod signals across the image.
  - Use fixed gain, not AGC.
  - Add an FM bandstop filter.
  - Quick test for fakes: drop the gain 10 dB. Real signals drop about 10 dB; spurs drop much more or vanish.
- **Host:** a Pi or an old laptop running unattended. Put the dongle on a USB extension away from the computer so you don't capture its noise.
- **Dongle:** a 24-hour capture ties it up, which is another argument for buying a second one.

## 2. Capture

Run a single pass first and time it:

```
rtl_power -f 24M:1700M:250k -g 30 -c 25% -1 test.csv
```

Then run the real capture:

```
rtl_power -f 24M:1700M:250k -g 30 -c 25% -i 60 -e 24h survey.csv
```

- `-f start:stop:bin` sets the range and bin width.
- `-c` crops the rolled-off edges of each hop.
- `-i` is the integration interval. If one pass takes longer than `-i`, rows just arrive slower, so set `-i` close to your measured pass time.
- At 250 kHz bins you get about 6,700 columns. One row a minute for 24 hours lands around 100 MB of CSV, so gzip it.

**Sweeper options:**

| Tool                                                         | What it's good for                                           |
| ------------------------------------------------------------ | ------------------------------------------------------------ |
| **rtl_power**                                                | Ships with the rtl-sdr package. QSpectrumAnalyzer's docs recommend Keenerd's fork, saying the osmocom build of rtl_power is broken, especially with cropping. Check your output for banding at hop edges either way. |
| **[rtl_power_fftw](https://github.com/AD-Vega/rtl-power-fftw)** | Built at a Slovenian astronomical society; it uses the much faster FFTW library and runs acquisition and FFT in separate threads. One catch: it doesn't stitch overlapping hops, so overlap handling is up to you. It's also the right tool if you later do the hydrogen-line project. |
| **[soapy_power](https://github.com/xmikos/soapy_power)**     | Python, built on SoapySDR. It can write rtl_power-format output, lets you choose the FFT window and overlap, and applies fixes for RTL-SDR quirks. |
| **Your own sweeper**                                         | pyrtlsdr + numpy with Welch averaging, writing `.npy` or Parquet. Probably where you'll end up, since you'd control windowing, overlap, and storage directly. |

## 3. Render

**Off-the-shelf renderers for rtl_power CSV:**

- **[keenerd heatmap.py](https://github.com/keenerd/rtl-sdr-misc)** is the original.
  - It reads plain or gzipped CSV and has options for palette, dB limits, time ticks, time compression, and slicing by frequency range or time window.
  - Gotcha: it calls `Image.ANTIALIAS` and the font `getsize` method. Both were removed in Pillow 10, so the labeling step crashes on current installs. Patch those two calls or pin `pillow<10`.
  - It also draws pixel by pixel in pure Python, so large files are slow.
- **[CGrassin/rtl_power_scripts](https://github.com/CGrassin/rtl_power_scripts)**: keenerd's heatmap plus a flatten script that collapses the data to 1D, grouped by frequency or by time. Useful for a "busiest bands" chart alongside the portrait.

**Live exploration before you commit to a 24-hour run:**

- **[QSpectrumAnalyzer](https://github.com/xmikos/qspectrumanalyzer)**: a PyQtGraph GUI over soapy_power, rtl_power, and rtl_power_fftw. For consistent results it recommends turning off AGC and setting crop to 20% or more.
- **[Spektrum](https://github.com/pavels/spektrum)**: has max/min hold, and its relative mode pairs with a wideband noise source to measure filter response and antenna VSWR. That's the bench-instrument idea from the earlier list.



Sources:

- [QSpectrumAnalyzer (GitHub)](https://www.github.com/xmikos/qspectrumanalyzer) · [QSpectrumAnalyzer (PyPI)](https://pypi.org/project/qspectrumanalyzer)
- [soapy_power (PyPI)](https://pypi.python.org/pypi/soapy_power)
- [rtl_power_fftw — RTL-SDR.com](https://www.rtl-sdr.com/?p=10563) · [rtl_power_fftw man page](https://github.com/AD-Vega/rtl-power-fftw/blob/master/doc/rtl_power_fftw.1.md)
- [keenerd heatmap.py](https://raw.githubusercontent.com/keenerd/rtl-sdr-misc/master/heatmap/heatmap.py)
- [rtl-gopow (GitHub)](https://www.github.com/dhogborg/rtl-gopow) · [rtl-gopow (ecosyste.ms)](https://awesome.ecosyste.ms/projects/github.com%2Fdhogborg%2Frtl-gopow)
- [CGrassin/rtl_power_scripts](https://github.com/CGrassin/rtl_power_scripts)
- [Spektrum — RTL-SDR.com](https://www.rtl-sdr.com/spektrum-new-rtl-sdr-spectrum-analyzer-software/comment-page-161)


## What already exists

1. "Show me everything around me" dashboards
- Intercept (smittix) is the closest match. It's a free web dashboard that wraps proven decoders: rtl_433 (200+ device types like weather stations, tire-pressure sensors and IoT gadgets),
  dump1090 for aircraft, AIS for ships, pagers, APRS and satellites. It's actively developed, and there's an Adafruit guide for running it on a Raspberry Pi. It shows you what's happening now;
  it doesn't build up history.                                                                    Kismet turns rtl_433, ADS-B, AIS and utility-meter (rtlamr) output into a device inventory,
  with one record per thing it hears. This is the nearest thing to "a list of what's around me."  OpenWebRX+, BrowSDR and Cascade-SDR are browser-based receivers with built-in decoders.
                                                                                                   Claude controlling the radio (MCP servers)
- AetherLink-SDR-MCP (pip install aetherlink) gives Claude tools for ADS-B, AIS, pagers, scanning the 315/433/868/915 MHz bands and FFT spectrum analysis. It also has a mock mode that replays
  recordings.                                                                                     sdr-mcp offers spectrum, waterfall, FM audio and a station database. shack-mcp is aimed at ham
  radio.                                                                                          These control the radio live. None of them keeps a long-term history.
                                                                                                   Logging to a database
- rtl_433 can send its output straight to MQTT or InfluxDB, with Grafana for charts. This is well documented (Hackaday, rtl-sdr.com). The limitation is that it only logs devices it already has
  a decoder for.                                                                                 
4. Identifying unknown signals
- Universal Radio Hacker is the standard tool for picking apart unknown remotes and sensors.
- sigidwiki and ARTEMIS are reference catalogs for matching a signal to what it probably is.
- Mike Ossmann's Black Hat 2017 paper describes the overall approach (sweep, then detect, then classify) and is worth reading.
                                                                                                Long-term spectrum monitoring
- Specmon logs spectrum activity over long periods on a schedule and makes daily plots, but it doesn't alert on new signals. The rest of what I found here is academic work (RadioHound,
  crowdsourced anomaly detection) rather than tools you can install.                           

## The gap

Nothing ties all of this together into:
1. one store that holds both sweep data and decoded devices, over weeks;
2. a learned "normal" for your location, with alerts like "a new transmitter appeared at 912 MHz on Tuesday nights";
3. leftover signals that no decoder recognized, matched against band plans and sigidwiki;
4. a way for me to query that history, not just control the radio live.

That's a fairly small layer to build on top of existing tools. There's no reason to rewrite decoders or a dashboard.

## Two constraints to plan around

- The V3 can only receive. You can see control signals like garage remotes, key fobs and sensors, but you can't send any. That's also the safer position legally. Be aware that in the US, sharing or acting on the contents of some transmissions (pager messages, cellular) can be restricted even when receiving them is legal.
- Only one program can use the dongle at a time. That's a known problem with the MCP servers too. A single dongle has to take turns between sweeps and decoders, which is another argument for the second dongle your README mentions.

## Suggested next step

Spend an evening with Intercept (or rtl_433 alone) plus AetherLink to see how much they already cover. Then build only the missing layer here in sdr-sweeper: a scheduler that takes turns on the dongle, one SQLite or Parquet store, and tools I can query.

## 4. The sdr-sweeper CLI

Everything lands in one SQLite file, `data/sdr.db` (git-ignored), so the history can be queried later by you or by Claude.

**Install the radio programs** (macOS):

```
brew install librtlsdr rtl_433 soapysdr soapyrtlsdr
pipx install --python python3.15 --system-site-packages soapy_power
```

soapy_power needs `--system-site-packages` so it can import Homebrew's SoapySDR bindings, which are built for Homebrew's Python only.

**Capture and review:**

```
uv run sdr-sweeper ism                          # 5 min of rtl_433 on 433.92 MHz
uv run sdr-sweeper ism -f 315M -f 433.92M -f 915M --hop 60 -t 900   # hop US ISM bands
uv run sdr-sweeper sweep                        # one soapy_power pass, 24 MHz-1.7 GHz
uv run sdr-sweeper sweep --engine rtl_power --bin 1M  # coarse sweep with rtl_power
uv run sdr-sweeper sigid-update                 # download sigidwiki's signal list (once)
uv run sdr-sweeper identify 433.92M             # likely band + sigidwiki candidates
uv run sdr-sweeper report                       # devices, observations, strongest signals
sqlite3 data/sdr.db "SELECT * FROM devices ORDER BY packets DESC"
```

- `ism` stores every packet rtl_433 decodes (`ism_events`, rolled up in the `devices` view).
- `sweep` stores every bin (`sweep_bins`), then marks runs of bins at least 8 dB above the local noise floor as `signals`, each tagged with its likely US allocation.
  - Soapy defaults to a requested 250 kHz bin width and 25% edge crop. At 2.4 MS/s its FFT rounding gives nominal 240 kHz bins and a 40% crop. It uses Welch averaging and constant detrending, which suppresses receiver DC and reduces sensitivity to real signals at and near each hop's center.
  - Choose `--engine rtl_power` for coarse bins that leave Soapy fewer than two bins per hop. Check `rtl_power` output for banding at hop edges.
  - New captures store both engines' timestamps in UTC. Soapy emits UTC, and `rtl_power` emits local time.
- `identify` and `report` add candidates from the [Signal Identification Wiki](https://www.sigidwiki.com). Nearby listed frequencies rank first, followed by range-only matches in order of increasing width. Reports link to the original pages and show how each candidate matched.
  - Some wiki entries list only band edges, such as 2400 and 2485 MHz for Bluetooth. A narrow observation far from either edge can be missed. A wider observation can bring an edge within matching tolerance. The wiki entry titled `POCSAG` is skipped because its 25 and 932 MHz values are the outer bounds of several paging allocations.
- `sigid-update` saves the generated `sigidwiki.json` cache beside the database selected by `--db` or `SDR_SWEEPER_DB`. Git ignores the cache. Run `sigid-update` again if upgrading from the original cache format. A failed refresh preserves the last complete cache.
- Band tags and wiki candidates are hints, not identifications.
- Recordings and tool logs go to `raw/` next to the database.
- Only one program can use the dongle at a time: stop AetherLink, SDR++ or GQRX before running these.

### Capture one weather observation

With an RTL-SDR and `rtl_433` installed, listen for one complete packet from a
915 MHz `Fineoffset-WH24` outdoor sensor and append it to a separate
`ambientweather2sqlite` database.

```sh
uv run --extra weather sdr-sweeper weather --device-id 123 --weather-db data/aw2sqlite-rf.db
```

Replace `123` with the sensor ID shown by `uv run sdr-sweeper ism -f 915M`.
The ID can change after a battery replacement. Each invocation writes one row
and exits. Use `--seconds` to change the default 60-second wait. If no complete
packet arrives, the command exits with an error and adds no row.

Rows use the receiver's UTC timestamp and the logger's outdoor temperature,
humidity, wind, and UV index columns. Wind speeds use the decoder's scaling.
`solarrad` estimates solar irradiance from the decoded light level.
`rain_counter_in` is the sensor's cumulative rain counter in inches, which can
reset or roll over. Read the database with `aw2sqlite export` using an
`aw2sqlite` configuration with its `database_path` set to the RF database.

### Survey activity and follow-up captures

```sh
uv run sdr-sweeper import-sweep paging.csv --engine rtl_power --timezone America/Los_Angeles
uv run sdr-sweeper survey --range 902M:941M:2500 --range 433.05M:434.79M:5k --passes 2 --verify
uv run sdr-sweeper report --run-id 1 --all-signals --format json
```

`import-sweep` preserves each measurement window and saves a copy of the CSV. An identical file imported with the same engine, time zone and threshold returns the existing run ID. Specify the time zone of the machine that recorded an `rtl_power` file when it differs from yours. Soapy timestamps are UTC.

`survey` repeats each requested range. `--verify` adds one pass per range with a shifted lower edge and up to 10 dB less gain. If a survey stops partway through, its completed passes remain available under the survey run ID.

In a run report, `seen/sampled` is the number of windows with a detection divided by the number that measured that frequency. The verification column shows the same count for the shifted passes. JSON includes the actual frequency coverage and timestamps of all windows and the individual detection times of each signal. Use `--format text` for a table.

Replace the IDs in these examples with the IDs returned by your commands. `--survey-run-id` also accepts the ID of an imported or live sweep.

```sh
uv run sdr-sweeper capture-iq --frequency 929.6125M --seconds 10 --survey-run-id 1
uv run sdr-sweeper ism -f 433.92M --seconds 90 --survey-run-id 1
uv run sdr-sweeper capture-adsb --seconds 45 --survey-run-id 1
uv run sdr-sweeper record-observations findings.json --source my-decoder --kind pager --capture-run-id 2
```

I/Q recordings use interleaved unsigned 8-bit samples (`.cu8`). ADS-B captures retain the raw frames and count checksum-valid DF17/18 frames and distinct addresses. The survey report includes decoded `rtl_433` packets and linked external findings. For P25, DMR or FLEX, use an external decoder on the recording and import a JSON array of findings. Each finding can include `frequency_hz`, `protocol`, `summary`, `evidence` and `reference` fields.

## 5. Claude's view: the MCP server

`sdr-sweeper mcp` serves the store to Claude over MCP (stdio). Register it for this project:

```
claude mcp add sdr-sweeper -s local -- uv run --directory "$PWD" sdr-sweeper --db "$PWD/data/sdr.db" mcp
```

To start a fresh survey, use a new path such as `--db "$PWD/data/v2/sdr.db"` in the MCP registration and CLI commands. The server creates the survey on startup.

| Tool | What it does |
|---|---|
| `schema`, `query` | Read the schema and run one read-only `SELECT` using common analytic functions |
| `report` | The same summary as `sdr-sweeper report` |
| `capture_ism`, `capture_sweep`, `capture_survey`, `capture_iq`, `capture_adsb` | Run and store captures. Cancelling stops the radio program. Pass `survey_run_id` to link an ISM, I/Q or ADS-B follow-up. |
| `record_observations` | Save findings from other tools and optionally supply `capture_run_id`. Each encoded observation or run record must fit in 1,047,552 bytes, including metadata and any run note. An oversized record rejects the batch. |
| `identify`, `update_sigidwiki` | Band + sigidwiki candidates; refresh the wiki cache |

[AetherLink](https://github.com/N-Erickson/AetherLink-SDR-MCP) drives the radio live but keeps nothing. `record_observations` is how its aircraft, ships, pagers and ISM devices join the same history as everything else.

`query` supports survey tables, views, and SQL schema metadata. Binary cells use `{"type":"blob","base64":"…"}`. Non-finite numbers use `{"type":"float","value":"Infinity"}`, with `"-Infinity"` and `"NaN"` for the other values. SQL `NULL` is returned as JSON `null`. SQLite limits values and encoded records to 1 MiB and results to 100 columns. Submitted SQL is capped at 64 KiB, 16 arguments per function call, expression depth 32, 16 compound `SELECT` terms, and 1024-byte `LIKE`/`GLOB` patterns. A SQLite progress handler checks a 10-second deadline, and up to 4 queries run concurrently.

Results include up to `max_rows` rows (at most 1000). UTF-8 text and raw blob cells share a 16 MiB budget measured before JSON encoding. If either limit causes a row to be omitted, the result has `"truncated": true`. A first row that exceeds the byte budget raises an error. The server upgrades pre-observations databases when it starts.

Analytic functions depend on the SQLite library linked to Python. Math functions require `SQLITE_ENABLE_MATH_FUNCTIONS`. MCP queries using `json_each` or `json_tree` require SQLite 3.41 or later with JSON support. `jsonb_each` and `jsonb_tree` require SQLite 3.51 or later with JSON support. `json_group_array` and `json_group_object` require SQLite 3.55 or later. The MCP query tool disables `jsonb_array`, `jsonb_object`, `jsonb_group_array`, and `jsonb_group_object` because their intermediate buffers can grow beyond SQLite's value limit.
