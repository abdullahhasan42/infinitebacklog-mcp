![Infinite Backlog MCP](docs/assets/readme-header.svg)

<h1 align="center">Infinite Backlog MCP</h1>

<p align="center">Manage your <a href="https://infinitebacklog.net/">Infinite Backlog</a> account from an AI assistant or from your terminal.</p>
<p align="center">
  <img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/license-MIT-green.svg" alt="License: MIT" />
  <img src="https://img.shields.io/badge/protocol-MCP-555555.svg" alt="MCP" />
  <a href="https://mcpservers.org/servers/abdullahhasan42/infinitebacklog-mcp"><img src="https://mcpservers.org/badge.svg" alt="Listed on mcpservers.org"></a>
</p>

You get two programs from one install: `ibl`, a command for your terminal, and `infinitebacklog-mcp`, an [MCP](https://modelcontextprotocol.io/) server for assistants such as Claude. They do the same things and share one sign-in. No browser is involved, and you type your password once.

This is an unofficial project for personal use, not affiliated with Infinite Backlog. It uses the site's private API, which can change without notice. It was built against version 2.1.0 of the site. Check the site's terms before you use it heavily.

## Install

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

```bash
uv tool install git+https://github.com/abdullahhasan42/infinitebacklog-mcp
```

`pipx install` with the same address works too. Then check the setup:

```bash
ibl doctor
```

## Sign in

```bash
ibl login
```

Type your username or email and your password. The password goes to infinitebacklog.net over HTTPS and is not saved. What is saved is the token the site gives back, in your system's keyring (Credential Manager on Windows). It is renewed by itself, so you stay signed in between restarts.

The first time, `ibl login` also asks four questions: whether to ask you before deletes, before publishing and before sending public playtimes, and whether to back up what you delete.

`ibl logout` ends the sign-in on the site and removes the token from your computer.

## First commands

```bash
ibl search-games hades
ibl get-game hades--1 --include stats
ibl add-copy hades--1 --platform "Windows PC" --digital
ibl set-game-progress hades--1 --status playing --hours 12
ibl log-session hades--1 2026-12-20 --hours 2 --notes "Reached Elysium"
ibl list-collection --status playing
```

Games are named by their slug, which `search-games` shows. Hades from 2020 is `hades--1`, because an older game already has `hades`.

`ibl --help` lists every command and `ibl <command> --help` shows its arguments. Add `--json` to get JSON for scripts. The exit code tells you what went wrong: 1 for an error from the site, 2 for wrong input or a missing approval, 3 for not found, 4 for not signed in, 5 for no connection.

## Connect an AI assistant

Add this to the MCP settings of your client:

```json
{
  "mcpServers": {
    "infinitebacklog": {
      "command": "infinitebacklog-mcp"
    }
  }
}
```

For Claude Code, this does the same:

```bash
claude mcp add --scope user infinitebacklog -- infinitebacklog-mcp
```

If the client cannot find the command, use the full path that `uv tool dir --bin` points to.

You can sign in with `ibl login` beforehand. If you have not, the first tool that needs your account opens a terminal window on Windows, and you sign in there. The assistant never sees your password.

## Tools

There are 31. In the terminal, write them with dashes: `search_games` is `ibl search-games`.

| Area | Tools |
| --- | --- |
| Games | `search_games`, `get_game`, `list_achievements` |
| Collection | `list_collection`, `get_copies`, `add_copy`, `set_game_progress`, `set_game_details`, `set_game_acquisition`, `add_copy_content` |
| Ratings and reviews | `set_rating`, `save_review` |
| Play records | `list_play_records`, `set_play_record_category`, `set_play_record`, `link_play_records` |
| Playthroughs | `list_playthroughs`, `save_playthrough`, `log_session`, `get_play_journal` |
| Tags | `list_tags`, `set_tags` |
| Wishlist and lists | `list_wishlist`, `save_wishlist_item`, `get_lists`, `save_list` |
| Playtimes | `list_playtime_contributions`, `submit_playtime` |
| Stats | `get_user_stats` |
| Deleting | `delete_item` |
| Account | `auth_status` |

You can own a game more than once, with one copy for each platform. Progress, purchase details, DLC, tags, play records and playthroughs belong to a copy; ratings and reviews belong to the game. If you own several copies, the tools ask for `collection_id`, which `get_copies` shows.

Play records are your own notes on a copy, kept in categories. A category is one of five kinds: `keyValue`, `checkbox`, `progress`, `table` or `text`.

Creating new tags needs a supporter account on Infinite Backlog.

## Approval and backups

Three things ask you first: deleting, publishing a review or list, and sending a playtime to the public data. You see what is about to change and answer yes or no. In the terminal, `--yes` skips the question.

An assistant asks through your MCP client. If the client cannot show a question, the tool returns a preview and a one-time code. The code works only for that exact change, for ten minutes, and the assistant should pass it only after you agree. An assistant that can run commands on your computer can also pass `--yes` or change `ibl settings` itself, so keep that in mind when you let one use your terminal.

To change what asks first:

```bash
ibl settings
ibl settings --deletes auto --publishing ask
```

Before a delete, the full item is saved in `.config/infinitebacklog/backups` in your home folder. If the backup cannot be written, nothing is deleted. To bring something back:

```bash
ibl backups
ibl restore 20261222-163712-tag-3f9a
```

A restored item gets a new id. Reviews and lists come back as drafts, and a restored tag is not put back on your games. Edits are not backed up, only deletes.

## Settings

These environment variables are optional. Put them in the `env` part of your MCP settings, or set them in your shell.

| Variable | What it does |
| --- | --- |
| `IB_TOOLSETS` | Offers only some groups of tools, for example `catalog,collection,wishlist`. The groups are `catalog`, `collection`, `reviews`, `play_records`, `playthroughs`, `tags`, `wishlist`, `lists`, `playtime`, `stats` and `delete`. |
| `IB_READ_ONLY` | `1` leaves out every tool that changes something. |
| `IB_LOGIN_ON_DEMAND` | `off` never opens a sign-in window. Use it for unattended runs. |
| `IB_CONFIG_DIR` | Another folder for settings and backups. |
| `IB_USERNAME`, `IB_PASSWORD` | Read only by `ibl login --from-env`, from the environment or a `.env` file in the current folder. |

## Limits

- It cannot change your profile, account settings, friends or feed.
- It calls only the API addresses on its own list, and only on infinitebacklog.net.
- It does not get past a captcha or a second sign-in step. If the site asks for one, `ibl login` stops and says so.
- A submitted playtime cannot be deleted, only replaced.
- The site posts some changes to the public feed on your profile, such as a game added to your wishlist. Deleting the item does not remove the post.
- It is used and tested on Windows. macOS and Linux should work, except for the sign-in window; reports are welcome.

## Working on the code

In a clone of this repository:

```bash
pip install -e .
python -m unittest discover -s tests
```

The tests use a made-up site, so they need no account and send nothing to Infinite Backlog.

## More

- [CHANGELOG.md](CHANGELOG.md) has the changes in each release, with old and new tool names for 3.0.
- [docs/api-v2.md](docs/api-v2.md) describes the API calls. Start there if the site changes.
- [AGENTS.md](AGENTS.md) has notes for assistants.

## License

MIT. See [LICENSE](LICENSE).

<img src="https://hits.sh/github.com/abdullahhasan42/infinitebacklog-mcp.svg" width="1" height="1" alt="" />
