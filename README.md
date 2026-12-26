# PN-Last

Scriptable PROFINET net load generator for rig tests of Profinet-analys. It is step 1 of the
disturbance box: the same mini PC, scenario format and (from phase 2) web page and REST API.

Design: [Net load tool – design proposal](https://claude.ai/artifact/PMF1zaMRq8EabYGkESjt3S).
Box setup: [SETUP-VP2420.md](SETUP-VP2420.md).


## Chaos Box (from 0.3.0)

PN-Last is the start of the Chaos Box: an inline box that disturbs a PROFINET link on purpose, to test the
diagnosis rules of Profinet-analys. Besides the net load, `pnlast serve --bridge PORT_A,PORT_B` now gives:

- a transparent bridge on two ports, without address, that lets LLDP through (`pnlast/box.py`)
- the placement: the box hears the LLDP of both neighbours, proposes "between A and B", stores it after
  confirmation and refuses to start when the neighbours have changed
- disturbances on the bridged link: deleted frames (%), silent break (ms, how often) and jitter (µs), per
  direction, with limits, time limit and dead-man (`pnlast/disturb.py`, Linux `netem`)
- from 0.3.1: exact frame gaps, N cyclic frames in a row for every device, M times per hour, which is what
  the analyzer counts (kernel filter `pnlast/bpf/gap.c`, built file `gap.o` in the repo, loaded with `tc`;
  alarms, DCP, LLDP and IP pass untouched)
- from 0.3.1: the knobs carry the analyzer's limits as marks (`MARKS` in `pnlast/faults.py`, read from
  Profinet-analys 0.2.81). The analyzer is the source: when a limit changes there, change it here
- from 0.3.6: `install.sh` asks once for the WiFi name and password (control link), and the system is told to
  leave the four PROFINET ports alone (no address questions from a factory setting into the PROFINET network).
  The installation is proven in CI on a real Ubuntu 22.04: `tests/install_check.py` runs `install.sh` and then
  uses the page as the operator does (first-day tests, restart, ports, new version, a broken version taken back,
  nothing left on the link when the program is killed). Step by step for the first day: the PDF "Linux computer
  startup and commissioning instruction" on the shared Drive.
- from 0.3.7: `sudo sh install.sh check` looks at the computer and changes nothing (ports, WiFi card, internet,
  Ubuntu version); both the check and the installation save `chaosbox-report.txt` beside the script (no password,
  no access code). The WiFi question is asked again when the WiFi does not connect, the installer warns before it
  takes the four sockets on a computer with neither WiFi nor a USB network adapter, and it can be run again
  without internet. The installation check runs on Ubuntu 22.04 and 24.04.
- from 0.3.8: the frame gap filter is put on both bridge ports when the program starts and stays there, switched
  off. A frame gap disturbance only writes the filter's table (with the ports of its direction), so nothing on the
  link changes when it starts or stops. Before, the filter was loaded at each start, which cost one extra frame in
  about one start of eight on kernel 7.0. `install.sh` no longer ends a successful installation with "THE
  INSTALLATION STOPPED" (fault in 0.3.7), and `CHAOSBOX_PORTS="p1 p2 p3 p4"` names the four ports on a computer
  with more than four. The bench gap test shows where each gap lies (`gap_at`) and what the filter counted.
- from 0.3.9: the bench test "Jitter 2000 µs" is judged on 99 of 100 frames (one frame that the computer itself
  held back for 6 ms failed it once on a test machine); the largest delay is still shown.
  FIXED: the access code that the installer makes could begin with "-" (about 1 install of 64), and then the
  program never started ("argument --token: expected one argument"). The code is now made of 0-9 and a-f only,
  and one that begins with "-" works too.
- from 0.3.10: the installer also handles the desktop version of Ubuntu (NetworkManager is told to leave the four
  ports, the bridge and the service port alone, at every start of the program), the computer can no longer go to
  sleep (sleep, suspend and hibernate are masked), and a firewall that is on lets the web page and the service
  port through. The install check also runs on machines with NetworkManager.
  Script 10 no longer holds the step for 10 gaps per hour: after 2 in a row the analyzer stays red, so the step
  showed nothing, and 5 gaps were too few. It is its own script 14 now (12 gaps in 6 minutes).
- from 0.3.11: your own scripts. In the tab Scenarier a script can be edited and saved on the box under a name of
  your own, uploaded from a file, downloaded and deleted. They are kept in the state folder (scripts/), so they
  survive a new version of the program; the scripts that come with the program cannot be changed or deleted. A
  script that cannot be read is not saved; limits are checked at every start as before.
  The look of the page follows Josef's sketch of 13 Dec 2026 more closely (dark, tabs as buttons, fault buttons in
  a grid). Only styles were changed: no function, no text, no order. Still different from the sketch: sliders
  instead of knobs with - and +, no oscilloscope picture, no choice of one device, texts in English.
  Signed versions (Mattias 26 Dec 2026). Hälsa, Version of the program: paste the one line of the public key
  (chaosbox-key.pub). From then on the box takes a new version only together with its signature file (.sig),
  made with `ssh-keygen -Y sign -f chaosbox-key -n chaosbox-release chaos-box-x.y.z.zip`. The box checks with its
  own ssh-keygen before anything in the zip is opened. The key in the box can be changed or removed only on the
  service port. Without a key the box takes unsigned versions as before and says so. Going back to the version
  before needs no signature. Not covered: the first installation from the USB stick (install.sh) is not checked.
  The installer sets up the WiFi FIRST and fetches its packages over it, so no cable to a router is needed where
  the only internet is the WiFi (Mattias 26 Dec 2026). If the computer has a WiFi card but not yet the program
  that runs it, the installer and `install.sh check` say so: then a cable or a phone with USB tethering is needed
  this one time (the installer asks a tethering phone for an address by itself). Not proven on a test machine:
  they have no WiFi card.
- from 0.3.5: **service port** (Mattias 22 Dec 2026). Any USB network adapter plugged into the box gets the fixed
  address 192.168.77.1 and hands the laptop on its cable an address by itself. `http://192.168.77.1:8470/` there
  opens the page with its access code, so no WiFi is needed and a lost address is no problem. Nothing is routed
  between the service port and the other ports. Shown under Hälsa, Ports. Set up by `install.sh` through
  systemd-networkd; not yet run on the real computer.
- from 0.3.4 (Mattias 20 Dec 2026: everything the operator needs is done in the web page), under Hälsa:
  **Ports** (which socket has which role; plug a cable in and the row that changes is that socket; saved to the
  settings file of the service), **Clock** (difference against a time server typed on the page, checked once an
  hour, warning above 0.5 s; the clock is never set), **Version of the program** (upload the zip of a new version,
  it is checked and shown with its SHA-256, then installed beside the running one; the one before is kept and can
  be taken back, and a new version that fails to start twice is taken back by `start.sh` by itself), **Restart and
  fault finding** (restart the program, shut down the box, download one diagnostics zip without the access code).
  `install.sh` now copies the program to `/opt/chaosbox/versions/` and starts it through `/opt/chaosbox/start.sh`.
  Open (CRA): an uploaded version is checked for form and shown with its fingerprint, but it is not signed.
- from 0.3.3: the injector control (still only against the simulated injector) first feels its way with small
  steps, works out how many mA the clamp gives per unit of drive and sizes its steps in mA, so a strong clamp
  cannot overshoot a low level. A sensor that reads nothing stops the injector at 20 % drive instead of at full
  drive. The ramp (about 2 s) and the stop values are unchanged.
  Calibration of the current sensor is a guided procedure under Hälsa: build a test loop with a 10 Ω 1 % resistor,
  the box runs three fixed low levels, the operator types the measured current at each, and the factor is stored
  only when the three agree within 10 %. Without a stored factor the injector is refused.
- from 0.3.2: a script step can say where the box must sit, `place = { a = "192.168.1.1", b = "192.168.1.5" }`
  (a = neighbour towards the PLC, b = towards the devices, by IP address or PROFINET name). When the box is
  not there, the page shows "Please move the box to be between A and B" and the script waits for the button
  "I moved it". The box then listens up to 45 s for the new neighbours (LLDP): the right ones are stored as the
  placement, other ones are refused with what it hears, and a side where nothing is heard is taken on the
  operator's word and logged as not verified
- from 0.3.1: control of the shield current injector clamp (`pnlast/clamp.py`): level in mA, ramp, hold loop
  on the measured value, relay as hard stop. Only the simulated injector exists; a real box says
  "injector not connected" until the hardware side is written (step 3)
- first-day tests on a bench loop, started with buttons and saved as yes or no (`pnlast/firsttest.py`)
- the web page in four tabs (Trafik, Scenarier, Hälsa, Logg)

`python -m pnlast serve --simulate --bridge a,b` shows the whole page on any computer, with a simulated box.
Installation on the Protectli: `sudo sh install.sh`, see SETUP-VP2420.md.

A step in a scenario file can be a disturbance, alone or together with net load, so a whole test runs
from the tab Scenarier and writes one step log with the placement and one answer key file:

```toml
[[step]]
name = "50 ms var 10:e s"
hold_s = 120
disturb = { fault = "break", level = 50, every_s = 10, direction = "both" }
```

Scenarios 07 to 09 are the first three. Their `expect` lines are not set yet.

Not built yet: exactly N deleted frames in a row (kernel filter), disturbances aimed at one device, the link
to Profinet-analys, error frames, real link down.

## What it sends

| Module | Frames | Exercises (Profinet-analys rule) |
| --- | --- | --- |
| `udp` | UDP/IPv4 unicast to a chosen MAC/IP | `lastdev`, `last`, `planlast` |
| `unknown_unicast` | Unicast to a MAC no switch has learned (flooded to all ports) | `lastpeak`, `last` |
| `multicast` | UDP to 239.255.80.1 (flooded without IGMP snooping) | `lastpeak`, `last` |
| `arp` | ARP requests (own MAC; `random_source` = random MAC/IP, disruptive) | `storm`, `nyenhet` |
| `dcp_identify` | DCP Identify: `names = "unresolved"` (names nobody has), a list, or `"all"` | `dcp` |
| `duplicate_ip` | Gratuitous ARP for a real device's IP (disruptive) | duplicate IP (P33) |

Any module can send short peaks: `peak = { burst_ms = 5, every_s = 1 }`. Several modules can run
at once with `streams = [ {...}, {...} ]` in a step.

It never sends DCP Set, factory reset, PROFINET cyclic frames or anything that writes to a device.

## Web page and remote control (phase 2)

```
sudo python3.11 -m pnlast serve --adapter aa:bb:cc:dd:ee:ff --protect 192.168.1.20
```

It prints an address with an access token, e.g. `http://pnlast.local:8470/?token=Xy...`. Open it in the
laptop's browser (over the box's WiFi). The page has:

- **STOP** at the top, always on screen. Esc on the page also stops. Stop never needs the token.
- **Live**: total load in % of 100 Mbit/s, frames/s per module, the current step and a 2-minute chart
  with the cap line.
- **Scenarios**: the files in `scenarios/`, tagged if they need `--allow-high` or `--allow-disruptive`.
  Click one to see and edit it (the file itself is not changed), then **Check**.
- **Quick test**: one module, rate, time and optional peaks, without writing a file.
- **Start**: tick the flags if needed, type the network name, Start.
- **Logs**: step log and facit of every run, to download.

Dead-man: while a run is active the page sends a heartbeat every second. If the box hears nothing for
5 s (laptop asleep, WiFi gone, page closed), it stops sending.

`--simulate` runs the page with real timing but sends nothing and needs no adapter (for trying the page,
or for Josef's design work). Without `--token` a new random token is made at each start; `--no-token`
only on a closed network.

### REST API

All calls take the header `X-PNLast-Token` (or `?token=`), except `/` and `POST /api/stop`.

| Call | What it does |
| --- | --- |
| `GET /api/status?since=N` | state, current run and step, rate records after N, last result |
| `GET /api/scenarios` | scenario files with limit tags, and the modules with their settings |
| `GET /api/scenarios/<file>` | the scenario text |
| `POST /api/validate` | `{"name"}`, `{"text"}` or `{"quick": {...}}` + `allow_high`, `allow_disruptive` -> plan and errors |
| `POST /api/run` | same body + `"network"` (typed name) and optional `"watchdog"` IP -> starts |
| `POST /api/heartbeat` | keeps a run alive (send every 1-2 s from scripts) |
| `POST /api/stop` | stops at once |
| `GET /api/logs`, `GET /api/logs/<file>` | list and download step logs and facit files |

## Rates

Give exactly one of `rate_fps`, `rate_mbit` or `rate_pct` per module. Mbit/s and % count the frame
including FCS (like switch octet counters). % is of the scenario's `reference_link_mbit`
(default 100), never of the sending card. (PRONetLoad's % is of the card: 1 % on a 1 Gbit card is
10 % of a PROFINET link.)

## Safety locks (defaults proposed 10 Dec 2026, awaiting Mattias)

| Lock | Default | Raise with |
| --- | --- | --- |
| Total average load | 70 % of the reference link | `--allow-high` (100 %) |
| DCP Identify | 200 frames/s | `--allow-high` (5000/s) |
| ARP | 1000 frames/s | `--allow-high` (20000/s) |
| Step with traffic | 60 s | `--allow-high` (600 s) |
| Whole scenario | 15 min | `--allow-high` (60 min) |
| Peaks above the cap, random-source ARP, duplicate IP | refused | `--allow-disruptive` |
| Load adapter | named by MAC, no default; refused if it has IPv4 or carries the route to a `--protect` IP | `--allow-ipv4` |
| Network name | typed at start (or `--network`) and must match the scenario | – |
| Rate guard | stops if one second carries more than the cap + 10 % | – |
| Stop | Esc, q, Ctrl+C, `pnlast stop` from another window | – |
| Watchdog | `--watchdog IP`: stops after 3 missed pings in a row | – |

The limits live in `pnlast/scenario.py` (`Limits`).

## Use

```
python3 -m pnlast adapters                       # find the load adapter's MAC
python3 -m pnlast validate scenarios/02-dcp-olosta-namn.toml
python3 -m pnlast run scenarios/02-dcp-olosta-namn.toml --dry-run dcp.pcap   # nothing sent, open in Wireshark
sudo python3 -m pnlast run scenarios/02-dcp-olosta-namn.toml --adapter aa:bb:cc:dd:ee:ff \
     --protect 192.168.1.20 --ntp pool.ntp.org
```

Every run writes to `pnlast-logs/`:

- `pnlast-<time>-<name>.jsonl`: step log, one line per event (`run_start`, `step_start`, `rate` every
  second, `step_end`, `stop`, `run_end`, `clock_check`), with UTC and local time.
- `pnlast-<time>-<name>.facit.json`: facit in the shape of Profinet-analys
  `tester/riggdata/*.facit.json`, built from each step's `expect` / `expect_not`. Put it next to the
  analyzer's felsökningslogg (set `"logg"` to its file name) and `t35.js` checks the diagnoses.

## Scenario file

```toml
name = "DCP Identify, olosta namn"
network = "rigg"                 # typed at start
adapter = "aa:bb:cc:dd:ee:ff"    # or --adapter
reference_link_mbit = 100

[[step]]
module = "dcp_identify"
names = "unresolved"
rate_fps = 15
hold_s = 60
check_before_end_s = 10          # facit check time, before the step ends
expect = [{ rule = "dcp", severity = "varning" }]   # also: link, devices, title, active

[[step]]
module = "pause"
hold_s = 120
expect = [{ rule = "dcp", active = false }]
```

## Platforms

- **Linux** (the Protectli box): raw packet socket, run with `sudo`. Measured on a virtual cable:
  148,800 frames/s with 64-byte frames (100 Mbit line rate) without lag.
- **Windows** (laptop): Npcap (`wpcap.dll`), timer at 1 ms. Not yet tested on a real adapter.
  Unbind IPv4 on the load adapter.

Python 3.10+ (3.10 needs `pip install tomli`). No other dependencies.

## Tests

```
python3 -m unittest discover -s tests -t .           # unit + dry-run (+ veth tests when root)
sudo python3 -m unittest tests.test_veth -v          # real sending through a veth pair
node tests/ui_test.js                                # the web page in Chromium (Playwright)
```

GitHub Actions runs them on Ubuntu 22.04 (Python 3.10 and 3.12, veth as root), on Windows, and the
web page in Chromium.
