# Checkbot (cb3) architecture: verified notes

Source: `C:\Users\shywolf91\Downloads\cb3.7z` (inspected 2026-12-08, read-only, in a scratch directory). These notes contain no secret values.

## Runtime

- "CheckBot by CapRex": aloha.pk's staff bot. It is **IRC-first** (raw-socket IRC in `interface.py`, ~1.9k lines) with a Discord bridge.
- Python 3 (bytecode caches exist for 3.8, 3.10 and 3.12). `checkbot.py` refuses to start unless the OS user is `ircbot` or `checkbot`, and it shells out to `dropbox status`/`dropbox start`.
- Key deps (`frozen_requirements.txt`): `discord.py==2.4.0` (plus the `discord==2.3.2` wrapper), `discord-py-slash-command==4.2.1` (not used for our commands), `aiohttp==3.10.5`, `pymongo`, `matplotlib`, `numpy`, `dropbox`, `python-dotenv`.
- The Discord client (`scripts/discord_interface.py`, `class DiscordClient(discord.Client)`) runs **in its own thread with its own asyncio loop** and `Intents.all()`. Other threads talk to it via `asyncio.run_coroutine_threadsafe(coro, DiscordInterface.discord_client.loop)`. Outgoing messages are batched through a `MessageQueue`.
- Channel routing uses a hard-coded name→ID dict in `discord_interface.py`. Command channels: `allowed_from_channels = ['bot-testing', 'warnings', 'mw']`.

## Command system

- The prefix is **`!`**, parsed by `IRC_REGEX = ^!([a-z\d_]+)( .+)?$` (backtick-wrapped is also accepted). The same functions serve IRC and Discord.
- A command is a plain **sync** function in `scripts/<module>.py`. Its **function name is the command name**:
  ```python
  def demos(nick, chan: str, message: str, is_query: bool, is_master: bool, to_discord: bool):
      """
      List recent server demos.
      :info: Reads <demo_root>/index.jsonl written by the server recorder.
      :discord: True
      :alias: dl
      :usage: !demos [server] [count]
      :access: guards
      :channels: default
      :query: True
      """
      ...
      CheckBot.msg(chan, text, discord=to_discord)
  ```
  The tags are parsed by `commands.Command._read_doc`. `:access:` is one of guard(s)=0, moderator(s)/officer=1, admin(s)/manager(s)=2, sysadmin(s)/bk/big kahuna(s)=3. At least `:channels:` or `:query: True` is required (otherwise `NoAccessError`).
- Register them in the module's `on_import()` with `CheckBot.commands.add(demos)`. Script callbacks follow `script_template.py`: sync `on_import`, `on_scripts_imported`, `on_close`, `on_entered_game`, `on_logged_in`, `on_disconnected`, `on_staff_login`, `on_ban`, `on_quote`; async `on_discord_message`, `on_discord_bot_message`, `on_reaction_add`.
- Discord role → level mapping: `allowed_roles` (big kahuna 3, manager 2, sysadmin 3, admin 2, moderator 1, guard 0), checked by `DiscordInterface.nick_can_execute_from_discord`.
- Execution: `CheckBot.execute_function(DiscordInterface.execute_irc_command, [...])` puts the call on `CheckBot._command_queue`, which is drained by **one** worker thread. Long work blocks every other command, so offload it.
- Output: `CheckBot.msg(channel, message, discord=False|True)` and `CheckBot.discord_embed(channel, embed, content=None)`. There is **no file-send API** yet.
- Per-script persistent files: `CheckBot.get_script_file(script, file_name)` / `write_script_file(...)` (backed by `data/`).

## Link to game servers

- The game servers talk to Checkbot over **IRC** (`#AoS.Aloha`). Checkbot sends server commands as `"<server>!<command> <params>"` (`scripts/aos_commands.py::execute`). Server names match `[a-z\d]+_(aloha|useast)_*`. Join/login/ban events arrive as IRC PRIVMSG lines (`scripts/privmsg.py` → `CheckBot.queue_on_entered_game`).
- Discord users can also type `<server>!<cmd>` in `#warnings`/`#bot-testing`, which is routed to `aos_commands.execute_from_discord`.
- `scripts/web_socket.py` is a raw TCP listener ("AlohaWeb Server Thread"), a possible local push channel.
- `sh/aos_management.sh` copies configs into `/home/aloha/PySnip/base/<server>/`, so the servers live **on the same host**, and a shared demo directory is viable.

## Recommended integration (in order of preference)

1. **Shared directory + index.jsonl.** The recorder appends one line per finished demo. `!demos` reads the tail. No network and no new secrets.
2. **IRC announce.** The server-side script says "demo saved: <id>" through the existing IRC relay. An `on_*` callback or a PRIVMSG parser in Checkbot then posts to `#warnings`.
3. **Discord webhook** from the recorder, made off the reactor thread with the URL in an env var. Use it only if Checkbot is not co-located.

`!audit` → subprocess `python -m aos_forensics.report <demo> --pid ... --json out.json`, then post an embed summary (tick health, stalls, top suspicious windows with times). `!clip` → subprocess `python -m aos_render.headless ... --out clip.mp4`, then upload, or post a path/link if the file is over the limit. Both run in a `threading.Thread(daemon=True)` started from the command function, with a per-user concurrency limit of 1 and a global limit of 2.

## Don'ts

- Don't edit `discord_interface.py` channel tables or tokens. Put new channel names in our own module's config.
- Don't import heavy toolkit modules into the Checkbot process. Always use a subprocess (it isolates crashes and memory).
- Don't commit anything from cb3 `data/`.
