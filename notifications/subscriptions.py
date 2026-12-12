from .repository import utcnow
from .schemas import Preferences, Subscription
from .security import AuthorizationError, Tokens, rate_limit


class SubscriptionService:
    def __init__(self, repo, config, mailer):
        self.repo, self.config, self.mailer = repo, config, mailer
        self.tokens = Tokens(config.signing_secret)

    def subscribe(self, request: Subscription):
        if len(self.config.signing_secret) < 32:
            raise ValueError(
                "Configure NOTIFY_SIGNING_SECRET before accepting subscriptions."
            )
        rate_limit(self.repo, "registration:global", 50)
        rate_limit(self.repo, "registration:" + request.email, 3)
        now = utcnow()
        prefs = Preferences(**request.model_dump(exclude={"name", "email", "consent"}))
        with self.repo.connection(write=True) as c:
            existing = c.execute(
                "SELECT id FROM subscribers WHERE email=?", (request.email,)
            ).fetchone()
            if existing:
                # Reconfirmation permits recovery/reactivation, but cannot change data without inbox ownership.
                sid = existing["id"]
            else:
                sid = c.execute(
                    """INSERT INTO subscribers(name,email,preferences,created_at,updated_at,consent_at,verification_requested_at)
                    VALUES (?,?,?,?,?,?,?)""",
                    (
                        request.name,
                        request.email,
                        prefs.model_dump_json(),
                        now,
                        now,
                        now,
                        now,
                    ),
                ).lastrowid
        subscriber = self.repo.subscriber(sid)
        token = self.tokens.issue(subscriber, "verify")
        rate_limit(self.repo, "smtp:all", self.config.emails_per_minute, 60)
        outcome = self.mailer.send_verification(
            subscriber, self.config.public_url.rstrip("/") + "/verify?token=" + token
        )
        if outcome.status != "SENT":
            # No verification token is returned to the caller: ownership must be proved through the inbox.
            return {
                "status": "verification_unconfirmed",
                "message": "Verification delivery was not confirmed. Use the verification resend action after the cooldown.",
            }
        return {
            "status": "verification_requested",
            "message": "Check your inbox and confirm ownership to activate job alerts.",
        }

    def resend_verification(self, email):
        rate_limit(self.repo, "registration:global", 50)
        rate_limit(self.repo, "registration:" + str(email).lower(), 3)
        with self.repo.connection() as c:
            row = c.execute(
                "SELECT id FROM subscribers WHERE email=?",
                (str(email).lower(),),
            ).fetchone()
        if row:
            rate_limit(self.repo, "smtp:all", self.config.emails_per_minute, 60)
            subscriber = self.repo.subscriber(row[0])
            token = self.tokens.issue(subscriber, "verify")
            self.mailer.send_verification(
                subscriber,
                self.config.public_url.rstrip("/") + "/verify?token=" + token,
            )
        return {
            "status": "requested",
            "message": "An eligible address will receive a verification email.",
        }

    def authorize(self, token, purpose="manage", conn=None):
        data = self.tokens.validate(token, purpose)
        subscriber = self.repo.subscriber(data["id"], conn)
        if subscriber["token_version"] != data["version"]:
            raise AuthorizationError("This authorization link has been revoked.")
        if purpose == "manage" and not subscriber["is_verified"]:
            raise AuthorizationError("Verify ownership first.")
        return subscriber

    def verify(self, token):
        with self.repo.connection(write=True) as c:
            subscriber = self.authorize(token, "verify", c)
            c.execute(
                "UPDATE subscribers SET is_verified=1,is_active=1,token_version=token_version+1,updated_at=? WHERE id=?",
                (utcnow(), subscriber["id"]),
            )
            subscriber = self.repo.subscriber(subscriber["id"], c)
        return {
            "status": "active",
            "management_token": self.tokens.issue(subscriber, "manage", 365 * 86400),
        }

    def update(self, token, preferences: Preferences):
        with self.repo.connection(write=True) as c:
            s = self.authorize(token, conn=c)
            c.execute(
                "UPDATE subscribers SET preferences=?,updated_at=? WHERE id=?",
                (preferences.model_dump_json(), utcnow(), s["id"]),
            )
        return {"status": "updated"}

    def unsubscribe(self, token, purpose="manage"):
        with self.repo.connection(write=True) as c:
            s = self.authorize(token, purpose, c)
            c.execute(
                "UPDATE subscribers SET is_active=0,token_version=token_version+1,updated_at=? WHERE id=?",
                (utcnow(), s["id"]),
            )
        return {"status": "unsubscribed"}

    def links(self, subscriber):
        base = self.config.public_url.rstrip("/")
        return {
            purpose: base
            + "/"
            + purpose
            + "?token="
            + self.tokens.issue(subscriber, purpose, 365 * 86400)
            for purpose in ("manage", "unsubscribe")
        }
