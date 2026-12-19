# Plugin "sitac"

VEAF-specific plugin: it drives the recording of the VEAF website's campaign map (the SITAC) from Discord and from the DCS in-game chat (VMCT FEAT-SITAC-FLIGHT-RECORDING, ticket 05).
The website records a rolling memory of the last two hours of flight on each recorded server, and a recorder (« magnétoscope ») started and stopped by hand.
This plugin lets a pilot save the last minutes of that memory, start and stop the recorder, and read the state, without opening the website.

The bot decides nothing: it names the server and the player who typed the command, and the website acts in the name of the account linked to that player, with that account's roles.
Saving, starting and stopping need the website's role `ROLE_SITAC_RECORDER` (or `ROLE_ADMIN`); the state is open to everyone.

## The commands

### In the DCS chat

The bot's chat prefix is `-` on the VEAF servers (`chat_command_prefix` in `main.yaml`): `/` belongs to the VEAF scripts.
The command is `-sitac`; no other plugin of the bot uses that name.

| Typed in the chat | What it does |
|---|---|
| `-sitac` (or `-sitac status`, `-sitac etat`) | The state: the recorder running or stopped, who started it and when; for a recorder, how much flight the memory holds |
| `-sitac save <minutes>` (or `sauve`) | Saves the last `<minutes>` of flight of the memory as a recording, pauses not counted; the whole memory when it holds less |
| `-sitac start` | Starts the recorder; it stops by itself 30 minutes after the player who started it left the server |
| `-sitac start <minutes>` | The same, beginning with the last `<minutes>` of flight of the memory |
| `-sitac stop` | Stops the recorder; the recording is saved |

Anything else gets the list of these commands in the chat.
The answer comes in the chat, to the player only, after the website answered (a few seconds at most): the chat is not held meanwhile.

The website finds the player by his UCID (the DCS player linked to a website account), else by his Discord id when the bot knows a verified link (`/linkme`).

### On Discord

| Command | What it does |
|---|---|
| `/sitac status server:<server>` | The state |
| `/sitac save server:<server> minutes:<minutes>` | Saves the last minutes of flight |
| `/sitac start server:<server> [minutes:<minutes>]` | Starts the recorder, optionally with the last minutes of the memory |
| `/sitac stop server:<server>` | Stops the recorder |

The answer is visible to the member who ran the command only.
The website finds the member by his verified DCS player (`/linkme`), else by his Discord id: a member who logs in to the website with Discord is found even without a DCS player.

### The answers

The website writes the answers, in French; the plugin shows them as they are.
A player whose account is not linked is told how to link it (log in to the website with Discord, then `/linkme` on the VEAF Discord).
A player without the role is told so.
A website down, a timeout or a key refused give a short message to the player and a line in the bot's log; the key never appears in the log.

## Configuration

`config/plugins/sitac.yaml`, see `samples/plugins/sitac.yaml`:

```yaml
DEFAULT:
  url: https://www.veaf.org     # base URL of the website
  timeout: 10                   # seconds to wait for the website's answer
```

| Key | Meaning |
|---|---|
| `url` | Base URL of the website; the plugin posts to `<url>/api/sitac-bot/<status\|save\|start\|stop>` |
| `api_key` | The website's `SITAC_BOT_KEY`; better in the secret store (below) |
| `timeout` | Seconds to wait for the website; default 10 |
| `site_server` | The server's name on the website, per instance, when it is not the bot's display name of the server |
| `enabled` | `false` answers « not configured » for that server |

The website knows each server by its « Nom DCSServerBot » (admin page Serveurs), which must be the bot's display name of the server (`server.name`).
Without `url` or a key, every command answers « not configured » and logs a warning.

The chat command can be renamed, disabled or restricted to Discord roles like any other, with `chat_commands` at the top of `sitac.yaml`.

### The key

The key goes in the bot's secret store, not in a file.
Run once on the master node, from the bot's folder:

```powershell
& "$env:USERPROFILE\.dcssb-<node>\Scripts\python.exe" -c "import getpass; from core.utils.os import set_password; set_password('sitac_bot_api_key', getpass.getpass('Key: '), 'config')"
```

The key is typed at the prompt, hidden: it stays off the screen and out of the shell history.
It is the value of `SITAC_BOT_KEY` in the website's `backend.env`.
`api_key` in `sitac.yaml` also works and wins over the secret store.

The plugin goes in `opt_plugins` of `main.yaml`.
