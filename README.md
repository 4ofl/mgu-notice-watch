# MGU Notice Watch

Independent notice feed for Mahatma Gandhi University (Kerala). Polls every five minutes and sends new matches to Discord or WhatsApp.

## Run locally

Requires Docker with Compose v2.

```powershell
Copy-Item .env.example .env
docker build -t mgu-notice-watch:local .
docker compose run --rm --no-deps watcher check-sources
docker compose run --rm --no-deps watcher watch --once
```

On Linux, use `cp .env.example .env`. `check-sources` reads the public pages. `watch --once` also saves the results in SQLite. Use `docker compose up -d watcher` to keep polling and `docker compose logs -f watcher` to watch its output.

## Enable delivery

Keep `DRY_RUN=true` for the initial scan. After setting up a destination, set `DRY_RUN=false` and run `docker compose up -d watcher`.

### Discord

In the destination channel, open **Edit Channel → Integrations → Webhooks**. Put the webhook URL in `DISCORD_WEBHOOK_URL`. Set `WHATSAPP_ENABLED=false` for Discord-only delivery.

To send one labeled test, even in dry-run mode:

```sh
docker compose run --rm --no-deps watcher test-discord --send --category 'CDOE exams'
```

Posts use the source name and the MGU or CDOE icon. Use `DISCORD_PROFILE_OVERRIDES` to override a source's name or icon. Set `DISCORD_STATUS_MENTION_USER_ID` for confirmed WhatsApp pairing alerts.

### WhatsApp

1. Generate separate values for `WAHA_API_KEY` and `WAHA_DASHBOARD_PASSWORD` in `.env` with `openssl rand -hex 32`. Run `docker compose up -d waha`.
2. For a VPS, open this tunnel from your computer and leave it running:

   ```sh
   ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8300:127.0.0.1:3000 user@vps
   ```

   Use the VPS's `WAHA_LOOPBACK_PORT` for the rightmost port if it differs. Open the [WAHA dashboard](http://127.0.0.1:8300/dashboard/) and enter your dashboard credentials and API key. For local WAHA, open `http://127.0.0.1:3000/dashboard/` directly.

3. Start the `default` session and pair it under **WhatsApp → Linked devices → Link a device**. Wait for `WORKING`.
4. Set `WHATSAPP_CHAT_ID`. WAHA API requests use the `X-Api-Key` header. Change `default` in the paths if you use another session name.

   | Destination | Where to get the ID                                                                                                          |
   | ----------- | ---------------------------------------------------------------------------------------------------------------------------- |
   | Group       | `GET /api/default/groups` returns the `@g.us` ID. The linked account must be a member.                                       |
   | Direct chat | Use the international number without `+` followed by `@c.us`, or look up an `@lid` in `GET /api/default/chats/overview`.     |
   | Channel     | `GET /api/default/channels?role=OWNER&role=ADMIN` returns the `@newsletter` ID. The linked account needs permission to post. |

To send one labeled test to the configured destination, even in dry-run mode:

```sh
docker compose run --rm --no-deps watcher test-message --send
```

## Deploy with GHCR

After CI passes on `main`, GitHub publishes the checked image to private GHCR. Copy the `sha-…` image tag from the CI run summary. On a Linux amd64 VPS, put `compose.yaml` and `.env.example` in the same folder. On first setup, copy `.env.example` to `.env` and restrict it with `chmod 600 .env`. Set `WATCHER_IMAGE` to the new tag each time you upgrade.

For a private package, log in with a classic GitHub token that has `read:packages` and access to the package.

```sh
docker login ghcr.io -u YOUR_GITHUB_USER
docker compose pull watcher
docker logout ghcr.io
docker compose up -d watcher
```

Keep the `watcher-state` and `waha-sessions` volumes on upgrades. `docker compose down -v` deletes the notice history and WhatsApp session.

## Sources

| Site                | Pages                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| MGU exams           | [Notifications](https://www.mgu.ac.in/exam-category/exam-notifications/), [Theory timetables](https://www.mgu.ac.in/exam-category/time-table-for-theory-examinations/), [Practical timetables](https://www.mgu.ac.in/exam-category/time-table-for-practicals/), [Project and viva timetables](https://www.mgu.ac.in/exam-category/time-table-for-project-evaluationviva-voce/), [Exam orders](https://www.mgu.ac.in/orders-notifications-category/exams/) |
| MGU student notices | [Notifications](https://www.mgu.ac.in/orders-notifications-category/notifications/), [Circulars](https://www.mgu.ac.in/orders-notifications-category/circulars/), [Announcements](https://www.mgu.ac.in/orders-notifications-category/announcements/), [Academic calendar](https://www.mgu.ac.in/infodesk/calendar/academic/)                                                                                                                             |
| MGU results         | [Honours results](https://www.mgu.ac.in/examinations/results/mgu-ugp-honours/), [CBCSS results](https://www.mgu.ac.in/examinations/results/cbcss2013-admissions/)                                                                                                                                                                                                                                                                                         |
| CDOE                | [Exam notifications](https://cdoe.mgu.ac.in/exam-notifications/), [News and events](https://cdoe.mgu.ac.in/newsevents/), [Result notifications](https://cdoe.mgu.ac.in/result-notifications/)                                                                                                                                                                                                                                                             |

- The first successful check of each source saves existing notices without alerts. The watcher deduplicates across pages and prefers official PDF links.
- Paginated archives default to two pages (`ARCHIVE_PAGES`). The poll interval defaults to 300 seconds (`POLL_INTERVAL_SECONDS`).
- The default filter matches BCA, FYUGP, MGU-UGP, practicals, and German AEC. Override it with `ALERT_FILTER_REGEX`. Notices seen in dry run stay quiet when live delivery starts.
- Discord and WhatsApp retry separately. WAHA timeouts are checked again on the next poll without a Discord ping.

## Tests

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```
