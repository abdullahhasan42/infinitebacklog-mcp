# Notes for assistants

This is for assistants that call the `infinitebacklog` tools or run `ibl`. People installing the project should read [README.md](README.md). Never commit tokens, passwords, API keys or `.env`.

## How it works

- `src/infinitebacklog_mcp/ops/` holds every operation once. `registry.py` turns each into an MCP tool and an `ibl` command with the same arguments and the same reply.
- Everything goes through the site's JSON API. There is no browser and no page reading. If no tool covers a task, say so.
- Only the addresses in `security.API_RULES` can be called. Profile, settings, feed and friends are not among them.
- API shapes are in [docs/api-v2.md](docs/api-v2.md).

## Sign-in

- `not_logged_in`: ask the person to run `ibl login` in a terminal.
- `login_pending`: a sign-in window is open on their screen. Ask them to sign in there, then call the tool again.
- Never ask for a password, a code or a token in chat, and never run `ibl login --from-env` unless they asked for it.

## Picking a tool

| Goal | Tool |
| --- | --- |
| Find a game and its slug | `search_games` |
| Facts about a game, community stats, DLC and editions | `get_game` with `include` |
| Achievements and trophies | `list_achievements` |
| The whole collection, or part of it | `list_collection` |
| Everything about the copies of one game | `get_copies` |
| Add a game, or another platform | `add_copy` |
| Status, completion, progress, playtime, notes, finish date | `set_game_progress` |
| Platform, ownership, region, edition, lending | `set_game_details` |
| Where a copy came from, its price and condition | `set_game_acquisition` |
| Attach DLC and packs | `get_copies` with `include=content`, then `add_copy_content` |
| Rating, review | `set_rating`, `save_review` |
| Notes and checklists on a copy | `list_play_records`, `set_play_record_category`, `set_play_record` |
| The same play records on two copies | `link_play_records` |
| Playthroughs and sessions | `list_playthroughs`, `save_playthrough`, `log_session`, `get_play_journal` |
| Tags | `list_tags`, `set_tags` |
| Wishlist | `list_wishlist`, `save_wishlist_item` |
| Custom lists | `get_lists`, `save_list` |
| Public playtime figures | `list_playtime_contributions`, `submit_playtime` |
| Yearly and profile stats | `get_user_stats` |
| Delete anything | `delete_item` |

## How the data fits together

- Games that share a title get a suffix: Hades from 1995 is `hades`, Hades from 2020 is `hades--1`.
- Progress, details, purchase, DLC, tags, play records and playthroughs belong to one copy. With several copies, a tool answers `collection_id_required` and lists them. Pick from context, or ask.
- A rating and a review belong to the game.
- DLC and packs are attached to the parent copy. Never add them with `add_copy`. Skins and cosmetic items are usually packs, so look through all related content before you say something does not exist.
- An edition is a detail of a copy (`set_game_details` with `edition_slug`), not a game of its own.
- Prices are normal amounts, such as 9.99.
- Achievements come from linked store accounts and are read-only. To track some by hand, make a `checkbox` play records category.
- `feature_locked` means the account cannot do this, usually because it needs supporter status. Say so and do not retry.

## Rules

- Change only what was asked. What you leave out keeps its value, so do not fill in fields to be safe.
- Reviews and lists stay drafts unless the person says to publish.
- Deletes, publishing and playtimes ask the person first. If a tool returns `approval_needed`, show them the preview and pass `confirm` only after they agree. `not_approved` means no: do not try again.
- With `ibl`, use `--yes` only when the person has agreed to that exact change. Do not change `ibl settings` for them.
- After a delete, tell them the restore command from the reply.
- Playtimes are public and cannot be deleted. Never submit one unasked.
- Replies are short. Ask for `detail=full` only when you need a field that is missing, and use `next_offset` for the next page.
