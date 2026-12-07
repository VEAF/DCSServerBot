# Plugin "srsgateway"

VEAF-specific plugin: it sends the mission's SRS messages to the VEAF SRS gateway ([VEAF/VEAF-SRS-Gateway](https://github.com/VEAF/VEAF-SRS-Gateway)).
The gateway is a service that stays connected to the SRS servers; it speaks a text (text to speech) or plays a sound file on a frequency.
Without this plugin, the VEAF scripts start `DCS-SR-ExternalAudio.exe` once per message.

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
