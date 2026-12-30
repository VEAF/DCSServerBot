# Plugin Campaign
Serves persistent-campaign state files through the [REST API](../restapi/README.md), so that a website can draw the campaign map (zones, front line, territory, ...) without reading the DCS machine's disk, and the [live feed](#the-live-feed) a game master or a controller asks for.
It also keeps a [history of the saves](#the-save-history) off the DCS server, and restores a copy on request.

A persistent campaign saves itself to `<missions_dir>\Saves\<folder>\persistent.state`, a Lua data literal; newer builds write it in turn to two slots, `persistent.state` and `persistent.state.b` (see [How it reads](#how-it-reads)).
Its `sitac` block holds what a map needs.
The plugin finds those files on the instances of the node, reads them, and answers two `GET` routes; the live feed adds two more.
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
    campaign/live/lease:
      security: {remote: api_key}
    campaign/live:
      security: {remote: api_key}
    campaign/history/restore:
      security: {remote: api_key}
    campaign/action:
      security: {remote: api_key}
    campaign/point:
      security: {remote: api_key}
```
Neither route should ever be anonymous: give them a level in `restapi.yaml`, like the `/stats` routes. `enabled: false` under an endpoint removes the route, as for the other restapi routes.

The plugin has its own optional `config/plugins/campaign.yaml` (see [samples/plugins/campaign.yaml](../../samples/plugins/campaign.yaml)):

| Key | Default | Meaning |
|---|---|---|
| `instances` | all | Search only these instances. |
| `folders_exclude` | none | Regex; a `Saves` sub-folder whose name matches is not a campaign (backup folders such as `Northern Syria.before-reset-20261118` are otherwise listed). |
| `stale_seconds` | 600 | A file older than this, while its server runs, is served with `stale: true`. |
| `history.directory` | none | Folder of the [save history](#the-save-history), one sub-folder per campaign. Without it, no copy and no restore. |
| `history.guard_frequencies` | `243.0,121.5` | Frequencies (MHz, AM) an admin's restore warning is spoken on. |
| `history.warn_message` | an English sentence | The restore warning; `{time}` is the time left. |
| `history.discord_channel` | the server's events channel | The Discord channel of the restore warning. |
| `actions.per_minute` | 6 | [Website actions](#the-websites-actions) a user may run in a sliding minute. |
| `point.per_minute` | 30 | [Points](#get-campaignpoint) a user may ask DCS in a sliding minute. |

## Routes
The prefix is the restapi one (`/serverapi` for instance). Both routes are `GET`.

### `/campaign/list`
`[{key, server_name, instance, campaign, theatre, kind, updated_at, server_status, private}]`.
`key` is `<instance>@<folder>`. `kind` is `veaf`. `updated_at` is the file time in ISO 8601 UTC.
`server_status` is the bot's status of the instance's server (`Running`, `Paused`, `Shutdown`, ... or `Unknown`).
It is `Stopped` for a campaign whose server runs another campaign or none, as [its mission says](#the-campaign-that-runs); `/campaign/sitac` says the same, and the live routes asked by the campaign's `key` answer 409 `server_not_running`.
`theatre` comes from the state (read through the cache) and is `null` when the state cannot be read.
`private` is `true` when the instance's DCS server has a password (VMCT FEAT-CAMPAIGN-SITAC-ACCESS): only members and cadets join it, so the website opens the campaign to them only; `false` otherwise. The password itself never leaves the bot.

### `/campaign/sitac`
Parameters: `key=<instance>@<folder>`, or `server_name=<server or instance name>&campaign=<folder>`; and `view=public|advanced|full` (default `public`, anything else is a 422).

Answer: `{key, server_name, campaign, theatre, kind, view, updated_at, age_seconds, stale, server_status, sitac}`.
`sitac` is the block of the requested view (see below); in the `full` view it is the block as the campaign wrote it, with the same keys. A Lua table whose keys are all positive integers is a list, in index order, any other table is an object; a list with holes (`{[1]=a, [3]=c}`) stays a list without them, and the bot log says so once per key. An empty table is `[]`, except under `playerStats`, `sides`, `bullseye` and `capture` (`{}`). Malformed entries (a zone without `name`/`lat`/`lon`, a front segment that is not two points, a territory cell under 3 points) are dropped, not fatal.

### The three views
The bot cannot know who the website's visitor is: it only authenticates the website.
**The website is trusted**: it asks for the view it grants its user (visitor: `public`, advanced pilot: `advanced`, game master: `full`), with the restapi key. The plugin has no per-key view level, so the key may ask for any view. The only check: a route configured with the level `none` in `restapi.yaml` answers `public` only (403 for `advanced` and `full`).
The split lives in `reader.py` (`public_view`, `advanced_view`, `view_of`, and the `PUBLIC_*_KEYS` / `ADVANCED_*_KEYS` whitelists). The views are read levels only; the one write route, [`/campaign/action`](#the-websites-actions), maps the role the website sends to a VEAF level.

| | `public` (visitor) | `advanced` (advanced pilot) | `full` (game master) |
|---|---|---|---|
| top level | `player_side` (always: `blue` or `red`), `weather` (the mission's weather, the ATIS at sea level: `qnh_hpa`, `qnh_inhg`, `temperature_c`, `wind_from_true`, `wind_from_mag`, `wind_kt`, `wind_mps`, `calm`, `visibility_m`, `clouds.coverage`, `clouds.base_ft` above sea level), `theatre`, `campaign`, `updated`, `started` (the real time the mission run started: a new value is a restart), `zones`, `connections`, `front`, `territory`, `bullseye`, `convoys`, `players`, `support`, `sides`, `missions`, `playerStats`, `ejectedPilots` | `public` + `units`, `losses`, `supply` | the whole block (`player_side` as written, absent from older files), `impacts` included |
| zone | `name`, `kind`, `lat`, `lon`, `mgrs`, `elevation` (the terrain at its centre, m), `owner`, `waypoint`, `awake`, `capture.side`, `capture_ends`, `rebuilt_at`, `rebuild_kind` (`depot` or `factory`), `assaults` of the players' side only (`[{side, from, at}]`), `weather` (airfields only: `qnh_hpa`, `qnh_inhg`, `qfe_hpa`, `qfe_inhg`, `temperature_c`, `wind_from_true`, `wind_from_mag`, `wind_kt`, `wind_mps`, `calm`, `runway`, `clouds.coverage`, `clouds.base_ft`) | `public` + `intel` (`level`: `informed` or `detected`, `seconds` left) and `composition` (`[{type, count}]`), written only for a zone the players' side knows | adds `garrison`, `structures`, `capture.seconds`, every side's `assaults`, `bans` (`[{kind, side, ends}]`), ... |
| territory cell | `zone`, `owner`, `polygon` | same | whole |
| convoy | `side`, `from`, `to`, `units` | `public` + `informed` and `route` (its axis), written only for a convoy the players' side knows | whole |
| player | `playerName`, `unitType`, `coalition`, `latitude`, `longitude`, `altitude`, `pressure_altitude` (m, what an altimeter set to 1013.25 hPa reads, the website's flight level; absent from a mission older than VMCT FEAT-CAMPAIGN-SITAC-WEAPONS 06), `callsign` (his DCS slot's), `spawnedAt` (the mission time of his birth in that aircraft: the website's contact card belongs to the pair « player + spawn ») | same | whole |
| support | `name`, `kind`, `side`, `alive`, `latitude`, `longitude`, `altitude`, `pressure_altitude`, `frequency`, `tacan` | same | whole |
| `sides` | **the players' side only**: `resources`, `stock`, `credits`, `air` | same | both sides, whole, with `priority_base` |
| `units` | absent | the players' side units, and the other side's units with `detected: true` (no tag counts as undetected); per unit `side`, `kind`, `type`, `role`, `group`, `lat`, `lon`, `mgrs`, `zone`, `route`, `heading` (degrees true) and `speed` (ground speed, m/s), `threat` (an air defence unit's engagement range, m), `elevation` (a ground unit's terrain elevation, m), and for an enemy aircraft (`kind` = `aircraft`) `altitude` and `pressure_altitude` (m), and `detected` as written (an enemy unit that leaves is `true`: the website's profiles need the tag to show it); an enemy ground unit the players' side detected has its `contact` (`age` and `left`, whole seconds since it was seen and before it leaves the map) and, once lost from sight, stands at its [last known position](#last-known-positions) | every unit, whole, tagged, at its true position |
| `losses` | absent | the destroyed units of the players' side, and of the other side with `detected: true` (no tag counts as undetected); per entry `side`, `kind`, `type`, `role`, `group`, `lat`, `lon`, `mgrs`, `zone`, `at` (simulation time of the loss), `time` (its real time, seconds since 1970 UTC, for the site's timeline), `by` (a player's name, or `ai`), `elevation` (the terrain at the wreck, m), and `detected` as for units | every loss, whole, tagged |
| `impacts` | absent | absent | where the missiles, bombs and rocket salvos of the running mission ended (VMCT FEAT-CAMPAIGN-SITAC-WEAPONS): `lat`, `lon`, `mgrs`, `altitude`, `elevation`, `at`, `time`, `firedAt`, `type`, `name`, `category`, `shooter`, `shooterType`, `side`, `count`, and `target` (`type`, `side`, `player`) when DCS said what it hit; until the end of the running mission, never across missions |
| `supply` | absent | **the players' side only** (`supply.<player_side>`), if present: `stock`, `per_hour`, `air_stock`, `air_per_hour`, `factories`, `routes`, `deliveries`, with the keys below | both sides, whole |
| supply factory | absent | `zone`, `standing`, `total` | whole |
| supply route | absent | `zone`, `source`, `kind`, `delay`, `cut_off` | whole |
| supply delivery | absent | `zone`, `source`, `how`, `phase`, `eta`, `cost`, `route` | whole |
| `shop` | absent | the players' shop for the website's campaign panel: `items` (`id`, `title`, `price`, `targets` `[{name, title}]` when it takes one), `upgrades` (`id`, `title`, `price`), `upgrade_zones` (`[{name, title}]`), `assaults` (`price`, `orders` `[{from, to}]`, blue only) | whole |
| task (`missions`, the players' board) | `id`, `title`, `description` (an `air` task's progress), `kind`, `zone`, `reward`, `by` (`gm` for a game master's), `ends` (a `defend`'s, in mission time); a `free` task, or any with a `text`, without its `title`, which is made of that text | `public` + every `title`, and a `free` task's `text` and `target` (`[lat, lon]`) | adds `isRunning`, `isEscortMission` |
| `playerStats` (the ranking, by player name) | `Points`, `Air`, `Helo`, `SAM`, `Ground Units`, `Infantry`, `Structure`, `Deaths`, `Warehouse delivery`, numbers only | same | whole |
| `ejectedPilots` (the players' side's only, as VMCT writes them) | `playerName` (for an AI pilot, VMCT's label with his aircraft's unit name), `latitude`, `longitude`, `altitude`, `elevation`, `lostCredits` | same | whole |
| every other key | absent | absent | present |

Public and advanced are **whitelists**, at every level: a field added to the block, to a zone, a convoy, a unit or a delivery later stays private until it is listed here and in `reader.py`.
A `route` (of a unit, a convoy or a delivery) leaves as its `[lat, lon]` pairs only.
`units` (`{side, kind, type, role, group, lat, lon, mgrs, zone, detected, route}`, `route` only on convoys; `role` the unit's family for the map's icon — `sam`, `aaa`, `heavy_armor`, `light_vehicle`, `infantry`, `other` — absent from older files) `losses` (the same shape plus `at`, `time` and `by`, FEAT-CAMPAIGN-SITAC-LOSSES) and `supply` are written by the campaign tooling; they may be absent from older state files, and an absent key never breaks a view.
`supply` holds, per side (`blue`, `red`): `stock` and `per_hour` (resource points of the ground stock), `air_stock` and `air_per_hour` (the air stock, made by the side's airbases: VMCT FEAT-CAMPAIGN-AIR-ECONOMY); `factories` `[{zone, standing, total}]`; `routes` `[{zone, source, kind, delay}]`, or `{zone, cut_off: true}` for a zone no source reaches; `deliveries` `[{zone, source, how, phase, eta, cost, route}]`, where `how` is `convoy`, `staged`, `helicopter` or `timer`, `phase` is `waiting_calm`, `waiting_delay`, `staged`, `on_road`, `in_the_air` or `landed`, `delay` and `eta` are seconds, `cost` is the resource points the delivery was paid, and `route` is its path as `[lat, lon]` pairs.
**The players' side** is the block's `player_side` key (`blue` or `red`, written by the campaign from its `player_side` option); absent (older files) or any other value reads as `blue`. The `public` and `advanced` views always carry the side they were cut for, so the website knows which side it shows.
`sides` is read as `resources` (the current writer) or `stock`, plus `credits` and `air` (the air stock); the enemy side never leaves in `public` or `advanced`. `priority_base`, the airbase a side short of aircraft concentrates its defence on, leaves in `full` only.
A save file cut in the middle of a multi-byte character (a player's name) is a cut file like any other: never served, and `/campaign/list` still answers.

## The campaign that runs
A save on disk does not say whether its server runs it now, and a campaign paused since it loaded has not saved yet: the mission says it itself (VEAF/website-2026#356).
As it starts, a VMCT mission sends `campaignMissionStarted` `{theatre, campaign}`: `campaign` is `{name, folder, persistent}`, or `false` for a mission with no campaign. The same message asks for the server's tactical notes.
The bot asks for it (`campaignMissionRequest`, this plugin's `lua/commands.lua`) when it starts while a mission runs, and 10 s after a mission's start when nothing came: the mission's clock stands still on a server paused while empty.
It is kept in memory, by instance, until the next mission loads.

The restapi plugin's `/servers` shows it as `campaign` on a running or paused server: `{name, persistent, key}`, `key` being the one of the routes above, or `null` while they cannot serve that campaign (not saved yet, not persistent, or left out by the config).
`campaign` is `null` when the mission has none, and when it does not say: a mission built before, or without the VEAF scripts. In that last case `server_status` stays the server's own.

DCS reads `lua/commands.lua` when it starts: until its restart after the update that brought `campaignMissionRequest`, a server only knows what the mission sends by itself.

## The live feed
The state file is written once a minute: asking for it faster shows nothing new.
For a game master or a controller (GCI, air traffic control) who wants to follow the aircraft as they fly, the mission also sends positions straight to the bot, **only while a lease is open**.
The mission's side is the VEAF scripts (`veafLive`, VEAF-Mission-Creation-Tools, FEAT-CAMPAIGN-SITAC-REALTIME and FEAT-SITAC-LIVE-ANY-MISSION); a mission without them ignores the lease.
Any VMCT mission sends the feed, a campaign or not (an Open Training, an operation): the routes take a campaign, or a server (`server`, below).

1. The website opens the lease with `POST /campaign/live/lease` and renews it every 30 s while its "Real-time" switch is on.
2. The bot hands it to the mission: `campaignRealtimeLease` (this plugin's `lua/commands.lua`) runs `veafLive.lease(seconds, weather)` in the mission environment, `weather` true while the bot has no weather from this mission and false once it has (VMCT FEAT-SITAC-LIVE-WEATHER) (`veafCampaign.realtimeLease(seconds)` for a mission built before VMCT FEAT-SITAC-LIVE-ANY-MISSION).
3. While the lease runs, the mission sends through `dcsbot.sendBotTable`, and this plugin's listener keeps in memory (never on disk) the last table of each:
   - `campaignLivePlayers` `{time, started, players, aircraft}`: the players' aircraft, every second by default, and the AI aircraft in flight (the enemy's in a campaign, both sides' in any other mission) (`aircraft`, same shape as a `units` entry of `kind` `aircraft` plus `name`), in the `players` shape of the `sitac` block plus `name` (the unit), `heading` (degrees true) and `speed` (ground speed, m/s), and for a players' side pilot `fuel` (a fraction of a full internal tank) and `weapons` (`{name, count, kind}` each); and, as the table's own `weapons`, the missiles, bombs and rocket salvos in flight (VMCT FEAT-CAMPAIGN-SITAC-WEAPONS): `id` (the same through the weapon's flight), `latitude`, `longitude`, `altitude`, `heading`, `speed`, `type` (DCS's), `name` (its display name), `category` (`missile`, `bomb` or `rocket`), `shooter` (the player's name, else the unit's), `shooterType`, `side` and `count` (a salvo's rockets);
   - `campaignLiveUnits` `{time, pass, first, count, total, last, units}`: the ground units, every 3 s by default, a batch at a time, in the `units` shape of the `sitac` block plus `name`. The units of a pass are served once its `last` batch is in; a pass cut short is dropped.
   - Outside a campaign, the units are both sides' ground units and ships of the activated groups, each with `detected = {blue, red}` (whether that side's radars see it, its own side always true), and every pilot carries his `fuel` and `weapons`; the bot cuts them for the side asked (below).
4. With no renewal, the mission stops by itself when the lease runs out; a page closed or hidden costs the server nothing after a minute.

   - `campaignLiveAirfields` `{time, airfields, bullseye}`: each airfield of the map, `{id, name, side}` (`id` DCS's airdrome id, `side` `blue`, `red` or `neutral`), when a lease opens or is renewed and when an airfield changes sides (VMCT FEAT-SITAC-LIVE-FEEDBACK); and, outside a campaign, `bullseye`, `{blue, red}` with `{latitude, longitude}` each, a side with none left out (VMCT FEAT-SITAC-LIVE-GAPS).
   - `campaignLiveWeather` `{time, weather, airfields}`, outside a campaign (a campaign's map has its weather in its `sitac` block): `weather`, the mission's weather at sea level, with the keys of the `sitac` block's top-level `weather`; `airfields`, `{id, weather}` per airfield, `weather` with the keys of an airfield zone's weather (`clouds.base_ft` above the ground). The mission reads it once and sends it when the lease says the bot waits for it: at the first lease after the mission loads, and after a restart of the bot (VMCT FEAT-SITAC-LIVE-WEATHER). It is kept until the mission loads again: static weather does not change, and DCS's dynamic weather is not followed.

At each capture, the mission pushes `campaignRefresh` `{time, captures}` once the save that holds it is written, lease or not.
The plugin reads the instance's campaigns at once, so the next `/campaign/sitac` finds the new state parsed, and counts the push in the live route's `refresh`.

The rates are the mission's settings (`dynamic.realtime` of the campaign, 1 s, 3 s and batches of 50 for any other mission); the bot has none.
When a mission loads, the plugin forgets the last one's tables and lease (`onMissionLoadEnd`).

### A server rather than a campaign
The four live routes (`/campaign/live/lease`, `/campaign/live`, `/campaign/action`, `/campaign/point`) take `server`, the DCS server's name or its instance's, in place of a campaign (VMCT FEAT-SITAC-LIVE-ANY-MISSION).
Their answer then carries `key: null` and `server`; an unknown server, or one outside the configured `instances`, is 404 `unknown_server`.
The paths are those of the campaign, so a reverse proxy that lets the campaign's live routes through lets these through too.
The website lists the servers, their map and whether they are private from restapi's `/servers`.

### `POST /campaign/live/lease`
Parameters: the campaign, as for `/campaign/sitac` (`key`, or `server_name` and `campaign`), or `server`, `seconds` (1 to 300, default 60; anything else is a 422), and `view` (`full`, the default, or `advanced`; `public` is a 422). The view changes nothing to the lease: there is one per mission, whoever asks.
Answer: `{key, lease_seconds}`, or `{key: null, server, lease_seconds}`.
409 `server_not_running` when the campaign's server is neither `Running` nor `Paused`; 503 `lease_not_sent` when the bot could not reach it.

### `GET /campaign/live`
Parameters: the campaign or the server, as above, `view`: `full` (the default) or `advanced` (`public` is a 422), and `side`: `blue` (the default) or `red`, the side a server's table is cut for (a campaign's is its players' side, read from its save, or said by its mission when it is asked by server; any other value is a 422), and `slots` (`true` or `false`, the default).
Answer: `{key, view, side, lease_seconds_left, players, aircraft, weapons, players_age_seconds, units, units_age_seconds, units_pass, airfields, weather, airfields_weather, refresh: {seq, age_seconds, captures}, started, received}` (and `server`, asked by server, and `bullseye`, when the mission sent one).
`started` is the real time the mission run started, as the mission says, else when the bot saw it load; the website keys its contact cards on it.
A bot restarted while the mission runs never saw it load: it then reckons the start once, from the first `campaignLivePlayers`, as the real time less the mission time the table carries (`time`), in whole seconds, and keeps it for the run.
This start may differ from the one served before the restart (the mission time stops while the server is paused, and the load is not exactly mission time 0): contact cards made before the restart stay on the old value.
`started` is null only until that first table arrives.
`received` says whether the mission sent a feed since it loaded: a mission without VMCT's `veafLive` never does.
`airfields` is `null` until the mission sends them, and with no lease: a mission built before VMCT FEAT-SITAC-LIVE-FEEDBACK never does.
`weather` and `airfields_weather` are `null` until the mission sends them, and with no lease: a campaign (its `sitac` block has its weather) and a mission built before VMCT FEAT-SITAC-LIVE-WEATHER never do. `weather` has the keys of the `sitac` block's mission weather; `airfields_weather` is `[{id, weather}]`, `weather` with the keys of an airfield zone's. Both leave in every view and for both sides: the weather is no secret, and an enemy airfield's weather leaves while its side stays cut. A key the mission adds later stays in the bot until it is listed (`reader.PUBLIC_MISSION_WEATHER_KEYS`, `PUBLIC_WEATHER_KEYS`, `PUBLIC_CLOUDS_KEYS`).
`bullseye` is `{blue, red}`, `{latitude, longitude}` each: both in `full`, the reader's side's alone in `advanced`. The key is absent with no lease, for a campaign (its `sitac` block has it), and for a mission built before VMCT FEAT-SITAC-LIVE-GAPS.
`players`, `aircraft`, `weapons` and `units` are empty (and their ages `null`) when no lease runs, or for a table older than the lease; `lease_seconds_left` is 0 with no lease.
`slots=true` adds `slots`, `{<ucid>: "blue" | "red"}`: the side of the slot each player connected to the server holds now (VMCT FEAT-SITAC-PILOT-SIDE-BY-SLOT).
A spectator, a player who picked a side and no slot yet, and a player who left are not in it; a Combined Arms slot counts.
A crew member of a multicrew aircraft has his pilot's side when DCS gives him none.
It is empty for a campaign asked by key, and for one asked by server once its mission said its side, with its first live table: its map follows its players' side, whatever the slot.
It comes with or without a lease, from the bot's own players: nothing is asked to DCS, and the Lua hook did not change for it.
**It holds UCIDs**: the website's backend reads it to pick the side of a pilot's map, and must never hand it to a browser.
`view` is the cut served, so a website can refuse the answer of a bot too old to know the parameter (it ignores it and serves `full`).
`refresh.seq` counts the capture pushes since the mission loaded (a new mission counts from 0 again): when it moves, the website reads `/campaign/sitac` again.

**Game master and controller only.** The website calls both routes only for a game master (`view=full`) or a controller, the GCI or air traffic controller (`view=advanced`); as for the views, the bot trusts it and checks nothing more than the key.
A route that `restapi.yaml` leaves open to anyone (level `none`) answers 403.
The `full` live tables are whole: every unit, whatever its `detected` tag; a `detected` of `{blue, red}` leaves as the side's boolean.
The `advanced` live tables are cut as the `advanced` view is, before they leave the bot (`reader.live_view_of`), the players' side read from the campaign's save, or for a server the side its mission says (a campaign's mission sends `side` with its players), else the `side` asked:

| table | `advanced` |
|---|---|
| `players` | both sides, as in the public and advanced views of the save, with the public player keys plus `name`, `heading`, `speed`; the players' side ones also with `fuel`, `weapons` (`name`, `count`, `kind`) and `iff` (below), never an enemy one; never `objectId` |
| `aircraft` | the players' side ones and the enemy ones with `detected = true`, with the advanced unit keys plus `name` |
| `units` | the same rule and keys as `aircraft` |
| `airfields` | those the side holds (VMCT FEAT-SITAC-ATC-OWN-SIDE) |
| `bullseye` | the one of the side the view is cut for, alone (VMCT FEAT-SITAC-LIVE-GAPS) |
| `weapons` | those fired by the side the view is cut for (David, 2026-12-16), with `id`, `type`, `name`, `category`, `shooter`, `shooterType`, `side`, `count`, `latitude`, `longitude`, `altitude`, `heading`, `speed`; never an enemy one, even aimed at the reader, nor one without a side: it would give away what he cannot see. Outside a campaign, a mission built before VMCT FEAT-SITAC-LIVE-GAPS sends none. Where they ended (`impacts`) stays the game master's |

**No enemy name leaves the `advanced` view**, of the live tables or of the save (VMCT FEAT-SITAC-LIVE-FEEDBACK): the name a mission maker gave a group (« SA-6 nord ») tells what no radar sees.
An enemy unit, aircraft or loss has no `group` but a `group_id`, and its `name` is replaced, as an enemy pilot's unit name is: both are neutral (`enemy-` and 12 characters), the same from a read to the next, and drawn anew when the bot starts.
Its `type` stays, and so does an enemy pilot's `playerName`, which the server's list of players shows anyway.

An entry of the other side without the tag counts as not detected; `detected` leaves as for the `advanced` view's `units`.

#### Last known positions

VMCT `FEAT-SITAC-GROUND-CONTACTS`. The mission sends an enemy ground unit with `contacts`, by the side that detected it: `{"blue": {"age": 90, "left": 510, "lat": …, "lon": …, "mgrs": …, "elevation": …, "heading": …}}`.

- `age` 0: the side sees the unit now, there is no place in the contact and the unit's own is the right one.
- `age` above 0: the side lost it. The `advanced` views put the contact's place in the unit's, and drop its speed. The true place never leaves in a side's view, nor what the other side knows of the unit.
- `left`: seconds before the contact leaves the map. `left / (age + left)` is the share of its time that remains.

The `advanced` views give it as `contact`, `{age, left}`. The `full` views keep the unit whole, at its true position. A unit without `contacts` (a radar alone sees it, or the mission was built before this) is served as before.

### The transponders from SRS

A controller asks a pilot for a transponder code and an IDENT, and finds the contact on the map (VMCT FEAT-CAMPAIGN-SITAC-CONTROLLER 17).
Before the cut, the live route joins each player to his transponder as the [srsgateway plugin](../srsgateway/README.md#the-transponders) reads it from the VEAF SRS gateway:

- by the aircraft's DCS object id: the mission's `objectId` against the gateway's `unit_id` (SRS's `unitId`);
- else by the player's name among the SRS names of the aircraft's crew: exact, then with case and edge spaces ignored.

A joined player gains `iff`: `{mode1, mode2, mode3, mode4, ident}`, the codes as text with their leading zeros (`"0400"`), `null` for a mode that is off, `ident` true while the pilot squawks IDENT (SRS ends it after 40 s at most).
A transponder that is off is not listed, so its player has no `iff`.
The `advanced` table keeps it for the players' side only; the `full` table for everyone.
Without the srsgateway plugin, or when the gateway cannot answer, the live table goes on without `iff`.
On the VEAF servers, the Caddyfile of `VEAF-Servers` must let `/serverapi/campaign/live` and `/serverapi/campaign/live/lease` through to the bot, like the other campaign routes.

## The save history
Every 30 seconds the plugin reads each campaign (a `stat` when nothing changed) and, when the save served is new, writes a compressed copy of it to `history.directory`, with a JSON summary:

```
<directory>\<instance>@<folder>\copies\<stamp>.state.gz + <stamp>.sitac.json.gz + <stamp>.json
<directory>\<instance>@<folder>\before-restore\<stamp>.state.gz + <stamp>.sitac.json.gz + <stamp>.json
<directory>\<instance>@<folder>\restores.jsonl
```

`<stamp>` is the save time, UTC (`20261213T101500Z`).
A save that holds the same as the newest copy (its `seq` and keyword aside) is not copied again; a paused server writes nothing, so nothing is copied.

**Tiers.** After each copy the copies are thinned out: the newest copy of each 6-minute slot over the 10 latest slots (the last hour), of each hour over the 12 latest hours (11 copies: the current hour is in the first tier), of each day over the 30 latest days.
About 51 copies per campaign.

**Summary** (`<stamp>.json`): `saved_at`, `mission_time` (the block's `updated`), `campaign`, `theatre`, `seq`, `sha256` (of the content), `size`, zones per owner and each zone's owner, each side's `resources`, `stock`, `credits` and `air` (its air stock), units per side, and `since_previous`: the zones that changed hands and the units lost since the previous copy.

**Share out of reach.** One warning per campaign, and the copy of that save is lost; the next save is tried again. The campaign is never slowed down.

The folder must never be served publicly: a save shows every unit of both sides.
For a network share, give its UNC path and keep its credential in the Windows credential store of the bot's account (`cmdkey`), never in a configuration file.

### `POST /campaign/history/restore`
Query: `key`, `copy` (`copies/<stamp>` or `before-restore/<stamp>`), `role` (`game_master` or `admin`), `by` (who asked, logged), `warn` (default false), `delay` (seconds, default 120, 0 to 900).
The website decides who is a game master or an admin; the bot trusts it like it trusts the view it asks for.

1. Refused when the role is unknown (403 `forbidden`), the copy unknown (404 `unknown_copy`), a restore of the campaign already runs (409 `restore_running`), or a **game master** asks while a player is connected (409 `players_connected`). An admin goes ahead with players.
2. Answer 202 `{"status": "scheduled"}`; the rest runs in the background.
3. An admin with `warn`: a DCS text to all and the same text on the guard (through the `srsgateway` plugin) at once and every 30 seconds, a Discord message once; then the restore after `delay`.
4. The present save is copied to `before-restore` (the last 5 kept), the mission stopped, the copy written into **both** slots (the reload cannot pick the other one) and the legacy `.tmp` removed, the cache dropped, the mission started.
5. Each restore writes `restores.jsonl` lines: `scheduled`, then `done` or `failed` with the step that failed. Who, when, which copy, role, warned or not, players connected, the before-restore copy.

A failure at any step leaves the before-restore copy, and both slots whole (each is written to a `.part` file then renamed).

## The website's actions
A website user acts in the running mission (VMCT FEAT-CAMPAIGN-SITAC-GAME-MASTER): a VEAF marker command at a point of the map, or an action of the players' campaign menu (the shop, a zone upgrade, the assault order).
**The bot is a thin adapter**: it gives the website user a VEAF security level, bounds the rate per user, and hands the request to the mission, which runs it through the same functions as in game (`veafLive.websiteAction`, which hands a campaign's to `veafCampaignEconomy.websiteAction`) and answers.

The level is the one the user has **in game** (VMCT FEAT-CAMPAIGN-SITAC-ACCESS): the website says whether he has the base level (`pilot`) and sends his Discord id; the bot reads the level of that id in the table [`veafpilots`](../veafpilots/README.md) writes `veaf-pilots.txt` from — the roles of `config/plugins/veafpilots.yaml`, and the exception on any of his verified UCIDs (`veafpilots.level_of_discord_id`). One table for DCS and the website.

| Website role (`role`) | VEAF level | What it reaches |
|---|---|---|
| `pilot`, `controller` | the veafpilots level of `discord_id` (Membre VEAF 10, DCS Admin 50, DCS Super Admin 99, an exception), 0 without any, without `discord_id`, without the `veafpilots` plugin, or when it cannot be read | 0: the commands open to every player in game (the shop, the open marker commands); above, what that level allows in game |
| `game_master` | 90 (admin), whatever his Discord roles | every marker command, `_task` included |
| anything else (`public`, `advanced`, ...) | none | 403 `forbidden`, before the mission |

### `POST /campaign/action`
`?key=<instance@folder>` (or `?server=<server>`) `&user=<website name>&role=<role>&discord_id=<the user's Discord id, optional>`, and a JSON body:
- `{"kind": "marker", "lat": 36.5, "lon": 37.1, "text": "-smoke red"}`: a marker command at that point;
- `{"kind": "campaign", "action": "buy", "item": "intel", "target": "Anadan"}`, `{"kind": "campaign", "action": "upgrade", "upgrade": "sa15", "zone": "Minakh"}` or `{"kind": "campaign", "action": "assault", "from": "Minakh", "to": "Tal Rifaat"}`: the campaign menu, paid from the players' side credits.

A marker command may carry `"side": "blue"` or `"red"`, the side it runs for in a mission that is not a campaign (blue by default; a campaign runs it for its players' side); any other side is a 422.
Outside a campaign, only `marker` runs: the mission answers `bad_request` to `campaign`.
Only these fields go to the mission (texts of 200 characters at most); never raw Lua.
The answer is the mission's: `{key, id, ok, reason, message}` (and `server`, asked by server), `reason` one of `level` (above the user's level), `policy` (reserved or turned off in this mission), `unknown`, `not_run`, `refused` (the shop, or a command such as `_task`, said no; `message` says why, as told in game), `bad_request`, `error`.
The bot sends `campaignAction` to DCS (`lua/commands.lua` builds the request as a Lua table and runs `veafLive.websiteAction` in the mission, else `veafCampaignEconomy.websiteAction` for a mission built before VMCT FEAT-SITAC-LIVE-ANY-MISSION); the mission answers `campaignActionResult`, matched by `id`.
The mission logs every action with the user's name and role in `dcs.log`, and tells the players' side (`<name> (site): ...`).

### The tactical notes of a server
`{"kind": "notes", "theatre": "Syria", "notes": [{"id": "7", "side": "blue", "kind": "attack", "text": "...", "author": "Zip", "lat": 35.5, "lon": 36.5}]}` on the same route, with `server` and the role `controller` or `game_master` (VMCT FEAT-SITAC-LIVE-FEEDBACK, `notes.py`).
`kind` is one of `attack`, `capture`, `resupply`, `defend`, `free`; a text is 200 characters at most, a set 100 notes.

The set is the **whole** set of that server and that theatre: a note it lacks is erased.
The bot keeps it in `<missions_dir>\Saves\veafSitacNotes.json`, by instance (two servers may share that folder) and by theatre, and hands it to the mission (`campaignNotes`, run by `veafLive.setNotes`), which draws each note on its side's F10 map.
When a mission starts, it asks for its notes (`campaignMissionStarted`, with its theatre) and the bot hands them over again: **the notes outlive a restart** of the mission, of DCS and of the bot, and they are deleted on the website only.
Answer: `{key: null, server, ok, drawn}`; `drawn` is the mission's own word, awaited 3 s: false when no mission runs, when its DCS or its VEAF scripts are older than the notes, when it runs on another map or plays a campaign.
The notes are kept all the same, and handed to each mission that starts and asks.
A set that cannot be written is 503 `notes_not_saved`, and nothing is drawn.

### `GET /campaign/point`
`?key=<instance@folder>` (or `?server=<server>`, the server's own map then) `&user=<website name>&role=<role>&lat=<degrees>&lon=<degrees>`: what DCS gives for a point of the map (VMCT FEAT-CAMPAIGN-SITAC-ELEVATION 02), for the website's markpoints and its clicks on an empty point.
The answer is `{key, elevation, mgrs, latitude, longitude, theatre}`: the terrain elevation in whole metres, DCS's MGRS spelt as in the sitac (`37S BV 12345 67890`), and the latitude and longitude DCS gives back for the point.
The roles are those of the actions: `pilot`, `controller` and `game_master`; any other is 403 `forbidden`, before the server is asked.

The bot asks the **hook environment** of the campaign's server (`dcsbot.campaignPoint` in `lua/commands.lua`), never the mission: any campaign mission answers, whatever its VEAF version.
It calls the very functions of the F10 map's coordinates window (DCS `Scripts/UI/coords_info.lua`): `Terrain.convertLatLonToMeters`, `Terrain.GetHeight`, `Terrain.GetMGRScoordinates` and `Terrain.convertMetersToLatLon`.
`Terrain.GetTerrainConfig('SW_bound')` and `('NE_bound')` (km, as the mission editor reads them) tell a point off the map; `Sim.getCurrentMission().mission.theatre` the map the server runs.
`coord.LLtoMGRS` and `land.getHeight` belong to the mission's scripting environment, and are not used.

## Updating the plugin: DCS must be restarted
**After an update that changes `lua/commands.lua`, restart DCS itself on each server**, not only the mission nor the bot: DCS loads this file when it starts, and keeps the old one until it stops.
An old file ignores a command it does not know without a word.
On 2026-12-15 a server whose DCS had started the day before `campaignAction` was added took no action from the website, and the website said that the mission had not answered.

The file therefore tells its version to the bot with each command (`campaignHook`, `HOOK_VERSION` in `lua/commands.lua` and in `actions.py`: raise both when a command or a field is added).
A server that tells none within 3 s of an action, and does not answer it either, gets 409 `hook_outdated`; one that tells an older version gets it at once.

## Errors
Every error body is `{"reason": ..., "detail": ...}`.

| Case | Answer |
|---|---|
| No key, or a level too low | 403 (from `restapi`'s verifier) |
| Unknown instance, folder, or key; a name with a separator, a drive or `..` | 404 `unknown_campaign` |
| Folder with a state but no `sitac` block (older campaign build) | 404 `no_sitac_block` |
| `key` and `server_name`/`campaign` all missing (and `server` too, on the live routes) | 422 `missing_parameter` |
| Live route for a server this node does not run, or outside `instances` | 404 `unknown_server` |
| No whole save on disk (both slots being written or cut, or a legacy file and its `.tmp` both cut) | the last whole block kept in memory, with `stale: true` |
| No whole save on disk and none in memory (the bot restarted during a drain) | 503 `state_unreadable`, `Retry-After: 5` (never a cut file) |
| No state file at all | 503 `state_missing`, `Retry-After: 5` |
| Server stopped | 200, the last save, `stale: true` (a stopped server is a normal state of a campaign) |
| File older than `stale_seconds` while the server runs | 200, `stale: true`, `age_seconds` |
| Restore with no `history.directory` | 503 `history_disabled` |
| Restore on a campaign whose server this node does not run | 409 `server_unknown` |
| Action from a role that acts on nothing | 403 `forbidden` |
| Action with a bad kind, action or field | 422 `bad_request` |
| Action with a `discord_id` that is not 1 to 20 digits | 422 |
| Action while the campaign's server is not running | 409 `server_not_running` |
| Action or point on a server whose DCS runs an older `lua/commands.lua` | 409 `hook_outdated` |
| Notes from a role other than `controller` and `game_master` | 403 `forbidden` |
| Notes that could not be written on disk | 503 `notes_not_saved` |
| More actions than `actions.per_minute` | 429 `rate_limited` |
| Action that could not be handed to DCS | 503 `action_not_sent` |
| The mission did not answer within 10 s (a mission without VEAF scripts of this version) | 504 `no_answer` |
| Point from a role that acts on nothing | 403 `forbidden` |
| Point off the globe, or off the map the server runs | 422 `bad_request`, 422 `outside_theatre` |
| Point while the campaign's server is not running | 409 `server_not_running` |
| Point while the server runs another map than the campaign's | 409 `other_theatre` |
| More points than `point.per_minute` | 429 `rate_limited` |
| A call of DCS failed on the point | 502 `dcs_error` |
| The server did not answer a point within 5 s | 504 `no_answer` |

## How it reads
* Files are found from `node.instances`: `<instance.missions_dir>\Saves\<folder>\persistent.state`. A folder is a campaign when that file, its second slot `persistent.state.b`, or its `.tmp`, carries the `["sitac"]=` marker.
* **Two slots.** The campaign writes its save a batch per tick, in turn into `persistent.state` and `persistent.state.b`, always into the older one. A slot opens with its save number, `return {["seq"]=<seq>,...`, and is **whole** only when its last line is the Lua comment `-- VEAF-STATE-COMPLETE <seq>` with the same number. The reader serves the whole slot with the highest `seq`; a slot being written (or cut by a crash) is never parsed nor served.
* **Legacy file.** When no slot is whole: `persistent.state` if it is a whole legacy file (neither `seq` nor keyword, campaign builds before the slots); otherwise `persistent.state.tmp` if it is a whole legacy file (the complete copy those builds wrote first), **whatever `persistent.state` holds**, a cut slot included. This is the campaign's own reload order, so the bot and the campaign agree on which file is the state.
* **Last whole copy.** With nothing whole on disk, the last whole block read is served, with `stale: true`.
* A request stats each file and reads and parses one again only when its `(mtime_ns, size)` changed. The parse runs in a thread, under one lock per campaign, so ten simultaneous requests parse once. The converted `sitac` block of each whole file is kept, with its text for the [save history](#the-save-history).
* `updated_at` (list and sitac) is the time of the file served, not of a slot being written.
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
