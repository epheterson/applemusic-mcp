# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.26.0] - 2026-12-29

The playlist list now returns descriptions. Thanks to [@patrickduganbrain](https://github.com/patrickduganbrain) for the suggestion.

### Added

- **Playlist descriptions:** `playlist(action="list")` includes each one on every platform, whole in JSON and CSV. Text shows a one-line preview, or all of it with `full=True` ([#130](https://github.com/epheterson/applemusic-mcp/issues/130)).

## [0.25.1] - 2026-12-26

Fixes for controlling the Music app on macOS. Thanks to [@parkjbdev](https://github.com/parkjbdev) for [#128](https://github.com/epheterson/applemusic-mcp/pull/128).

### Fixed

- **Switching apps while Music is being controlled** no longer sends the clicks and keystrokes to the app you switched to. Each step brings Music back once; if another app is still in front, it stops and says so.
- **Playing a link while another song plays** no longer reports success without playing it. The other song is paused, and resumes if the link can't be played. If the web player takes over, Music stays paused so the two don't overlap.
- **Permission messages** name the setting your macOS shows. Apple renamed Accessibility to Device Control and Data Access in macOS 27, and to System & App Protection Override in 27.3. A refused Automation permission is no longer reported as Accessibility.
- **`playback(action="settings")`** shows the real volume, shuffle, repeat and player state. It always said volume 0 and shuffle off ([#128](https://github.com/epheterson/applemusic-mcp/pull/128)).

## [0.25.0] - 2026-12-23

Adding songs to a playlist is now one piece of code instead of four, so every way of adding follows the same rules and `dry_run` runs the same steps, stopped before anything is written. (By name on macOS the Music app still picks the song, so a preview can differ there.) Thanks to [@brzzdev](https://github.com/brzzdev), whose reports, fixes and tests this is built from.

### Fixed

- **The song you asked for:** an ID adds that exact version ([#95](https://github.com/epheterson/applemusic-mcp/issues/95)), `album` picks the version ([#113](https://github.com/epheterson/applemusic-mcp/issues/113)), and `auto_add` won't take another artist's song ([#119](https://github.com/epheterson/applemusic-mcp/issues/119)).
- **Duplicates** are compared by artist too, and a song listed twice is added once ([#105](https://github.com/epheterson/applemusic-mcp/issues/105), [#115](https://github.com/epheterson/applemusic-mcp/issues/115)).
- **Songs Apple drops** are reported instead of counted as added, and one it only lists late isn't called dropped ([#103](https://github.com/epheterson/applemusic-mcp/issues/103), [#118](https://github.com/epheterson/applemusic-mcp/issues/118)).
- **A failed search** says so instead of "not found" ([#114](https://github.com/epheterson/applemusic-mcp/issues/114)).
- **Removing by ID:** `playlist(action="remove")` takes a library ID off macOS, and a `p.` playlist ID on macOS.
- **Names listed beside an ID** are added too ([#108](https://github.com/epheterson/applemusic-mcp/issues/108)).
- **`dry_run`** previews library IDs ([#120](https://github.com/epheterson/applemusic-mcp/issues/120)).
- **Swapping a song** finds the old one before adding, so it can't remove the song it just added, and changes nothing if the old one isn't there or is unclear.

### Changed

- **Another version of a song** you already have in the playlist is now added when you give its ID, instead of being skipped as a duplicate. The result names both and how to remove one. By name it's still skipped.
- **Clean and explicit versions** that look the same in the Music app can't be told apart by ID there, so that add is refused; use the name instead.

## [0.24.2] - 2026-12-22

Adding songs by ID no longer touches your library unless you allow it. Thanks to [@brzzdev](https://github.com/brzzdev) for finding these and for [#99](https://github.com/epheterson/applemusic-mcp/pull/99), [#100](https://github.com/epheterson/applemusic-mcp/pull/100), [#101](https://github.com/epheterson/applemusic-mcp/pull/101) and [#107](https://github.com/epheterson/applemusic-mcp/pull/107).

### Changed

- **Adding by ID or album follows `auto_add`** ([#94](https://github.com/epheterson/applemusic-mcp/issues/94)). It's off by default, so songs you don't own are now skipped. Import scripts need `auto_add=True`.

### Fixed

- **Library adds are reported** in the output and audit log when adding by ID or name, even if the playlist add then fails ([#97](https://github.com/epheterson/applemusic-mcp/issues/97)).
- **A rate limit stops the batch** instead of retrying Apple for every song left.
- **A sign-in token pasted with a space or line break** now works, and no longer appears in full in error messages ([#107](https://github.com/epheterson/applemusic-mcp/pull/107)).
- **Swapping a song** keeps the old one unless the new one is confirmed.
- **Adding by playlist ID on macOS** stops when it can't check for duplicates, instead of adding anyway ([#96](https://github.com/epheterson/applemusic-mcp/issues/96)).
- **Older songs work by ID.** IDs with 7 or 8 digits were searched for as titles.
- **Adding by ID on macOS waits for Apple's sync** (about 30 seconds at most), keeps your order, and uses the version you picked ([#95](https://github.com/epheterson/applemusic-mcp/issues/95), in part). If your copy has an edited title or album, it says which one it used.
- **Adding to a Music app playlist** skips a song when its duplicate check fails, instead of adding it anyway.
- **A same-named song by another artist** is no longer called an exact match, and adding to your library by name won't take it.
- **Playing a song** says so only once Music has switched to it, and a failed queue call explains how to use the Music app instead.
- **Music on macOS 27:** searching in the app, playing one song from an album page, and shuffling an album work with its new layout.
- **The default test run** no longer deletes test-named playlists from your Music library; live runs (`TEST_API`, `TEST_UI`) still clean them up ([#98](https://github.com/epheterson/applemusic-mcp/issues/98)).

## [0.24.1] - 2026-12-10

You can favorite an artist, the red star in Music's All Artists. Thanks to [@patrickduganbrain](https://github.com/patrickduganbrain) for [#92](https://github.com/epheterson/applemusic-mcp/issues/92).

### Added

| What | How |
|---|---|
| Favorite an artist | `library(action="rate", rate_action="love", artist="Radiohead")`; `clear` removes it, `get` says which. Needs `applemusic-mcp login` |
| Favorite status in artist details | Shows `Favorite: Yes/No` when signed in |

## [0.24.0] - 2026-12-09

Nested folders work, adds by ID work with just the web sign-in, and names in every script match properly. Thanks to [@brzzdev](https://github.com/brzzdev) for [#89](https://github.com/epheterson/applemusic-mcp/pull/89) and [#90](https://github.com/epheterson/applemusic-mcp/pull/90), and to [@zongwei-tang](https://github.com/zongwei-tang), whose fork three of these fixes come from.

### Added

| What | How |
|---|---|
| Folders by ID (macOS) | `folder` takes a folder's persistent ID, like playlists do |
| Full folder tree | `playlist(action="tree")` shows every level |
| "Title artist" library search | `Idol YOASOBI` finds the song |
| Playlist links from your library | A link to a playlist you already have plays it from your library |
| Sort a playlist | `playlist(action="sort", sort_by="artist")` makes a sorted copy; `tracks` with `sort_by` shows it sorted without writing; `in_place=True` reorders the original after a backup ([how and why](https://github.com/epheterson/applemusic-mcp#good-to-know)) |

### Fixed

- **Nested folder paths** (`A/B/C`) resolve on macOS and no longer leave empty folders at the top level ([#87](https://github.com/epheterson/applemusic-mcp/issues/87)).
- **Adding by track ID or album** works with only `applemusic-mcp login` ([#88](https://github.com/epheterson/applemusic-mcp/issues/88)).
- **Chinese, Japanese, Korean and Cyrillic names** no longer all match each other.
- **Removing one copy of a repeated song** over the web API keeps the other copies.
- **Moving a playlist out of a folder** no longer deletes it when Music.app refuses a song partway through.
- **Two playlists with the same name** are refused with their IDs on macOS, and when adding or sorting over the web API, not guessed.
- **Moving a folder into a folder** is refused instead of reporting a move that didn't happen.
- **Copying a playlist** no longer skips up to 500 tracks after a song Music.app refuses.

## [0.23.0] - 2026-12-06

Apple Music Replay for every year, playlists you can pick by ID, and a `status` that shows the macOS permissions. Replay started with [@besthunterhj](https://github.com/besthunterhj) ([#84](https://github.com/epheterson/applemusic-mcp/pull/84)).

### Added

| What | How |
|---|---|
| Apple Music Replay | `library(action="replay")`: top songs, albums and artists for any year or all-time, with play counts when signed in |
| Replay playlists | `year="list"` shows each with its link; `replay_action="add"` adds them, then they play and move like your other playlists |
| Pick a playlist by ID (macOS) | Pass the ID `playlist list` shows; a same-name refusal lists each one's ID |
| macOS permissions in `status` | Each permission the level needs, what it's used for, and the fix |

- **Without the sign-in**, Replay reads the Replay playlists you added in Music.app (top songs, in rank order).
- **Copying to a name already in use** warns and gives the new playlist's ID.

### Fixed

- **macOS:** the playlist list includes Apple Music playlists you added, such as Replay.
- **macOS:** checking whether Music is running no longer asks to control System Events.
- **macOS:** a copy that stops on a refused track no longer copies tracks twice.
- **Web API:** adds say the song is in your library and the playlist, not that it was newly added.
- **`login`:** the Chrome hint gives the `uvx --with` form for uvx users.

## [0.22.1] - 2026-11-07

`playlist copy` on macOS is fast and exact, library songs add over the web API again, and `login` waits for you to sign in.

### Fixed

| What | Before | Now |
|---|---|---|
| Copying 972 tracks | 6.4 minutes | 2 seconds |
| Copying 12,466 tracks | Over an hour | 13 seconds |
| Tracks in the copy | Looked up again by title and artist, sometimes a different song | The source's own tracks, in order |
| Copy to a name that already exists | Tracks could go into the older playlist | Tracks go into the new one |

- **macOS:** the copy result counts tracks that didn't copy and names up to five that Music.app refused.
- **Web API:** `playlist add`, its preview and `library remove` said songs in your library weren't there.
- **Web API:** adding a library song said it wasn't stored when it was.
- **macOS:** an exact Music.app name now beats a loose web-API match, so "Music" no longer picks "New Music".
- **macOS:** delete, rename, move and remove-track refuse built-in playlists like "Music", which is your whole library.
- **macOS:** moving a playlist into a folder follows the same name rule as delete and rename.

### Changed

- **`login` on macOS waits for you to sign in** instead of printing the steps and quitting.

## [0.22.0] - 2026-11-06

Long playlists and big libraries are no longer silently cut off. Fixes from [@melodysium](https://github.com/melodysium) ([#78](https://github.com/epheterson/applemusic-mcp/pull/78), [#79](https://github.com/epheterson/applemusic-mcp/pull/79)).

### Fixed

| What | Before | Now |
|---|---|---|
| `playlist tracks` on a long playlist (macOS) | Stopped at 500 tracks, said the playlist had 500, `offset` couldn't go further | Real total (`1-500 of 2253 tracks`), `offset` pages to the end, a note says how to get the rest |
| `playlist list` with many playlists | Text output stopped at 200 with no notice | Every playlist, with `limit`/`offset` paging |
| Other text listings over 200 items (albums, artists) | Stopped at 200 with no notice | Every item |
| `playlist copy` | Copied only the first 500 tracks | Copies every track, and fails if the playlist changes mid-read |
| `playlist delete` audit log | Logged at most 500 tracks | Logs the real count |
| `filter` on `playlist tracks` (macOS) | Searched only the first 500 tracks | Searches the whole playlist |

- A track titled `total: …` can't hide itself from a listing or a copy.
- A filtered `playlist tracks` read fails if the playlist changes mid-read, rather than reporting a short count as complete.
- Reading a big page or a whole playlist goes 500 tracks per Music.app call, so it stays under the AppleScript timeout.
- **Windows/Linux `add` and `remove`:** if Apple throttled a later page while reading a playlist, the read returned only the earlier pages as if they were the whole playlist. `add` could then report tracks that did land as dropped and miss duplicates, and `remove` could say a track wasn't there. Now a failed read is reported as one: `add` stops instead of skipping its duplicate check (pass `allow_duplicates=True` to add anyway), and `remove` says it couldn't read the playlist.

### Changed

- **`playlist` now defaults to `limit=500`, on every OS.** `limit=0` means every track or playlist. macOS already returned 500 tracks by default; on Windows and Linux a call with no `limit` used to return the whole playlist. In text output the header and a closing note show when there's more. JSON and CSV hold just the page.
- **`export` follows `limit`.** Pass `limit=0` to export a whole playlist.

## [0.21.0] - 2026-10-22

Choose what the server can reach. You set this in the MCP client config, and the assistant can't change it. **Leave `--level` off and nothing changes from 0.20.3.**

### Added

**Permission levels**: `applemusic-mcp serve --level <level>`

| Level | Reaches |
|---|---|
| `music` | Music.app only. No network, no browser. |
| `api` | + Apple's music APIs |
| `web` | + the Safari and Chrome web players (Up Next queue) |
| `full` | Everything (same as no `--level`) |

- **`--allow-ui`** turns on Accessibility clicks at any level. Those clicks are what play catalog songs without signing in and nudge iCloud sync.
- **Tools the level can't use are hidden** from the assistant entirely.
- **The assistant can't raise the level.** A `mode` above the level is refused, and one saved earlier is ignored. Every refusal says where to change the level.
- **Backstops:** at `music`, every network request is refused. Without `--allow-ui`, no UI script or synthetic click runs.
- **`config info` and `applemusic-mcp status` show the level.** `python -m applemusic_mcp serve --level …` respects it too.

### Changed

- **The README now leads with the levels and the feature table**, and its setup snippets start new installs at `--level music`. Sign-in, configuration and usage patterns moved to [`docs/`](https://github.com/epheterson/applemusic-mcp/tree/main/docs), and the README is half as long.
- **The live-environment check catches an expired sign-in** before the release gate runs.

## [0.20.3] - 2026-10-07

### Security

- **The web player was reused on any page whose URL merely contained `music.apple.com`.** Before running player commands, the browser engine checked whether the current page was already the Apple Music web player with a substring test, so a page like `evil.tld/?next=music.apple.com` would have had player scripts run in it instead of being navigated back to Apple Music. It now compares the parsed hostname, the same check `play_url` and `reveal_url` already used. Found by CodeQL. (#67)

### Internal

- **Lockfile refreshed**, clearing all 31 open Dependabot alerts (cryptography, mcp, starlette, python-multipart, anyio and others; urllib3 and PyJWT in #64 and #65). The lockfile pins the dev and CI environments only, so this doesn't change what a `pip install` resolves: the declared ranges already allowed every fixed version. It stays on mcp 1.x; mcp 2.x keeps its own CI job.

## [0.20.2] - 2026-10-06

### Fixed

- **Listing playlists timed out on large libraries.** `playlist(action="list")` read five properties per playlist, each as its own Apple Event, so a 738-playlist library ran past the 30-second AppleScript deadline and the call could only report a timeout. All playlist properties are now read in one event; only the track count, which isn't a playlist property, is still read per playlist. 738 playlists: timed out → 12.5s. If one playlist can't give up a property (a cloud playlist mid-sync), the old per-playlist read is the fallback. Contributed by [@JacopKane](https://github.com/JacopKane) in #62.
- **Playlist operations by name paid for the full listing too.** When a name wasn't found through the API, resolving it read every playlist with its track count just to compare names, so add, remove, copy and rename by name hit the same timeout on large libraries. Resolution now reads names only, in one Apple Event.

### Security

- **Every GitHub Action is pinned to a full commit SHA**, first-party ones included, and each workflow's token defaults to read-only with write access granted per job. Checkouts no longer keep the token in the git config.
- **Releases carry a build-provenance attestation** for the sdist and wheel (`gh attestation verify <file> --repo epheterson/applemusic-mcp`) and an SPDX SBOM as a workflow artifact.
- **CodeQL** (Python and Actions) and **OpenSSF Scorecard** now run on `main` and weekly. Dependabot is configured for security updates only.

## [0.20.1] - 2026-08-27

### Fixed

- **Playing an album or playlist from its page did nothing on macOS 26.** Music 26 rebuilt the header, and which activation works inverted: `AXPress` drives the new controls while a synthetic mouse click no-ops, where on Music 1.5 it is the other way round. Only the 1.5 answer was implemented, so album playback silently failed on macOS 26. Both activations are now tried and the result is decided by observation rather than by either call's return value — a playback fingerprint (player state plus current track) taken before and after, requiring an observed change. Whichever worked is remembered so the usual case costs one attempt.
- **"Playback started" could be reported when nothing had happened.** The check was "is Music playing?", which is true whenever Music was already playing something, so an activation that did nothing at all looked successful. It now requires what is playing to have *changed*.
- **The Play/Shuffle button is found by searching the accessibility tree** for a button with that name, instead of two hardcoded paths that a future re-nesting would break — macOS 26 already wrapped the album header in a new container. The known paths remain as a fallback.

### Internal

- `st` is reserved in AppleScript as an ordinal suffix ("1st"), so `set st to player state` is a syntax error. It parsed on Music 26 and failed on Music 1.5, where the unreadable value made every activation look like a no-op. A failed read now returns empty rather than a placeholder that compares equal to itself.

## [0.20.0] - 2026-08-22

Security release. Reported privately by [@jaminben](https://github.com/jaminben) in GHSA-82fm-fh3q-54fj, with fixes and reproduction detail supplied alongside the report.

### Security

- **An Apple Music URL was validated by prefix, so a lookalike host reached `open`.** `startswith("https://music.apple.com")` accepts `https://music.apple.com.attacker.tld/…` and `https://music.apple.com@attacker.tld/…`, whose real host is the attacker's, and the `music://` branch accepted any host at all. The value is passed to `open`. Since track titles, album names and playlist descriptions are text an attacker can influence and that reaches the model, a URL-open primitive is an outbound channel rather than merely a bad link. Both schemes are now validated on the parsed **hostname**, matching what the Chrome and Safari engines already did, and both URLs are rebuilt from the validated remainder so the host that was checked is the host that is opened. The host must also be a syntactically valid hostname: a backslash is not an authority delimiter to Python's `urlparse` but browsers normalise it to `/`, so `https://evil.tld\.music.apple.com/x` would otherwise parse with a host that passes a suffix test and resolve to `evil.tld` once opened. A malformed URL now returns an error rather than raising.
- **The `exports://` containment check could not have stopped a traversal.** `Path.is_relative_to` is lexical, so `cache_dir/"../../.ssh/id_rsa"` satisfied it while resolving outside the cache, and the check ran after the file was already opened. Not exploitable as shipped — the MCP SDK binds `{filename}` to a single path segment — but that is a control this server does not own. The path is now rejected if absolute or containing `..`, resolved, and confirmed inside the cache before any filesystem access.

### Fixed

- **Destructive operations acted on a substring match and could hit the wrong item.** `library(action="remove", track="Love")` deleted whichever of 376 matching tracks sorted first; `playlist(action="delete", name="Alice")` could destroy a 467-track playlist called "Alice & Bob". All five destructive native paths — library removal, playlist delete, playlist rename, removing a track from a playlist, and `move_to_root` — now enumerate first: an exact case-insensitive match wins, a single partial match is accepted, and anything else is refused with the candidates named. This is the behaviour the API rail already had; the native rail, which is the default on macOS, never got it.

  Two of the five were found by auditing for the same shape rather than in the report: removing a track from a playlist was ambiguous *twice over* (the playlist resolved by partial match **and** the track by first-substring-match, so it could remove the wrong track from the wrong playlist — the two cases are now reported distinctly), and `move_to_root` is a delete-and-recreate rather than a move, so a partial match there destroyed a playlist and changed its persistent ID.
- **`clean_only` lost its signal in CSV and exported JSON.** The verification note is suppressed for structured formats on the grounds that each row carries `explicit` — true for inline JSON, but the CSV field list and the JSON export writer both omitted the key, so `format="csv"` returned a list that read as vetted while containing tracks that were never checked. Both now carry it.
- **A refused rollback claimed the cleanup had happened.** When creating a playlist inside a folder fails at the move step, the orphan is deleted — but that delete can now legitimately refuse (duplicate names), and its result was discarded while the message still said "Playlist was removed." It now reports what actually happened.
- **Disambiguating a broad term could time out instead of refusing.** The exact-title check read `name of` per match, one Apple Event each: 8478 matches took ~10s, so a broad term hit the 30s `osascript` deadline and reported a timeout rather than the candidate list — failing in exactly the high-ambiguity case the guard exists for. It is now a single query: **10.3s → 0.6s**.
- **`SECURITY.md` described a control that does not exist.** It instructed setting a `secure_storage` preference to use the OS keychain; there is no such preference (storage is chosen by platform, and `config(set-pref)` rejects the key), so a reader following it believed they had hardened token storage and had not. The browser-argument claim is also narrowed to the engine it actually describes.

## [0.19.1] - 2026-08-20

### Fixed

- **`clean_only` still reported unchecked tracks as "verified clean" on every API-sourced path** — Windows, Linux, and `api` engine mode, where the library API is the only source. `/me/library/songs` does not return `contentRating` at all, and the extractor read absent as "not explicit", so a request for clean content came back confidently clean having verified nothing. Library objects now report `Unknown` when the field is absent; catalog objects keep the (correct) reading that absent means clean, discriminated on the object's `type`. Audited against an independent catalog lookup on both the native and API paths: zero tracks reported clean that are actually explicit.
- **An unverified rating could be written to the cache and become permanent.** The extractor cached whatever it had inferred, including the false "not explicit" above, and the cache is consulted as authoritative and refuses to overwrite an existing entry. Only an established `Yes`/`No` is cached now.

### Changed

- **Ratings are resolved in one batch request by catalog id** instead of one fuzzy search per track. Matching is exact — no name comparison is involved — and only tracks with no catalog id (user-uploaded songs that are not in the catalog) fall back to searching, which is also why those are the ones reported unverified. A 25-track `clean_only` browse went from 9.7s and 20 searches to 3.9s and 3.

## [0.19.0] - 2026-08-20

### Fixed

- **`clean_only` could report success while letting explicit tracks through.** The filter kept everything whose rating was not literally `"Yes"`, and any track whose rating was not already cached was set to `"Unknown"` — so on a cold cache it removed almost nothing while appearing to work. Ratings that are not already known are now resolved against the catalog before filtering, confirmed-explicit tracks are removed, and anything that still could not be verified is kept with its `Unknown` rating and **named in the output** rather than passing silently as clean.
- **Music.app's `explicit` property was read as authoritative and defaulted to "not explicit".** The scripts fell back to `false` when the property could not be read, and the parser mapped anything that was not `true` to `"No"`, so "could not tell" became "this is clean". Music.app leaves the property unset on many cloud tracks: on a real 463-track playlist it reported **zero** explicit tracks where the catalog reported **eight**. It now reports `Unknown` and defers to the catalog.

### Changed

- **Where clean content is requested, the result says what was actually verified.** A `clean_only` request reports how many tracks were verified clean, how many were removed as explicit, and how many could not be checked — **naming the unverified ones**, since a count alone does not tell you which tracks they are. Verification is capped per call so a large result set cannot exhaust the shared web-sign-in rate limit; when the cap is reached, the output says so. `format="json"` and `format="csv"` stay pure: they carry each track's `explicit` field instead of a prose note.
- **A rating is only accepted when the catalog match agrees on artist as well as title.** Matching on title alone is how #50 queued an unrelated song; here a wrong match would not merely return the wrong track, it would label an explicit one clean. A track with no artist is reported unverified rather than matched on title.
- **A cached "Unknown" no longer disables verification permanently.** "Unknown" is a cached failure, not an answer, but it is truthy and the cache refuses to overwrite an existing entry — so one failed lookup would have made a track unverifiable forever.
- `SKILL.md` documents that Music.app's `explicit` property is unreliable and must not be used for filtering.

## [0.18.5] - 2026-08-17

No runtime code changed in this release.

### Fixed

- **The MCP registry entry described the wrong install command.** `server.json` carried `serve` in `runtimeArguments`, which the schema defines as arguments to the *runtime* (`uvx`) and places before the package name, so a client consuming the entry built `uvx serve applemusic-mcp` and tried to resolve a PyPI package called `serve`. Arguments for the package's own binary are `packageArguments`. This could only affect anyone once the entry was first published, which happened on 0.18.4.

### Changed

- **Releases now publish to the official [MCP registry](https://registry.modelcontextprotocol.io) automatically**, after PyPI, authenticating with GitHub OIDC rather than a stored token. The entry previously had to be published by hand, which is why it went unlisted for so long, and nothing would have kept it current: every version bump would have left it stale at the previous release.

## [0.18.4] - 2026-08-15

### Fixed

- **Listing playlist tracks was ~10x slower than it should be, and always reported genre and year as empty.** The bulk fast path read each property off an intermediate `set allTracks to tracks of targetPlaylist`. That materializes a plain AppleScript list, and a property of a plain list does not distribute, so Music answers -1728 and names every track of the playlist in the error message. The fast path therefore failed on *every* call, and every listing was quietly served by the per-track fallback, which skips genre and year for speed. Reading the range off the playlist itself (`name of tracks 1 thru N of targetPlaylist`) restores it, keeping the bound-before-fetch from [#53](https://github.com/epheterson/applemusic-mcp/pull/53) by [@nkcmr](https://github.com/nkcmr), which found the unbounded property read. On a 12,457-track playlist at the default limit of 500: **7.3s to 1.2s, with genre and year populated** (a track with no year still reads as empty rather than as year 0).
- **A slow playlist read failed instead of falling back.** The per-track retry was gated on the error text containing `Can` and `get`, which no timeout carries and which is English-only, so a playlist slow enough to hit the 30s `osascript` deadline gave up rather than retrying on the path that would have served it. The gate now classifies the failure (`classify_error`) and retries only logic-level ones; an environmental failure is reported once instead of being retried on a path that sends ~7x more Apple Events and fails again.

### Changed

- **`limit` is validated and clamped before it reaches AppleScript.** It was interpolated into the script as-is, where a bound below 1 is an error rather than an empty result, and a negative bound counts back from the *end* of the playlist. A `limit` below 1 now yields an empty list, and a non-numeric `limit` is rejected with a message instead of reaching `osascript`.
- `SKILL.md` documents the bounded playlist-track read, including the plain-list trap and the single-element `as list` coercion.

## [0.18.3] - 2026-08-05

### Fixed

- **Queueing a track by name could queue an unrelated song.** `queue(action=
  "play_next"/"play_last"/"jump"/"set")` resolved a name by taking the first row of a
  catalog search without checking that it corresponded to the query. Apple's search
  returns loosely-related rows first — `"Yesterday"` matched "Renaissance Fair (Single
  Version)" by The Byrds. Resolution now requires the title to correspond and honours
  an artist hint, and resolves to nothing rather than queueing a track that was not
  asked for.
- **A rate-limited queue lookup reported "not found in catalog".** A 429 empties the
  search results, so the throttle read as a missing track. It now names the rate limit.
- **`serverInfo.version` reported the wrong version.** On `mcp` 1.x it reported the mcp
  library's own version, so a client displayed "Apple Music 1.25.0"; on 2.x it was
  blank. It now reports this package's version where the runtime accepts one.

### Changed

- **`mcp` 2.x is now supported alongside 1.x.** The requirement is `mcp>=1.0.0,<3`.
  The MCP interface is unchanged: same tools, same annotations on the wire, no client
  or configuration change needed.

## [0.18.2] - 2026-07-28

### Fixed

- **Fresh installs were broken by `mcp` 2.0.0.** The dependency was declared as
  `mcp>=1.0.0` with no upper bound. `mcp` 2.0.0 (published 2026-07-28) moved
  `mcp.server.fastmcp`, so a new `pip install applemusic-mcp` resolved 2.x and died
  on import with `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`. This
  affected every published version, not just the most recent. Now pinned to
  `mcp>=1.0.0,<2`.

  Existing installs that already resolved `mcp` 1.x were unaffected. Supporting
  `mcp` 2.x is a migration rather than a constraint change, and is not attempted
  here.

## [0.18.1] - 2026-07-28

### Fixed

- **A playlist add reported tracks it did not actually add.** Apple answers the add
  request with a 2xx and silently drops recordings it will not store, so the count
  came from what was *requested* rather than what landed: asking for three tracks
  with one unusable id reported "Added 3 track(s)" while two were in the playlist.
  The add now re-reads the playlist and reports what actually landed, listing
  anything Apple dropped. Costs one extra request per add, not per track. Surfaced
  by [@Design-UU](https://github.com/Design-UU) in
  [#42](https://github.com/epheterson/applemusic-mcp/issues/42) while running a
  961-track import.
- **The pre-release gate could reject a passing run.** Its "did the live tests
  actually PASS" guard used `echo "$out" | grep -q`, and under `set -o pipefail`
  `grep -q` exits on the first match, closing the pipe; `echo` then takes SIGPIPE
  and the pipeline reports 141, so a successful match read as a failure. It is a
  race between the write and the exit, so it passed for months and then blocked a
  release. Both `preflight.sh` and `preflight-ui.sh` now use a herestring. The bug
  was fail-closed — it could block a good release but never pass a bad one.

## [0.18.0] - 2026-07-27

### Added

- **`playlist(action="add", ..., dry_run=True)`** — reports what an add would do,
  without writing. Runs the same resolution as the real add, diffs against the
  playlist's current contents, and lists would-add / would-skip / would-fail entries
  with a match-confidence marker on each. Honours `auto_add` and `allow_duplicates`,
  states when a long list was truncated, and previews a `replace=` swap without
  performing it.

  Scope: it previews track matching and duplicate detection. It does not predict
  whether the write itself succeeds — on macOS the native path adds a catalog track to
  the library before attaching it to the playlist, so the attach result is not
  knowable in advance.

### Changed

- **`catalog(action="resolve")` supersedes `resolve_isrc` and `match`.** Both were the
  same operation — resolving identifiers to catalog IDs without writing — and are now
  a single action routed by parameter:

  - `resolve(isrcs=...)` — exact matching, 25 ISRCs per request.
  - `resolve(tracks=...)` — title/artist matching, with per-track match confidence.

  `resolve_isrc`, `match`, `match_tracks`, and `resolve_tracks` continue to work as
  aliases. No caller changes are required.

### Fixed

- **Adding a track by name could add an unrelated song.** Apple's library search is
  loose: `search_library_songs("Yesterday", limit=1)` returns "Renaissance Fair
  (Single Version)" by The Byrds, and the add path used that first result without
  checking it. With the default `auto_add=False`, `playlist(action="add",
  track="Yesterday")` added The Byrds and reported success. Name resolution now
  requires the title to correspond to the query and honours an artist hint, and
  reports "not in your library" instead of adding an unrelated track. This matches
  the matching already applied on the catalog path.
- **`catalog(action="resolve", tracks=...)` named the wrong parameter** when a list
  exceeded the per-call cap: it suggested raising `limit`, which does not affect the
  cap. It now names `max_tracks`.

## [0.17.0] - 2026-07-27

### Added

- **`catalog(action="resolve_isrc", isrcs=…)` — batch-resolve tracks by ISRC.** The import
  shape ("one catalog search per track to get a catalog id") costs one request per track
  and matches fuzzily. Where the caller has ISRCs — Spotify, Rekordbox, and Plex exports
  all carry them — this resolves **25 per request** and matches **exactly**: ~25x fewer
  requests, which is what keeps a large import under Apple's rate limit, and no
  fuzzy-match errors. Accepts a comma-separated list or a JSON array, with or without the
  printed separators (`US-ABC-12-34567`). Resulting IDs go straight into
  `playlist(action="add", track=…)`.

  It distinguishes three outcomes rather than flattening them: resolved (with a match
  count, since one ISRC can map to several releases), **asked and not in your storefront**,
  and **never asked** (a batch that got throttled — status unknown, not absent).
  Malformed ISRCs are reported instead of being sent, since a bad batch still costs a
  request. Suggested by [@Design-UU](https://github.com/Design-UU) in
  [#42](https://github.com/epheterson/applemusic-mcp/issues/42).

- **`catalog(action="match", tracks=…)` — dry-run a bulk add before it writes.** Adding by
  name runs each title through the fuzzy matcher and commits immediately, so a long import
  is a long list of unreviewed guesses, and the failures are silent: `Dont Let Me Down`
  with no artist resolves to The Chainsmokers, not The Beatles. `match` runs the same
  matcher, adds nothing, and reports what each name *would* resolve to with a confidence
  marker (`exact` / `partial` / `fuzzy` / `id`), explicitly flagging every row that wasn't
  an outright title match. Returns IDs ready to paste into `playlist(action="add")`.

  Unlike `resolve_isrc` this costs one request **per track** — Apple has no batch
  title+artist endpoint — so it is capped at 25 by default (`max_tracks` raises it
  deliberately) rather than handing you a new way to hit the rate limit.

### Fixed

- **A rate limit no longer masquerades as "song not found."** The catalog/library reads
  swallowed every non-200 into an empty list, so an `HTTP 429` was indistinguishable
  from a genuine miss — a bulk playlist import would quietly record hundreds of false
  negatives. 429s are now recorded and named: the bulk add path reports the throttle
  instead of "not found in catalog" and stops resolving (further requests inside Apple's
  window only push recovery further out), and every `API Error: 429 Client Error…` is
  replaced with the real explanation. Reported and measured by
  [@Design-UU](https://github.com/Design-UU) in
  [#42](https://github.com/epheterson/applemusic-mcp/issues/42).
- **Throttle checks no longer spend a request.** `session_status()` short-circuits on a
  recently-seen 429 rather than issuing a probe that would both fail and add to the count
  keeping you throttled. The marker clears on the next successful response, so a real
  miss is never mislabelled.
- **Honest retry advice.** "Wait a moment and retry" was wrong: Apple's window is rolling
  and up to ~60 minutes, with no `Retry-After` header. The message now says so and points
  at `login --dev`.

### Documentation

- README and SKILL.md now state that web sign-in uses Apple's *shared* public web-player
  token, that bulk catalog work (playlist imports, library migrations) will hit `429` after
  a few hundred searches in an hour, and that `applemusic-mcp login --dev` gets its own
  much larger quota.

## [0.16.0] - 2026-07-02

Cross-platform playback and hardening: library, playlists, *and playback* on macOS,
Windows, and Linux, plus a Safari playback engine and data-safety fixes.

### Added

- **Transactional playlist swaps — never silently lose a track.** `playlist(action=
  "add", …, replace="<old track>")` adds the new track, CONFIRMS it actually persisted,
  and only then removes the old one. On macOS it verifies against native AppleScript
  truth; on Windows/Linux it re-reads the playlist over the API. If the add can't be
  confirmed — e.g. Music.app's silent server-side revert — the old track is KEPT. Fixes
  a real data-loss case (a swap where the remove stuck but the add reverted).
- **`now_playing` shows position/progress** (e.g. `1:12/5:05`) on the Safari and Chrome
  engines, matching native.
- **System-aware guidance.** Error/setup messages now name only the engines that exist
  on the current OS (native/safari are macOS-only; Chrome is cross-platform), instead
  of listing every platform's steps to everyone.

### Fixed (Windows/Linux hardening)

- **The Chrome web player stays signed in across launches.** Playwright's persistent
  profile doesn't reliably persist session cookies and can corrupt on an ungraceful
  exit; the saved `media-user-token` is now re-asserted as the authoritative cookie on
  every launch, and the browser context is closed gracefully on shutdown (atexit +
  SIGTERM). No more "signed-out every launch."
- **First-run no longer looks hung.** The one-time ~150 MB browser download used to
  block the first play for minutes with no output; under the server it now fails fast
  with "run `applemusic-mcp login` once in a terminal" (where the download shows
  progress). The CLI still auto-installs.
- **Honest off-mac messaging.** Preview-only playback is labeled "preview only ~90s"
  (not the contradictory "no audio"); `move`/`remove`/`delete`/`rename` are no longer
  mislabeled "(macOS)" (they work off-mac via the API); the add-by-name error states
  the real cause instead of a wrong "requires macOS."

- **Safari is now a full playback + queue engine on macOS — not just sign-in.** The
  same Apple-Events `do JavaScript` channel drives your signed-in Safari's MusicKit
  to play songs/albums/playlists/URLs and manage the Up Next queue — DRM-native, no
  Chrome, no Playwright. The engine model is one `mode` knob with five values:
  `auto` (best of each — native Music.app playback, Safari queue, API data on macOS;
  Chrome off-mac), `native`, `safari`, `chrome`, `api`, plus a per-call `engine=`
  override (`native`/`safari`/`chrome`/`web`). Using the queue makes its engine the
  active one, so transport controls follow it (queue in Safari → pause/next reach
  Safari). The shared MusicKit JS (`musickit_js.py`) drives the Safari and Chrome
  engines identically. Net: one macOS `login` powers the API, native playback, *and*
  the Safari web player/queue — Chrome stays an option (`mode=chrome`) and the only
  web engine off-mac.
- **macOS: sign in via Safari — no Chrome, no ~1 GB Playwright download.**
  `applemusic-mcp login --safari` reads your `media-user-token` directly from a
  signed-in Safari (it's not httpOnly) via one AppleScript `do JavaScript
  "document.cookie"`, and the developer token is already a tokenless fetch — so a
  Mac user signed into Apple Music in Safari needs no Chrome, no Playwright, and no
  fresh sign-in (playback uses Music.app). Opt-in; Chrome stays the default and the
  cross-platform path. Requires the one-time Safari setting "Allow JavaScript from
  Apple Events" (Develop menu); if it's off or Safari isn't signed in, the tool
  says exactly what to fix and you can fall back to the Chrome flow.
- **Drift-proof queue jump.** The web Up Next auto-advances in real time, so an
  index captured a moment ago lands on the wrong track. `queue jump` now accepts
  `track` (name or catalog id) and targets that track regardless of drift; the
  `▶` marker in `queue list` now follows the *actual* now-playing item (it read
  the queue pointer, which lags), so the marker and `now_playing` agree.
- **Mutating playback/queue commands now return the resulting state** — no more
  blind "ok" that forces a follow-up `now_playing`/`list` call. `playback
  control` (play/pause/next/seek) returns the now-playing line; queue
  `set`/`jump`/`play_next`/`play_last`/`remove`/`clear` return the affected item
  plus the resulting Up Next (windowed around the current item), e.g. a jump
  replies `Jumped to: Roxanne — The Police` followed by the queue with `▶` on it.
- **Clearer `now_playing` engine-split message.** It now labels the active engine
  on the primary line (`Now playing — web player [playing]: …`), reports the
  *other* engine's real state instead of assuming "playing" (it's usually
  paused), names which engine your transport controls reach, and shows the exact
  `engine='web'`/`engine='native'` override to target the other one.
- **Managed Chrome uses your real Keychain now.** The sign-in/playback browser
  was launched with Playwright's automation defaults (`--use-mock-keychain`,
  `--password-store=basic`, `--disable-extensions`), which locked users out of
  Touch ID, passkeys, saved/iCloud passwords, and extensions — making sign-in
  needlessly painful. Those are dropped (like the Widevine flag already is), so
  the dedicated profile behaves like normal Chrome: sign in with Touch ID /
  passkey / your password manager. (First Keychain use shows a one-time macOS
  permission prompt.) The Chrome **sandbox is also kept on** (Playwright defaults
  it off via `--no-sandbox`, which downgrades security and shows a scary warning
  banner) — the window now runs sandboxed like real Chrome.
- **Sanctioned-first write routing.** Writes (create / add / remove / delete /
  rename / move / rate) now choose their path by *credential and capability*,
  independent of the playback `mode`: the official Apple Music API when you hold a
  developer token, the web player only for the operations the public API can't do
  (delete, add-to-a-Music.app-made-playlist, move) or when you have no developer
  token, and local Music.app on macOS. Choosing web *playback* no longer forces
  your writes onto the web path. Each write reports the path it took, e.g.
  `(via Apple Music API)` / `(via web player)` / `(via Music.app)`. Star ratings
  now work on macOS regardless of the playback mode (they need AppleScript, not a
  particular mode). See the README "What's sanctioned vs web" section.
- **`now_playing` surfaces an engine split.** When the active engine is playing
  one track and the OTHER engine is also live with a different track (the classic
  "queued in the web player but transport drove the native app" confusion),
  now_playing reports both instead of silently showing only one. The other engine
  is only peeked when already running, never launched just to check.
- **`queue` warns when it can't be reached.** The Up Next lives in the web player;
  if the active engine is native, queue build/jump operations now prepend a notice
  that transport controls won't reach this queue unless you play via the web
  engine. Stops you building an unreachable queue.
- **`queue(action="set", track="id1,id2,...")`** replaces the whole Up Next in
  order in one atomic call, instead of N sequential `play_last` calls.
- **Per-call playback engine override.** `playback(action=..., engine="web")` or
  `engine="native"` picks the engine for one call without touching the `mode`
  preference. Lets you queue tracks in the web player and then
  `playback(action="play", engine="web")` so transport reaches that queue,
  instead of flipping a global pref (and accidentally driving the native app,
  which has its own separate playback state).
- **Find a playlist by name** with `playlist(action="list", filter="alice")`, a
  loose name match that returns just the matching playlists with their IDs
  (instead of dumping the whole library). `action="search"` stays what it was:
  searching the tracks inside a given playlist.
- **Single engine `mode`** that governs both data and playback: `auto` (native
  Music.app on macOS, web everywhere else), `native` (local Music.app), or `web`
  (Apple Music web API + Chrome web player on any OS, even a Mac not signed into
  the Music app). Set it from the tool: `config(action="set-pref",
  preference="mode", string_value="web")`. Playback always follows the engine,
  so there is no separate playback preference. (`api` is accepted as a
  back-compat alias for `web`.)
- **Cross-platform playback** via the music.apple.com web player (MusicKit in a
  local Chrome window): play, play-by-URL (song/album/playlist), pause, skip,
  seek, volume, shuffle, repeat, now-playing. DRM through Google Chrome.
  Registered on every platform (was macOS-only). `reveal` now opens a track in
  Chrome too. `auto` falls back native→browser when a native play can't start.
- **Up Next queue** — a new `queue` tool driving the web player's MusicKit:
  list, play-next, play-last, remove, jump, clear, autoplay. Cross-platform
  (browser); the queue has no REST endpoint and AppleScript can't reach it.
- **Full API routing of library/playlist mutations** in api mode (any OS):
  create/rename/delete playlists, add/remove tracks, single-level folders and
  moving playlists between folders (beyond the web UI, which only drags),
  love/dislike ratings, catalog→library add, and **remove-from-library** (the
  verified `DELETE /me/library/songs/{id}`). Library search/browse read via the
  API in api mode. (macOS-only: 1–5 star ratings, favorites, snapshots, genre
  search, nested folder paths, AirPlay.)
- **Conversational auth** through `config` — `status`, `signin` (opens a browser,
  any OS), `logout` (switch accounts), `reset` (clean slate / drop a dev token
  for the web path). No terminal needed.
- **Self-renewing tokens**: the Apple Developer token auto-renews from your `.p8`
  when ≤30 days from expiry; the harvested web token re-fetches itself ≤15 days
  out. Clear, escalating expiry messaging for the keyless case.
- **MCP tool annotations** (read-only / destructive / open-world hints) on all
  tools, so clients can auto-approve reads and warn before destructive ops.

### Fixed

- **Review pass (correctness + honest errors).** A multi-reviewer pass over the
  release caught several issues, now fixed: (1) a web-rail add/remove that 401s no
  longer always blames "playlist created in Music.app" — it probes the session
  first and says "re-run login" when the session actually expired; (2) on macOS,
  `auth-status` no longer reports writes as broken when only the *web* session is
  stale — the verdict follows the real write rail (Music.app locally), with web
  health shown as informational; (3) `_playlist_remove_api` surfaces the real
  error instead of a flat "remove failed"; (4) `queue set` flags tracks MusicKit
  dropped (unplayable/region-locked) instead of implying all landed; (5) the
  FORCE_TOKENLESS message no longer overclaims (macOS local edits/ratings still
  work); (6) `applemusic-mcp status` now has a request timeout so it can't hang.
- **Smoother re-auth.** Three sign-in papercuts fixed: (1) error/status messages
  now consistently point to `applemusic-mcp login` (the documented command;
  `signin` stays as a hidden alias) instead of a mix of both; (2) a standalone
  `applemusic-mcp login` now **fails fast** when the MCP server is already running
  and holding the Chrome profile — it tells you to sign in through the server
  rather than fighting for the profile lock (which orphaned windows and killed the
  server's browser context); (3) if Playwright's Chromium build is missing (common
  right after a version bump), the engine **auto-installs it once and retries**
  instead of dumping a raw stack trace — with a clear one-line fix if that fails.
- **A stuck cloud/shared track reference (`-10006`) gets a clear message.** When a
  specific library copy is an un-attachable shared/cloud reference, the AppleScript
  attach fails with a raw `-10006`; the add now says "this library copy is a
  cloud/shared reference Music.app can't add to a playlist — try a different
  version of the track" instead of the stack trace. (A different catalog version of
  the same song attaches fine.)
- **`queue remove` on the currently-playing item gives a clear error** instead of
  an opaque MusicKit `mk-007 INVALID_ARGUMENTS` — "can't remove the
  currently-playing item — jump to another track first."
- **Catalog adds to Music.app-made playlists now complete in one call.** Adding a
  not-yet-owned track to a user-made playlist is inherently two-step (library-add
  in the cloud → AppleScript attach locally), and Apple's passive iCloud sync
  could take *minutes* in between. The tool now actively nudges the sync (File >
  Library > Update Cloud Library, a single stable menu action — not the retired
  result-row UI automation) and polls until the track lands locally, so it attaches
  in one shot (~5s measured) instead of returning a half-done "added to library."
  The nudge briefly focuses Music.app and restores your previous app afterward.
  When the sync is unusually slow, the add self-heals — it re-nudges with backoff
  for ~75s rather than handing a "re-run it" error back after one short try.
- **Music.app-made playlists add via native AppleScript (macOS); the web API
  can't write them at all.** Verified live (in-page MusicKit *and* external REST,
  both id forms): adding a track to a `canEdit=False` playlist returns HTTP 500
  "Unable to update tracks" — the web path genuinely cannot do it. So the tool now
  classifies playlists by origin (`playlist_kind`: `api` / `user` / `apple`, via
  the `pl.u-` globalId tell) and routes a catalog add to a user-made playlist
  through native AppleScript on macOS, rejects Apple-curated playlists with a clear
  message (no rail can add to them), and gives an honest "requires macOS" off-mac
  instead of a raw 500.
- **Catalog-add to a Music.app-made playlist (the path that actually runs on
  macOS) is now origin-aware.** The first canEdit fix only taught the *new*
  web-rail helpers; the legacy auto-search-add path still used a second resolver
  (`_resolve_library_playlist_id`) that hard-skipped Music.app-made playlists and
  then POSTed to the dev-token endpoint that can't write them — so adds to those
  playlists still failed. That resolver is retired; the path now resolves via
  `amp_api.resolve_playlist(api_created_only=False)` and attaches through the rail
  that can write the playlist: the sanctioned dev-token API for API-created
  playlists, the web session for Music.app-made ones (with a dev-token→web
  fallback). Same cloud namespace as the library-add, so no cross-engine race.
- **Adds to Music.app-made playlists failed with "could not find playlist."**
  `resolve_playlist_id` silently skipped every playlist amp-api flags
  `canEdit=False` — which is all playlists created in the Music app — so the web
  rail couldn't even find them. That flag is about *origin* (API-created vs
  Music.app-made), not editability: those playlists are perfectly editable via the
  web session or AppleScript, just not via the generated developer token. Now the
  web/native rails resolve them (`api_created_only=False`), macOS routes the
  attach through AppleScript (which edits any playlist), and an off-macOS web
  write that 401s explains it's a playlist-origin limitation instead of blaming
  auth. `is_api_created()` names the distinction.
- **`APPLEMUSIC_FORCE_TOKENLESS` was invisible and caused silent add failures.**
  The test flag forces tokenless mode (disabling every API write), but
  `auth-status` didn't check it, so it green-lit "add works" while every add was
  blocked, and the add errors blamed missing auth and told you to sign in (which
  doesn't help while the flag is set). Status now calls the flag out prominently
  and reports writes as DISABLED, and the catalog/library add errors name the flag
  and say to unset it. (This flag, left set in a host's environment, was the real
  cause of adds silently failing.)
- **`auth-status` could claim "add works" while adds failed.** Its API probe
  tested the generated developer token against `api.music.apple.com`, but catalog
  adds, playlist edits, and ratings run through `amp-api.music.apple.com` with the
  harvested web token, a different credential against a different host. The two
  could disagree (reads fine, writes 401). Status now probes the actual mutation
  path and reports it on its own line, and the "Ready" verdict reflects whether
  add/playlist/rate truly work, not just whether tokens are present.
- **Stale `playback`-preference help text.** Error messages and the playback
  docstring still told users to "set the `playback` preference to `browser`" — a
  preference that was removed and an engine name (`browser`) that no longer
  exists. They now point at the real knob (`mode=web`) and the `engine=` override.
- **`playlist(action="list")` flaked intermittently on macOS.** A single cloud
  playlist that couldn't return its `persistent ID` mid-sync (AppleScript -1728)
  aborted the whole listing, so the call sometimes returned zero playlists and
  sometimes the full set. Each property is now read defensively per playlist, so
  one bad entry can't take down the listing.
- **Browser playback was preview-only.** Playwright's default
  `--disable-component-update` flag stopped Chrome from registering the Widevine
  CDM, so MusicKit silently served ~30s previews and playlists errored "No DRM
  KeySystem available." Restoring component updates unlocks full-track DRM
  playback in the managed Chrome window — no CDP connection required.
- **Native catalog playback didn't actually play.** AppleScript's AXPress
  (`click button …`) returns success but never fires Music.app's custom Play
  control or track rows, so "play this catalog song" opened the page and did
  nothing. Now driven by real CoreGraphics mouse events: a click on the album /
  playlist Play button, or a name-matched double-click on the specific `?i=`
  track row. Needs Accessibility permission.
- **No more catalog-play dead end.** In `auto`/`browser` playback, a failed
  native UI play falls back to the Chrome web player; pinned `native` keeps it
  Music-app-only and returns an actionable message (grant Accessibility, set
  `playback="browser"`, or `signin`).
- **Playback `repeat` accepts `none`/`off`** on both engines.

### Security

- **Token storage**: auto-decided by platform, no user knob. macOS and Linux use
  `0600` files (reliable across the separate CLI and server processes, where the
  keychain's per-process ACL is not); Windows uses the Credential Locker (POSIX
  file bits are a no-op there). Token files and `auth.html` are created `0600`
  atomically; the config dir and Chrome profile are `0700`.

### Changed

- Install is now the published PyPI package: `claude mcp add applemusic -- uvx
  applemusic-mcp serve` or `pipx install applemusic-mcp` (git-clone is the
  from-source path). Tokens self-heal, so re-auth is rare.

### Requirements / notes

- Browser playback needs a **desktop session and Google Chrome installed**; the
  bundled Chromium has no DRM and stays silent. It does not run on headless
  servers, and audio plays on the machine running the server.
- macOS still uses native Music.app playback by default (and remains the only
  platform for AirPlay, 1–5 star ratings, nested folders, and playlist/track
  deletion).

## [0.15.1] - 2026-06-24

### Fixed

- **Playlist delete works off-macOS / without Music.app.** It was gated
  macOS-only and the public API's `DELETE` returns 401 even with a paid token.
  Deletion now routes through the web player's host (which accepts it) using the
  captured token. Folders remain macOS-only.

### Changed

- GitHub Release titles are prefixed **"Apple Music MCP vX.Y.Z"**.

## [0.15.0] - 2026-06-23

### Added

- **Tokenless API path — no Apple Developer account required.** Catalog
  add-to-library and auto_search→playlist run over the unified Apple Music API
  even without a generated developer token:
  - A **developer-token fallback** that sources the public `AMPWebPlay`
    web-player token (a generated/paid token is still **preferred** — it's the
    sanctioned path, 6-month validity, cleaner limits).
  - A **browser sign-in** (`applemusic-mcp signin`) that captures your
    `media-user-token` once from a local signed-in Chrome profile. Sign in once;
    it persists. Uses your installed Chrome when present.

### Changed

- **Catalog add-to-library and add-to-playlist now run over the API on every
  platform.** The version-fragile UI automation that broke across macOS/Music.app
  releases (#37) has been **removed entirely** — there is no UI add fallback. If
  no token is configured, the tool tells you to run `signin`/`generate-token`.
- Add-to-playlist resolves the playlist's library id and posts the catalog track
  directly over the API — reliable and cross-platform, replacing the AppleScript
  insert that raced iCloud sync.
- API requests send an `Origin: https://music.apple.com` header (required by the
  web-player token; ignored by generated tokens).

### Removed

- `ui_add_to_library`, `ui_add_to_library_via_url`, `ui_add_to_playlist` and their
  hover/row helpers. Playback control and play-from-URL (AppleScript) are unaffected.

### Notes

- A **brand-new** playlist can take a moment to propagate to the cloud library
  before it's addable over the API; existing playlists are immediate.

## [0.14.0] - 2026-06-17

### Added

- **Genre search for `library(action="search")`.** `types="genre"` lists your
  own tracks whose genre matches the query (e.g. `query="Rock"`), filtering on
  the track's genre field. macOS-only (local Music app); without it the call
  reports that genre filtering isn't available through the Apple Music API.
  Thanks @Tosd0 (#35).

- **Paging for `library(action="search")`.** `offset` pages through hits beyond
  the first screenful (previously capped at the first 100 with no way to reach
  the rest), and the text header shows `start-end of total` so it's clear when
  more results remain. Backed by O(limit) AppleScript range access, mirroring
  `action="browse"`. Thanks @Tosd0 (#35).

### Fixed

- **`library(action="search")` now honors `limit` on macOS.** The AppleScript
  search path ignored `limit` and always returned up to 100 hits, so `limit=5`
  still produced a full screenful. It now returns exactly the requested count.
  Thanks @Tosd0 (#35).

- **Genre search with zero matches no longer reports "not available."** On a
  macOS host with a developer token configured, a genre search that genuinely
  matched no tracks fell through to the API-fallback guard and wrongly claimed
  genre filtering "isn't available through the Apple Music API." It now returns
  a plain "No tracks found" — genre is local-only and never cascades to the API.

### Internal

- **Test suite no longer leaks `_TEST_*` folders into the user's library.** The
  session cleanup fixture swept only `user playlist`; Music's `folder playlist`
  is a separate collection, so every test folder leaked. The sweep now covers
  folders and playlists and runs as both pre-clean and teardown.

## [0.13.0] - 2026-06-10

### Added

Both contributed by **@bluishoul** (#29) — thank you. Validated live on both
old (1.5.6) and new (1.6.5) Music.app.

- **`library(action="favorites")`** (alias `loved`): list songs marked Favorite
  in Music.app — closes the long-standing gap where you could love a track via
  `rate` but never retrieve the loved subset. Version-robust AppleScript:
  `whose favorited is true` (modern) → `whose loved is true` (legacy) → manual
  per-track scan, each step wrapped in `try` so an unsupported property name
  falls through instead of aborting. macOS only (loved status isn't exposed by
  the catalog REST API). Supports the standard `limit`/`offset`/`format`/
  `export` parameters.
- **Newline-separated batch input for the `track` parameter.** One entry per
  line now batches — the safe separator for titles that contain commas (e.g.
  "Take Me Home, Country Roads"). Previously a newline-delimited blob was
  treated as a single track name. CSV and JSON-array inputs unchanged.

## [0.12.2] - 2026-06-09

### Security

External security audit + fixes contributed by **Timo Prager-Mai (@777Timo)**
([#32]) — thank you. Each fix verified and the pinned Action SHAs checked against
their upstream releases before merge.

- **Forged-token injection blocked on the local auth server (`auth.py`).**
  Follow-up analysis of the audit's CORS finding: the `Access-Control-Allow-Origin`
  header (tightened from `*` to the exact localhost origin per the audit) cannot
  by itself stop a cross-origin form POST — simple requests skip CORS preflight
  and are processed regardless; the header only gates response *reads*. So a
  malicious webpage open during the auth window could still inject a forged
  Music User Token into `/save-token`, silently rerouting subsequent library
  writes to an attacker-readable Apple Music account. Added a server-side
  **Host + Origin gate** (403 on any non-localhost Host or foreign Origin) on
  both endpoints — this also blocks DNS-rebinding reads of the auth page (which
  embeds the developer token). The audit's header fix is kept as defense-in-depth.
  (The same handler rewrite also fixes a latent crash on a missing/malformed
  `Content-Length` header.)
- **Token files written `0o600` (`auth.py`).** `developer_token.json` and
  `music_user_token.json` are now owner-read/write only, so other users on a
  multi-user machine can't read the tokens.
- **`auth.html` cleanup (`auth.py`).** The auth page embeds the developer token;
  it's now `chmod 600` while it exists and deleted in a `finally` block after the
  flow completes, instead of lingering in `~/.config/applemusic-mcp/`.
- **Content-Length cap (`auth.py`).** The `/save-token` handler now rejects
  bodies over 64 KB (tokens are <1 KB), closing a local memory-DoS vector.
- **Third-party GitHub Actions pinned to commit SHA.** Adopted the same policy
  as GitHub's own MCP server: true third parties (`astral-sh/setup-uv`) are
  pinned to a verified commit SHA (tag mutation on a compromised third-party
  repo is the real supply-chain risk), while first-party orgs stay on their
  maintained tags/branches (`actions/*` on tags, `pypa/gh-action-pypi-publish`
  on `release/v1`) — those channels auto-deliver the org's own security patches,
  which a stale SHA pin would silently opt out of.
- **`config.example.json`:** `auto_search` set to `false` to match the safe code
  default (was `true`, which could surprise users copying the example verbatim).

## [0.12.1] - 2026-06-03

### Fixed

- **Intermittent pop-over search failure on macOS 26** (`"Can't get group 1 of
  toolbar 1 of window Music"`). `_open_search_popover` (the catalog→library add
  path) cached the toolbar search-field path but, unlike the results-page search
  path, never self-healed when that cached path went stale for the current view
  (e.g. after a prior op left Music on a playlist/detail view). It now
  invalidates the cache and re-navigates once on such an error. Surfaced by the
  new live pre-release gate.
- **Add-to-playlist could fail on a slow iCloud sync.** `ui_add_to_playlist`
  waited only 12 s for a freshly-added track to appear in the local library
  before the playlist `duplicate` step; the iCloud index can lag a fresh add by
  tens of seconds. Widened to 30 s so a slow-but-successful add isn't reported
  as a failure.

### Added

- **Local pre-release integration gate** (`make preflight` / `scripts/preflight.sh`
  / `tests/test_live_integration.py` / `RELEASING.md`). GitHub CI can't sign into
  Music.app, so the tokenless add paths were never validated before release —
  this runs them on a real signed-in Mac and refuses to pass if the cross-OS add
  flows didn't actually run. It immediately caught both fixes above.

## [0.12.0] - 2026-06-02

### Fixed

- **Tokenless library-add now works for obscure tracks on macOS 26 / new Music**
  ([#28]). The add flow resolved a track's canonical title via the free iTunes
  Search API but then queried Music's search autocomplete with the *raw* user
  query — and Apple's autocomplete is ranking-sensitive, so a vague query
  ("Lemons" / "Brye") surfaced popular homonyms and never the target. It now
  queries the pop-over with the **canonical title** ("LEMONS (feat. Cavetown)"),
  which makes the exact row appear. Validated end-to-end on macOS 26.5.
- **Wrong-track resolution when an artist was named.** The iTunes resolver
  weighted exact-title over artist, so `library(action="add", track="Lemons",
  artist="Brye")` could silently resolve to "Lemons" by *Hairitage* (exact
  title, wrong artist). Scoring is now **artist-primary**: a named artist is the
  strong signal, and a different artist's identically-titled song is rejected
  outright rather than added silently.
- **False-failure on a successful add.** The post-add verify checked only the
  local `library playlist 1`, which lags the iCloud add by ~3 s, so a real add
  could be reported as failed (and wrongly fall through to the macOS-15
  deep-link path, which can't navigate on macOS 26). The pop-over UI is now
  trusted as the authoritative success signal, with the library lookup as
  confirmation rather than a gate; the verify retry window was widened (3→6
  attempts) to outlast the index lag.
- **"Already in library" misreported as a failure.** When a track is already in
  the library, Music shows a "Download" button where "Add to Library" would be;
  the flow treated the missing Add button as an error. It now recognizes the
  Download button as "already in the library" (success) — on both the pop-over
  and deep-link paths.
- **macOS 15 deep-link add was completely broken by a reserved word.** The
  highlighted-row button finder used `set {bx, by} to position of b`, but `by`
  is an AppleScript reserved word (`repeat … by`), so the script was a silent
  syntax error and the finder returned None every time — the macOS-15 add never
  worked. Fixed (and guarded with a regression test); validated live on
  macOS 15.7.3 (Music 1.5.6). The hover→find and click steps were also made
  resilient (retry the hover-reveal; a second insurance click).

### Changed

- The macOS UI surface for catalog→library add is now **version-aware**: the
  search autocomplete pop-over on macOS 26 / new Music (in the accessibility
  tree there), and the resolved-URL deep-link on macOS 15 / old Music (where the
  pop-over is not in the accessibility tree but deep-links still navigate). Apple
  changed catalog deep-link handling in the new Music app so it no longer
  navigates to a browsable page — hence the split.

## [0.11.0] - 2026-05-30

### Fixed

- **Playback failed for tracks whose title has a typographic apostrophe**
  (U+2019, e.g. "That's a No No") even though search found them ([#26]). Root
  cause was an asymmetry between two Music.app engines: the native `search`
  command folds smart punctuation, but the `whose name contains` object-query
  filter used by playback is glyph-exact, so a straight-apostrophe query missed
  a curly-stored title (and vice versa). `osascript` also normalizes
  U+2019→U+0027 on stdout, so names returned by search re-queried the curly
  database and missed.

### Changed

- **Track resolution for play/love/dislike/rate/reveal is now a two-stage
  matcher.** Stage 1 is the fast glyph-exact `whose` filter (now robust to
  apostrophe/quote/ellipsis variants by matching the quote-free fragments of
  the title). Stage 2, only on a miss, bulk-fetches every track name in one
  Apple Event and folds in-memory under AppleScript's native
  `ignoring punctuation and diacriticals` — matching curly quotes, ellipses,
  and accents (café ≈ cafe) via Apple's Unicode tables. The bulk fetch is
  essential: per-track property access in a loop is ~1 Apple Event each
  (seconds on a large library); the bulk fetch is one event (~instant).
- **One canonical normalized matcher at every point a user string is compared
  to a candidate** (server side). `_normalize_for_match` now folds diacritics
  (NFD) in addition to quotes/`&`/punctuation, and a new `_loose_contains` /
  `_loose_equals` pair replaces the ad-hoc `x.lower() in y.lower()` guards
  across playback, library add, rating, search filters, and playlist
  resolution — so the same smart-quote/accent class of bug can't recur at other
  entry points.

### Notes

- The generic fuzzy matcher (`_fuzzy_match_entity`, used for catalog/playlist
  matching) keeps its own normalization core (`_normalize_with_tracking`),
  now behavior-aligned with `_normalize_for_match`. Consolidating both onto a
  single core remains a follow-up.

[#26]: https://github.com/epheterson/applemusic-mcp/issues/26
[#28]: https://github.com/epheterson/applemusic-mcp/issues/28
[#32]: https://github.com/epheterson/applemusic-mcp/issues/32

## [0.10.5] - 2026-05-13

### Fixed

- **`applemusic-mcp authorize` crash on Windows with non-UTF-8 system locale**
  (e.g. Chinese GBK). The auth HTML page contains a `✓` glyph; writing it to
  disk used Python's locale-default codec, which raised
  `UnicodeEncodeError: 'gbk' codec can't encode character '✓'`. The file
  is now opened with `encoding="utf-8"`, and the local auth server advertises
  `Content-Type: text/html; charset=utf-8` so browsers render the glyph
  correctly.

## [0.10.4] - 2026-05-09

### Renamed

- **PyPI package and GitHub repo renamed** from `mcp-applemusic` to `applemusic-mcp`.
  - Install: `pip install applemusic-mcp`
  - GitHub: https://github.com/epheterson/applemusic-mcp (old URL auto-redirects)
  - The `mcp-applemusic` name on PyPI was registered by an unrelated project
    in February 2025, blocking us from publishing under that name. v0.10.4 is
    the first PyPI release under the new name.
- **CLI command `applemusic-mcp` is unchanged** (was already this name).

## [0.10.3] - 2026-05-05

### Faster

- Adding a track (to a playlist or just to your library) now takes ~5 seconds instead of ~19.

### Better at finding tracks

- Picks the canonical recording (preferring it over remixes, lives,
  and covers), disambiguates by artist when supplied, and fails with
  a clear error when no canonical match exists — no more silent
  wrong-track adds.
- Empty searches return no results (was treating Apple's "No results"
  placeholder as a fake hit).

### More reliable

- Music.app is auto-launched and restored to a usable state if it's quit,
  windowless, or stuck on an album/song page.
- v0.10.2 was tagged but never reached PyPI (CI permissions gap). v0.10.3
  ships v0.10.2's improvements alongside its own.

### Better release notes

- GitHub Releases now show this changelog instead of auto-generated PR lists.

## [0.10.2] - 2026-05-04

### Changed

- **`ui_add_to_library` rewritten with popover-canonical-match flow.** The previous Top Results-based approach was unreliable on macOS 26: Apple's Top Results ranking lottery sometimes surfaced only Album rows for our query, sometimes the Song row had no Add to Library button (only `[play]` + `[More]`), and "Hong Kong" by Gorillaz / Holocene by Bon Iver consistently failed to expose the per-row +. The new flow uses Music.app's autocomplete pop-over (the suggestions that appear as you type) which exposes structured `{Title}` + `Song · {Artist}` rows — canonical (name, artist) match, no ranking ambiguity. CoreGraphics-clicking the matched pop-over row navigates to the song's detail page where the per-row Add to Library button has stable accessibility description `"Add to Library"`. Validate-before-act at every step: pop-over visible, row matched, navigation completed (track group present in album section), button visible after hover with the EXACT expected description before clicking. Refuses to click anything else (Favorite, Download, More, Bon-Iver-artist-link). Signature change: `ui_add_to_library(name, artist="")` — artist is now a meaningful parameter for canonical disambiguation.
- **`ui_add_to_playlist` removed its Top Results pre-search** — now goes straight to popover via the rewritten `ui_add_to_library`. Splits free-form `"Track - Artist"` queries automatically; strips trailing artist tokens when artist is supplied separately.

### Fixed

- **Mid-poll re-hover in `_hover_then_click_subelement`** to catch macOS 26 dropped `mouseMoved` events. The 2-pixel nudge wasn't always sufficient — empirically observed that hover-revealed buttons sometimes failed to appear within the 1.5s poll window. New behavior re-hovers halfway through the poll if the inner element still isn't visible.

### Internal

- **Live UI integration tests** (opt-in via `TEST_UI=1` + `-m ui`) — `TestUIFlowsLive` covers the full search → add-to-library → add-to-playlist chain. Candidate-track fallback (picks the first of several known-indexed tracks not already in your library AND surfacing as Song row in pop-over). Strict per-test cleanup removes the test track from playlist + library; `teardown_class` deletes `_UI_TEST_PLAYLIST_`. Verified 3 passed locally on macOS 26.
- **Auto-release + auto-publish chain validated end-to-end** — pipeline landed in [#18](https://github.com/epheterson/mcp-applemusic/pull/18) and [#19](https://github.com/epheterson/mcp-applemusic/pull/19): pushing a version bump to `main` now auto-creates the matching tag + GitHub Release, then dispatches `publish.yml` which uploads the sdist/wheel to PyPI via Trusted Publishing. v0.10.2 is the proving release for the publish step.

## [0.10.1] - 2026-05-04

### Fixed

- **`library(action="browse")` no longer times out on libraries larger than the page limit** — `_library_browse` was fetching only `limit` songs from the top via AppleScript and then slicing, so any request with `offset > 0` left nothing to slice (and `offset=450` on a >500-track library hit a 30s AppleScript timeout). New `get_library_songs_page(offset, limit)` uses `items N through M of trackList` for O(limit) range access (~0.6s vs ~30s for large offsets). Reported and fixed by [@mik-rzo](https://github.com/mik-rzo) in [#15](https://github.com/epheterson/mcp-applemusic/pull/15).
- **`_apply_pagination` treats `offset == total_count` as a valid "end of list"** rather than an error — required by cursor-style pagination through full library scans. (Pre-existing semantic bug exposed by the new paginated path.)

### Internal

- Extracted `_build_library_track_data` helper to dedupe the track-dict construction + explicit-enrichment + clean_only filter logic that was copy-pasted across two AppleScript branches.
- `clean_only=True` now routes through the full-fetch path so the displayed `X of Z` total reflects the post-filter count rather than the raw library size.
- Defensive guard in `get_library_songs_page` rejects `limit <= 0` before any AppleScript runs (the implicit `items 1 through 0` range was invalid).

### Documentation

- Added neutral first-party badges (PyPI version, supported Python versions, monthly downloads via pepy.tech, License, macOS, MCP) to the top of the README.
- Added `[UI Catalog]` to the documented `playback(action="play")` response prefixes (was inadvertently omitted from the v0.10.0 docs even though the prefix was wired through that release).
- Documented the screen-unlocked requirement for UI flows.
- Brief note in Limitations about the [known Music.app/AppleScript playlist-revert bug](https://www.macscripter.net/t/add-current-track-from-apple-music-to-playlist/72058) and how the MCP detects + reports it.

## [0.10.0] - 2026-05-04

This release consolidates the macOS UI automation paths onto a small set of shared primitives and tightens every data-modifying operation with post-mutation verification. The headline outcome: no more silent false-positive success messages when AppleScript reports OK but the change doesn't actually persist (a real failure mode some user-created playlists exhibit, where iCloud-side reconciliation reverts local AppleScript edits).

### Added

- **Verify-after-modify on every playlist + library data path** — `_playlist_add` (both names path and IDs path), `ui_add_to_playlist`'s final step, `_playlist_remove` (all 4 input-type branches), `_library_remove` (all 4 input-type branches), and `_library_add_track_via_ui` now confirm the change actually persisted before reporting success. On verify miss the call retries once with sync-lag delay; if still missing, the user sees a clear actionable error (Music.app silently reverted the edit server-side — an Apple bug where even a manual add fails; quit and reopen Music.app, then retry) instead of a misleading "Added 1 track(s)" with nothing in the playlist. The previous behavior could return success three times in a row for the same track that never actually landed (caught during live testing — Lionel Richie "Hello" added to a `canEdit:false` user-created playlist).
- **`playlist_tracks` paginated header now shows true total on the API path** — when a `limit` is set on the API-optimized branch (used when both `api_id` and `applescript_name` resolve, or when only `api_id` is available), the header now reads `=== 1-200 of 436 tracks ===` rather than `=== 200 tracks ===`. Captured from `meta.total` on the first /tracks API response — no extra API call. The AppleScript-only branch (used in tokenless mode and for playlists with no API ID) was already correct: it fetches the full list, then `_apply_pagination` records the pre-slice count, so the header has always shown the true total there. This fix closes the API-path gap. Prevents callers (including AI agents) from treating a partial view as authoritative when surveying playlist contents. Same hard-rule lesson Eric called out: "don't define a limit, and even if a limit is defined the true count is returned."
- **`_SEARCH_FIELD_TOOLBAR_FLAT` variant** — third toolbar layout for macOS 26 builds where the search text field sits directly under `toolbar 1` without a wrapping `group 1`. The dual-path probe in `_get_search_field()` now tries grouped → flat → sidebar in order, caches the first hit, and picks up future toolbar variants without code changes if needed.
- **TestUIPrimitives** — 13 new mock-based unit tests covering each new internal primitive (`_focus_search_field`, `_wait_for_top_results`, `_parse_top_results`, `_find_top_result_position`, `_hover_then_click_subelement`, `_verify_track_playing`).

### Changed

- **UI automation refactored onto shared primitives** — `applescript.py` now exposes a small set of internal primitives that compose into every `ui_*` public entrypoint. Each macOS-specific quirk (toolbar layout variants, autocomplete popover dismissal, hover-then-click row mismatches, post-click verification timing) gets fixed in exactly one place. Public API is unchanged. `ui_search_catalog` shrank from ~150 lines to ~12; `ui_play_result` and `ui_add_to_library` are now thin wrappers around `_hover_then_click_subelement` (which polls for the inner sub-element to appear and CoreGraphics-clicks its exact pixel position — solving the play-checkbox-clicks-wrong-row bug along the way).
- **`_try_ui_catalog_play` helper extracted** — three duplicated UI-Catalog play branches in `_play_from_catalog` (server.py) collapsed into one helper with `source_label` + `prefix` parameters. The `(False, msg)` vs `(False, None)` return discriminates "UI tried and failed" (surface the inline `[UI Catalog failed: ... ] Falling back —` reason) from "UI not available" (fall through to next path) — preserving exact previous behavior of all three call sites.
- **Search popover self-heal** — when results don't appear within ~1.2s after Enter, the autocomplete popover may still be covering them; the poll loop now sends one recovery Enter to dismiss it (matches the manual "two Enters" Eric observed). Replaces the previous fixed 4-second sleep, so search returns as soon as results render.

### Fixed

- **Search field path discovery now used everywhere** — `ui_search_catalog`'s consolidated AppleScript previously hardcoded `text field 1 of group 1 of toolbar 1 of window "Music"` instead of calling `_get_search_field()`. On macOS 26 builds where the toolbar lacks `group 1` (the new flat variant above), the search would error immediately with no fallback. Search now resolves the path at call time using the same probe everything else uses.
- **Race-resistant catalog play** — `ui_play_result` previously re-found the result row by description in a second AppleScript and called `click checkbox 1 of e`, which sometimes landed on the wrong row when descriptions were similar (resulting in "Clicked play but got 'Other Track' instead of 'Target Track'"). The new path queries the play checkbox's exact pixel position after hover and CoreGraphics-clicks at that pixel — deterministic, no AppleScript element-resolution ambiguity. Verified: same flow that intermittently played the wrong track now plays the requested one reliably.
- **Result waits are now poll loops** — fixed sleeps of 1.5s (post-hover) and 2.0s (post-click) replaced with poll-for-state loops. Best case 10× faster on a responsive Music.app; worst case identical to the old fixed sleep.

### Internal

- Net code change: ~+961 / −193 across `applescript.py`, `server.py`, and the test suite. `applescript.py` UI-automation section is materially smaller and more readable after the duplication collapse. Test count: 301 → 315 (+13 new + 1 toolbar variant).

## [0.9.6] - 2026-05-01

### Fixed

- **Dual-path search-field probe supports both macOS 15 and macOS 26 (Tahoe)** — on macOS 26, the Music.app search field moved from the sidebar outline row to `text field 1 of group 1 of toolbar 1 of window "Music"`. Rather than hardcoding either path, `_get_search_field()` probes for the toolbar element at runtime using an AppleScript `exists` check and falls back to the sidebar path when not found. Result is cached per server session so the probe runs at most once. Verified on macOS 15 (sidebar path correctly detected); toolbar path validated by horrorshow75 on macOS 26 (Tahoe). Diagnosed and reported by horrorshow75 on Reddit.
- **Catalog result type-line parser handles macOS 26 extra static text node** — macOS 26 prepends an empty static text element inside each result row, shifting the type line (e.g. "Song · Radiohead") from the second to the third static text. The old code used a fixed `item 2` index; the new code iterates and picks the first static text containing the middle-dot separator `·`, making it version-agnostic.
- **Hover dwell increased and nudge added at 3 UI-interaction sites** — on macOS 26, `CGEventMouseMoved` events posted to the same coordinates as the previous position are silently dropped, so hover-dependent buttons (Add to Library, play checkbox) never appeared. A small 2-pixel nudge move before the final position guarantees a real delta and event delivery. Dwell increased from 0.5–1.0 s to 1.5 s at all three sites.

## [0.9.5] - 2026-04-29

### Fixed

- **`library(action="search")` no longer leaks "Developer token not found" on tokenless macOS when the search returns zero hits** — same bug class as v0.9.3 / v0.9.4, missed by both sweeps. The early-return guard in `_library_search` was `if success and results:`, which fails on a clean empty list and falls through to the API path. On a tokenless macOS host, that path raises `FileNotFoundError("Developer token not found...")` for what was actually just "song's not in your library." A Claude session reading the leaked error then (correctly) tells the user to run `applemusic-mcp generate-token` and `applemusic-mcp authorize` — sending tokenless users back down the developer-account rabbit hole the README explicitly says they don't need. Reported on Reddit by horrorshow75 immediately after testing v0.9.4. Fix: empty AS results now return a hint pointing to `catalog(action='search')` instead of cascading to the API. When a token IS configured the cascade still fires (the API may see cloud-synced tracks AS hasn't seen yet).

### Added

- **`library(action="add")` now works tokenlessly on macOS via UI automation** — the actual root cause of horrorshow75's report. His Claude session likely tried `library(action="add", track="<song>")` to add catalog tracks to library *before* adding to playlist, and the API-only `_library_add` path leaked the developer-token error. The README has always promised tokenless macOS works for "most features" — `library(action="add")` was a gap. New helper `_library_add_track_via_ui` orchestrates `asc.ui_search_catalog` + `asc.ui_add_to_library` (the same primitives `ui_add_to_playlist` already uses). For tracks by name on a tokenless macOS host, the function now actually completes the add instead of returning a misleading auth error.
- **Tool-routing hints when error suggests user is in the wrong place** — `library(action="search")` empty-result message now points at `catalog(action='search')`. `playlist(action="add")` "Track not found" without `auto_search` now suggests setting `auto_search=True`. Tool docstrings updated so a Claude session reading the registry alone (before any error) knows when to use which action.
- **SKILL.md "Tool routing" section** — table mapping user goals to the right MCP action, with explicit note that "No songs found in library" is NOT a hint to set up an API token.

### Internal

- 8 new regression tests across 2 new test classes (`TestLibrarySearchEmptyDoesNotLeakToken`, `TestLibraryAddUiOnTokenlessMacos`) covering the empty-AS cascade case, the UI library-add happy path, UI-search-empty and album-input fallbacks, and the catalog-ID-without-token guard.
- Pre-fix sweep covered every `if APPLESCRIPT_AVAILABLE:` block in server.py for similar empty-cascade patterns (an Explore subagent did the first pass; a feature-dev:code-reviewer agent independently re-swept to verify). Only `_library_search` was vulnerable — all other sites either return "no results" directly on empty AS or have no API fallback at all.

## [0.9.4] - 2026-04-29

### Fixed

The v0.9.3 sweep missed several callsites in the same bug class — tokenless macOS paths leaking "Developer token not found" when AppleScript failed or when an API call sat upstream of an AS-only path. A user reported on Reddit that `playlist(action="create")` still surfaced the misleading token error. Each callsite below is now fixed individually:

- **`_playlist_create` (`playlist(action="create")`)** — no longer cascades to the API path on AS failure. AS error surfaces directly via `_format_applescript_error` with actionable guidance.
- **`_playlist_list` (`playlist(action="list")`)** — same fix. The API path returned a strict subset (only API-visible playlists), so cascading wasn't even useful on macOS.
- **`_library_browse` (`library(action="browse")`)** — same shape, same fix. Caught in the second review pass.
- **`_playlist_copy` (`playlist(action="copy")`)** — refactored to defer `get_headers()` to the API-mode (by-ID) branch only. AS-mode (by-name) is now strictly tokenless on macOS.
- **`_playlist_add` track-ID path** — `playlist(action="add", track="<catalog_id>")` requires the API to resolve metadata, but previously called `get_headers()` unconditionally. Now gated on `_has_developer_token()` with a specific "use track name instead" message when no token is configured.
- **`_playlist_add` album path** — `playlist(action="add", album="X")` requires the API to fetch the album's tracklist. Same gate, same shape.
- **`_library_rate` gated fallthrough** — `rate(action="love"|"dislike")` AS failure now classifies before cascading. Environmental errors (Music.app not running, Automation denied, timeout) surface actionable messages; logic-level errors (track not found) still cascade so the catalog API can rate songs not downloaded locally.
- **`_library_rate` get/set + `_playlist_tracks` + `_playlist_search`** — AS failures now run through `_format_applescript_error` instead of surfacing raw osascript stderr. No token leak (these paths don't cascade), but the error message now tells users HOW to fix it (open Music.app, grant Automation permissions, etc.).

### Added

- **`asc.classify_error(text)`** — categorizes AppleScript error strings into stable categories (`music_not_running`, `automation_denied`, `timeout`, `syntax`, `unknown`) by matching numeric error codes (-609, -1743, -10810) and stable phrases (`Connection is invalid`, `not authorized`, `not allowed assistive`, etc.). `-1728` ("can't get") is deliberately left as `unknown` — it's a logic-level error (track/playlist doesn't exist), not environmental, so callers with legitimate API fallbacks can still cascade. Used to decide whether an AS failure should block API cascade (environmental errors do; logic errors don't).
- **`_format_applescript_error(raw, operation)`** — translates a raw AppleScript stderr into a user-facing actionable message. Tells users to open Music.app for `-609`, opens the path to System Settings → Privacy & Security → Automation for `-1743`, etc. Includes the operation context so users know which call surfaced the problem.
- **`_playlist_copy` AS-mode no longer requires a developer token** — refactored to defer `get_headers()` to the API-mode (by-ID) branch only. The AS-mode (by-name) branch is now strictly tokenless on macOS, matching the README's promise.

### Internal

- 27 new unit tests across 9 new test classes (verified by `grep -cE '^\s+def test_' tests/test_server.py` against origin/main: 143 vs 116) covering `classify_error` categorization (codes + phrases + unknown fallback), `_format_applescript_error` per-category messaging, and regression tests confirming none of the fixed callsites (`_playlist_create`, `_playlist_list`, `_library_browse`, `_library_rate` love/dislike, `_playlist_add` track-ID path, `_playlist_add` album path, `_playlist_copy`) leak the developer-token error on AS environmental failures, plus a test for the `"not allowed"` overmatch fix in the classifier. Total suite: 279 passed, 3 skipped (282 collected).
- Existing test `test_fallback_to_api_when_applescript_fails` was capturing the prior bad behavior — rewritten to assert the new contract: AS failure on macOS surfaces actionable error, not silent API cascade with misleading token error.
- SKILL.md updated with a "Common Failures" categorization table aligned with `classify_error` so a Claude session reading the skill teaches its user the same env-vs-logic error categorization the package now produces.

## [0.9.3] - 2026-04-27

### Fixed

- **One broken track no longer aborts library iteration** — `get_library_songs`, `search_library`, `search_playlist`, and the playlist-level loop in `library_snapshot` previously bailed on the first AppleScript error -1728 ("Can't get") thrown by an inaccessible track reference. The loop now wraps the per-track property reads in `try/on error` and skips the offending track instead of returning empty. When the AppleScript path silently bailed, `_library_search` would fall through to the API and surface a misleading "Developer token not found" — completely hiding what was actually wrong. Diagnosis credit: mik-rzo (PR #11, withdrawn before testing).
- **`_library_search` surfaces both failures when both paths fail** — when AppleScript fails AND the API call fails (or returns zero songs), the message now includes the AppleScript error alongside the API error so the real cause isn't hidden behind a misleading token message.
- **`_unified_auto_search_to_playlist` no-paths-available message is platform-aware** — replaced the legacy "need API token or macOS with Accessibility" with a darwin-specific "AppleScript unavailable (Music.app + Accessibility permissions required)" or non-darwin "API token required" so users see what's actually missing for their platform, not both.

### Added

- **`_has_developer_token()` feature-detection helper** — extracts the inline probe pattern from `_unified_auto_search_to_playlist` so future callsites can choose between API and AppleScript paths without raising the misleading token error. Returns False on any exception from `get_developer_token()`.
- **`_smart_as_add_track_to_playlist` verifies split-resolved adds** — when a "Song - Artist" combined input is split into candidates and one matches, `_verify_track_in_playlist` now confirms the right track actually landed before claiming success. On verify-fail returns False with a "may have landed; check manually" message rather than cascading to the next candidate (which could compound a second wrong-track add if iCloud sync is just slow). First-attempt success still skips verification — preserves latency profile and existing behavior for the common path.

### Internal

- Renamed local variable `shits` → `s_hits` in the library-sync poll loop. Cosmetic.
- Black formatter applied to `applescript.py` and `test_applescript.py` (split into separate prep commits so the logic diffs stay reviewable).
- Test `test_create_and_delete_playlist` made hermetic against leftover state — Music.app allows duplicate playlist names, so prior failed runs could leave a stale `_TEST_PLAYLIST_DELETE_ME_` that cascaded into future-run failures. Now drains by name before creating.
- 13 new unit tests covering the probe helper, split-resolved verify behavior, platform-aware error message, AppleScript per-track wrap presence in generated scripts, and AppleScript-error surfacing in `_library_search`.

## [0.9.2] - 2026-04-12

### Fixed

- **`playlist(action="add")` surfaced misleading "Developer token not found" on macOS** — when `auto_search=True` and the track couldn't be found in the local library, the fallback path unconditionally hit the API and bubbled the token error up, even though macOS has a full UI-automation catalog path that needs no API credentials. Now the auto-search fallback prefers API when a token is present, falls back to UI automation via `asc.ui_add_to_playlist` when not, and only returns a token-related error if both paths are genuinely unavailable.
- **API auto-search failed on non-API-created playlists** — `_auto_search_and_add_to_playlist` added the resolved track to the playlist via `POST /me/library/playlists/{id}/tracks`, which returns HTTP 500 for any playlist not originally created by the API (most user playlists). On macOS the playlist-add step now goes through AppleScript after polling `search_library` for iCloud→local sync propagation, so any playlist works. API playlist-add remains as a last-resort fallback for headless / non-macOS setups.
- **Empty-artist false-match in local sync poll** — the library-visibility check used a substring test that matched empty strings against anything; a track added with no artist metadata could select the wrong library hit. Now guards on a minimum-length artist and trusts the first name hit when artist is unusable.

### Added

- **Open-ended `track` input** — `playlist(action="add", track="Silvera - GOJIRA")` now works without a separate `artist` parameter. The new `_split_track_artist_candidates` helper splits on ` - ` and tries forward (Song - Artist) and reverse (Artist - Song) candidate pairs, plus last-dash variants for multi-dash names. Only activates when the caller provided no artist/album filter and the first lookup hit a "Track not found" error — explicit caller intent is always respected.
- **Post-add playlist verification** — both the API and UI auto-search paths now verify via `track_exists_in_playlist` that the intended track actually landed in the target playlist before claiming success. Catches two real failure modes: AppleScript propagation lag (retries once on verify miss) and silent UI misclicks where Music.app's search state led the automation to add the wrong song.
- **Error folding on cascade fail** — when both API and UI auto-search paths fail, the returned message now includes both reasons (`"{ui_error} (API attempt: {api_error})"`) so users can tell what broke where.
- **Tuning constants at module level** — `_LIBRARY_SYNC_DEADLINE_S`, `_LIBRARY_SYNC_TICK_S`, `_VERIFY_ATTEMPTS`, `_VERIFY_DELAY_S` for easy adjustment.
- **7 unit tests** for `_split_track_artist_candidates` covering forward/reverse forms, no-separator, `Jay-Z`-style plain hyphens, multi-dash splits, whitespace trimming, and empty-part rejection.

## [0.9.1] - 2026-04-05

### Added

- **Slash-separated folder paths** — `create(folder="Summer/Chill/Deep")` creates nested folder hierarchies. Works with `move`, `delete`, and `create`. Intermediate folders created automatically.
- **`path` action** — `playlist(action="path", playlist="Road Trip")` returns the full path like `Summer/Chill/Road Trip`. No args shows the full folder hierarchy (macOS).
- **Move-out-of-folder** — `move(playlist="...", folder="")` moves a playlist back to the top level (macOS).
- **API fallback for folder creation** — `create(folder="...")` works on non-macOS via `POST /v1/me/library/playlist-folders` (single-level only).
- **Folder-into-folder nesting** — Moving folders into other folders works via the shared playlist lookup helper.
- Audit log display for `move_to_root` entries.
- `get_playlist_parent` renamed to `get_playlist_path` — returns full slash-separated path instead of just immediate parent.
- Integration tests for nested folder creation, move-to-root, get-playlist-path, folder tree.

### Fixed

- **Security: AppleScript injection via newline characters** — `_escape_for_applescript()` now strips `\n`, `\r`, and `\t` from all user input. Previously, a newline in a playlist/folder name could break out of an AppleScript string literal. Affects all versions prior to 0.9.1.

### Changed

- **Snapshot format** — Playlists in snapshots now include folder path info (`{"folder": "...", "tracks": [...]}`). The `library_diff` function handles both old (list) and new (dict) formats for backward compatibility. Snapshots also track folder additions/removals.

## [0.9.0] - 2026-04-04

### Added

- **Playlist folder management** — Create, delete, rename, and move playlists into folders via AppleScript. Contributed by @jamisonbryant in PR #4.
- **Unified folder parameter** — `create(folder="...")` creates a folder. `create(name="...", folder="...")` creates a playlist inside a folder. `delete(folder="...")` and `rename(folder="...", new_name="...")` target folders explicitly. `move(playlist="...", folder="...")` moves a playlist into a folder.
- **Audit log for preferences** — `config(action="set-pref")` changes are now logged.
- **Audit log for folder operations** — create, delete, rename, and move folder operations logged.
- **Audit log rotation** — Log file automatically rotates at 10 MB to prevent unbounded growth.

### Changed

- `create_folder` action still works for backward compatibility but `create(folder="...")` is the preferred form.
- Playlist lookup (`_find_playlist_applescript`) now falls back from user playlists to folder playlists (exact then partial match).

## [0.8.1] - 2026-04-03

### Fixed

- **No credentials? No crash.** Server now starts without Apple Developer credentials. AppleScript features (playback, library, playlists) work out of the box. API features (catalog search, recommendations) fail gracefully at call time instead of crashing on startup.

## [0.8.0] - 2026-03-27

### Added

- **UI Catalog Free Tier** — catalog search, add-to-library, and play from search results all work without an API token via Music.app UI automation. Falls back automatically when API is unavailable.
- **Library Snapshots** — `library(action="snapshot")` captures full library state (tracks, playlists, playback) as a baseline. Subsequent calls diff against it. Sub-commands via `query`: `new`, `history`, `list`, `delete`.
- **Audit logging for playback** — all play, pause, skip, volume, shuffle, repeat, and AirPlay operations now logged to the audit log.
- **UI add-to-playlist** — composite flow: search catalog via UI, add to library via hover+click, wait for iCloud sync, then add to playlist via existing AppleScript backend.

### Notes

- UI automation features require macOS with a display (not headless), Music.app visible, and Accessibility permissions for System Events.
- Library snapshots store one full baseline + lightweight diffs. Diffs auto-rotate at 50.
- Search results show Top Results only (not full catalog categories).

## [0.7.0] - 2026-03-26

### Added

- **URL playback** — `playback(action="play", url="...")` plays any Apple Music URL directly. Supports albums, editorial playlists, personal playlists, and specific songs via `?i=` parameter. Uses UI scripting to auto-click the Play/Shuffle button across different page layouts.
- **Specific song playback via `?i=`** — Album URLs with `?i=songId` find the highlighted track row, hover via CoreGraphics to reveal the per-track play checkbox, and click it. Auto-scrolls off-screen tracks into view.
- **Song URL conversion** — `/song/` URLs are automatically converted to `/album/?i=` format via the Apple Music API when available. Without API, returns a helpful error with the correct URL format.
- **Shuffle support for URL playback** — `playback(action="play", url="...", shuffle=True)` clicks the Shuffle button instead of Play.
- Zero new dependencies — CoreGraphics mouse events generated via `osascript -l JavaScript` (JXA).

### Notes

- URL playback requires macOS with a display (not headless), Music.app visible (not minimized), and Accessibility permissions for System Events.
- For `?i=` song playback, the mouse cursor will briefly move to click the track row.
- Inspired by [PR #2](https://github.com/epheterson/mcp-applemusic/pull/2) from @hummusonrails.

## [0.6.1] - 2026-03-06

### Fixed

- **Album param dumps entire album into playlist** — When both `track` and `album` are provided to `playlist(action="add")`, the `album` param now acts as a disambiguation filter instead of adding all tracks from the album. Album-only adds (no `track`) still work as before.
- **Artist disambiguation picks wrong version** — `add_track_to_playlist` now uses exact artist match (`artist is`) first, falling back to partial match (`artist contains`) only if exact fails. Prevents "The Wiggles" from matching "Dorothy the Dinosaur & The Wiggles".
- **Library IDs fail with 403 on non-API playlists** — Library IDs (e.g., `i.abc123`) now correctly route through AppleScript for playlists not created via the API, instead of falling through to the API endpoint which rejects them.

### Improved

- `add_track_to_playlist` now accepts an optional `album` parameter for disambiguation when multiple versions of a track exist in the library.
- AppleScript add responses now include album and artist info for better feedback (e.g., "Added Hot Potato (Ready, Steady, Wiggle!) by The Wiggles").

## [0.6.0] - 2026-01-06

### Breaking Changes

**MCP Tool Consolidation** - Reduced from 37 to 5 action-based dispatchers to minimize MCP context footprint (80%+ reduction):

#### Playlist Operations → `playlist(action=...)`

| Old Tool | New Call |
|----------|----------|
| `get_library_playlists()` | `playlist(action="list")` |
| `get_playlist_tracks(playlist, ...)` | `playlist(action="tracks", playlist=playlist, ...)` |
| `search_playlist(query, playlist)` | `playlist(action="search", query=query, playlist=playlist)` |
| `create_playlist(name, description)` | `playlist(action="create", name=name, description=description)` |
| `add_to_playlist(playlist, ...)` | `playlist(action="add", playlist=playlist, ...)` |
| `copy_playlist(source, new_name)` | `playlist(action="copy", source=source, new_name=new_name)` |
| `remove_from_playlist(...)` | `playlist(action="remove", ...)` _(macOS only)_ |
| `delete_playlist(name)` | `playlist(action="delete", name=name)` _(macOS only)_ |

#### Library Operations → `library(action=...)`

| Old Tool | New Call |
|----------|----------|
| `search_library(query, ...)` | `library(action="search", query=query, ...)` |
| `add_to_library(track, album, ...)` | `library(action="add", track=track, album=album, ...)` |
| `get_recently_played(...)` | `library(action="recently_played", ...)` |
| `get_recently_added(...)` | `library(action="recently_added", ...)` |
| `browse_library(item_type, ...)` | `library(action="browse", item_type=item_type, ...)` |
| `rating(rate_action, ...)` | `library(action="rate", rate_action=rate_action, ...)` |
| `remove_from_library(...)` | `library(action="remove", ...)` _(macOS only)_ |

#### Catalog Operations → `catalog(action=...)`

| Old Tool | New Call |
|----------|----------|
| `search_catalog(query, ...)` | `catalog(action="search", query=query, ...)` |
| `get_album_tracks(album, ...)` | `catalog(action="album_tracks", album=album, ...)` |
| `get_song_details(song_id)` | `catalog(action="song_details", song_id=song_id)` |
| `get_artist_details(artist)` | `catalog(action="artist_details", artist=artist)` |
| `get_song_station(song_id)` | `catalog(action="song_station", song_id=song_id)` |
| `get_genres()` | `catalog(action="genres")` |

#### Discovery → `discover(action=...)`

| Old Tool | New Call |
|----------|----------|
| `get_recommendations(...)` | `discover(action="recommendations", ...)` |
| `get_heavy_rotation(...)` | `discover(action="heavy_rotation", ...)` |
| `get_charts(chart_type)` | `discover(action="charts", chart_type=chart_type)` |
| `get_artist_top_songs(artist)` | `discover(action="artist_top_songs", artist=artist)` |
| `get_similar_artists(artist)` | `discover(action="similar_artists", artist=artist)` |
| `get_search_suggestions(term)` | `discover(action="search_suggestions", term=term)` |
| `get_personal_station()` | `discover(action="personal_station")` |

#### Configuration → `config(action=...)` _(unchanged)_

Playback tools (`play`, `playback_control`, `playback_settings`, `get_now_playing`) remain unchanged.

**Rationale:** Reduces MCP context overhead from 37 tools to 5 dispatchers, enabling more efficient token usage for Claude and other LLM clients. Each dispatcher accepts a superset of parameters and routes to internal implementation functions.

**Migration:** All functionality preserved. Update MCP client code to use action-based API.

### Added

- **Storefront parameter for discover actions** - All catalog-based discover actions (`charts`, `top_songs`, `similar_artists`, `song_station`) now accept an optional `storefront` parameter to query other regions without modifying your default storefront setting. No more 3-step workflow for international queries!
  ```python
  discover(action="charts", chart_type="songs", storefront="it")  # Italy charts
  ```

- **Album details action** - New `catalog(action="album_details")` provides complete album information including metadata and full track listing in a single call. Eliminates the need for a 2-step workflow (search → get tracks).
  ```python
  catalog(action="album_details", album="GNX", artist="Kendrick Lamar")
  # Returns: metadata (artist, release date, genre, label) + full track listing
  ```

- **Rename playlist action** - New `playlist(action="rename")` allows renaming playlists in-place without creating a copy (macOS only).
  ```python
  playlist(action="rename", playlist="Old Name", new_name="New Name")
  # Much cleaner than copy + delete workflow
  ```

### Fixed

- **Recommendations limit parameter** - The `discover(action="recommendations", limit=N)` action now correctly respects the `limit` parameter. Previously returned all 77 items regardless of limit.

- **README documentation errors**:
  - Fixed action name: `artist_top_songs` → `top_songs`
  - Fixed parameter name in `reveal_in_music`: `track_name` → `track`

### Changed

- **Trimmed tool docstrings** - Reduced verbose multi-line docstrings to concise 1-2 line summaries to further reduce MCP context footprint (commit 0984338)
- **Action normalization** - All dispatchers normalize action names: `action.lower().strip().replace("-", "_")` allows both "recently-played" and "recently_played"
- **Consistent error messages** - All dispatchers validate required parameters and provide helpful error messages with valid action lists

### Improved

- Enhanced album resolution - All album lookup operations now use fuzzy matching for improved flexibility
- Better album support - User can provide album name, ID, or any identifier; the system resolves to the optimal format for each operation

## [0.4.3] - 2026-01-05

### Added

- **Fuzzy matching for all entity types** - Unified fuzzy matching across playlists, tracks, and albums:
  - 3-pass algorithm: exact match → partial substring → fuzzy (normalized)
  - Transformations: lowercase, diacritics removal, "and" ↔ "&", emoji stripping, apostrophe normalization
  - Partial-after-normalization support: "Sgt Peppers" matches "Sgt. Pepper's Lonely Hearts Club Band"
  - AppleScript fuzzy resolution: emoji playlists resolve correctly ("My Mix" → "🎵 My Mix")
  - Fuzzy match info shown in output when non-exact match used

- **ResolvedPlaylist dataclass** - All playlist operations now use structured resolution:
  - `api_id` - p.XXX ID for API calls (fast, cross-platform)
  - `applescript_name` - Actual playlist name for AppleScript (required for remove operations)
  - `fuzzy_match` - Details about any fuzzy matching performed
  - Eliminates tuple unpacking bugs and provides type safety

- **Search result deduplication** - `search_catalog` and `search_library` now deduplicate by track ID

- **Comprehensive integration tests** - 15 new tests covering:
  - API-only mode (first 2, 5, 10 user actions)
  - macOS-only mode (AppleScript-preferred operations)
  - Combined mode (routing logic, fallback behavior)
  - Fuzzy matching workflows (playlists, tracks, albums)
  - Power user workflows (album operations, copy playlist, deduplication)

### Fixed

- **API/AppleScript routing** - Functions now correctly prefer API when `api_id` is available:
  - `get_playlist_tracks`, `search_playlist`, `copy_playlist`, `add_to_playlist`
  - Previously incorrectly preferred AppleScript even when API ID was available

- **Fallback logic in fuzzy matching** - Fixed condition that checked if filtered list was empty instead of whether a match was found

- **Variable shadowing in `remove_from_playlist`** - Renamed internal variable to avoid shadowing the resolved playlist

### Changed

- **DRY fuzzy matching** - Extracted `_fuzzy_match_entity()` generic function used by:
  - Playlist resolution (`_find_api_playlist_by_name`)
  - Track matching (`_find_matching_catalog_song`)
  - Album matching (`_find_matching_catalog_album`)

- **Performance optimization** - Fuzzy matching uses 3-pass approach:
  - Pass 1: Exact match (O(n), no normalization) - fastest
  - Pass 2: Partial match (O(n), substring only) - fast
  - Pass 3: Fuzzy match (normalization, only if needed) - slower but thorough

## [0.4.2] - 2026-01-02

### Fixed

- **add_to_playlist regression** - v0.4.1's API-first playlist resolution broke library track lookup. "Four Tops" couldn't find "The Four Tops" because AppleScript mode (which does partial matching on library) was skipped in favor of API mode (which only searched catalog).

### Changed

- **add_to_playlist prefers AppleScript on macOS** - When user provides track names, now uses AppleScript mode (searches library directly with partial matching) instead of forcing API mode. API mode only used for explicit playlist IDs or track IDs.

### Added

- **`_find_track_id()` helper** - Canonical way to find a track: searches library first, then catalog. Used as fallback when API mode is needed.
- **`_search_library_songs()` helper** - Matches `_search_catalog_songs()` for consistency.

## [0.4.1] - 2026-01-01

### Added

- **Pagination with `offset` parameter** - Skip first N items in `get_playlist_tracks`, `get_album_tracks`, `browse_library`:
  ```python
  get_playlist_tracks(playlist="Mix", limit=50, offset=100)  # Get tracks 101-150
  ```
- **`_find_api_playlist_by_name()`** - New helper to look up `p.XXX` playlist IDs from names via API (case-insensitive, exact match prioritized)
- **`_apply_pagination()` helper** - DRY pagination logic for all listing tools
- **Catalog/library ID support for removal** - `remove_from_playlist` and `remove_from_library` now accept any ID type via cache lookup

### Changed

- **20x faster playlist queries for shared tracks** - Playlists with Apple Music subscription content now resolve via API instead of slow AppleScript per-track iteration (~29s → ~1.6s for 432-track playlist)
- **API-first playlist name resolution** - `_resolve_playlist()` now looks up API playlist ID by name before falling back to AppleScript
- **Performance stats in output** - `get_playlist_tracks` API path now shows timing and API call count
- **Improved pagination display** - Shows "X-Y of Z tracks" when paginating, simple count otherwise
- **Cache stores track metadata** - Name, artist, album now cached alongside explicit status for ID-to-name lookups
- **Slimmed tool docstrings** - Removed verbose format detection examples, kept essential info

### Fixed

- **Offset shadowing bug** - When `fetch_explicit=True` on AppleScript path, internal API pagination loop overwrote the function's offset parameter, causing wrong headers like "401-432 of 432" when no pagination was requested

## [0.4.0] - 2025-12-30

### Breaking Changes

**Tool consolidation** - Reduced from 40 to 37 tools:

| Removed | Replacement |
|---------|-------------|
| `play_track` | `play(track="...")` |
| `play_playlist` | `play(playlist="...")` |
| `get_music_videos` | `search_catalog(types="music-videos")` |
| `get_storefronts` | `config(action="list-storefronts")` |
| `seek_to_position` | `playback_control(action="seek", seconds=...)` |

### Added

- **Unified `play` tool** - Play tracks, playlists, or albums with one tool:
  ```python
  play(track="Hey Jude")                    # play a track
  play(playlist="Road Trip", shuffle=True)  # shuffle a playlist
  play(album="Abbey Road", artist="Beatles") # play an album
  ```

- **Album playback** - New `album` parameter in `play` tool

- **Music video search in catalog** - `search_catalog(types="music-videos")` or leave query empty for featured videos

### Changed

- **Enhanced `get_now_playing`** - Now includes player state (playing/paused/stopped)

- **Expanded preference scope**:
  - `clean_only` now works in `search_library` and `browse_library` (was only `search_catalog`)
  - `fetch_explicit` now works in `search_library` and `browse_library` (was only `get_playlist_tracks`)

### Fixed

- **Documentation** - Removed ghost tool `get_player_state` that never existed in code

## [0.3.0] - 2025-12-29

### Breaking Changes

This release introduces a **unified parameter architecture** where entity parameters (track, album, artist) accept any format with automatic detection. Old parameter names are replaced:

| Tool | Old Parameters | New Parameters |
|------|----------------|----------------|
| `add_to_playlist` | `ids`, `track_name`, `tracks` | `track`, `album` |
| `add_to_library` | `ids`, `track_name`, `tracks` | `track`, `album` |
| `remove_from_playlist` | `ids`, `track_name`, `tracks` | `track` |
| `remove_from_library` | `ids`, `track_name`, `tracks` | `track` |
| `rating` | `song_id`, `track_name` | `track` |
| `play_track` | `track_name` | `track` |
| `get_album_tracks` | `album_id` | `album` |
| `get_artist_details` | `artist_name` | `artist` |
| `get_artist_top_songs` | `artist_name` | `artist` |
| `get_similar_artists` | `artist_name` | `artist` |

### Added

- **Universal input detection** - All entity parameters auto-detect format:
  - JSON array: `track='[{"name":"Hey Jude","artist":"Beatles"}]'`
  - Prefixed IDs: `track="i.ABC123"` (library), `playlist="p.XYZ789"`
  - CSV names: `track="Hey Jude, Let It Be"`
  - Catalog IDs: `track="1440783617"` (10+ digits)
  - Persistent IDs: `track="ABC123DEF456"` (12+ hex chars)
  - Names: `track="Hey Jude"` (triggers search)

- **Album support for playlists** - Add entire albums to playlists:
  ```python
  add_to_playlist(playlist="Road Trip", album="Abbey Road", artist="Beatles")
  add_to_playlist(playlist="Mix", album="1440783617")  # by catalog ID
  ```

- **Album by name lookup** - `get_album_tracks` now accepts album names:
  ```python
  get_album_tracks(album="Abbey Road", artist="Beatles")  # search by name
  get_album_tracks(album="1440783617")  # catalog ID still works
  get_album_tracks(album="l.ABC123")    # library ID still works
  ```

- **Artist by ID** - `get_artist_details`, `get_artist_top_songs`, `get_similar_artists` now accept catalog IDs:
  ```python
  get_artist_details(artist="136975")       # by catalog ID
  get_artist_details(artist="The Beatles")  # by name still works
  ```

- **Extended cache** - Cache now stores albums and name index:
  - Cache file renamed from `track_cache.json` to `cache.json`
  - Stores album metadata (name, artist, track count, year)
  - Name index for reverse lookups (name+artist → ID)
  - Automatic migration from legacy format

### Changed

- **Simplified API surface** - Each tool now has 1-2 main parameters instead of 3-5 mutually exclusive ones
- **Consistent naming** - All tools use `track`, `album`, `artist` parameter names consistently
- **Detection order priority**: JSON → prefixed ID → CSV → catalog ID → persistent ID → name

### Migration Guide

```python
# Before (0.2.x)
add_to_playlist(playlist_name="Mix", track_name="Hey Jude", artist="Beatles")
add_to_playlist(playlist_name="Mix", ids="1440783617")
add_to_playlist(playlist_name="Mix", tracks='[{"name":"Hey Jude","artist":"Beatles"}]')

# After (0.3.0) - all equivalent, auto-detected
add_to_playlist(playlist="Mix", track="Hey Jude", artist="Beatles")
add_to_playlist(playlist="Mix", track="1440783617")
add_to_playlist(playlist="Mix", track='[{"name":"Hey Jude","artist":"Beatles"}]')

# New: add albums to playlists
add_to_playlist(playlist="Mix", album="Abbey Road", artist="Beatles")

# New: get album tracks by name
get_album_tracks(album="Abbey Road", artist="Beatles")
```

### Documentation

- **Restructured README** - Quick Start (macOS) section now comes first with zero-config setup
- **Clearer platform guidance** - Windows/Linux users directed to API Setup section
- **Better usage examples** - Organized by category (playlist management, discovery, API features)
- **MCP link added** - Links to modelcontextprotocol.io for newcomers
- **Token expiration clarity** - Notes that warnings appear 30 days before expiration

## [0.2.10] - 2025-12-23

### Fixed

- **`auto_search` now works with batch add** - JSON tracks mode (`tracks='[...]'`) now falls back to auto_search when tracks aren't found in library
- **DRY refactoring** - Consolidated auto_search logic into `_auto_search_and_add_to_playlist()` helper (~100 lines reduced to ~15)

### Changed

- **Unified playlist parameters** - All playlist-related tools now accept a single `playlist` parameter:
  - Starts with `p.` → playlist ID (API mode, cross-platform)
  - Otherwise → playlist name (AppleScript, macOS only)
  - Affects: `get_playlist_tracks`, `add_to_playlist`, `remove_from_playlist`, `search_playlist`
  - `copy_playlist` uses `source` parameter with same auto-detection
- **Unified ID parameters** - Simplified ID parameters across tools:
  - `add_to_library`: `catalog_ids` → `ids` (auto-detects catalog/library IDs), added `type` param for albums
  - `add_to_playlist`: `track_ids` → `ids` (auto-detects catalog/library IDs)
  - `remove_from_playlist`: `track_ids` → `ids`
  - `remove_from_library`: `track_ids` → `ids`
- **ID auto-detection** - New `_detect_id_type()` helper identifies ID types:
  - All digits → catalog ID
  - Starts with `i.` → library ID
  - Starts with `p.` → playlist ID
  - Otherwise → persistent ID (hex)
- **README features table sorted** - Double-checkmark features (both macOS and API) now listed first

## [0.2.9] - 2025-12-23

### Added

- **Audit logging for destructive operations** - All library/playlist modifications now logged:
  - Logs to `~/.cache/applemusic-mcp/audit_log.jsonl`
  - Operations: add_to_library, remove_from_library, add_to_playlist, remove_from_playlist, create_playlist, delete_playlist, copy_playlist, rating
  - View via `config(action="audit-log")`, clear via `config(action="clear-audit-log")`
  - Includes undo hints for recovery guidance
- **JSON `tracks` parameter for `add_to_playlist`** - Consistent with `add_to_library`:
  - `add_to_playlist(playlist_name="Mix", tracks='[{"name":"Song","artist":"Artist"},...]')`
  - Supports multiple tracks with different artists in a single call

### Changed

- **Renamed `system` tool to `config`** - Better reflects purpose (configuration, preferences, cache management)
- **Improved limit parameter docs** - Now says "default: all" instead of "0 = all" to discourage explicit 0
- **DRY refactoring of track operations** - Extracted common patterns into reusable helpers:
  - `_split_csv()` - Consistent comma-separated value parsing
  - `_parse_tracks_json()` - Standardized JSON tracks array parsing
  - `_validate_track_object()` - Unified track object validation
  - `_find_matching_catalog_song()` - Shared catalog search with partial matching
  - `_build_track_results()` - Consistent success/error message formatting
  - Reduced code duplication across `add_to_library`, `add_to_playlist`, `remove_from_library`, `remove_from_playlist`

## [0.2.8] - 2025-12-23

### Added

- **Configurable storefront via system tool** - Set your Apple Music region:
  - `system(action="set-pref", preference="storefront", string_value="gb")` - Set UK region
  - `system(action="list-storefronts")` - List all available regions
  - `system()` - Now shows current storefront in preferences
  - Supports all Apple Music storefronts (175+ countries)
  - Enables non-US users to get localized catalog results
- **`auto_search` preference now displayed** in `system()` info output

### Changed

- **Thread-safe track cache** - Singleton initialization now uses double-check locking pattern
- **Named constants for play_track retry loop** - Magic numbers extracted to descriptive constants:
  - `PLAY_TRACK_INITIAL_DELAY`, `PLAY_TRACK_RETRY_DELAY`, `PLAY_TRACK_MAX_ATTEMPTS`, `PLAY_TRACK_READD_AT_ATTEMPT`
- **Consolidated storefront functionality** - `get_storefronts()` tool still available, but `system(action="list-storefronts")` preferred

### Fixed

- **Request timeouts** - All 51 API calls now have 30-second timeout (prevents indefinite hangs)
- **Cache error logging** - Track cache load/save errors now logged instead of silently swallowed

## [0.2.7] - 2025-12-22

### Changed

- **`check_playlist` → `search_playlist`** - Renamed for clarity and enhanced:
  - Uses native AppleScript search on macOS (fast, same as Music app search field)
  - API path manually filters tracks (cross-platform support maintained)
  - Now searches album field in addition to name/artist
  - Better name reflects actual functionality

### Fixed

- **Album search** - API path now searches album field (was missing)

## [0.2.6] - 2025-12-22

### Added

- **Auto-search feature** - Automatically find and add tracks from catalog when not in library (opt-in):
  - New `auto_search` parameter for `add_to_playlist` (uses preference if not specified, default: false)
  - When track not in library: searches catalog → adds to library → adds to playlist (one operation!)
  - Uses optimized API flow: `/catalog/{catalog_id}/library` to get library ID instantly (no retry loop)
  - Includes API verification to confirm track added to playlist
  - Reduces 7-step manual process to 1 call
  - Set via `system(action="set-pref", preference="auto_search", value=True)` to enable by default
- **New `auto_search` preference** - Control automatic catalog search behavior (default: false, respects user choice)

### Changed

- **Partial matching everywhere** - ALL track operations now support partial name matching:
  - `add_track_to_playlist` - Changed from `is` to `contains` (CRITICAL FIX)
  - `love_track` - Now supports partial matching
  - `dislike_track` - Now supports partial matching
  - `get_rating` - Now supports partial matching
  - `set_rating` - Now supports partial matching
  - No more frustration with exact titles like "Song (Live at Venue, Date)"
- **Optimized auto_search flow** - Minimal API calls:
  1. Search catalog → get catalog_id
  2. Add to library via API
  3. Get library ID from `/catalog/{catalog_id}/library` (instant!)
  4. Get playlist ID from name (AppleScript, local)
  5. Add to playlist via API
  6. Verify via API

### Fixed

- **Critical:** `add_to_playlist` with track names required EXACT match (now uses `contains`)
  - Example: "Give Up the Funk" now finds "Give up the Funk (Tear the Roof Off the Sucker)"
  - Fixes the user's exact scenario where 7 attempts were needed to add one song

## [0.2.5] - 2025-12-22

### Added

- **Track metadata caching system** - Intelligent caching for stable track metadata:
  - Dedicated `track_cache.py` module with clean interface
  - Multi-ID indexing: caches by persistent IDs (AppleScript), library IDs (API), and catalog IDs (universal)
  - Stores stable fields only: explicit status and ISRC
  - Eliminates redundant API calls (90% reduction for repeated checks)
  - Extensible design for adding more stable fields
  - 10-20x speedup for subsequent playlist explicit status checks
  - Cache persisted to `~/.cache/applemusic-mcp/track_cache.json`
- **Explicit content tracking** - Comprehensive explicit status throughout:
  - `[Explicit]` marker in all track output formats (text, JSON, CSV)
  - `fetch_explicit=True` parameter for `get_playlist_tracks()` to fetch explicit status via API
  - `clean_only=True` parameter for `search_catalog()` to filter explicit content
  - AppleScript mode shows "Unknown" by default (contentRating not exposed)
  - API mode shows accurate "Yes"/"No" explicit status
- **User preferences system** - Set defaults for common parameters:
  - `fetch_explicit` - always fetch explicit status (default: false)
  - `reveal_on_library_miss` - auto-reveal catalog tracks in Music app (default: false)
  - `clean_only` - filter explicit content in catalog searches (default: false)
  - Set via `system(action="set-pref", preference="...", value=True/False)`
  - View current preferences via `system()` info display
  - Stored in `~/.config/applemusic-mcp/config.json`
  - See `config.example.json` for format
- **New `system` tool** - Comprehensive system configuration and cache management:
  - `system()` - show preferences, track cache stats, and export files
  - `system(action="set-pref", ...)` - update preferences
  - `system(action="clear-tracks")` - clear track metadata cache separately
  - `system(action="clear-exports")` - clear CSV/JSON export files separately
  - Shows cache sizes, entry counts, file ages
  - Replaces old `cache` tool with more intuitive naming
- **Partial playlist matching** - Smart playlist name matching with exact-match priority:
  - "Alice & Bob" now finds "🤟👶🎸 Alice & Bob"
  - Exact matches always prioritized over partial matches
  - Applied to all playlist operations via `_find_playlist_applescript()` helper
- **Comprehensive documentation**:
  - `CACHING.md` - Multi-ID caching architecture, E2E flow, performance analysis
  - `COMPOSITE_KEYS.md` - Why we use composite keys for AppleScript ↔ API bridging
  - `config.example.json` - Example configuration with preferences
- **Test suite expansion** - 30 new tests (120 total: 26 track cache, 4 preferences)

### Changed

- **Error messages cleaned up** - Removed redundant playlist names from error responses
- **Helpful guidance** - Error messages suggest `search_catalog` + `add_to_library` workflow when tracks not found
- **Tool parameters** - `fetch_explicit`, `clean_only`, `reveal` now use `Optional[bool]` to support user preferences
- **Asymmetry fixes** - Systematic review and fixes for add/remove inconsistencies:
  - **`remove_from_playlist` enhanced**:
    - **Partial matching fixed** - Now uses `contains` instead of `is` (no more exact match requirement!)
    - **Array support** - Remove multiple tracks at once (comma-separated names, IDs, or JSON array)
    - **ID-based removal** - Remove by persistent IDs via `track_ids` parameter
    - **Better output** - Shows removed count, lists successes and failures separately
  - **`remove_from_library` enhanced** - Now matches `add_to_library` capabilities:
    - **Array support** - Remove multiple tracks: `track_name="Song1,Song2"` or `track_ids="ID1,ID2"`
    - **ID-based removal** - Remove by persistent IDs via `track_ids` parameter
    - **JSON array support** - Different artists: `tracks='[{"name":"Hey Jude","artist":"Beatles"}]'`
    - **Flexible formats** - Same 5 modes as `remove_from_playlist`
  - **`search_library` parameter standardized** - Renamed `search_type` → `types` to match `search_catalog`
  - **`copy_playlist` name support** - Added `source_playlist_name` parameter for macOS users (matches other playlist operations)

## [0.2.4] - 2025-12-21

### Added

- **No-credentials mode on macOS** - Many features now work without API setup:
  - `get_library_playlists` - Lists playlists via AppleScript first
  - `create_playlist` - Creates playlists via AppleScript first
  - `browse_library(songs)` - Lists library songs via AppleScript first
  - New `get_library_songs()` AppleScript helper function
- **Test cleanup** - Automatically removes test playlists after test runs

### Changed

- **AppleScript-first approach** - macOS tools try AppleScript before falling back to API
- **README** - Documents no-credentials mode, simplified requirements

## [0.2.3] - 2025-12-21

### Changed

- **format=csv** - Inline CSV output in response (in addition to text/json/none)
- **export=none** - Consistent "none" default instead of empty string
- **play_track response prefixes** - Shows `[Library]`, `[Catalog]`, or `[Catalog→Library]` to indicate source
- **Featured artist matching** - `play_track` matches "Bruno Mars" in "Uptown Funk (feat. Bruno Mars)"
- **Catalog song reveal** - `reveal=True` opens song in Music app via `music://` URL (user clicks play)
- **Add-to-library retry** - Retries add at 5s mark in case first attempt silently failed
- **URL validation** - `open_catalog_song` validates Apple Music URLs before opening

## [0.2.2] - 2025-12-20

### Added

- **MCP Resources for exports** - Claude Desktop can now read exported files:
  - `exports://list` - List all exported files
  - `exports://{filename}` - Read a specific export file

### Changed

- **Tool consolidation (55 → 42 tools)** - The answer to life, the universe, and everything:
  - `browse_library(type=songs|albums|artists|videos)` - merged 4 library listing tools
  - `rating(action=love|dislike|get|set)` - merged 5 rating tools into one
  - `playback_settings(volume, shuffle, repeat)` - merged 4 settings tools
  - `search_library` - now uses AppleScript on macOS (faster), API fallback elsewhere
  - `airplay` - list or switch devices (merged 2 tools)
  - `cache` - view or clear cache (merged 2 tools)
- **Unified output format** - List tools now support:
  - `format="text"` (default), `"json"`, `"csv"`, or `"none"` (export only)
  - `export="none"` (default), `"csv"`, or `"json"` to write files
  - `full=True` to include all metadata
- **Extended iCloud sync wait** - `play_track` now waits ~10s for add-to-library sync (was ~7s)

## [0.2.1] - 2025-12-20

### Added

- **`remove_from_library`** - Remove tracks from library via AppleScript (macOS only)
- **`check_playlist`** - Quick check if song/artist is in a playlist (cross-platform)
- **`set_airplay_device`** - Switch audio output to AirPlay device (macOS)
- **`_rate_song_api`** - Internal helper for rating songs via API

### Changed

- **`love_track` / `dislike_track` now cross-platform** - Uses AppleScript on macOS, falls back to API elsewhere

- **play_track enhanced** - Now properly handles catalog tracks not in library:
  - `add_to_library=True`: Adds song to library first, then plays
  - `reveal=True`: Opens song in Music app for manual play
  - Clear messaging about AppleScript's inability to auto-play non-library catalog tracks
- **Code refactoring** - Extracted `_search_catalog_songs()` and `_add_songs_to_library()` internal helpers to reduce duplication

### Fixed

- Fixed `play_track` calling non-existent `reveal_in_music` (now correctly calls `reveal_track`)
- Replaced misleading `play_catalog_track` AppleScript function with honest `open_catalog_song`

## [0.2.0] - 2024-12-20

### Added

- **AppleScript integration for macOS** - 16 new tools providing capabilities not available via REST API:
  - Playback control: `play_track`, `play_playlist`, `playback_control`, `get_now_playing`, `seek_to_position`
  - Volume/settings: `set_volume`, `get_volume_and_playback`, `set_shuffle`, `set_repeat`
  - Playlist management: `remove_from_playlist`, `delete_playlist`
  - Track ratings: `love_track`, `dislike_track`
  - Other: `reveal_in_music`, `get_airplay_devices`, `local_search_library`
- **Clipped output tier** - New tier between Full and Compact that truncates long names while preserving all metadata fields (album, year, genre)
- **Platform Capabilities table** in README showing feature availability across macOS and Windows/Linux
- **Cross-platform OS classifiers** in pyproject.toml (Windows, Linux in addition to macOS)
- **Security documentation** for AppleScript input escaping

### Changed

- Renamed package from `mcp-applemusic-api` to `mcp-applemusic` (repo rename pending)
- Updated README with comprehensive macOS-only tools documentation
- Improved input sanitization: backslash escaping added to prevent edge cases in AppleScript strings
- Test count increased from 48 to 71 tests

### Fixed

- Exception handling in AppleScript module: replaced bare `except:` with specific exception types

## [0.1.0] - 2024-12-15

### Added

- Initial release with REST API integration
- 33 cross-platform MCP tools for Apple Music
- Playlist management (create, add tracks, copy)
- Library browsing and search
- Catalog search and recommendations
- Tiered output formatting (Full, Compact, Minimal)
- CSV export for large track listings
- Developer token generation and user authorization
- Comprehensive test suite (48 tests)
