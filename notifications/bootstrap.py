from .config import NotificationConfig
from .digest_service import DigestService
from .email_service import SMTPEmailService
from .repository import NotificationRepository


def build(config=None):
    config = config or NotificationConfig.from_env()
    from database.database import Database

    db = Database(config.database_path)
    db.close()
    repo = NotificationRepository(config.database_path)
    return DigestService(repo, config, SMTPEmailService(config))
