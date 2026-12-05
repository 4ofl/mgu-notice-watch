import argparse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import re
import time
from urllib.parse import unquote, urlsplit

from .delivery import DeliveryError
from .discord import DEFAULT_PROFILE, PROFILES, Discord, TEST_MESSAGE as DISCORD_TEST_MESSAGE
from .sources import Notice, SOURCES, Source, fetch_html, read_source
from .state import State, drain
from .waha import TEST_MESSAGE, Waha


LOG = logging.getLogger("notice_watch")
DEFAULT_FILTER = (
    r"\bb[\W_]*c[\W_]*a\b|\bbachelor\s+of\s+computer\s+applications?\b|"
    r"\bfy[\W_]*ugp\b|\bmgu[\W_]*ugp\b|\bpracticals?\b|"
    r"(?=.*\bgerman\b)(?=.*(?:\ba[\W_]*e[\W_]*c\b|\bability enhancement courses?\b))"
)


def positive_env(name: str, default: int, maximum: int | None = None) -> int:
    value = int(os.getenv(name, str(default)))
    if value < 1 or (maximum is not None and value > maximum):
        raise ValueError(f"{name} is out of range")
    return value


def bool_env(name: str, default: str) -> bool:
    value = os.getenv(name, default).strip().lower()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return value == "true"


def filter_matches(pattern: re.Pattern, notice: Notice) -> bool:
    filename = unquote(urlsplit(notice.pdf).path.rsplit("/", 1)[-1])
    text = f"{notice.title} {notice.context} {filename}".replace("_", " ")
    return bool(pattern.search(text))


def snapshots(
    sources: tuple[Source, ...], fetch: Callable[[str], str], archive_pages: int,
) -> tuple[dict[str, list[Notice]], int]:
    results = {}
    failures = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = {pool.submit(read_source, source, fetch, archive_pages): source for source in sources}
        for future in as_completed(tasks):
            source = tasks[future]
            try:
                results[source.name] = future.result()
            except (OSError, ValueError) as error:
                LOG.warning("%s unavailable: %s", source.name, error)
                failures += 1
            else:
                LOG.info("%s: %d notices", source.name, len(results[source.name]))
    return {source.name: results[source.name] for source in sources if source.name in results}, failures


def sender() -> Waha:
    return Waha(
        os.getenv("WAHA_BASE_URL", "http://127.0.0.1:3000"),
        os.getenv("WAHA_API_KEY", ""),
        os.getenv("WAHA_SESSION", "default"),
        os.getenv("WHATSAPP_CHAT_ID", "").strip() or os.getenv("WHATSAPP_GROUP_ID", "").strip(),
        positive_env("WAHA_TIMEOUT_SECONDS", 15, 60),
    )


def discord_sender(url: str) -> Discord:
    profiles = json.loads(os.getenv("DISCORD_PROFILE_OVERRIDES") or "{}")
    return Discord(
        url, positive_env("DISCORD_TIMEOUT_SECONDS", 15, 60), profiles,
        os.getenv("DISCORD_STATUS_MENTION_USER_ID", "").strip(),
    )


def check_whatsapp(state: State, waha: Waha) -> str:
    try:
        status = waha.session_status()
    except DeliveryError as error:
        LOG.warning("Could not check WhatsApp session: %s", error)
        return "UNREACHABLE"
    state.record_whatsapp_health(waha.session, status, time.time())
    if status != "WORKING":
        LOG.info("WhatsApp session status: %s", status)
    return status


def watch(args: argparse.Namespace) -> int:
    dry_run = bool_env("DRY_RUN", "true")
    interval = positive_env("POLL_INTERVAL_SECONDS", 300)
    timeout = positive_env("SOURCE_TIMEOUT_SECONDS", 15, 60)
    archive_pages = positive_env("ARCHIVE_PAGES", 2, 10)
    pattern = re.compile(os.getenv("ALERT_FILTER_REGEX") or DEFAULT_FILTER, re.I)

    def fetch(url: str) -> str:
        return fetch_html(url, timeout)

    if args.command == "check-sources":
        _, failures = snapshots(SOURCES, fetch, archive_pages)
        return int(bool(failures))

    senders = {}
    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    discord = discord_sender(webhook) if webhook and not dry_run else None
    waha = sender() if not dry_run and bool_env("WHATSAPP_ENABLED", "true") else None
    if discord:
        senders["discord"] = discord.send
    if waha:
        senders["whatsapp"] = waha.send
    if not dry_run and not senders:
        raise ValueError("Enable WhatsApp or configure DISCORD_WEBHOOK_URL for live alerts")
    LOG.info("Watcher started in %s mode", "dry-run" if dry_run else " + ".join(senders))
    with closing(State(Path(os.getenv("STATE_DB", "data/notices.sqlite3")))) as state:
        while True:
            cycle_started = time.monotonic()
            results, failures = snapshots(SOURCES, fetch, archive_pages)
            baselines, alerts = state.record(
                results, lambda notice: filter_matches(pattern, notice), tuple(senders), time.time(),
            )
            for name, count in baselines:
                LOG.info("Baselined %s with %d existing notices", name, count)
            if dry_run:
                for notice in alerts:
                    LOG.info("[DRY RUN] %s | %s", notice.title, notice.link)
            else:
                whatsapp_status = check_whatsapp(state, waha) if discord and waha else None
                for channel, send in senders.items():
                    if channel == "whatsapp" and whatsapp_status not in {None, "WORKING"}:
                        continue
                    failures += drain(
                        state, channel, send,
                        lambda delivery_id, delay, error: LOG.warning(
                            "%s delivery %d failed, retry in %ds: %s", channel, delivery_id, delay, error,
                        ),
                        lambda delivery_id: LOG.info("Delivered %s job %d", channel, delivery_id),
                    )
            if args.once:
                return int(bool(failures))
            time.sleep(max(0, interval - (time.monotonic() - cycle_started)))


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m notice_watch")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-sources", help="verify public source parsing without writing state")
    run = commands.add_parser("watch", help="poll official notices and process the outbox")
    run.add_argument("--once", action="store_true", help="poll and process one cycle")
    test = commands.add_parser("test-message", help="send one clearly labeled message to the configured WhatsApp destination")
    test.add_argument("--send", action="store_true", required=True, help="explicitly send this one test message")
    discord_test = commands.add_parser("test-discord", help="send one labeled webhook test")
    discord_test.add_argument("--send", action="store_true", required=True)
    discord_test.add_argument("--category", choices=tuple(PROFILES), default=DEFAULT_PROFILE)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.command == "test-message":
            sender().send(TEST_MESSAGE)
            LOG.info("WAHA accepted the one-time test message")
            return 0
        if args.command == "test-discord":
            discord_sender(os.getenv("DISCORD_WEBHOOK_URL", "").strip()).send(
                DISCORD_TEST_MESSAGE, args.category,
            )
            LOG.info("Discord accepted the one-time webhook test")
            return 0
        return watch(args)
    except (ValueError, re.error, DeliveryError) as error:
        LOG.error("%s", error)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
