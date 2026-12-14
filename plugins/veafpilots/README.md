# Plugin "veafpilots"

VEAF-specific plugin: it generates the VEAF pilots file, `veaf-pilots.txt`, from the verified Discord ↔ UCID links and the Discord roles.
The VEAF server hook (`VEAF-Server-hook.lua`, repository VEAF-Mission-Creation-Tools) reads this file and gives each UCID a level for the in-game VEAF commands.

## The rule

1. Only verified links count: `players.manual = TRUE`, a Discord member (`discord_id <> -1`), a 32-character UCID.
   A link the bot guessed from the player name (`manual = FALSE`) gives nothing.
2. The member's Discord roles give the level, as configured in `roles`.
   A member with several roles gets the highest level.
   A member with none of the configured roles, or gone from the guild, gets no entry.
3. An exception (`exceptions`) always wins over the roles, up or down, and needs no link.
4. The name written is the exception's name if it has one, else the member's Discord display name.
   The DCS name is used only when the member cannot be found: it usually carries a callsign ("Ninja 1-1 | Zip").

Levels the hook knows: ≥ 1 commands, ≥ 10 scheduled restart and pause, ≥ 30 reload with players on, ≥ 50 stop with players on, ≥ 90 code execution.

## When the file is written

- When the plugin starts (as soon as the bot is ready), then every hour.
- A few seconds after a member's roles or display name change, a member leaves the guild, or a link is made or removed (`onMemberLinked`, `onMemberUnlinked`).
- Only when the content changes; the file is written to a temporary file first, then replaces the old one in one step.
- Nothing is written when none of the linked members can be found in Discord (guild not loaded yet): the file is left as it is.

The file is UTF-8 without BOM, with LF line ends, sorted by level then name, and carries no timestamp.

## Dry run

`dry_run: true` (the default) writes `dry_run_file` (default: `veaf-pilots.generated.txt` next to `file`) and leaves `file` alone.
After each write, and once at start-up, the bot log lists what the generated file would change in the real one:

```
veafpilots [DRY RUN] what the new file would change in C:\Users\veaf\Saved Games\veaf-pilots.txt:
  enters: Somebody (…) level 10 [role:Membre VEAF]
  raised: Somebody (…) level 10 -> 50 [role:DCS Admin]
  lowered: Somebody (…) level 50 -> 10 [role:Membre VEAF]
  leaves: Somebody (…) level 10
veafpilots [DRY RUN] exception Somebody (…) level 10: redundant, the roles give the same level [role:Membre VEAF]
```

The `exception` lines say, for each exception on a UCID the roles already give a level to, whether it is still needed.
Live (`dry_run: false`), the same lines describe what was just written.

## The same level on the website

The `campaign` plugin asks this plugin the level of a website user, known by his Discord login (`level_of_discord_id`, VMCT FEAT-CAMPAIGN-SITAC-ACCESS).
The answer follows the rule of the file, through one function (`generator.level_of_member`): the level of his roles, and the exception on any of his verified UCIDs, which wins; with several UCIDs, the highest.
A member with no verified link gets the level of his roles: the website knows him by his login, not by a link.
So a role or an exception changed in `config/plugins/veafpilots.yaml` changes the website and the game together.

## Configuration

As an optional plugin, it is activated in `main.yaml`:

```yaml
# config/main.yaml
opt_plugins:
  - veafpilots
```

```yaml
# config/plugins/veafpilots.yaml
DEFAULT:
  file: '%USERPROFILE%\Saved Games\veaf-pilots.txt'
  dry_run: true
  roles:
    DCS Super Admin: 99
    DCS Admin: 50
    Membre VEAF: 10
  exceptions:
    "0123456789ABCDEF012345-AdminVEAF":
      name: Server administrator
      level: 100
```

| Parameter    | Description                                                                                              |
|--------------|----------------------------------------------------------------------------------------------------------|
| file         | Path of the pilots file the hook reads. Environment variables and `~` are expanded.                     |
| dry_run      | `true` (default): write `dry_run_file` instead of `file`, and log the differences.                       |
| dry_run_file | File written in a dry run. Default: the name of `file` with `.generated` before the extension.          |
| roles        | Discord role name (or role id, as digits) → level. Default: the three roles above.                       |
| exceptions   | UCID → `name` (optional) and `level`. Always wins over the roles.                                        |

Roles are matched by name, like the role mapping in `services/bot.yaml`: anyone able to create a role with one of these names (Discord permission "Manage Roles") can give a level.
Write the role id instead of the name to tie a level to one role.

The hook reads the file when a mission starts: a new file takes effect at the next mission start.

## Discord commands

None.
