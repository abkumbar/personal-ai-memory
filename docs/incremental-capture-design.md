# Incremental capture: manifest and dedupe design

Status: steps 1 (manifest v2, migration, content_hash) and 2 (extraction watermark) built
2026-11-22; real state migrated for both. Step 3 (capture_sessions.py) built 2026-11-23: 107 sessions imported
(15 Claude Code, 92 Codex), launchd job installed in ~/Library/LaunchAgents and running every 15 min.
Step 4 (coverage report) built 2026-11-23, except the two pull-only items, which come
with step 5. Step 5 (browser-session pull) built
2026-11-23, then **shelved 2026-11-24**: Anthropic's Consumer Terms (s.3) and OpenAI's Terms of Use
both prohibit automated or programmatic extraction from their consumer apps, with no
personal-use exception. The receiver and extension are not in the public repo;
the pull-aware ingest, extract and report code is inert without pulls.
Step 6 (MCP `save_memory`) built 2026-11-24 and live the same day: gateway restarted, write-only
tokens `claude-save` (Claude Desktop) and `claude-code-save` (Claude Code) created, both apps
connected under the server name `vault`. First real save queued 2026-11-24 12:20 UTC.
2026-11-26: claude.ai (`claude-web-save`, Funnel URL plus a Request header) and ChatGPT web
(`chatgpt-save`, through an OpenAI Secure MCP Tunnel) also connected, and each made a real save.
Still open: the first full extraction of the 107 sessions.
Deploy lesson (2026-11-26): the publish watcher had kept its pre-step-6 code since 2026-11-20 and
ignored approved `_inbox/` saves until it was restarted. Restart long-running jobs after code
changes; see "After changing code (deploy)" in README.md.

## Goal

New conversations reach the vault without a manual export each time, from five capture paths:

| Path | Source key | Trust | Trigger |
|---|---|---|---|
| Official exports (ChatGPT, Claude, Grok) | `chatgpt`, `claude`, `grok` | Authoritative | You export weekly or monthly; `sync.py` picks it up from Downloads |
| Claude Code sessions | `claude_code` | Authoritative (local file) | launchd every 15 min, plus optional `SessionEnd` hook |
| Codex sessions | `codex` | Authoritative (local file) | Same launchd job |
| Browser-session pull | `chatgpt`, `claude` (same keys as exports) | Provisional | launchd hourly, reading via your logged-in browser |
| MCP `save_memory` | `mcp_save` | Not a conversation | On demand, from any connected app |

Every path hands `ingest.py` the same normalized conversation. Only the readers differ.

## What the current code does, and what has to change

- `state/manifest.json` is keyed by the bare source ID (`00000000-...`), and `run()` aborts if
  two exports share an ID. **Change:** key on `"<source>:<id>"`. Migrate once by prefixing each
  existing key with the `source` property of the note that has that `source_id`.
- `source_hash` hashes the raw export JSON. A browser pull returns the same conversation in a
  different JSON shape, so every pulled chat would look "changed" and later turn into a conflict
  when the export arrives. **Change:** add `content_hash`, a hash of the normalized message list
  (message ID, role, timestamp, visible text). Decide changed or unchanged on that.
- `extract.py` re-extracts the whole conversation when `source_hash` changes. That's fine for
  weekly exports but expensive for sessions that grow every hour (2 to 3 min per chunk).
  **Change:** keep a per-conversation watermark and extract only new messages, plus one message
  of overlap for context.

## Manifest entry (v2)

```json
"claude:00000000-1111-2222-3333-444444444444": {
  "source": "claude",
  "id": "00000000-1111-2222-3333-444444444444",
  "content_hash": "sha256 of normalized messages",
  "source_hash": "sha256 of raw record (kept for audit only)",
  "message_ids_hash": "sha256 of the ordered message IDs",
  "message_count": 42,
  "last_message_at": "2026-11-18T21:04:00Z",
  "updated_at": "2026-11-18T21:04:00Z",
  "via": "pull",
  "fidelity": "provisional",
  "first_seen": "2026-11-18T22:00:03Z",
  "last_seen": {"pull": "2026-11-19T05:00:01Z", "export": null},
  "render": 2,
  "body_hash": "sha256 of note body as last written"
}
```

`body_hash` and `render` keep their current meaning, so the never-overwrite-your-edits logic in
`sync_conversation` stays as it is.

## Dedupe and update rules

For an incoming conversation `c` and existing entry `e`:

1. **No entry:** create the note and the entry.
2. **Same `content_hash`:** no change. Update `last_seen[via]`, and if `via` is `export`, set
   `fidelity: authoritative`. Don't touch the note.
3. **Different hash, and `c` has the same messages plus more** (same IDs in order, then new
   ones): it grew. Re-render the note (same body-edit protection as today) and advance the
   extraction watermark from the old count.
4. **Different hash, and existing messages changed** (a branch was switched or an earlier message
   was edited):
   - If `c` comes from an export, or `e` is provisional: the incoming version wins. Re-render,
     and reset the watermark to the first changed message.
   - If `c` is a provisional pull and `e` is authoritative and newer: ignore it. A stale pull
     never overwrites an export.
5. **Out-of-order arrivals:** compare `updated_at`, and never replace a newer version with an
   older one, whichever path it came from.
6. **In the manifest but missing from the vault:** stays deleted, as it does today.

A provisional entry that no export has confirmed after two exports is listed in the coverage
report. It could be a chat you deleted, or a pull reader bug.

## Per-source notes

### Claude Code (`~/.claude/projects/<project>/<session-id>.jsonl`)
- ID: the session UUID (the filename). Skip `subagents/` files, or attach them to the parent.
- Keep `user` and `assistant` text. Drop `queue-operation`, tool results and file snapshots, or
  render them as collapsed extras the same way render 2 does.
- Ingest only after the session has been idle for 30 minutes, so a live session isn't
  re-rendered on every poll. A `SessionEnd` hook can trigger the ingest sooner.
- Watch out: sessions in this repo contain your own memory data. Flag them with
  `project: personal-memory-tooling` and default them to `access: private` like everything else.

### Codex (`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl.zst`)
- Files are zstd-compressed. Read them with `zstd -dc`, which is installed. Python's
  `zstandard` module isn't installed, so call the binary rather than adding a dependency.
- ID: the thread ID from `session_meta` or the filename. Title: `thread_name` from
  `~/.codex/session_index.jsonl` (95 indexed out of 126 files, so fall back to the first user
  message).
- Keep `response_item` records where `type == "message"` and `role` is `user` or `assistant`.
  **Drop `developer` messages:** they're system prompts and AGENTS.md text, not things you said.
  Also strip injected context blocks from user messages (environment context, AGENTS.md
  includes), the same way `injected_prompt_block` is labeled for Claude.
- `reasoning` items are encrypted, so skip them. Tool calls go in as extras.
- `session_meta` contains account identifiers. Don't copy them into notes.
- Open question: Codex threads started from ChatGPT (`turn_trigger` mentions chatgpt) may also
  show up in the ChatGPT export or pull. Their IDs differ, so they won't collide. Check one real
  case before deciding whether to link them.

### Browser-session pull (shelved: against both providers' terms)
- **As built:** a launchd job can't use your logged-in browser without copying cookies, so
  the pull runs in a private Chrome extension (`browser_pull/`) while chatgpt.com or claude.ai is
  open, at most hourly, rather than on a fixed hourly timer. It asks the receiver
  (`pull_receiver.py`, 127.0.0.1:8766, token in `state/pull_token`) for `since`, the newest
  captured update time, lists newest-first until it reaches it, and fetches the changed ones
  oldest-first, capped at 40 per run. Raw records go to `01-Raw-Exports/pulls/<source>/`.
- `fidelity` is `provisional` after a pull and `authoritative` after an export or local capture.
  An export of a provisional entry records `pull_check`: `match` (same content), `behind` (the
  chat continued after the pull) or `mismatch` (same version, different content: a reader bug).
  An export that brings a chat updated after pulls began, with no pull having seen it, sets
  `missed_by_pull`. Extraction uses whichever of pull and export is newer (export on a tie).
- Reads the same internal endpoints the web apps use, through your own logged-in browser. No
  stored passwords, and no cookies copied into this repo.
- Lists conversations by update time and stops at the first one whose `updated_at` is at or
  before `last_seen.pull`. Fetches only those.
- Normalizes into the same message shape as the export readers, so `content_hash` matches the
  export when the content is the same. **This is the test that matters:** pull a conversation,
  then ingest an export, and you should get "unchanged".
- Writes `fidelity: provisional`. When a request fails, logs it to `state/sync_runs.jsonl` and
  keeps going. A broken pull just means you wait for the next export.

### MCP `save_memory`
- **As built:** tokens carry `scopes` (`read`, `write`); tokens without one are read-only, so
  `grok-bot` and `grok-app` cannot write. A token sees only its scope's tools. The gateway never
  writes the vault: each save is a 0600 file in `state/mcp_inbox/`, and `inbox.py` files it as
  `03-Memories/_inbox/mem-mcp-<hash>.md` (`attribution: mcp_saved`). Limits: 2,000 characters,
  20 saves an hour and 100 a day per token, 500 queued; credential-looking text is refused. The
  access log keeps a hash and length, not the text. `policy.py` sends `origin: mcp_save` to
  review whatever the rules say; once you approve one by hand, `publish.py` shares it and the
  read tools serve it.
- **Connected apps (2026-11-24):** both reach the gateway locally at `http://127.0.0.1:8765/mcp`,
  not through Funnel, each with its own write-only token so one can be revoked alone
  (`python3 mcp_gateway.py token revoke NAME`).
  - Claude Code: `claude mcp add --transport http --scope user vault ... --header "Authorization: Bearer ..."`
    (stored in `~/.claude.json`).
  - Claude Desktop: `claude_desktop_config.json` runs `/opt/homebrew/bin/npx -y mcp-remote` with the
    header passed as `Authorization:${AUTH}` and `AUTH` and `PATH` in `env`. The original config is
    in `backups/claude_desktop_config.json.pre-memory`. Desktop's Connectors screen can't be used: it
    is brokered from Anthropic's servers and has no bearer-token field.
  - Named `vault`, not `memory`: under `memory`, "update memory" went to Claude Desktop's built-in
    memory. The tool description and server instructions now say to use it when the user mentions
    the vault, and to save here too when the user doesn't say which memory. Saying "save to my vault"
    is the reliable phrasing.
- **Claude Desktop's Code tab:** it loads Claude Code's servers and Claude Desktop's, so it sees
  two servers named `vault`, and in practice its saves go out as `claude-save` (seen 2026-11-26).
  `claude-save` therefore means Claude Desktop, chat or Code tab, and `claude-code-save` means
  Claude Code in a terminal. This is harmless, since both tokens are write-only. Renaming one
  server would only give the Code tab two save tools.
- **Codex (2026-11-26), token `codex-save`:** `[mcp_servers.vault]` in `~/.codex/config.toml`
  (0600), `url = "http://127.0.0.1:8765/mcp"` with `http_headers = { Authorization = "Bearer …" }`.
  This is a header in the config rather than `bearer_token_env_var`, because the desktop app
  doesn't load shell variables. The Codex CLI and the ChatGPT desktop app's Codex share this file.
  The original is in `backups/codex_config.toml.pre-vault`. ChatGPT desktop's Chat needs nothing
  extra: it uses the web plugin through the tunnel (a save tested 2026-11-26).
- **Web apps (2026-11-26):** both connect from the provider's cloud, so neither can use
  `127.0.0.1`. Neither does OAuth here; the gateway has none.
  - claude.ai, token `claude-web-save`: a custom connector on the Funnel URL
    `https://your-machine.your-tailnet.ts.net/mcp`, Authentication **No sign-in**, and a Request header
    `Authorization: Bearer …`. Request headers are a beta feature; claude.ai doesn't allow them on an
    OAuth connection. Calls come from Anthropic's `160.79.104.0/21`.
  - ChatGPT web, token `chatgpt-save`: ChatGPT can't send a fixed bearer token (OAuth or no
    authentication only), so it uses OpenAI's Secure MCP Tunnel. OpenAI's `tunnel-client` (Homebrew `openai/tools/tunnel-client`)
    runs on the Mac and connects out to OpenAI only, then forwards calls to `127.0.0.1:8765/mcp`. It
    adds the gateway token itself (`mcp.extra_headers`), so the ChatGPT plugin uses **No
    authentication** and the gateway still checks a token. Funnel isn't involved.
    - Profile: `~/.config/tunnel-client/memory.yaml`, copied to `/opt/homebrew/etc/tunnel-client.yaml`
      for the service. `extra_headers` must be a map (`Authorization: "file:…"`), not a list.
      `oauth_discovery: disabled`. Health checks on `127.0.0.1:8767` (`/readyz`, `/health?details=true`).
    - Secrets (0600, in a 0700 folder): `runtime.key` and `memory-gateway.auth` (`Bearer …`). The
      runtime key is a Restricted key from Platform → API keys with only Tunnels Read and Use.
    - Service: `brew services start openai/tools/tunnel-client`. Starts at login and restarts if it
      exits; it only runs while you're logged in, and calls fail while the Mac sleeps. Log:
      `/opt/homebrew/var/log/tunnel-client.log`. After editing the profile, copy it again and run
      `brew services restart openai/tools/tunnel-client`.
- Doesn't create a conversation note. It writes a candidate memory to
  `03-Memories/_inbox/` with `access: private`, `origin: mcp_save`, the calling token's name and
  a timestamp. It never auto-approves. Policy rules can't promote `origin: mcp_save` until you
  review it.
- Needs a **separate write token**. The current gateway is read-only and publicly reachable
  through Funnel, so the existing `grok-bot` and `grok-app` read tokens must not gain write
  access.
- Dedupe on a hash of the normalized text. The same fact saved twice becomes one note with two
  `saved_at` entries.
- Rate-limit writes and cap the text length. Log every call to `state/mcp_access.jsonl` as today.

## Coverage report (`05-Reports/Sync Status.md`)

Per source:
- Last export date, and days since. Nudge after 7 days, warn after 30.
- Conversations in the latest export that were missing before it arrived (what the pull missed).
- Provisional entries not confirmed by the last two exports.
- Last successful pull and Claude Code/Codex scan, plus errors.
- Extraction backlog: conversations whose watermark is behind their message count.
- Deleted conversations (in the manifest, gone from the vault), which stay deleted.

Built in step 4: export age nudges, last scan (from `state/capture_sessions_last.json`, warned
when over an hour old or failed), extraction backlog split into new, grown and changed, and deleted
counts. Not yet built, because they need the browser pull: conversations missing before an export
arrived, and provisional entries no export has confirmed.

## Export reminder

This stays manual. A scheduled reminder (for example, the first Sunday of each month) could open
the ChatGPT and Claude export pages. `sync.py` already finds the zip in Downloads.

## Build order

1. Manifest v2 + migration + `content_hash` (tests: re-importing the same export is a no-op, and
   a pull-shaped record of the same chat is a no-op).
2. Extraction watermark.
3. Claude Code + Codex readers, plus the launchd job.
4. Coverage report additions.
5. Browser-session pull.
6. MCP `save_memory` with a write-scoped token.
