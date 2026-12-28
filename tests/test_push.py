"""What is sent to Apple and Google, and how their answers are read."""

import asyncio
import base64
import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from app.logsetup import configure_logging
from app.push import SENT, Alert, ApnsSender, FcmSender, PushResult, senders_from_env

TOKEN = "ab" * 32


def _pem(key) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


# Generated for each run: no key lives in this repository.
EC_KEY = ec.generate_private_key(ec.SECP256R1())
RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ACCOUNT = {"project_id": "p1", "client_email": "relay@p1.iam", "private_key": _pem(RSA_KEY)}


@pytest.fixture
def alert():
    return Alert("12", "Ligne 425 : départ annulé", "Départ de 12:31.", "tag1", datetime.now(UTC) + timedelta(minutes=9))


@pytest.fixture
def server(monkeypatch):
    """Real httpx clients on a scripted transport."""
    seen: list[httpx.Request] = []
    answers: list[httpx.Response] = []

    def handler(request):
        if request.url.host == "oauth2.googleapis.com":
            seen.append(request)
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        seen.append(request)
        return answers.pop(0) if answers else httpx.Response(200, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(**(kw | {"transport": httpx.MockTransport(handler)}))
    )
    return seen, answers


def _apns():
    return ApnsSender(_pem(EC_KEY), "KEY1", "TEAM1", "com.example.app")


def _refusal(status, reason, **more):
    return httpx.Response(status, json={"reason": reason, **more})


def test_apns_request(server, alert):
    seen, _ = server
    assert asyncio.run(_apns().send(TOKEN, alert)) == SENT
    (request,) = seen
    assert str(request.url) == f"https://api.push.apple.com/3/device/{TOKEN}"
    h = request.headers
    assert (h["apns-topic"], h["apns-push-type"], h["apns-priority"]) == ("com.example.app", "alert", "10")
    assert h["apns-collapse-id"] == "tag1"
    assert int(h["apns-expiration"]) == int(alert.expires_at.timestamp())
    claims = jwt.decode(h["authorization"].removeprefix("bearer "), EC_KEY.public_key(), algorithms=["ES256"])
    assert claims["iss"] == "TEAM1"
    payload = json.loads(request.content)
    assert payload["aps"]["alert"] == {"title": alert.title, "body": alert.body}
    # The button « Prochaines options » (app, src/lib/notifications/push.ts).
    assert payload["aps"]["category"] == "habit_alert"
    # expo-notifications (iOS) reads the data of a remote alert from `body`.
    assert payload["body"] == {"habit_id": "12"}


def test_apns_sandbox_token_is_found(server, alert):
    seen, answers = server
    answers += [_refusal(400, "BadDeviceToken"), httpx.Response(200)]
    assert asyncio.run(_apns().send(TOKEN, alert)) == SENT
    assert seen[1].url.host == "api.sandbox.push.apple.com"


@pytest.mark.parametrize(
    ("replies", "expected"),
    [
        ([(410, "Unregistered")], PushResult.gone),
        ([(410, "ExpiredToken")], PushResult.gone),
        ([(400, "BadDeviceToken"), (400, "BadDeviceToken")], PushResult.gone),
        ([(400, "BadDeviceToken"), (403, "BadEnvironmentKeyInToken")], PushResult.gone),
        # Our own mistakes and passing failures never erase a device.
        ([(403, "BadEnvironmentKeyInToken")], PushResult.failed),
        ([(403, "InvalidProviderToken")], PushResult.failed),
        ([(400, "DeviceTokenNotForTopic")], PushResult.failed),
        ([(429, "TooManyRequests")], PushResult.failed),
        ([(503, "Shutdown")], PushResult.failed),
        ([(400, "BadDeviceToken"), (503, "Shutdown")], PushResult.failed),
    ],
)
def test_apns_refusals(server, alert, replies, expected):
    server[1].extend(_refusal(*r) for r in replies)
    assert asyncio.run(_apns().send(TOKEN, alert)).result is expected


def test_apns_says_since_when_a_token_is_gone(server, alert):
    server[1].append(_refusal(410, "Unregistered", timestamp=1_776_000_000_000))
    outcome = asyncio.run(_apns().send(TOKEN, alert))
    assert outcome.gone_since == datetime.fromtimestamp(1_776_000_000, UTC)


def test_fcm_request(server, alert):
    seen, _ = server
    sender = FcmSender(ACCOUNT)
    assert asyncio.run(sender.send("fcm-token", alert)) == SENT
    assert asyncio.run(sender.send("fcm-token", alert)) == SENT
    oauth, first, _second = seen  # one access token for both
    assertion = httpx.QueryParams(oauth.content.decode())["assertion"]
    claims = jwt.decode(assertion, RSA_KEY.public_key(), algorithms=["RS256"], audience=FcmSender.TOKEN_URL)
    assert claims["scope"] == FcmSender.SCOPE
    assert str(first.url) == "https://fcm.googleapis.com/v1/projects/p1/messages:send"
    assert first.headers["authorization"] == "Bearer at"
    message = json.loads(first.content)["message"]
    # With a `notification` block, here or under `android`, Firebase draws the
    # alert of a closed app itself: no button.
    assert "notification" not in message
    assert set(message["android"]) == {"priority", "ttl"}
    assert message["android"]["priority"] == "HIGH"
    data = message["data"]
    assert (data["title"], data["message"]) == (alert.title, alert.body)
    assert (data["channelId"], data["categoryId"], data["tag"]) == ("habit-alerts", "habit_alert", "tag1")
    # FCM refuses the whole message for one value that is not a string.
    assert all(isinstance(value, str) for value in data.values())
    assert 500 < int(message["android"]["ttl"].removesuffix("s")) <= 540
    # expo-notifications (Android) parses `body` as the data of the alert.
    assert json.loads(message["data"]["body"]) == {"habit_id": "12"}


def _fcm_refusal(status, code, field=None):
    details = [{"errorCode": code}]
    if field:
        details.append({"fieldViolations": [{"field": field, "description": "Invalid"}]})
    return httpx.Response(status, json={"error": {"status": "X", "details": details}})


@pytest.mark.parametrize(
    ("field", "expected"),
    [("message.token", PushResult.gone), ("message.android.ttl", PushResult.failed), (None, PushResult.failed)],
)
def test_a_token_fcm_never_issued_is_erased(server, alert, field, expected):
    server[1].append(_fcm_refusal(400, "INVALID_ARGUMENT", field))
    assert asyncio.run(FcmSender(ACCOUNT).send("made-up", alert)).result is expected


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (404, "UNREGISTERED", PushResult.gone),
        (400, "INVALID_ARGUMENT", PushResult.failed),
        (403, "SENDER_ID_MISMATCH", PushResult.failed),
        (429, "QUOTA_EXCEEDED", PushResult.failed),
        (503, "UNAVAILABLE", PushResult.failed),
    ],
)
def test_fcm_refusals(server, alert, status, code, expected):
    server[1].append(_fcm_refusal(status, code))
    assert asyncio.run(FcmSender(ACCOUNT).send("fcm-token", alert)).result is expected


def test_nothing_private_is_logged_even_in_debug(server, alert, monkeypatch, caplog):
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    root = logging.getLogger()
    before = root.level
    configure_logging()
    try:
        server[1].extend([_refusal(403, f"free text with {TOKEN}"), _fcm_refusal(400, "INVALID_ARGUMENT")])
        asyncio.run(_apns().send(TOKEN, alert))
        asyncio.run(FcmSender(ACCOUNT).send(TOKEN, alert))
        assert logging.getLogger("hpack").getEffectiveLevel() >= logging.WARNING
    finally:
        root.setLevel(before)
    assert "APNs refused an alert: 403 ?" in caplog.text
    assert "FCM refused an alert: 400 INVALID_ARGUMENT" in caplog.text
    for private in (TOKEN, "Départ de", "PRIVATE KEY", "bearer"):
        assert private not in caplog.text


def _env(monkeypatch, **values):
    for name in ("APNS_PRIVATE_KEY", "APNS_KEY_ID", "APNS_TEAM_ID", "APNS_TOPIC", "FCM_SERVICE_ACCOUNT_JSON"):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("encode", [
    lambda s: s,
    lambda s: s.replace("\n", "\\n") if s.startswith("-----") else s,
    lambda s: base64.b64encode(s.encode()).decode(),
])
def test_credentials_in_any_pasted_form(monkeypatch, encode):
    _env(
        monkeypatch,
        APNS_PRIVATE_KEY=encode(_pem(EC_KEY)), APNS_KEY_ID="K", APNS_TEAM_ID="T",
        FCM_SERVICE_ACCOUNT_JSON=encode(json.dumps(ACCOUNT)),
    )
    assert set(senders_from_env()) == {"ios", "android"}


def test_missing_or_bad_credentials_turn_one_platform_off(monkeypatch, caplog):
    _env(monkeypatch)
    assert senders_from_env() == {}
    _env(
        monkeypatch,
        APNS_PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\nsecretnonsense\n-----END PRIVATE KEY-----",
        APNS_KEY_ID="K", APNS_TEAM_ID="T", FCM_SERVICE_ACCOUNT_JSON=json.dumps(ACCOUNT),
    )
    assert set(senders_from_env()) == {"android"}
    assert "APNs credentials unusable" in caplog.text and "secretnonsense" not in caplog.text
