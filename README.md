# SDR Hub

One program per PC that owns your software defined radios, shows you what they hear, and
hands slices of the band to your skimmers (CW-Skim, WS-Skim, FM-Skim and friends).

* See the band as a live **spectrum and waterfall** to judge band activity and antennas.
* **Click anywhere on the waterfall to listen** (CW, USB, LSB, AM or NFM) in the browser.
* Read the **noise floor, peak and SNR** while you swap antennas, to compare them fairly.
* Several skimmers can share **one** radio. The hub opens it once and gives each skimmer
  its own narrow slice.

SDR Hub only receives. It never transmits and never touches your transmit path.

## Start it

1. One time only: open a terminal in this folder and run `./scripts/install-desktop-launcher.sh`.
   That puts an **SDR Hub** icon on your Desktop and in the application menu.
2. From then on, **double-click the SDR Hub icon**. The first start sets itself up
   (it needs an internet connection that one time). Your browser opens the SDR Hub page.

You never type a port number. WS Hub (if it is running on this PC) lists SDR Hub in its
**Skimmers** table with an **Open** link.

## See a waterfall

1. Choose your radio in the **Radio** box. A built-in **Simulated IQ source** is always
   there, so you can try everything with no hardware.
2. Pick a **Band** (for example **40m CW** or **2m Weak Signal**) and, for a radio with
   several inputs, the **Antenna** (an RSPduo offers **Tuner 1 50 ohm**, **Tuner 1 Hi-Z**
   and **Tuner 2 50 ohm**).
3. Click **Start**.
4. Watch the **Noise floor**, **Peak** and **SNR** numbers while you change antennas.
5. Click the waterfall where a signal is, pick a **Mode**, and press **Listen**.

If **Refresh Inventory** does not show your USB radio, check that no other program (for
example CW-Skim or SDRconnect) is already using it. A radio can only be opened by one
program at a time, which is exactly why SDR Hub shares it for you.

### Sharing one radio between skimmers

While skimmers are connected, the radio's centre and span are locked so nobody's signal
moves. The **Active skimmer subscribers** table shows who is connected. To change band,
disconnect the skimmers first (or use another radio).

## For skimmer authors

Skimmers use the small client in `sdr_hub/client.py`:

```python
from sdr_hub.client import SdrHubClient

hub = SdrHubClient()                      # http://127.0.0.1:8789
if hub.available():
    with hub.subscribe("CW-Skim 2m", center_hz=144_180_000,
                       bandwidth_hz=160_000, rate_hz=192_000) as sub:
        for iq in sub.blocks():           # numpy complex64 blocks
            ...
```

The output rate is the radio rate divided by a whole number, so `sub.rate_hz` is the rate you
really get (for example 200 kS/s from a 2 MS/s capture when you asked for 192 kS/s). Pick
capture rates that are multiples of the rate you want (4.8 MS/s gives exactly 192 kS/s and
96 kS/s) when you need exact rates.

### HTTP API (127.0.0.1 only)

| Request | What it does |
|---|---|
| `GET /api/sdr/v1/inventory` | Radios found: USB (SoapySDR), Flex on the LAN, configured KiwiSDRs, and the simulator. Add `?refresh=1` to search again |
| `GET /api/sdr/v1/status` | The running radio, noise/peak, and every subscriber |
| `POST /api/sdr/v1/radio/start` | `{radio_id, center_hz, sample_rate_hz, antenna?, gain_db?, auto_gain?}` |
| `POST /api/sdr/v1/radio/stop` | Stop and release the radio |
| `POST /api/sdr/v1/radio/tune` | Change centre, span, antenna or gain (centre and span are locked while skimmers are connected) |
| `POST /api/sdr/v1/subscribe` | `{client, center_hz, bandwidth_hz, rate_hz, format: cf32 or cs16}` returns a slice id; refused with 409 if the slice does not fit the radio |
| `DELETE /api/sdr/v1/subscribe/<slice_id>` | Drop a slice |
| `GET /api/sdr/v1/stream/<slice_id>` | Continuous IQ bytes. Add `?framed=1` for frames with a 40 byte header (magic SDRH, version, format, slice, sequence, samples, centre Hz, rate Hz, dropped) |
| `GET /api/sdr/v1/waterfall` | Server-sent events, about 10 a second: spectrum bins in dBFS, noise, peak, centre and span |
| `GET /api/sdr/v1/audio?freq_hz=&mode=cw, usb, lsb, am or nfm` | Live 16-bit mono PCM (add `&format=wav` for a WAV header). The sample rate is in the `X-Sample-Rate` header |

### WS Hub

Every 15 seconds SDR Hub sends a `skim-v1` heartbeat to WS Hub on this PC
(`http://127.0.0.1:8787`) with `kind: sdr` and its page as `ui_url`. If WS Hub is not running, nothing happens.

### Settings

Optional file `~/.config/sdr-hub/config.json`, for example KiwiSDRs on your network (listed now,
streaming comes in a later phase):

```json
{ "kiwi": [ { "name": "Kiwi shack", "host": "192.168.1.60", "port": 8073 } ] }
```

## Status

Phase 1 (this release): USB radios through SoapySDR (RSPduo, B210, RTL-SDR, Airspy), simulator, one
radio at a time, fan-out of slices to several skimmers, spectrum, waterfall and listening.
Flex radios and KiwiSDRs are listed in the inventory but cannot stream yet (Phases 2 and 3).

## Development

`python3 -m unittest discover -s tests` runs every test with the simulator, no hardware needed.

Licence: GPL-3.0-or-later. Copyright 2026 Jeff Millar, WA1HCO.
