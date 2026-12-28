"""Alerts sent straight to APNs (Apple) and FCM (Google), decision of
2026-12-16: no Expo Push, no other third party.

Credentials only come from the environment. Nothing here logs a token, a stop
or a habit: APNs carries the token in the URL, so errors are logged by type,
status and reason only.
"""

import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum

import httpx

logger = logging.getLogger(__name__)

APNS_HOSTS = ("https://api.push.apple.com", "https://api.sandbox.push.apple.com")
APP_ID = "com.smarsys.swissbustracker"
# Created by the app before it asks for the permission.
ANDROID_CHANNEL = "habit-alerts"
# Names the button « Prochaines options », declared by the app when it starts
# (src/lib/notifications/push.ts). A build that does not know it shows the
# alert without the button.
ALERT_CATEGORY = "habit_alert"
# Apple refuses a provider token older than an hour, and refreshing it more
# often than every 20 minutes.
APNS_JWT_SECONDS = 45 * 60
TIMEOUT_SECONDS = 10.0


class PushResult(Enum):
    sent = "sent"
    # The token will never work again: erase it.
    gone = "gone"
    # Try again at the next look.
    failed = "failed"


@dataclass(frozen=True)
class Outcome:
    result: PushResult
    # APNs only: when the token stopped being valid.
    gone_since: datetime | None = None


SENT = Outcome(PushResult.sent)
FAILED = Outcome(PushResult.failed)


@dataclass(frozen=True)
class Alert:
    habit_id: str
    title: str
    body: str
    # Alerts with the same tag replace each other on the phone.
    tag: str
    # Not worth delivering later: a phone that was off must not show it.
    expires_at: datetime


def _secret(name: str) -> str:
    """A PEM or JSON secret: as is, with \\n written out, or in base64 (easier
    to paste in a hosting panel)."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return ""
    if not raw.startswith(("-----", "{")):
        try:
            raw = base64.b64decode(raw, validate=False).decode("utf-8").strip()
        except ValueError:
            return ""
    return raw.replace("\\n", "\n") if raw.startswith("-----") else raw


class ApnsSender:
    def __init__(self, key: str, key_id: str, team_id: str, topic: str):
        self._key, self._key_id, self._team_id, self._topic = key, key_id, team_id, topic
        self._jwt: tuple[float, str] | None = None
        # Kept open: Apple asks not to reconnect for each alert.
        self._client: httpx.AsyncClient | None = None
        # A missing library or an unusable key must fail at startup, not at the
        # first alert.
        import h2  # noqa: F401 - APNs only speaks HTTP/2

        self._authorization()

    def _authorization(self) -> str:
        import jwt

        now = time.time()
        if self._jwt is None or now - self._jwt[0] > APNS_JWT_SECONDS:
            token = jwt.encode(
                {"iss": self._team_id, "iat": int(now)},
                self._key,
                algorithm="ES256",
                headers={"kid": self._key_id},
            )
            self._jwt = (now, token)
        return f"bearer {self._jwt[1]}"

    async def send(self, token: str, alert: Alert) -> Outcome:
        payload = {
            "aps": {
                "alert": {"title": alert.title, "body": alert.body},
                "sound": "default",
                "thread-id": f"habit-{alert.habit_id}",
                "category": ALERT_CATEGORY,
            },
            # expo-notifications hands `body` over as the notification's data.
            "body": {"habit_id": alert.habit_id},
        }
        headers = {
            "authorization": self._authorization(),
            "apns-topic": self._topic,
            "apns-push-type": "alert",
            "apns-priority": "10",
            "apns-expiration": str(int(alert.expires_at.timestamp())),
            "apns-collapse-id": alert.tag,
        }
        refused_by_production = False
        if self._client is None:
            self._client = httpx.AsyncClient(http2=True, timeout=TIMEOUT_SECONDS)
        # A build signed for development has a sandbox token, which the
        # production host reports as BadDeviceToken.
        for host in APNS_HOSTS:
            try:
                response = await self._client.post(
                    f"{host}/3/device/{token}", json=payload, headers=headers
                )
            except httpx.HTTPError as e:
                logger.warning("APNs request failed: %s", type(e).__name__)
                return FAILED
            if response.status_code == 200:
                return SENT
            reason, timestamp = _apns_error(response)
            if reason != "BadDeviceToken":
                break
            refused_by_production = True
        if reason in ("Unregistered", "ExpiredToken"):
            since = datetime.fromtimestamp(timestamp / 1000, UTC) if timestamp else None
            return Outcome(PushResult.gone, since)
        if refused_by_production and reason in ("BadDeviceToken", "BadEnvironmentKeyInToken"):
            # Refused by both environments, or by the only one our key opens.
            return Outcome(PushResult.gone)
        if reason == "ExpiredProviderToken":
            self._jwt = None
        logger.warning("APNs refused an alert: %s %s", response.status_code, reason)
        return FAILED


def _word(value: object) -> str:
    """A reason fit for a log: a plain word, never free text."""
    return value if isinstance(value, str) and re.fullmatch(r"\w{1,40}", value) else "?"


def _apns_error(response: httpx.Response) -> tuple[str, int | None]:
    try:
        data = response.json()
        timestamp = data.get("timestamp")
        return _word(data.get("reason")), timestamp if isinstance(timestamp, int) else None
    except (ValueError, AttributeError):
        return "?", None


class FcmSender:
    SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
    TOKEN_URL = "https://oauth2.googleapis.com/token"

    def __init__(self, account: dict[str, str]):
        self._project = account["project_id"]
        self._email = account["client_email"]
        self._key = account["private_key"]
        self._access: tuple[float, str] | None = None
        self._assertion()  # an unusable key must fail at startup

    def _assertion(self) -> str:
        import jwt

        now = int(time.time())
        claims = {
            "iss": self._email,
            "scope": self.SCOPE,
            "aud": self.TOKEN_URL,
            "iat": now,
            "exp": now + 3600,
        }
        return jwt.encode(claims, self._key, algorithm="RS256")

    async def _access_token(self, client: httpx.AsyncClient) -> str:
        if self._access is None or time.time() > self._access[0]:
            response = await client.post(
                self.TOKEN_URL,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": self._assertion(),
                },
            )
            if response.status_code != 200:
                raise ValueError(f"token endpoint answered {response.status_code}")
            data = response.json()
            self._access = (time.time() + int(data["expires_in"]) - 300, data["access_token"])
        return self._access[1]

    async def send(self, token: str, alert: Alert) -> Outcome:
        ttl = max(0, int((alert.expires_at - datetime.now(UTC)).total_seconds()))
        message = {
            "token": token,
            # No `notification` block: with one, Firebase draws the alert itself
            # when the app is closed, without any button. With data only,
            # expo-notifications draws it when the app is closed or behind, and
            # the app itself when it is open (push.ts, showDataOnlyAlert):
            # builds older than app#35 show nothing while open. Keys: `message`
            # is the text, `body` the data (JSON), `tag` the identifier.
            # Every value must be a string.
            "data": {
                "title": alert.title,
                "message": alert.body,
                "body": json.dumps({"habit_id": alert.habit_id}),
                "tag": alert.tag,
                "channelId": ANDROID_CHANNEL,
                "categoryId": ALERT_CATEGORY,
            },
            # HIGH wakes a sleeping phone, which draws the alert.
            "android": {"priority": "HIGH", "ttl": f"{ttl}s"},
        }
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
                access = await self._access_token(client)
                response = await client.post(
                    f"https://fcm.googleapis.com/v1/projects/{self._project}/messages:send",
                    json={"message": message},
                    headers={"authorization": f"Bearer {access}"},
                )
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            logger.warning("FCM request failed: %s", type(e).__name__)
            return FAILED
        if response.status_code == 200:
            return SENT
        code = _fcm_error(response)
        if code == "UNREGISTERED" or (code == "INVALID_ARGUMENT" and _fcm_bad_token(response)):
            # A token FCM never issued (or no longer knows): erased like an
            # unregistered one, so a made-up token cannot keep using the
            # OJP quota for 90 days. Any other invalid argument is our bug:
            # logged, the token kept.
            return Outcome(PushResult.gone)
        if response.status_code == 401:
            self._access = None
        logger.warning("FCM refused an alert: %s %s", response.status_code, code)
        return FAILED


def _fcm_error(response: httpx.Response) -> str:
    """The FCM error code, from the `details` of a google.rpc.Status."""
    try:
        error = response.json()["error"]
        for detail in error.get("details", []):
            if "errorCode" in detail:
                return _word(detail["errorCode"])
        return _word(error.get("status"))
    except (ValueError, KeyError, TypeError, AttributeError):
        return "?"


def _fcm_bad_token(response: httpx.Response) -> bool:
    """Whether FCM blames the registration token itself (a BadRequest
    field violation on message.token)."""
    try:
        for detail in response.json()["error"].get("details", []):
            for violation in detail.get("fieldViolations", []):
                if violation.get("field") == "message.token":
                    return True
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return False


Senders = dict[str, ApnsSender | FcmSender]


def senders_from_env() -> Senders:
    """One sender per platform whose credentials are complete and usable. A
    bad key turns that platform off, and says so, without touching the rest."""
    senders: Senders = {}
    key = _secret("APNS_PRIVATE_KEY")
    key_id, team_id = os.getenv("APNS_KEY_ID", "").strip(), os.getenv("APNS_TEAM_ID", "").strip()
    if key and key_id and team_id:
        try:
            senders["ios"] = ApnsSender(key, key_id, team_id, os.getenv("APNS_TOPIC", "") or APP_ID)
        except Exception as e:  # noqa: BLE001 - any key problem, never its text
            logger.error("APNs credentials unusable: %s", type(e).__name__)
    account = _secret("FCM_SERVICE_ACCOUNT_JSON")
    if account:
        try:
            senders["android"] = FcmSender(json.loads(account))
        except Exception as e:  # noqa: BLE001
            logger.error("FCM credentials unusable: %s", type(e).__name__)
    return senders
