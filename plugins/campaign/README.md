# Plugin Campaign
Serves persistent-campaign state files through the [REST API](../restapi/README.md), so that a website can draw the campaign map (zones, front line, territory, ...) without reading the DCS machine's disk.

A persistent campaign saves itself to `<missions_dir>\Saves\<folder>\persistent.state`, a Lua data literal.
Its `sitac` block holds what a map needs.
The plugin finds those files on the instances of the node, reads them, and answers two `GET` routes.
It is generic: it names no community and no mission.

## Configuration
The plugin needs the `restapi` plugin, which must come **before** it in `opt_plugins`:
```yaml
# config/main.yaml
opt_plugins:
  - restapi
  - campaign
```
Its routes use the restapi prefix, the restapi key (`auth.api_key`) and the restapi levels.
Set the level of each route in `config/plugins/restapi.yaml` (without it, the `security.default` of `restapi` applies):
```yaml
# config/plugins/restapi.yaml
DEFAULT:
  endpoints:
    campaign/list:
      security: {remote: api_key}
    campaign/sitac:
      security: {remote: api_key}
```
Neither route should ever be anonymous: give them a level in `restapi.yaml`, like the `/stats` routes. `enabled: false` under an endpoint removes the route, as for the other restapi routes.

The plugin has its own optional `config/plugins/campaign.yaml` (see [samples/plugins/campaign.yaml](../../samples/plugins/campaign.yaml)):

| Key | Default | Meaning |
|---|---|---|
| `instances` | all | Search only these instances. |
| `folders_exclude` | none | Regex; a `Saves` sub-folder whose name matches is not a campaign (backup folders such as `Northern Syria.before-reset-20261118` are otherwise listed). |
| `stale_seconds` | 600 | A file older than this, while its server runs, is served with `stale: true`. |

## Routes
The prefix is the restapi one (`/serverapi` for instance). Both routes are `GET`.

### `/campaign/list`
`[{key, server_name, instance, campaign, theatre, kind, updated_at, server_status}]`.
`key` is `<instance>@<folder>`. `kind` is `veaf`. `updated_at` is the file time in ISO 8601 UTC.
`server_status` is the bot's status of the instance's server (`Running`, `Paused`, `Shutdown`, ... or `Unknown`).
`theatre` comes from the state (read through the cache) and is `null` when the state cannot be read.

### `/campaign/sitac`
Parameters: `key=<instance>@<folder>`, or `server_name=<server or instance name>&campaign=<folder>`; and `view=public|advanced|full` (default `public`, anything else is a 422).

Answer: `{key, server_name, campaign, theatre, kind, view, updated_at, age_seconds, stale, server_status, sitac}`.
`sitac` is the block of the requested view (see below); in the `full` view it is the block as the campaign wrote it, with the same keys. A Lua table whose keys are exactly 1..n is a list, any other table is an object; an empty table is `[]`, except under `playerStats`, `sides`, `bullseye` and `capture` (`{}`). Malformed entries (a zone without `name`/`lat`/`lon`, a front segment that is not two points, a territory cell under 3 points) are dropped, not fatal.

### The three views
The bot cannot know who the website's visitor is: it only authenticates the website.
**The website is trusted**: it asks for the view it grants its user (visitor: `public`, advanced pilot: `advanced`, game master: `full`), with the restapi key. The plugin has no per-key view level, so the key may ask for any view. The only check: a route configured with the level `none` in `restapi.yaml` answers `public` only (403 for `advanced` and `full`).
The split lives in `reader.py` (`public_view`, `advanced_view`, `view_of`). There is no write route and no action: only read levels exist.

| | `public` (visitor) | `advanced` (advanced pilot) | `full` (game master) |
|---|---|---|---|
| top level | `theatre`, `campaign`, `updated`, `zones`, `connections`, `front`, `territory`, `bullseye`, `convoys`, `players`, `support`, `sides` | `public` + `units`, `supply` | the whole block |
| zone | `name`, `kind`, `lat`, `lon`, `mgrs`, `owner`, `waypoint`, `awake`, `capture.side` | same as `public` | adds `garrison`, `structures`, `capture.seconds`, ... |
| territory cell | `zone`, `owner`, `polygon` | same | whole |
| convoy | `side`, `from`, `to`, `units` | same | whole |
| player | `playerName`, `unitType`, `coalition`, `latitude`, `longitude`, `altitude` | same | whole |
| support | `name`, `kind`, `side`, `alive`, `latitude`, `longitude`, `altitude`, `frequency`, `tacan` | same | whole |
| `sides` | **blue only**: `resources`, `stock`, `credits` | same | both sides, whole |
| `units` | absent | blue units, and red units with `detected: true`; the `detected` tag is dropped (a red unit with no tag counts as undetected) | every unit, tagged |
| `supply` | absent | the **blue** part only (`supply.blue`), if present | both sides |
| not in `public` nor `advanced` | `playerStats`, `ejectedPilots`, `missions` and every other key | same | present |

Public and advanced are **whitelists**: a field added to the block later stays private until it is listed.
`units` (`{side, kind, type, group, lat, lon, mgrs, zone, detected, route}`, `route` only on convoys) and `supply` (per side `{stock, per_hour, factories, routes, deliveries}`) are written by the campaign tooling; they may be absent from older state files, and an absent key never breaks a view.
`sides` is read as `resources` (the current writer) or `stock`, plus `credits`; the red side never leaves in `public` or `advanced`.

## Errors
Every error body is `{"reason": ..., "detail": ...}`.

| Case | Answer |
|---|---|
| No key, or a level too low | 403 (from `restapi`'s verifier) |
| Unknown instance, folder, or key; a name with a separator, a drive or `..` | 404 `unknown_campaign` |
| Folder with a state but no `sitac` block (older campaign build) | 404 `no_sitac_block` |
| `key` and `server_name`/`campaign` all missing | 422 `missing_parameter` |
| State file missing (between the remove and the rename of a save) | the `.tmp` is read; else the last good parse with `stale: true`; else 503 `state_missing`, `Retry-After: 5` |
| State half-written or unreadable | same fallback; else 503 `state_unreadable`, `Retry-After: 5` |
| Server stopped | 200, the last save, `stale: true` (a stopped server is a normal state of a campaign) |
| File older than `stale_seconds` while the server runs | 200, `stale: true`, `age_seconds` |

## How it reads
* Files are found from `node.instances`: `<instance.missions_dir>\Saves\<folder>\persistent.state`. A folder is a campaign when that file, or its `.tmp`, carries the `["sitac"]=` marker.
* A request stats the file and parses again only when `(mtime_ns, size)` changed. The parse runs in a thread, under one lock per file, so ten simultaneous requests parse once. Only the converted `sitac` block is kept, never the whole file.
* The Lua runs with an empty environment (`load(code, name, "t", {})`): a data literal can call nothing.
* Only the instances of the local node are searched.

### Parse time
Measured with `lupa` 2.8, Python 3.13, on a **synthetic** state of 814 KB (the `sitac` block of the test fixture plus 210 zones of 59-unit garrisons outside it, to reach the size of a real file; no real file was used).
Median of 7 runs, from the Lua text to the cleaned `sitac` block: **10.5 ms** (min 10.4, max 13.3).
That is far below the 100 ms limit, so the `sitac` literal is **not** sliced out of the text before parsing: the whole file is run.
A real file may differ (its `sitac` block is bigger than the fixture's); the cache means this cost is paid once per save, about once a minute.

## Tests
```
python -m pytest plugins/campaign/tests
```
