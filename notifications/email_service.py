import html
import smtplib
import ssl
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.utils import make_msgid


@dataclass(frozen=True)
class DeliveryOutcome:
    status: str
    retryable: bool = False
    error: str = ""


class SMTPEmailService:
    """Only a positive DATA response is success; lost DATA responses are uncertain."""

    def __init__(self, config):
        self.config = config

    def send(self, recipient, subject, text, html_body, message_id):
        cfg = self.config
        if not cfg.smtp_host:
            return DeliveryOutcome("FAILED", False, "SMTP is not configured")
        if cfg.smtp_username and not cfg.smtp_password:
            return DeliveryOutcome("FAILED", False, "SMTP password is not configured")
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = (
            str(cfg.smtp_from),
            recipient,
            subject,
            message_id,
        )
        msg.set_content(text)
        msg.add_alternative(html_body, subtype="html")
        client = None
        data_started = False
        try:
            context = ssl.create_default_context()
            if cfg.smtp_ssl:
                client = smtplib.SMTP_SSL(
                    cfg.smtp_host, cfg.smtp_port, timeout=30, context=context
                )
            else:
                client = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30)
                client.ehlo()
                client.starttls(context=context)
            client.ehlo()
            if cfg.smtp_username:
                client.login(cfg.smtp_username, cfg.smtp_password)
            code, _ = client.mail(str(cfg.smtp_from))
            if code != 250:
                return DeliveryOutcome(
                    "FAILED", 400 <= code < 500, f"SMTP MAIL rejected ({code})"
                )
            code, _ = client.rcpt(recipient)
            if code not in (250, 251):
                return DeliveryOutcome(
                    "FAILED", 400 <= code < 500, f"SMTP RCPT rejected ({code})"
                )
            data_started = True
            code, _ = client.data(msg.as_bytes(policy=policy.SMTP))
            if code != 250:
                return DeliveryOutcome(
                    "FAILED", 400 <= code < 500, f"SMTP DATA rejected ({code})"
                )
            return DeliveryOutcome("SENT")
        except smtplib.SMTPResponseException as exc:
            return DeliveryOutcome(
                "FAILED", 400 <= exc.smtp_code < 500, f"SMTP rejected ({exc.smtp_code})"
            )
        except (OSError, smtplib.SMTPException):
            return DeliveryOutcome(
                "UNKNOWN" if data_started else "FAILED",
                not data_started,
                "Connection lost during DATA"
                if data_started
                else "SMTP connection failed",
            )
        finally:
            if client:
                # QUIT failures must not turn a confirmed DATA acceptance into a retry.
                try:
                    client.close()
                except OSError:
                    pass

    def send_verification(self, subscriber, url):
        text = f"Hello {subscriber['name']},\n\nConfirm your job alerts subscription: {url}\n\nThis link expires in 24 hours. Ignore this email if you did not request it."
        body = f'<p>Hello {html.escape(subscriber["name"])},</p><p><a href="{html.escape(url, quote=True)}">Confirm job alerts</a></p><p>This link expires in 24 hours. Ignore this email if you did not request it.</p>'
        return self.send(
            subscriber["email"],
            "Confirm your AI Job Finder subscription",
            text,
            body,
            make_msgid(),
        )
