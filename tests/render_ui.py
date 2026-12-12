"""Offline visual smoke check against a disposable database; no email/network actions."""

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
temp = tempfile.TemporaryDirectory()
os.environ["DATABASE_PATH"] = str(Path(temp.name) / "ui.db")
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["NOTIFY_SIGNING_SECRET"] = "visual-test-secret-" * 3

from PyQt6.QtWidgets import QApplication

from database.database import Database
from database.models import Company, Job
from database.repositories import CompaniesRepository, JobsRepository
from notifications.repository import NotificationRepository, utcnow
from notifications.schemas import Preferences
from ui.main_window import MainWindow

app = QApplication([])
from PyQt6.QtGui import QFontDatabase

for filename in ("segoeui.ttf", "segoeuib.ttf", "seguisb.ttf", "seguiemj.ttf"):
    font = Path("C:/Windows/Fonts") / filename
    if font.exists():
        QFontDatabase.addApplicationFont(str(font))
db = Database()
cid = CompaniesRepository(db).upsert(
    Company(
        name="Example Labs (demo)",
        company_key="demo",
        normalized_name="example labs",
        city="Bengaluru",
        website_url="https://example.com",
        website_status="LIVE",
    )
)
JobsRepository(db).upsert(
    Job(
        company_id=cid,
        title="Python Developer",
        job_url="https://example.com/jobs/python",
        location="Bengaluru",
        skills=["Python", "SQL"],
        work_mode="Remote",
    )
)
repo = NotificationRepository(db.db_path)
with repo.connection(write=True) as c:
    for name, email, verified in [
        ("Alex Morgan (demo)", "alex@example.com", 1),
        ("Sam Patel (demo)", "sam@example.com", 0),
    ]:
        c.execute(
            "INSERT INTO subscribers(name,email,preferences,is_verified,is_active,created_at,updated_at,consent_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                name,
                email,
                Preferences().model_dump_json(),
                verified,
                verified,
                utcnow(),
                utcnow(),
                utcnow(),
            ),
        )

window = MainWindow()
window.resize(1366, 900)
window.show()
out = ROOT / "artifacts"
out.mkdir(exist_ok=True)


def settle():
    for _ in range(100):
        app.processEvents()
        if (
            not window.page_notifications.task
            or not window.page_notifications.task.isRunning()
        ):
            app.processEvents()
            return
        time.sleep(0.05)
    raise RuntimeError("UI worker did not finish")


for index, filename in [
    (0, "search-desktop.png"),
    (8, "notifications-desktop.png"),
    (2, "jobs-desktop.png"),
]:
    window.sidebar.setCurrentRow(index)
    settle()
    window.grab().save(str(out / filename))
    assert window.pages.currentIndex() == index
window.resize(1100, 680)
window.sidebar.setCurrentRow(8)
settle()
window.grab().save(str(out / "notifications-compact.png"))
window.close()
app.processEvents()
db.close()
print("UI navigation, workers, and four rendered screenshots passed.")
