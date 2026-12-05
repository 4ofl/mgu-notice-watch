import json
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class DeliveryError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, retry_after: int = 0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(request: Request, timeout: int, service: str) -> dict:
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            result = json.loads(response.read(1_000_001))
    except HTTPError as error:
        with error:
            retry_after = error.headers.get("Retry-After", "")
            try:
                seconds = max(0, int(float(retry_after) + 0.999))
            except (ValueError, OverflowError):
                seconds = 0
        raise DeliveryError(f"{service} returned HTTP {error.code}", error.code, seconds) from None
    except (OSError, ValueError):
        raise DeliveryError(f"{service} request failed or returned an invalid response") from None
    if not isinstance(result, dict):
        raise DeliveryError(f"{service} returned an unexpected response")
    return result
