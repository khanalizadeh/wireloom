# Wireloom

Wireloom collects the information you follow, applies your feed rules, and delivers the results on your schedule. A project is a folder of YAML settings and local state that you can keep outside the Wireloom checkout. Python plugins let you add sources, processors, and destinations.

## v0.1.0 preview

This proof of concept supports Hacker News feeds delivered to Telegram, Discord, email, or console output. It includes a single-file project scaffold, polling and score tracking, immediate and digest delivery, and per-project SQLite state. Use the local demo to try it without credentials. The YAML schema and Python plugin interfaces may evolve before a stable release.

## Deploy on a Linux server

Docker Compose runs one non-root Wireloom service with outbound access and a persistent SQLite volume. Start with the [Debian deployment guide](docs/deployment.md) and [single-file Hacker News to Telegram example](examples/wireloom.yaml). The [network-free demo](examples/local-demo/) uses only mock data and console output.

## Install and test

Use Python 3.11 or newer and run these commands in an activated virtual environment.

```shell
python -m pip install -e ".[test]"
python -m pytest
```

The tests use in-process fixture adapters and mocked HTTP responses. They require no credentials or live provider requests. GitHub Actions installs the package and runs the same suite on Python 3.11 and 3.13.

## Create your own project

Run these commands from the directory where you want to keep your projects.

```shell
wireloom new my-news -s hackernews -p console -p telegram
wireloom validate my-news
wireloom run my-news --dry-run
```

Edit `my-news/wireloom.yaml`. The comments explain the Hacker News listing, polling interval, score cutoff, Telegram chat and formatting, and delivery cadence. To use Telegram, copy `.env.example` to `.env` inside the project, set the referenced bot token, and give the bot permission to post in your chosen channel. `.env` accepts one literal `NAME=value` per line and whole-line comments. Existing environment variables take precedence. [Telegram setup](#telegram)

Pass `--plugin MODULE` for each installed Python plugin you want to enable. Select its sources with `-s`, its destinations with `-p`, and its feed-wide processors with `--processor`. The scaffold includes examples for the selected adapters. [Plugin examples](CONTRIBUTING.md#register-and-verify)

Run `wireloom start my-news` to poll and publish in the foreground. Stop it with Ctrl+C. For a first run using only stdout, omit `-p telegram`. From inside a project, you can omit the directory argument. Use `--config` to choose a different root YAML file.

## Run the local example

Run these commands from the repository root. [Local demo config](examples/local-demo/wireloom.yaml)

```shell
wireloom run --config examples/local-demo/wireloom.yaml
wireloom run --config examples/local-demo/wireloom.yaml --dry-run
```

The mock source returns four stories. With a fresh database, the technology feed prints *Python on Linux*. The general feed also prints *A practical Linux backup guide* and *Sponsored Python tooling*. Both feeds reject the unscored story. Run with `--dry-run` first to preview those four deliveries. After publishing, a repeat run or preview skips the recorded successes. `python -m wireloom` accepts the same arguments.

Each referenced source instance is fetched once per run. Wireloom applies the source-reference processors, combines the resulting batches in reference order, and then applies the feed-wide processors. A regular single run queues eligible items, sends work due now in queue order per destination, and exits. A single run ends on an adapter error. Dry-run previews newly qualifying routes without applying the destination schedule or showing items already queued from earlier polls. It skips publisher construction, item writes, and delivery attempts.

## Run continuously

```shell
wireloom serve --config examples/local-demo/wireloom.yaml
```

Each referenced source instance polls immediately and waits its configured `interval_seconds` after the poll and its retries finish. The engine allows up to `engine.max_concurrent_sources` active fetch attempts. Feeds sharing an instance use the same fetched batch. When a source succeeds, each affected feed processes its own rules using the latest successful batches available for its references. Sources that have yet to succeed contribute no items. A failed poll leaves the last successful batch available for feed processing.

Pending deliveries are stored in SQLite. A worker per named destination sends them in queue order while other destinations and sources continue independently. The queued item is the snapshot accepted by the feed at the time it qualified. Queued work survives restarts, and a recorded success suppresses another send. Removing a feed-to-destination route discards its pending work on the next service start. Updating a filter affects future evaluations. Delivery history is retained.

These are the defaults for continuous mode.

```yaml
engine:
  max_concurrent_sources: 4
  request_timeout_seconds: 20
  retry:
    max_attempts: 3
    initial_delay_seconds: 2
    max_delay_seconds: 60
```

`request_timeout_seconds` caps each complete fetch or send attempt. Adapter-level HTTP deadlines can end individual requests sooner. The engine alone retries timeouts and retryable adapter errors. `max_attempts` includes the initial attempt. Retry delays start between half and all of `initial_delay_seconds`, then double up to `max_delay_seconds` with jitter. A provider wait can exceed that cap and delays the next poll or send even after the attempt budget is exhausted. An exhausted or permanent delivery failure ends that queue entry. A later qualifying poll can queue the item again. Retry timers and per-cycle budgets are in memory, so a manual restart during provider backoff should respect the provider's stated wait.

Press Ctrl+C or send SIGTERM for graceful shutdown. The service stops starting new work, allows active fetches and sends to finish within their deadlines, and leaves pending deliveries in SQLite. Service logs are JSON lines on stderr with source, feed, or destination IDs where relevant, plus error types and retry timing. Recognized failures include a short `reason` and a `hint`. For example, `chat_not_found` points to the destination's `chat_id` and the bot's channel access. Service events use predefined hints to keep provider response text and credentials out of the logs.

### Choose a publishing cadence

Source polling and publisher delivery have separate intervals. The following publisher fragment collects Hacker News items for one hour and sends up to eight in a single Telegram message. The source can keep polling every 15 minutes.

```yaml
type: telegram
options:
  token_env: WIRELOOM_TELEGRAM_TOKEN
  chat_id: "@your_channel"
delivery:
  mode: digest
  interval_seconds: 3600
  batch_size: 8
```

| Settings | Behavior |
| --- | --- |
| Omit `delivery` | Send each eligible item immediately. |
| `mode: individual` with `interval_seconds` | Send the first item as soon as it is due, then space individual sends by at least the interval. |
| `mode: digest` with `interval_seconds` and `batch_size` | Wait an interval from the oldest queued item and the last attempt, then send one batch. Overflow stays queued for later sends. Telegram allows 2–10 items per batch and console allows 2–100. A smaller available batch, including one item, is valid. |
| `mail-digest` with `mode: digest` and `interval_seconds` | Send all items queued before the window closes in one email. The window starts when the first pending item is queued or at the last send attempt, whichever is later. Empty windows send no email. |

Intervals are measured in seconds and carry across restarts. Digest windows are relative to queued work. Each digest is one operation and records the same receipt for each included item. Bounded retries for a failed send follow the engine retry policy. A one-shot run leaves work that is still waiting in SQLite. Use `start` to send when it becomes due.

## SQLite persistence

Each generated project uses its own `data/wireloom.sqlite3`. Wireloom resolves relative storage paths beside the root YAML file, so separate project directories have independent databases even when launched from the same working directory. When keeping several configurations in one directory, assign each its own `storage.path`. The first writable run initializes schema version `4`. Versions `1` through `3` upgrade in a transaction, preserving existing items, delivery history, and pending work. Version `4` adds saved source state, including the Hacker News watchlist. SQLite's `application_id` identifies Wireloom and `user_version` tracks its schema. Dry-run opens a database read-only. A sibling `.lock` file gives one writer process exclusive access to delivery state. The OS releases the lock when the process exits.

- **Item identity.** A nonempty provider item ID is scoped to the `provider` namespace, independent of the configured source instance. Without an ID, Wireloom uses the URL in that same namespace. For HTTP(S) URLs with a plain ASCII hostname, it lowercases the scheme and hostname and preserves the port, path, query, and fragment exactly, including parameter order. Other URLs are used as supplied. A later observation with a native ID receives an ID-based identity of its own. Processors must preserve item identity across transformations.
- **Item updates.** Wireloom stores fetched items before filtering and upserts the latest observation by retrieval time. Each run filters the current fetched batch. A previously rejected item can qualify on a later fetch, while a prior success still suppresses publication to the same destination.
- **Destination identity.** A configured publisher instance ID is the stable destination key. An item can succeed independently for multiple publisher IDs. If several feeds route the same item to one destination, the first queued route supplies the item snapshot. Renaming a publisher creates a new destination identity eligible for delivery. Old history remains associated with the previous name. Use a new ID when changing a publisher to a different actual destination.
- **Delivery attempts.** Wireloom records an attempt before calling the publisher, then records success with the remote receipt ID when available, or failure with the exception type. A later run can retry a failed or unfinished attempt when the item is fetched and qualifies again. Exactly-once delivery cannot generally be guaranteed. If a platform accepts a publish and Wireloom crashes before recording success, retrying may produce a duplicate.

## Validate a configuration

Validate the deployment example from the repository root.

```shell
wireloom validate --config examples/hn-to-telegram/wireloom.yaml
```

Validation checks a UTF-8 YAML file and reports invalid fields with paths such as `feeds.technology.sources[0].source`, or a line and column for malformed YAML. It works offline and leaves SQLite untouched. Python callers can use `wireloom.config.load_config` for files or `parse_config` for YAML text.

### Optional split configuration

Each source or publisher instance can use an inline mapping or a `file` reference. Paths are relative to the root YAML and stay within its directory. A referenced file contains that instance's `type`, `options` and either the source's `interval_seconds` or the publisher's optional `delivery` settings. Validation checks the resolved settings against the same adapter schemas as inline YAML. The names in the root YAML remain the instance IDs used by the feeds and delivery history.

```yaml
sources:
  hackernews: {file: sources/hackernews/config.yaml}
publishers:
  telegram: {file: publishers/telegram/config.yaml}
```

Copy the whole example directory to deploy a split configuration. The root YAML keeps the feeds and their score thresholds together. Each built-in adapter's code folder also includes a `config.example.yaml` for assembling the single-file scaffold. [Split example](examples/hn-to-telegram/) · [Source packages](src/wireloom/sources/) · [Publisher packages](src/wireloom/publishers/)

| Field | Schema |
| --- | --- |
| `version` | Required integer, currently `1`. |
| `plugins` | Optional list of installed Python plugin modules. Wireloom also loads the modules required by their manifests. |
| `storage.path` | Optional nonblank SQLite file path, default `./data/wireloom.sqlite3`. |
| `engine` | Optional continuous-service concurrency, deadline, and retry settings. |
| `sources.<id>` | Required `type` and positive integer `interval_seconds`. Optional `options` map holds retrieval settings. |
| `publishers.<id>` | Required `type`. Optional `options` map holds destination settings. Optional `delivery` controls cadence. |
| `feeds.<id>.sources` | Nonempty list of entries with a required `source` instance ID and optional ordered `processors`. |
| `feeds.<id>.processors` | Optional ordered list of feed-wide processor rules. These run after the source-reference rules. |
| `feeds.<id>.publishers` | Nonempty list of publisher instance IDs. |

`sources`, `publishers`, and `feeds` are required, nonempty maps. IDs and type names start with an ASCII letter or digit and may also contain underscores and hyphens. Processor rules have a `type` and optional `options` map. Options default to `{}`. Unknown schema fields, duplicate YAML keys, and references to undefined instances are errors. Quote strings that YAML would otherwise interpret as numbers or booleans.

The `console` publisher takes an empty `options` map. Refer to credentials by environment variable name, such as `token_env: WIRELOOM_TELEGRAM_TOKEN`.

| Type | Options and behavior |
| --- | --- |
| `min_score` | Keeps items whose `metrics.score` is at least the required nonnegative integer `threshold`. Missing scores use `on_missing`, which defaults to `drop` and also accepts `keep`. |
| `min_comments` | Keeps items whose `metrics.comment_count` is at least the required nonnegative integer `threshold`. Missing counts use `on_missing`, which defaults to `drop` and also accepts `keep`. |
| `max_age` | Keeps items published at or after the cutoff computed from the run start minus the required positive, finite `hours`. This includes future publication times. Missing `published_at` values use `on_missing`, which defaults to `drop` and also accepts `keep`. |
| `keyword` | Requires a nonempty `keywords` list of nonblank strings. Matches are case-insensitive substrings in the title or summary. `mode: include` (default) keeps any match and `mode: exclude` drops any match. Use two rules to combine inclusion and exclusion. |

### Keep feeds quieter

New projects start with source-specific thresholds. A story must meet both thresholds when both rules are enabled.

| Source | Minimum score | Minimum comments |
| --- | ---: | ---: |
| Hacker News | 50 | 5 |
| Lobsters | 10 | 2 |

For an existing project, add rules under the source entry in `feeds.<id>.sources`. This example uses the Lobsters thresholds. Set `source` to the name of your configured source instance.

```yaml
- source: lobsters
  processors:
    - type: min_score
      options: {threshold: 10, on_missing: drop}
    - type: min_comments
      options: {threshold: 2, on_missing: drop}
```

Add `max_age` to skip older stories or `keyword` in include or exclude mode to control which topics arrive. Digest delivery can group qualifying stories into fewer notifications. Use `wireloom run . --dry-run` to preview the filters before making deliveries.

## Hacker News

- **Hacker News.** `listing` accepts `top` (default), `new`, `best`, `ask`, `show`, or `job`. `limit` defaults to 30 and accepts integers from 1 to 500. For Ask, Show, and job listings, retrieval is capped at 200. The adapter requests the selected IDs in groups of up to four and preserves listing order. Deleted, dead, and unusable items are skipped, so a batch can contain fewer items than the limit. The adapter stores points as `metrics.score` and total comments as `metrics.comment_count` when supplied. HN submissions without a usable article URL use their discussion URL. [Official Hacker News API](https://github.com/HackerNews/API)

### Track new stories after they leave the listing

Add `tracking` to a Hacker News source with `listing: new`. This example uses the tracking defaults and checks the new listing every 30 seconds.

```yaml
type: hackernews
interval_seconds: 30
options:
  listing: new
  limit: 50
  tracking:
    window_hours: 24
    recheck_interval_seconds: 300
    recheck_limit: 10
```

The first writable poll records the latest Hacker News item ID as its starting point. Later polls add newer IDs from the available new listing to the watchlist. With tracking enabled, `limit` caps the first item lookups per poll. Additional discoveries wait in the watchlist. Up to `recheck_limit` previously checked items are also refreshed per poll, with the longest-waiting checks first.

The watch window starts at publication time when supplied, or at discovery time. It continues after a story leaves the listing and expires after `window_hours`. The source supplies updated scores to the usual feed filters. For a 20-point cutoff, use a feed-level `min_score` rule with `threshold: 20`. Publisher history still prevents a second successful delivery to the same destination.

The cutoff and watchlist persist across restarts for the same source ID and database. A new named source instance starts its own watchlist. A dry run can preview eligible observations from an existing watchlist. Initializing a new watchlist requires a writable run, so its first dry run shows zero deliveries. Stories can be missed if they leave the returned listing between discovery polls, or if a score crosses the threshold and drops before a refresh. [Official Hacker News API](https://github.com/HackerNews/API#live-data)

## Lobsters

Use `type: lobsters` with `listing: hottest` (default), `newest`, or `active`. Each poll reads the first page in listing order. `limit` defaults to 25 and accepts integers from 1 to 25. Stories include scores, comment counts, tags, and discussion links when available. Stories without a usable article URL use their discussion link. To create a starter project, run `wireloom new my-news -s lobsters -p console`. [Lobsters listing routes](https://github.com/lobsters/lobsters/blob/main/config/routes.rb)

## Experimental adapters

Projects can opt in to the earlier RSS/Atom and Reddit adapters by listing `wireloom.sources.rss` or `wireloom.sources.reddit` in the root `plugins` list. The network-free demo enables `wireloom.sources.mock` the same way. To try the combined example, replace the illustrative RSS URL with a feed you have permission to retrieve, then run `wireloom run --config examples/sources.yaml --dry-run`. [Combined source example](examples/sources.yaml) · [Local demo](examples/local-demo/)

- **RSS/Atom.** `url` is a required HTTP(S) feed URL. The adapter uses each configured feed URL as its provider namespace because GUIDs may be feed-local. It reads entry titles, links, summaries, and IDs when available. Entries need a title and an HTTP(S) link. An explicit publication date with a known offset is stored in UTC. Update-only dates and absent scores stay missing. A feed with recoverable XML issues can still contribute its usable entries.

- **YouTube.** Add `wireloom.sources.youtube` to `plugins` and configure a source with `type: youtube` and `options.channel_id` set to the public channel's `UC…` ID. Wireloom loads the RSS/Atom plugin automatically. Each poll can pick up new video uploads using the video's feed ID to avoid duplicate deliveries. The first poll can include recent uploads already in the feed. To scaffold a project that polls every five minutes, run `wireloom new my-videos --plugin wireloom.sources.youtube -s youtube`, then replace the example channel ID. [YouTube source example](src/wireloom/sources/youtube/config.example.yaml)

Each HTTP retrieval has a 10-second deadline and accepts documents up to 5 MiB. The adapters identify themselves as `Wireloom`, follow up to five redirects, and perform no automatic retries. If HN requests are throttled, the adapter stops fetching new groups. Unavailable or unreadable feeds report an adapter error through the CLI.

### Reddit

Live retrieval requires explicit Reddit approval for this external use case and a confidential OAuth client that Reddit authorizes for application-only access to the intended listings. Request approval for the applicable subreddits, retention, and redistribution. Reddit generally directs app developers to Devvit and limits external programmatic access to explicitly approved use cases. Without the applicable approval and credentials, the Reddit adapter can be exercised with the mocked tests. [Responsible Builder Policy](https://support.reddithelp.com/hc/en-us/articles/42728983564564-Responsible-Builder-Policy) · [Data API access request](https://support.reddithelp.com/hc/en-us/requests/new?ticket_form_id=360000600232)

Set `subreddit` to the bare subreddit name and `limit` to an integer from 1 to 100 (default 30). Set `client_id_env` and `client_secret_env` to environment variable names holding the approved client's credentials. Replace the sample `user_agent` with your actual platform, app identifier, version, and contact handle in Reddit's `platform:app-id:version (by /u/username)` format. With approved access and those values set, preview via `wireloom run --config examples/reddit.yaml --dry-run`. [Example configuration](examples/reddit.yaml) · [Reddit Data API Wiki](https://support.reddithelp.com/hc/en-us/articles/16160319875092-Reddit-Data-API-Wiki)

The adapter obtains an OAuth token with `client_credentials` and fetches one page of `new` posts from the configured subreddit on `oauth.reddit.com`. It uses the native post ID and saves scores, total comments, link flair, permalink, and available flags. It skips posts marked deleted or removed and omits author identifiers and post bodies from stored items. In continuous mode, access failures are isolated to the affected source. Rate-limit responses preserve Reddit's wait hint, and subreddit instances using the same client respect the observed cooldown within the same registry. Each process holds its own cooldown state, so wait for the reported interval before rerunning the CLI. [OAuth documentation](https://github.com/reddit-archive/reddit/wiki/OAuth2#application-only-oauth) · [Subreddit listing API](https://www.reddit.com/dev/api/#GET_%5Br_subreddit%5D_new)

Wireloom stores Reddit items in SQLite before filtering during a regular run. Reddit requires removal of content it has deleted. Live runs that retain or republish content require a deletion process covering the database and retained outputs. Automatic Reddit deletion reconciliation is outside this adapter. [Data API retention rules](https://support.reddithelp.com/hc/en-us/articles/16160319875092-Reddit-Data-API-Wiki)

## Email

Use `type: mail` for one plain-text email per newly eligible item. Use `type: mail-digest` to collect items in one email. Set `delivery.interval_seconds` to the frequency you want and omit `batch_size` for a mail digest. Run `wireloom start` from the project directory to poll sources and send mail as it becomes due.

```yaml
publishers:
  email_summary:
    type: mail-digest
    options:
      host: smtp.example.com
      port: 587
      security: starttls
      username: wireloom@example.com
      password_env: WIRELOOM_SMTP_PASSWORD
      from_address: wireloom@example.com
      to_addresses: [reader@example.com]
    delivery:
      mode: digest
      interval_seconds: 3600
```

Add the publisher ID to the feed's `publishers` list. For individual emails, change the type to `mail` and omit the `delivery` block. Both types use the same SMTP options. Set the password variable in the environment or the project's `.env` file. Omit both credential fields for an unauthenticated relay. Set `security: tls` for implicit TLS, commonly on port 465. For a local SMTP catcher, use `host: 127.0.0.1`, the catcher's SMTP port, and `security: none`. [Mail example](src/wireloom/publishers/mail/config.example.yaml) · [Digest example](src/wireloom/publishers/mail_digest/config.example.yaml)

## Telegram

1. Open [@BotFather](https://t.me/BotFather), run `/newbot`, and follow the prompts. Store the resulting token in a targeted environment variable such as `WIRELOOM_TELEGRAM_TOKEN`. Keep the token out of YAML and logs. [Official bot setup guide](https://core.telegram.org/bots/tutorial#obtain-your-bot-token)
2. In each target channel, add the bot as an administrator and grant **Post Messages**. Use `@username` for a public channel or a numeric chat ID for a private channel. For a group, add the bot and allow it to send messages. For a private conversation, have the recipient start a chat with the bot first and use the numeric chat ID. You can obtain a known chat's numeric ID from the Bot API chat information or the `chat.id` in an authorized update. [Channel permissions](https://core.telegram.org/bots/api#chatadministratorrights) · [Bot conversations](https://core.telegram.org/bots#how-are-bots-different-from-users) · [Chat information](https://core.telegram.org/bots/api#getchat)
3. Give each destination its own publisher instance with `type: telegram` and `options.token_env` and `options.chat_id`. Multiple instances can reference the same token variable. Replace the placeholder channel handles in the mock-source example. Preview with `wireloom run --config examples/telegram.yaml --dry-run`, then omit `--dry-run` when ready to post. [Telegram example](examples/telegram.yaml)

The publisher calls `sendMessage` over outbound HTTPS. It works behind NAT with a dynamic IP. Webhooks are a separate feature for receiving updates. The message includes the available title, configured source name, and a clickable original HTTP(S) link. Telegram entities supply the formatting and keep the original URL intact when a long title is shortened to fit. [Bot API requests](https://core.telegram.org/bots/api#making-requests) · [sendMessage](https://core.telegram.org/bots/api#sendmessage) · [Receiving updates](https://core.telegram.org/bots/api#getting-updates)

Set `options.format.show_source: false` to hide the source line. Set `options.format.links` to an ordered list of `field` and `label` pairs. Each field is `url` or `metadata.<key>`. Missing and non-HTTP(S) URLs are skipped. When two fields supply the same URL, the first label is used. Without these options, Wireloom shows the source and an **Original link**. The Hacker News example applies a 50-point threshold at the feed and labels its two links **Article** and **Discussion**. [Hacker News feed config](examples/hn-to-telegram/wireloom.yaml) · [Telegram formatting config](examples/hn-to-telegram/publishers/telegram/config.yaml)

Each Telegram attempt makes one HTTP request with a 10-second deadline. Wireloom records Telegram's message ID when available. The continuous service handles retries and shares Telegram flood-control waits between destinations using the same bot. In single-run mode, wait for Telegram's reported delay before rerunning. A timeout can leave delivery unconfirmed, so retrying may duplicate a message Telegram already accepted. Dry-run previews pending destinations without loading bot tokens or submitting messages. [Telegram flood-control response](https://core.telegram.org/bots/api#responseparameters)

### Full articles in Telegram

Use `type: telegram-article` for one post per item, with the same `options.token_env` and `options.chat_id` as the Telegram publisher. Enable the RSS source with `wireloom.sources.rss` in the root `plugins` list and route the feed to the new publisher.

When the feed provides RSS `content:encoded` or inline Atom `content`, the post includes the article text under a collapsed **Read full article** section. With a headline and summary alone, the post shows the headline and original link. Wireloom uses the feed contents and does not fetch the linked page.

The article preserves basic formatting, including headings, paragraphs, bold, italics, and lists. Set `options.include_images: false` to omit inline HTTP(S) images or `options.include_inline_links: false` to keep inline link text without making it clickable. Both options default to `true`. The post's **Original link** is always available.

## Discord

Create an incoming webhook in the target channel's **Edit Channel → Integrations → Webhooks** settings and copy its URL. Keep the full URL private in the project’s `.env` file or process environment. [Discord webhook setup](https://support.discord.com/hc/en-us/articles/228383668-Intro-to-Webhooks)

```shell
wireloom new my-news -s hackernews -p discord
wireloom run my-news --dry-run
```

In the generated project, copy `.env.example` to `.env` and set `WIRELOOM_DISCORD_WEBHOOK_URL` to the copied URL. In an existing project, add this publisher and include its ID in the feed's `publishers` list.

```yaml
publishers:
  discord:
    type: discord
    options:
      webhook_url_env: WIRELOOM_DISCORD_WEBHOOK_URL
      # thread_id: "123456789012345678"
```

Use a separate publisher and environment variable for each webhook destination. Set `thread_id` to a quoted ID to post to an existing thread under the webhook's channel. Forum and media channels require a thread ID in Wireloom. Once the dry run shows the expected items and routes, use `wireloom start my-news` for continuous delivery or run once without `--dry-run`. [Discord Execute Webhook](https://docs.discord.com/developers/resources/webhook#execute-webhook)

Discord uses individual delivery and posts one embed per item with its title, original link, and available summary. Wireloom disables mentions and records the confirmed Discord message ID. The continuous service retries transient failures and respects Discord's rate-limit delays. In single-run mode, wait for the reported delay before rerunning if Discord returns a rate limit. A timeout can leave delivery unconfirmed, so retrying may duplicate a post Discord already accepted. [Discord rate limits](https://docs.discord.com/developers/topics/rate-limits)

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) for adapter contracts, registration, and test guidance. Wireloom is available under the [MIT License](LICENSE).
