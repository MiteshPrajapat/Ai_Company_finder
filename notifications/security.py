import base64
import hashlib
import hmac
import json
import time


class AuthorizationError(ValueError):
    pass


class Tokens:
    def __init__(self, secret):
        self.secret = secret

    def issue(self, subscriber, purpose, lifetime=86400):
        if len(self.secret) < 32:
            raise ValueError(
                "Configure NOTIFY_SIGNING_SECRET (at least 32 characters)."
            )
        payload = json.dumps(
            {
                "id": subscriber["id"],
                "version": subscriber["token_version"],
                "purpose": purpose,
                "exp": int(time.time()) + lifetime,
            },
            separators=(",", ":"),
        )
        body = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
        sig = hmac.new(self.secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        return body + "." + sig

    def validate(self, token, purpose):
        try:
            if len(self.secret) < 32 or len(token) > 2048:
                raise ValueError()
            body, signature = token.split(".")
            expected = hmac.new(
                self.secret.encode(), body.encode(), hashlib.sha256
            ).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError()
            data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            if data["purpose"] != purpose or data["exp"] <= time.time():
                raise ValueError()
            return data
        except (ValueError, KeyError, TypeError) as exc:
            raise AuthorizationError("Invalid or expired authorization token.") from exc


def require_admin(config, token):
    if len(config.admin_token) < 32 or not hmac.compare_digest(
        token or "", config.admin_token
    ):
        raise AuthorizationError("Administrator authorization required.")


def rate_limit(repo, scope, limit, seconds=3600):
    # Hash addresses/client identifiers so throttling records do not disclose them.
    key = hashlib.sha256(scope.encode()).hexdigest()
    window = int(time.time()) // seconds
    with repo.connection(write=True) as c:
        row = c.execute(
            "SELECT * FROM notification_rate_limits WHERE scope=?", (key,)
        ).fetchone()
        count = row["count"] if row and row["window"] == window else 0
        if count >= limit:
            raise ValueError("Rate limit reached. Please try again later.")
        c.execute(
            "INSERT INTO notification_rate_limits VALUES (?,?,?) ON CONFLICT(scope) DO UPDATE SET window=excluded.window,count=excluded.count",
            (key, window, count + 1),
        )
