# Apple Music (unofficial) for Claude

Manage your Apple Music library from Claude: search the catalog, build and edit playlists, add songs to your library, control playback and the Up Next queue. On a Mac it drives the Music app directly; on any OS it uses Apple's music APIs with your own Apple Music sign-in. Not affiliated with Apple.

This plugin runs the [applemusic-mcp](https://github.com/epheterson/applemusic-mcp) server (`uvx applemusic-mcp==<version> serve`, from PyPI) and adds a skill that tells Claude how to use it. Full documentation, setup and the source are in the [main README](https://github.com/epheterson/applemusic-mcp#readme).

## Install

In Claude Code:

```
/plugin marketplace add epheterson/applemusic-mcp
/plugin install applemusic-mcp@applemusic-mcp
```

## Setup

- **Mac, Music.app only:** nothing to set up. macOS asks once to let your Claude app control Music.
- **Apple's APIs and web playback:** run `uvx applemusic-mcp login` once. On a Mac it reads your signed-in music.apple.com session from Safari; on Windows and Linux it opens Chrome for you to sign in. [Signing in](https://github.com/epheterson/applemusic-mcp/blob/main/docs/sign-in.md) has the details.
- **Limit what it can do:** the plugin runs at the default level, `full`. To restrict it to `music`, `api` or `web`, add the server yourself with `serve --level`; see [configuration](https://github.com/epheterson/applemusic-mcp/blob/main/docs/configuration.md).

## What it reads, sends and stores

- **Network:** `uvx` downloads the pinned server from PyPI when it first runs. After that, only Apple: `music.apple.com`, `api.music.apple.com`, `amp-api.music.apple.com`, `js-cdn.music.apple.com` and `itunes.apple.com`. No telemetry, analytics or other services.
- **Credentials:** your Apple Music user token, read from your own Safari or Chrome sign-in, or an Apple developer key you supply. Sent only to Apple.
- **On your machine:** tokens in `~/.config/applemusic-mcp/` with owner-only permissions on macOS and Linux, and in the Windows Credential Locker on Windows; a Chrome profile for web playback in `~/.applemusic-mcp/`; a track cache, exports and an audit log of playlist and library changes in `~/.cache/applemusic-mcp/`. `uvx applemusic-mcp logout` signs out.
- **Changes it can make:** playlists and your library (add, remove, rename, delete), and playback. Library and playlist changes are written to the audit log; on a Mac, a deleted playlist's size and first 20 tracks are logged first.

## License

MIT. See [LICENSE](LICENSE).
