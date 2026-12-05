from dataclasses import dataclass, field
import json
import re
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request

from .delivery import DeliveryError, request_json
from .sources import Notice, SOURCES


MGU_AVATAR = "https://www.mgu.ac.in/uploads/2017/08/cropped-favicon-192x192.png"
CDOE_AVATAR = "https://cdoe.mgu.ac.in/wp-content/uploads/2025/01/MGU-CDOE-LOGO-footer.png"
STATUS_PROFILE = "WhatsApp status"
DEFAULT_PROFILE = "MGU Notice Watch"
PROFILES = {source.name: CDOE_AVATAR if source.name.startswith("CDOE ") else MGU_AVATAR for source in SOURCES}
PROFILES.update({STATUS_PROFILE: MGU_AVATAR, DEFAULT_PROFILE: MGU_AVATAR})

TEST_MESSAGE = "[TEST] MGU Notice Watch — Discord webhook delivery check."


@dataclass(frozen=True)
class Discord:
    webhook_url: str = field(repr=False)
    timeout: int
    profile_overrides: dict = field(default_factory=dict)
    status_mention_user_id: str = ""

    def __post_init__(self) -> None:
        parts = urlsplit(self.webhook_url)
        if (parts.scheme != "https" or parts.netloc not in {"discord.com", "discordapp.com"}
                or not re.fullmatch(r"/api(?:/v\d+)?/webhooks/\d+/[A-Za-z0-9_.-]+", parts.path)
                or parts.query or parts.fragment):
            raise ValueError("DISCORD_WEBHOOK_URL must be a copied Discord webhook URL")

        if self.status_mention_user_id and not re.fullmatch(r"[0-9]{17,20}", self.status_mention_user_id):
            raise ValueError("DISCORD_STATUS_MENTION_USER_ID must be a numeric Discord user ID")
        if not isinstance(self.profile_overrides, dict):
            raise ValueError("DISCORD_PROFILE_OVERRIDES must be a JSON object")
        for category, profile in self.profile_overrides.items():
            if category not in PROFILES or not isinstance(profile, dict):
                raise ValueError("DISCORD_PROFILE_OVERRIDES contains an unknown or invalid category")
            if profile.keys() - {"username", "avatar_url"}:
                raise ValueError("Discord profiles accept username and avatar_url")
            name = profile.get("username", category)
            if not isinstance(name, str) or not name.strip() or len(name) > 80:
                raise ValueError("Discord usernames must contain 1–80 characters")
            avatar = profile.get("avatar_url", PROFILES[category])
            if avatar is not None and (
                not isinstance(avatar, str) or not re.fullmatch(r"https://[^\s/]+/\S+", avatar)
            ):
                raise ValueError("Discord avatars must be public HTTPS image URLs or null")

    def send(self, message: Notice | str, category: str = DEFAULT_PROFILE) -> None:
        parts = urlsplit(self.webhook_url)
        url = urlunsplit(("https", "discord.com", parts.path, "wait=true", ""))
        if category not in PROFILES:
            category = DEFAULT_PROFILE
        profile = self.profile_overrides.get(category, {})
        allowed_mentions = {"parse": []}
        payload = {
            "username": profile.get("username", category),
            "allowed_mentions": allowed_mentions,
        }
        if avatar := profile.get("avatar_url", PROFILES[category]):
            payload["avatar_url"] = avatar

        if isinstance(message, Notice):
            title = message.title
            embed = {
                "title": title if len(title) <= 256 else title[:255].rstrip() + "…",
                "url": message.link,
                "color": 0x168074 if category.startswith("CDOE ") else 0x214578,
                "footer": {"text": "Official PDF" if message.pdf else "Official notice"},
            }
            if len(title) > 256:
                embed["description"] = title if len(title) <= 4096 else title[:4095].rstrip() + "…"
            payload["embeds"] = [embed]
        else:
            mention = ""
            if category == STATUS_PROFILE and self.status_mention_user_id and message != TEST_MESSAGE:
                mention = f"<@{self.status_mention_user_id}> "
                allowed_mentions["users"] = [self.status_mention_user_id]
            limit = 2000 - len(mention)
            if len(message) > limit:
                body, newline, link = message.rpartition("\n")
                if newline and link.startswith(("https://", "http://")) and len(link) < 1900:
                    message = body[:limit - 2 - len(link)] + "…\n" + link
                else:
                    message = message[:limit - 1] + "…"
            payload.update(content=mention + message, flags=4)
        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "mgu-notice-watch/1.0",
            },
            method="POST",
        )
        if not request_json(request, self.timeout, "Discord").get("id"):
            raise DeliveryError("Discord response did not include a message ID")
