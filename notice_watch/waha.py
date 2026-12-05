from dataclasses import dataclass, field
import json
import re
from urllib.parse import quote, urlsplit
from urllib.request import Request

from .delivery import DeliveryError, request_json
from .sources import Notice


TEST_MESSAGE = "[TEST] MGU Notice Watch — WhatsApp delivery check."


@dataclass(frozen=True)
class Waha:
    base_url: str
    api_key: str = field(repr=False)
    session: str
    chat_id: str
    timeout: int

    def __post_init__(self) -> None:
        parts = urlsplit(self.base_url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username or parts.password or parts.query or parts.fragment):
            raise ValueError("WAHA_BASE_URL must be an HTTP(S) URL without credentials, query or fragment")
        if not self.api_key or self.api_key.startswith("replace-with-"):
            raise ValueError("set WAHA_API_KEY before sending")
        if not self.session.strip():
            raise ValueError("set WAHA_SESSION before sending")
        if not re.fullmatch(r"(?:[0-9]+(?:-[0-9]+)?@g\.us|[0-9]+@(?:c\.us|lid|newsletter))", self.chat_id):
            raise ValueError("set WHATSAPP_CHAT_ID to an @g.us, @c.us, @lid, or @newsletter ID")

    def send(self, message: Notice | str, category: str = "") -> None:
        if isinstance(message, Notice):
            title = " ".join(message.title.split()).replace("*", "∗")
            link_label = "Official PDF" if message.pdf else "Official notice"
            details = f"{category} · {link_label}" if category else link_label
            message = f"*{title}*\n\n{details}\n{message.link}"
        request = Request(
            f"{self.base_url.rstrip('/')}/api/sendText",
            data=json.dumps({
                "session": self.session,
                "chatId": self.chat_id,
                "text": message,
                "linkPreview": False,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Api-Key": self.api_key},
            method="POST",
        )
        if not request_json(request, self.timeout, "WAHA").get("id"):
            raise DeliveryError("WAHA response did not include a message ID")

    def session_status(self) -> str:
        name = quote(self.session, safe="")
        request = Request(
            f"{self.base_url.rstrip('/')}/api/sessions/{name}",
            headers={"Accept": "application/json", "X-Api-Key": self.api_key},
        )
        try:
            result = request_json(request, self.timeout, "WAHA")
        except DeliveryError as error:
            if error.status == 404:
                return "MISSING"
            raise
        status = result.get("status")
        if not isinstance(status, str):
            raise DeliveryError("WAHA response did not include session status")
        if status == "FAILED":
            data = result.get("data")
            reason = data.get("reason") if isinstance(data, dict) else None
            if isinstance(reason, dict) and reason.get("event") == "LoggedOut":
                return "LOGGED_OUT"
        return status
