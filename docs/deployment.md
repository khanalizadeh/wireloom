# Self-host Wireloom on Debian

Install Docker Engine and the Docker Compose v2 plugin, then run the commands below from the root of your Wireloom checkout. The container runs as UID and GID `10001`, drops all Linux capabilities, and has a read-only root filesystem. The deployment example uses outbound HTTPS and publishes no ports. [Docker Engine on Debian](https://docs.docker.com/engine/install/debian/) · [Docker Compose plugin](https://docs.docker.com/compose/install/linux/)

## Set up the deployment

```sh
umask 077
mkdir -p config
cp -n examples/wireloom.yaml config/wireloom.yaml
cp -n .env.example .env
chmod -R a+rX config
chmod 0600 .env
```

Edit `config/wireloom.yaml` and set `storage.path` to `/app/data/wireloom.sqlite3` so SQLite uses the mounted data volume. Relative paths resolve beside the root YAML, which is on a read-only mount. In the same file, set `publishers.tech_telegram.options.chat_id` to a destination you control and enable **Post Messages** for the bot. The larger deployment example shares one Hacker News source across two feeds with different filters and shows a Telegram digest alongside immediate delivery. [Telegram setup](../README.md#telegram) · [Multi-feed deployment example](../examples/deployment.yaml)

Set `WIRELOOM_TELEGRAM_TOKEN` in `.env` if you use Telegram. Keep credentials out of YAML and version control. Docker administrators can inspect container environment variables, so restrict access to the Docker socket and `.env`. Use `docker compose config --quiet` to check the Compose model without printing the resolved environment. [Compose environment files](https://docs.docker.com/compose/how-tos/environment-variables/set-environment-variables/)

```sh
docker compose config --quiet
docker compose build
docker compose run --rm --no-deps wireloom validate --config /app/config/wireloom.yaml
docker compose run --rm --no-deps wireloom run --config /app/config/wireloom.yaml --dry-run
docker compose up -d
docker compose logs -f wireloom
```

`validate` checks the YAML offline. `run --dry-run` fetches configured live sources and prints pending routes without sending messages or writing delivery state. `up` starts `serve`, which polls continuously. Recreate the service after editing configuration or environment variables using `docker compose up -d --force-recreate wireloom`. After updating the checkout, add `--build` to rebuild the image. [Continuous service settings](../README.md#run-continuously)

For an existing deployment using a top-level `config.yaml`, copy it to `config/wireloom.yaml` and recreate the service. Inline entries still work. Keep the same Compose project and `storage.path` to reuse the existing database.

## Run once

Stop the service before starting a one-shot writer on the same volume. `run` performs one pass and exits. Start the service again if you want to resume polling.

```sh
docker compose stop wireloom
docker compose run --rm --no-deps wireloom run --config /app/config/wireloom.yaml
docker compose up -d wireloom
```

## Storage and permissions

Compose mounts `config/` read-only at `/app/config` so the root YAML and referenced files are available together. It mounts the `wireloom-data` named volume at `/app/data`. Keep `storage.path` inside the data directory, for example `/app/data/wireloom.sqlite3`. Docker initializes a fresh volume from the image directory owned by `10001:10001` with mode `0700`. An existing volume or a replacement host bind mount must grant that runtime identity write access to the directory and SQLite files. Rootless or remapped Docker installations use the corresponding host-mapped IDs for bind mounts.

The host user running Compose reads `.env`. The container reads the mounted YAML as UID `10001`. Mode `0644` for files and `0755` for directories works for YAML containing settings and credential names. For a more restrictive bind mount, use mode `0640` for files and `0750` for directories with a group accessible to the mapped container GID. Keep `.env` at mode `0600` outside `config/`. Host `.env`, `config/`, and the default local database directory are ignored by Git.

The named volume survives `docker compose down` and container recreation. Keep the same Compose project name to reuse it. Assign separate Compose project names with `-p` to give multiple deployments their own volumes. `docker compose down --volumes` deletes that project's volume and delivery history. The `local` logging driver rotates container logs. The service has a 30-second shutdown grace period by default. Increase `stop_grace_period` if your configured request deadline approaches or exceeds that window. [Compose service settings](https://docs.docker.com/reference/compose-file/services/) · [Local logging driver](https://docs.docker.com/engine/logging/drivers/local/)

## Back up and restore

Stop the service for a consistent archive of the SQLite directory. Retain the matching YAML and store credentials separately in your private backups. Backups can contain original articles and pending deliveries, so protect them with the same access and retention rules as the live data.

```sh
umask 077
mkdir -p backups
docker compose stop wireloom
docker compose run --rm --no-deps -T --entrypoint tar wireloom \
  --exclude='*.lock' -C /app/data -czf - . > backups/wireloom-data.tgz
tar -C config -czf backups/wireloom-config.tgz .
docker compose up -d wireloom
```

To restore, keep the old service stopped and restore the matching configuration tree and local `.env`. Use an unused Compose project name to create a fresh volume. This keeps the original volume available while you verify the restore. Use the same new project name for subsequent commands.

```sh
docker compose stop wireloom
docker compose -p wireloom-restored build
docker compose -p wireloom-restored run --rm --no-deps -T --entrypoint tar wireloom \
  --no-same-owner -C /app/data -xzf - < backups/wireloom-data.tgz
docker compose -p wireloom-restored run --rm --no-deps wireloom validate --config /app/config/wireloom.yaml
docker compose -p wireloom-restored up -d wireloom
```

Set `storage.path` to the same filename used when creating the backup. Deliveries already recorded as successful in the restored database are suppressed. Deliveries made after the backup may be sent again when their items qualify.

## Fixture-only smoke test

With Docker running and Wireloom installed in your Python environment, run `python3 tests/smoke_compose.py` from the checkout. It builds the Linux image, mounts a temporary copy of [the split mock configuration](../examples/local-demo/), disables container networking, and uses an isolated Compose project and volume. It checks project scaffolding from the installed wheel, offline validation, dry-run, initial publication, graceful stop, and delivery history after container recreation. The image build downloads public artifacts. The containers use fixture data and the console publisher.

Automated coverage for Reddit and Telegram uses mocked API responses. Live Reddit access and Telegram delivery require approved credentials and the destination permissions documented above.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Missing config or mount error | Create `config/wireloom.yaml` and `.env` first. `WIRELOOM_CONFIG_DIR` selects another directory containing `wireloom.yaml`. `WIRELOOM_ENV_FILE` selects another environment file. |
| Unable to open the database | Check that `storage.path` is under `/app/data` and the mounted directory is writable by the runtime UID. |
| Another writer holds the lock | Stop the continuous service before running a one-shot writer on its volume. The sibling `.lock` file may remain after a clean stop. The operating system releases the lock itself. |
| No messages after a restart | Existing success records suppress duplicate deliveries. Use dry-run to check eligible pending routes and review feed filters. Verify you're using the intended Compose project and volume. |
| Telegram authentication or permission error | Confirm the referenced variable in `.env`, recreate the container after changes, and check the bot's channel membership and **Post Messages** permission. Use a user-started bot conversation for private chat delivery. |
| Telegram `chat_not_found` | Check the destination's `chat_id` in the YAML. Use the public channel's `@username` or the private channel's numeric ID, and make sure the bot is an administrator. |
| Provider is rate limited | Check retry timing in service logs. For a manual run, wait for the provider's reported interval before retrying. |
| Reddit access error | Check approval for the external use case, the confidential OAuth client, identifying User-Agent, and access to the configured subreddits. |

Use `docker compose logs --tail 100 wireloom` for recent output. Review logs, config, and database copies before sharing them.
