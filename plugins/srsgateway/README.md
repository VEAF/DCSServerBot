# Plugin "srsgateway"

VEAF-specific plugin: it sends the mission's SRS messages to the VEAF SRS gateway ([VEAF/VEAF-SRS-Gateway](https://github.com/VEAF/VEAF-SRS-Gateway)).
The gateway is a service that stays connected to the SRS servers; it speaks a text (text to speech) or plays a sound file on a frequency.
Without this plugin, the VEAF scripts start `DCS-SR-ExternalAudio.exe` once per message.

It also keeps the [radio channels the mission publishes](#the-missions-radio-channels) and serves them to a website on `GET /radio/presets`, and gives the gateway [each server's mission time](#the-mission-time), so that the radio recordings keep it.

## The chain

1. The mission (VEAF scripts, `veafRadio`) calls `dcsbot.sendBotTable` with `command = "srsSay"` or `"srsPlay"`.
2. The plugin converts and checks the message, finds the SRS port of the DCS server that sent it, and posts it to the gateway: `POST /say` (JSON) or `POST /play` (multipart: `meta` + `file`), with the key in the `X-API-Key` header.
3. The gateway answers 202 (queued) and transmits; the plugin does not wait for the transmission.

The request runs in the background: the bot never waits for the gateway.
At most 4 requests run at once and 50 wait; beyond, a new message is dropped with a warning.

## The mission's message

| Field | Type | Required | Meaning |
|---|---|---|---|
| `command` | `"srsSay"` or `"srsPlay"` | yes | |
| `text` | string | for `srsSay` | Text to speak |
| `file` | string | for `srsPlay` | Path of the MP3/OGG file on the DCS machine |
| `frequencies` | string `"251.0,124.0"` (MHz) | yes | 1 to 10 frequencies, from 1 to 1000 MHz |
| `modulations` | string `"AM,FM"` | no, default `"AM"` | One per frequency, or one for all |
| `coalition` | integer 0, 1, 2 | no, default 0 | |
| `name` | string | no | Name of the transmitter in SRS |
| `voice` | string | no | Voice name; the gateway's default when absent |
| `lat`, `lon`, `alt` | numbers | no | Position of the transmitter (degrees, metres); absent = heard at any range |

Example, from the mission scripting environment:

```lua
dcsbot.sendBotTable({
  command = "srsSay", text = "Kobuleti information Alpha",
  frequencies = "251.0,124.0", modulations = "AM,FM", coalition = 2, name = "ATIS Kobuleti",
  lat = 41.93, lon = 41.86, alt = 18,
})
```

## The sound file (`srsPlay`)

The path may come from an F10 marker, so it is hostile data.
The plugin reads the file only when all of this holds:

- `allowed_dirs` is configured; without it, every `srsPlay` is refused;
- the path has no `..` and is not a network or device path (`\\host\share\…`, `\\?\…`), refused before any disk access;
- the extension is `.mp3` or `.ogg`;
- once links are resolved, the file is inside one of `allowed_dirs`;
- the file is 10 MB at most.

An absolute path is checked as it is; a relative path is looked up in each folder of `allowed_dirs`, in order.
The file is read on the machine of the bot's master node: with servers on other nodes, the sounds must be there too.

## The SRS port

The gateway knows the SRS servers by port. The plugin takes, in order:

1. `srs_port` in this plugin's section for the instance;
2. the SRS extension of the instance in `nodes.yaml`: its `port`, else the `SERVER_PORT` of its `SRS.cfg`.

## Errors

Every error is logged once and the message is dropped; there is no second try.

| Case | Log |
|---|---|
| Invalid message (frequency, modulation, coalition, position, missing text) | `WARNING srsgateway: <server>: say refused: …` |
| File refused (outside the folders, `..`, extension, size, missing) | `WARNING srsgateway: <server>: play refused: …` |
| Gateway answer other than 202 (400, 401, 404, 413, 503…) | `ERROR … refused by the gateway, HTTP <code>: <detail>` |
| Gateway answer 429: the SRS server's queue is full | `WARNING … refused by the gateway, HTTP 429: <detail>` |
| No answer within `timeout` | `ERROR … no answer from the gateway within <n>s.` |
| Gateway unreachable | `ERROR … gateway unreachable: …` |
| No `url`, no key, no SRS port | `ERROR … no url configured` / `no api_key configured` / `no SRS port found` |

The key never appears in the log.

## The transponders

The [campaign plugin](../campaign/README.md#the-transponders-from-srs) asks this plugin for the transponders of a server's SRS pilots, to show them to a controller on the website's real-time SITAC (VMCT FEAT-CAMPAIGN-SITAC-CONTROLLER 17).
The plugin asks the gateway `GET /transponders?srs_port=<port>`, with the key, and hands over its `transponders` list: one per aircraft lit, with `unit_id` (the aircraft's DCS object id), `names` (its crew's SRS names), the codes and `ident`.

- A list is reused for 1 s: each controller's page asks the live route every second.
- The live route waits `transponders_timeout` seconds at most (2 by default); then, or on any error, the list is unknown and the live table goes on without transponders. After a failure the gateway is asked again 30 s later only, so a gateway down does not slow the live table at each read.
- A gateway that cannot answer is logged once (`WARNING srsgateway: <server>: transponders not read, …`), and once again when it answers (`INFO … the gateway answers again with the transponders.`).
- A gateway older than this route answers 404: logged once in the same way.

## The mission time

The gateway records the radio transmissions of a server (VMCT FEAT-RADIO-RECORDING-REPLAY).
Each transmission keeps the real time and the mission time (D8), to line up the radio with a replay; SRS does not know the mission time, so this plugin gives it.

The mission time is DCS's model time: seconds since the mission started, stopped while the server is paused (the real time goes on).

1. The bot's monitoring asks every DCS server for its state each minute (`getMissionUpdate`: mission time and pause).
2. The plugin also asks for it at `onSimulationStart`, `onSimulationPause` and `onSimulationResume`, so a pause or a resume reaches the gateway at once.
3. For each answer from a server whose mission runs or is paused (not stopped, not loading), the plugin sends `PUT /recordings/clock` with the key: `{"srs_port": 5002, "mission_time_s": 3725.4, "paused": false}`.
4. Between two reports, the gateway moves the mission time forward with the real time, unless paused; a report older than 5 min is no longer believed, and the recording then keeps the real time only.

- Only a server with a gateway sends it: `url`, a key, not `enabled: false`, and an SRS port. Nothing is asked of a server without one.
- One request at a time per SRS port, 5 s at most. A report that arrives meanwhile waits; a newer one replaces it, so a pause is never overtaken by an older report. A report that waited is moved forward by its wait, unless paused.
- A server the gateway does not record still answers 200 (`"recording": false`): nothing to do.
- A gateway that refuses the report (HTTP other than 200, a gateway older than the route answers 404) or cannot be reached is logged once: `WARNING srsgateway: <server>: mission time not sent, …`. The next failures go to the debug log, until the gateway takes a report again: `INFO … the gateway takes the mission time again.`
- A mission time that is not a number from 0 up is not sent (debug log).
- The route has no "no mission" value: for 5 min after a mission stops, the gateway still moves its last report forward, so a transmission in that gap keeps a mission time that no longer means anything.

## The mission's radio channels

A mission built with the VEAF scripts (`veafRadioPresets`) publishes its named radio plan: the channels of its `presets.yaml` (airfields, support, carriers, flights…), with their band.
A website (the VEAF website's Radio page) offers them in a list, so a member tunes "Magic" instead of typing 282.2 AM.

1. At start (1 s of mission time), the mission sends its whole list through `dcsbot.sendBotTable`; each list replaces the previous one.
2. The plugin keeps it in memory, per instance; it forgets it when a mission loads and when the server stops. Nothing goes to disk.
3. The plugin asks the mission for its list again with `radioPresetsRequest` (this plugin's `lua/commands.lua`): when the bot connects to a running server (a bot restart), 10 s after `onSimulationStart` (a server paused without players may never reach the mission's own sending; the smooth pause has run the mission's scripts by then, and the request also runs while the mission is paused), and to every running server once its route is mounted (a reload of the plugin). A mission without the module ignores it.

```lua
dcsbot.sendBotTable({
  command = "radioPresets", seq = 7, theatre = "Caucasus",
  presets = {
    { side = "blue", kind = "support", name = "Magic", title = "Magic", freq = 282.2, mod = "AM" },
    { side = "blue", kind = "airfield", name = "Batumi", title = "Batumi / 16X", freq = 260.0, mod = "AM" },
  },
})
```

| Field | Type | Meaning |
|---|---|---|
| `seq` | integer | the mission's counter, +1 at each list |
| `theatre` | string | the map |
| `presets[].side` | `blue`, `red`, `neutral`, `all` (default `all`) | the camp the channel serves |
| `presets[].kind` | `airfield`, `support`, `carrier`, `jtac`, `flight`, `beacon`, `other` (an unknown kind reads `other`) | the heading in the website's list |
| `presets[].name` | string, 64 characters at most | the channel's short name |
| `presets[].title` | string, 128 characters at most, optional (default `name`) | the kneeboard title, TACAN included |
| `presets[].freq` | number, MHz, 1 to 1000 | |
| `presets[].mod` | `AM` or `FM` (default `AM`) | |

The names come from whoever built the mission: a channel without a name, with a frequency out of range, an unknown side or another modulation is dropped (one warning per list, with the count); texts lose their control characters.
At most 500 channels are kept.

### `GET /radio/presets`

Parameter: `server_name`, the DCS server's name or its instance's name.
The route uses the restapi prefix (`/serverapi/radio/presets` on the VEAF servers), the restapi key and the restapi levels; it is served only when the `restapi` plugin is in `opt_plugins`.
Give it a level in `config/plugins/restapi.yaml`, never `none`:

```yaml
# config/plugins/restapi.yaml
DEFAULT:
  endpoints:
    radio/presets:
      security: {remote: api_key}
```

Answer: `{server_name, mission, theatre, seq, age_seconds, presets}`, `presets` in the shape above, `mission` the name of the running mission.
A known server whose mission sent nothing (a mission without the module, or not yet) answers 200 with `presets: []` and `seq: null`.
A server with no mission running or paused (stopped, loading, or DCS gone without `onSimulationStop`) answers the same, even if an old list is kept.
`seq` counts within one mission run: a new mission starts again at 1, so a client that tells lists apart uses `mission` and `seq` together.
An unknown server answers 404 `{"reason": "unknown_server", ...}`.
On the VEAF servers, the Caddyfile of `VEAF-Servers` must let `/serverapi/radio/presets` through to the bot.

The `lua/commands.lua` of this plugin is copied into each DCS server when the server starts: a DCS server started before the plugin had it does not answer `radioPresetsRequest` until its next start (the mission's own sending at start is not affected).

## Configuration

As an optional plugin, it is activated in `main.yaml`:

```yaml
# config/main.yaml
opt_plugins:
  - srsgateway
```

```yaml
# config/plugins/srsgateway.yaml
DEFAULT:
  url: https://srs-gateway.example.org   # base URL of the gateway
  allowed_dirs:                          # srsPlay reads sound files from these folders only
    - '%USERPROFILE%\Saved Games\sounds'
  timeout: 10                            # seconds to wait for the gateway's answer (default 10)
  transponders_timeout: 2                # seconds the campaign's live route waits for the transponders (default 2)
DCS.server1:
  srs_port: 5002                         # only if the SRS extension of this instance does not give it
  enabled: false                         # this server keeps quiet (default true)
```

### The key

The key goes in the bot's secret store, not in a file.
On the master node's machine, from the bot's folder, with the bot's Python (`run.cmd` keeps it in `%USERPROFILE%\.dcssb-<node>`; replace `<node>` with the node name):

```powershell
& "$env:USERPROFILE\.dcssb-<node>\Scripts\python.exe" -c "import getpass; from core.utils.os import set_password; set_password('srsgateway_api_key', getpass.getpass('Key: '), 'config')"
```

The key is typed at the prompt, hidden: it stays off the screen and out of the shell history.

`api_key` in `srsgateway.yaml` also works and wins over the secret store; the file is outside the repository, but the secret store is preferred.
