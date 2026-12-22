# Changelog

## 3.0.0 (2026-12-22)

You sign in once, no browser is needed, and everything also works from the terminal.

This release renames most tools. If you have prompts or scripts that use the old names, see the table below.

### Added

- `ibl`, a command for the terminal. It does everything the server does, with `--json` for scripts.
- `ibl login` keeps you signed in between restarts. The token is kept in the system keyring, and the password is not saved anywhere.
- On Windows, a sign-in window opens when an assistant needs your account and you are not signed in.
- Deleting, publishing and sending playtimes ask you first. `ibl settings` changes which of them do.
- Everything you delete is backed up first. `ibl backups` lists the backups and `ibl restore` brings an item back.
- `IB_READ_ONLY` and `IB_TOOLSETS` limit the tools an assistant gets.
- `ibl doctor` checks the setup.

### Changed

- 50 tools became 31, and their descriptions take about a third less of an assistant's context.
- Replies are shorter. `detail=full` returns every field, and long results have pages.
- Failures are marked as errors and say what to do next.
- `delete_item` replaces the separate delete tools. A play record row and a whole category are separate kinds, because leaving out the row number used to delete the category.

### Fixed

- A failed lookup was read as "nothing there", which could add a second copy, rating or review.
- Editing a published review without `publish=true` made it a draft again and dropped its images.
- Editing a play session without a status set it to "playing" and cleared its DLC, season and stream.
- `submit_playtime` sent 0 for the figure you left out.
- Adding a game could create a second copy on the same platform.
- An unknown status was saved as "unplayed".
- Two programs saving at the same moment could overwrite each other.
- Large replies were cut in the middle.

### Removed

- The browser sign-in modes and Playwright. If you used one, you can remove the `.playwright` folder.
- `IB_BROWSER`, `IB_BROWSER_PATH`, `IB_CDP_URL`, `IB_HEADLESS`, `IB_VIEWPORT_WIDTH`, `IB_VIEWPORT_HEIGHT` and `IB_CHROMIUM_NO_SANDBOX`.
- Reading `.env` when the server starts. Only `ibl login --from-env` reads it now.

### Old and new tool names

| 2.1.0 | 3.0.0 |
| --- | --- |
| `choose_browser`, `open_site`, `current_url`, `close_browser` | removed |
| `login` | `ibl login` in a terminal; `auth_status` shows the state |
| `get_game_stats`, `list_related_content` | `get_game` with `include` |
| `list_collection_game_options` | `get_copies` |
| `list_collection_content_menus` | `get_copies` with `include=content` |
| `add_game_to_collection`, `add_game_platform_copy` | `add_copy` |
| `add_game_content` | `add_copy_content` |
| `set_game_rating` | `set_rating` |
| `add_game_review` | `save_review` |
| `copy_play_records`, `share_play_records` | `link_play_records` |
| `set_playthrough` | `save_playthrough` |
| `add_play_session` | `log_session` |
| `list_custom_tags` | `list_tags` |
| `set_game_tags` | `set_tags` |
| `add_to_wishlist` | `save_wishlist_item` |
| `list_my_lists`, `get_list` | `get_lists` |
| `create_list`, `update_list` | `save_list` |
| `delete_game_copy`, `remove_game_content`, `delete_game_review`, `remove_play_record`, `remove_playthrough`, `remove_play_session`, `delete_custom_tag`, `remove_from_wishlist`, `delete_list`, and `clear` in `set_game_rating` | `delete_item` |

These keep their names: `search_games`, `get_game`, `list_achievements`, `list_collection`, `set_game_progress`, `set_game_details`, `set_game_acquisition`, `list_play_records`, `set_play_record_category`, `set_play_record`, `list_playthroughs`, `get_play_journal`, `list_wishlist`, `list_playtime_contributions`, `submit_playtime` and `get_user_stats`.

Some arguments changed too. Numbers and yes or no values are real numbers and booleans, several names go in a list, `clear_fields` is `clear`, and `confirm=true` is gone.

## 2.1.0 (2026-11-12)

### Added

- HTTP sign-in mode (`http`). No browser is needed. The server signs in with `IB_USERNAME` and `IB_PASSWORD` from `.env` through Infinite Backlog's own login form over HTTPS (authorization code with PKCE). It solves no captchas. If the login asks for one, it stops with `browser_sign_in_required`; use a browser mode then.

### Removed

- The eight page tools: `get_page_text`, `get_page_html`, `get_links`, `screenshot`, `click`, `fill`, `evaluate_js` and `run_browser_use_task`. The code is kept in the git tag `v2.0.0-with-dom-tools`.
- The optional browser-use `[agent]` extra, the `IB_ALLOW_EVAL_JS` setting and the LLM API key variables.

Total: 50 tools.

### Changed

- API only. Every tool reads and writes through Infinite Backlog's JSON API. A browser is only used, if you pick a browser mode, as the place where you sign in and the short-lived token comes from.
- Network hiccups are retried once for repeatable calls (reads, full updates, deletes) and reported as `network_error` instead of crashing the server. Creates are never resent, so nothing is added twice.
- Oversized replies stay valid JSON.

## 2.0.0 (2026-11-12)

Rebuilt for Infinite Backlog v2.1.0.

### Changed

- Tools call the site's own JSON API from inside a signed-in browser tab instead of scraping pages.
- Every call is checked against an allowlist before it runs.
- Nothing opens a browser until you pick one, through the MCP prompt or `choose_browser`.
- Each launched browser uses its own private profile.
- Browser detection is generic: Chromium-based browsers are found by their resource files, with no brand names.
- The browser window stays visible, because the site renders blank in headless mode.

### Added

- Wishlist.
- Custom lists. Lists stay drafts unless `publish=true`.
- Playtime contributions (`submit_playtime`, needs `confirm=true`). There is no delete; submitting again replaces your figures.
- Playthroughs and play sessions.
- Play records with five category types (`keyValue`, `checkbox`, `progress`, `table`, `text`), and copying or sharing them between copies of a game.
- Custom tags.
- Achievement lists.
- Game and profile stats.
- Collection details: ownership, region, edition and lending.
- `choose_browser`.

Total: 58 tools.

### Removed

- The v1 page scraping.
- The browser-specific relaunch and debug-port bridge code.

### Security

- HTML passed to reviews and play records is checked and escaped if unsafe.
- Delete actions need `confirm=true`.
- No paths, process lists or tokens are reported.

## 1.x

The original page-scraping version for Infinite Backlog v1.
