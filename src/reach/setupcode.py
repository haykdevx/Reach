"""Setup codes: one string that tells a new PC where the hub is and lets it join once."""
import base64
import json
from urllib.parse import urlparse

PREFIX = "reach1-"


def make(hub_url: str, token: str) -> str:
    payload = json.dumps({"u": hub_url.rstrip("/"), "t": token}, separators=(",", ":")).encode()
    return PREFIX + base64.urlsafe_b64encode(payload).decode().rstrip("=")


def parse(code: str) -> tuple[str, str]:
    code = (code or "").strip()
    if not code.startswith(PREFIX):
        raise ValueError("not a Reach setup code (it should start with reach1-)")
    body = code[len(PREFIX):]
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        url, token = data["u"], data["t"]
    except Exception as exc:  # noqa: BLE001 - any decoding problem means a bad code
        raise ValueError("the setup code is damaged; copy it again") from exc
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not isinstance(token, str):
        raise ValueError("the setup code is damaged; copy it again")
    return url, token
