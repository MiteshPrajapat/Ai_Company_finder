"""Notification control center. Database and network work stays off the Qt UI thread."""

import os
import subprocess
import sys
from pathlib import Path

from PyQt6.QtCore import Qt, QThread, QTime, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from notifications.bootstrap import build
from notifications.config import NotificationConfig
from notifications.scheduler import scheduler_status
from notifications.schemas import Preferences, Subscription


class Task(QThread):
    result = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, callback, parent=None):
        super().__init__(parent)
        self.callback = callback

    def run(self):
        try:
            self.result.emit(self.callback())
        except Exception as exc:
            # Do not surface SMTP responses, credentials, or tokens.
            self.failed.emit(
                "The action could not be completed. Check your notification configuration and try again. "
                + type(exc).__name__
            )


class PreferencesDialog(QDialog):
    def __init__(self, subscriber=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Edit preferences" if subscriber else "Add subscriber")
        self.resize(540, 650)
        self.subscriber = subscriber
        outer = QVBoxLayout(self)
        area = QScrollArea()
        area.setWidgetResizable(True)
        content = QWidget()
        form = QFormLayout(content)
        form.setSpacing(12)
        self.fields = {}
        cfg = NotificationConfig.from_env()
        values = (
            subscriber["preferences"]
            if subscriber
            else Preferences(
                notification_time=cfg.default_time, timezone=cfg.default_timezone
            ).model_dump()
        )
        if not subscriber:
            for name in ("name", "email"):
                self.fields[name] = QLineEdit()
                form.addRow(name.capitalize(), self.fields[name])
        labels = {
            "preferred_job_roles": "Job roles",
            "preferred_locations": "Locations",
            "preferred_skills": "Required skills",
            "minimum_salary": "Minimum annual salary",
            "salary_currency": "Salary currency",
            "experience_level": "Experience text",
            "employment_type": "Employment type",
            "timezone": "Timezone",
        }
        for key, label in labels.items():
            value = values.get(key)
            field = QLineEdit(
                ", ".join(value)
                if isinstance(value, list)
                else str(value)
                if value is not None
                else ""
            )
            if key.startswith("preferred_"):
                field.setPlaceholderText("Comma separated; blank for any")
            if key == "minimum_salary":
                field.setToolTip(
                    "Only jobs with an explicit annual salary amount and matching currency qualify."
                )
            self.fields[key] = field
            form.addRow(label, field)
        self.remote = QComboBox()
        self.remote.addItems(["any", "remote", "onsite", "hybrid"])
        self.remote.setCurrentText(values["remote_preference"])
        form.addRow("Work arrangement", self.remote)
        self.time = QTimeEdit(QTime.fromString(values["notification_time"], "HH:mm"))
        self.time.setDisplayFormat("HH:mm")
        form.addRow("Daily email time", self.time)
        self.consent = QCheckBox("The subscriber requested these job alerts")
        self.consent.setVisible(subscriber is None)
        form.addRow(self.consent)
        hint = QLabel(
            "New subscribers must confirm ownership through their inbox. Times use the subscriber’s timezone."
        )
        hint.setWordWrap(True)
        hint.setObjectName("headerSubtitle")
        form.addRow(hint)
        area.setWidget(content)
        outer.addWidget(area)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setText(
            "Save preferences" if subscriber else "Send verification email"
        )
        buttons.accepted.connect(self.validate)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    def validate(self):
        values = {k: field.text().strip() for k, field in self.fields.items()}
        for k in ("preferred_job_roles", "preferred_locations", "preferred_skills"):
            values[k] = [v.strip() for v in values[k].split(",") if v.strip()]
        values["minimum_salary"] = values["minimum_salary"] or None
        values.update(
            remote_preference=self.remote.currentText(),
            notification_time=self.time.time().toString("HH:mm"),
        )
        try:
            self.value = (
                Preferences(**values)
                if self.subscriber
                else Subscription(**values, consent=self.consent.isChecked())
            )
        except ValueError:
            QMessageBox.warning(
                self,
                "Check preferences",
                "Enter a valid name, email, salary, and IANA timezone. New subscriptions require consent.",
            )
            return
        self.accept()


class NotificationsWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.task = None
        self.subscribers = {}
        self._buttons = []
        self._init_ui()
        self.timer = QTimer(self)
        self.timer.setInterval(15000)
        self.timer.timeout.connect(lambda: self.refresh() if self.isVisible() else None)
        self.timer.start()

    def button(self, text, callback, primary=False):
        button = QPushButton(text)
        button.setObjectName("btnPrimary" if primary else "btnSecondary")
        button.clicked.connect(callback)
        self._buttons.append(button)
        return button

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 24, 26, 20)
        layout.setSpacing(18)
        top = QHBoxLayout()
        heading = QVBoxLayout()
        eyebrow = QLabel("DELIVERY CENTER")
        eyebrow.setObjectName("eyebrow")
        heading.addWidget(eyebrow)
        title = QLabel("Job notifications")
        title.setObjectName("pageTitle")
        heading.addWidget(title)
        subtitle = QLabel(
            "Fresh opportunities. Personal schedules. A clear delivery record."
        )
        subtitle.setObjectName("headerSubtitle")
        heading.addWidget(subtitle)
        top.addLayout(heading, 1)
        top.addWidget(self.button("Refresh", self.refresh))
        top.addWidget(self.button("+ Add subscriber", self.add_subscriber, True))
        layout.addLayout(top)
        metrics = QHBoxLayout()
        metrics.setSpacing(12)
        self.metrics = {}
        for key, label in [
            ("active_subscribers", "ACTIVE SUBSCRIBERS"),
            ("emails_sent", "EMAILS DELIVERED"),
            ("jobs_notified", "JOBS NOTIFIED"),
            ("failed_emails", "FAILED DELIVERIES"),
        ]:
            card = QFrame()
            card.setObjectName("metricCard")
            box = QVBoxLayout(card)
            box.setContentsMargins(18, 16, 18, 16)
            value = QLabel("—")
            value.setObjectName("statValue")
            label_widget = QLabel(label)
            label_widget.setObjectName("metricLabel")
            box.addWidget(value)
            box.addWidget(label_widget)
            metrics.addWidget(card, 1)
            self.metrics[key] = value
        layout.addLayout(metrics)
        service_card = QFrame()
        service_card.setObjectName("compactCard")
        service_layout = QVBoxLayout(service_card)
        service_layout.setContentsMargins(18, 14, 18, 14)
        self.service_label = QLabel("Scheduler status will appear here")
        self.service_label.setObjectName("sectionTitle")
        self.next_label = QLabel("Default schedule: 08:00 · Asia/Kolkata")
        self.next_label.setObjectName("headerSubtitle")
        self.next_label.setWordWrap(True)
        service_layout.addWidget(self.service_label)
        service_layout.addWidget(self.next_label)
        controls = QHBoxLayout()
        for text, callback in [
            ("Start service", self.start_service),
            ("Stop service", self.stop_service),
            ("Send digests", self.send_now),
            ("Retry failures", self.retry_failed),
        ]:
            controls.addWidget(self.button(text, callback))
        controls.addStretch()
        service_layout.addLayout(controls)
        layout.addWidget(service_card)
        self.tabs = QTabWidget()
        subscriber_page = QWidget()
        sub_layout = QVBoxLayout(subscriber_page)
        sub_layout.setContentsMargins(0, 12, 0, 0)
        bar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Find a subscriber by name or email…")
        self.search.textChanged.connect(self.filter_subscribers)
        bar.addWidget(self.search, 1)
        for text, callback in [
            ("Preferences", self.edit_subscriber),
            ("Preview", self.preview),
            ("Test email", self.test_email),
            ("Unsubscribe", self.unsubscribe),
        ]:
            bar.addWidget(self.button(text, callback))
        sub_layout.addLayout(bar)
        self.sub_table = self.table(
            ["Name", "Email", "Status", "Schedule", "Last email"]
        )
        sub_layout.addWidget(self.sub_table)
        self.tabs.addTab(subscriber_page, "Subscribers")
        self.history_table = self.table(
            ["Job", "Company", "Subscriber ID", "Delivery", "Attempts", "Sent at (UTC)"]
        )
        self.tabs.addTab(self.history_table, "Delivery history")
        self.logs_table = self.table(
            [
                "Started (UTC)",
                "Result",
                "Subscribers",
                "Emails sent",
                "Failed",
                "Jobs notified",
            ]
        )
        self.tabs.addTab(self.logs_table, "Execution logs")
        layout.addWidget(self.tabs, 1)
        self.footer = QLabel(
            "Add a subscriber to begin. Ownership verification is required before delivery."
        )
        self.footer.setObjectName("headerSubtitle")
        self.footer.setWordWrap(True)
        layout.addWidget(self.footer)

    @staticmethod
    def table(headers):
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setAlternatingRowColors(True)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(46)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.setShowGrid(False)
        return table

    def work(self, callback, on_result=None):
        if self.task and self.task.isRunning():
            return
        for button in self._buttons:
            button.setEnabled(False)
        self.footer.setText("Working…")
        self.task = Task(callback, self)
        self.task.result.connect(on_result or self.completed)
        self.task.failed.connect(self.show_error)
        self.task.finished.connect(self.work_finished)
        self.task.start()

    def work_finished(self):
        completed = self.sender()
        if self.task is completed:
            self.task = None
        if completed:
            completed.deleteLater()
        for button in self._buttons:
            button.setEnabled(True)

    def completed(self, result):
        self.footer.setText(
            result.get("message", str(result))
            if isinstance(result, dict)
            else str(result)
        )
        QTimer.singleShot(800, self.refresh)

    def show_error(self, text):
        self.footer.setText(text)

    def refresh(self):
        def load():
            d = build()
            with d.repo.connection() as c:
                subscribers = [
                    d.repo.subscriber(r[0], c)
                    for r in c.execute(
                        "SELECT id FROM subscribers ORDER BY id DESC LIMIT 500"
                    )
                ]
            return (
                d.repo.statistics(),
                scheduler_status(d.repo),
                subscribers,
                d.repo.history(),
                d.repo.logs(),
            )

        self.work(load, self.show_snapshot)

    def show_snapshot(self, snapshot):
        stats, status, subscribers, history, logs = snapshot
        for key, label in self.metrics.items():
            label.setText(f"{stats[key]:,}")
        self.service_label.setText(
            ("● Scheduler running" if status["running"] else "○ Scheduler stopped")
            + "    ·    "
            + ("MCP connected" if status["mcp_running"] else "MCP not connected")
        )
        next_time = status["next_scheduled_execution"]
        if next_time:
            from datetime import datetime
            from zoneinfo import ZoneInfo

            next_time = (
                datetime.fromisoformat(next_time)
                .astimezone(ZoneInfo("Asia/Kolkata"))
                .strftime("%d %b, %H:%M IST")
            )
        self.next_label.setText(
            f"Next email: {next_time or 'No active schedule'}    ·    {stats['pending_notifications']} pending    ·    {stats['unknown_emails']} uncertain    ·    {stats['duplicates_prevented']} prior deliveries excluded"
        )
        self.subscribers = {s["id"]: s for s in subscribers}
        selected = self.selected_id()
        self.sub_table.setRowCount(len(subscribers))
        for row, s in enumerate(subscribers):
            state = (
                "Active"
                if s["is_active"] and s["is_verified"]
                else "Unverified"
                if not s["is_verified"]
                else "Unsubscribed"
            )
            values = [
                s["name"],
                s["email"],
                state,
                s["preferences"]["notification_time"]
                + " · "
                + s["preferences"]["timezone"],
                s["last_notification_at"] or "Not sent yet",
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setData(Qt.ItemDataRole.UserRole, s["id"])
                item.setToolTip(str(value))
                self.sub_table.setItem(row, col, item)
            if s["id"] == selected:
                self.sub_table.selectRow(row)
        self.populate(
            self.history_table,
            history,
            [
                "title",
                "company_name",
                "subscriber_id",
                "delivery_status",
                "attempt_count",
                "sent_at",
            ],
        )
        self.populate(
            self.logs_table,
            logs,
            [
                "execution_start",
                "execution_status",
                "total_subscribers",
                "total_emails_sent",
                "total_emails_failed",
                "total_jobs_notified",
            ],
        )
        self.filter_subscribers()
        self.footer.setText(
            f"{stats['total_subscribers']} subscribers · Showing latest 100 delivery records and executions"
            if subscribers
            else "No subscribers yet. Add one above, then confirm ownership from their inbox."
        )

    @staticmethod
    def populate(table, rows, keys):
        table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            for j, key in enumerate(keys):
                item = QTableWidgetItem(
                    str(row.get(key) if row.get(key) is not None else "—")
                )
                item.setToolTip(str(row.get("error_message") or row.get(key) or ""))
                table.setItem(i, j, item)

    def filter_subscribers(self):
        query = self.search.text().strip().lower()
        for row in range(self.sub_table.rowCount()):
            text = " ".join(
                self.sub_table.item(row, col).text() for col in (0, 1)
            ).lower()
            self.sub_table.setRowHidden(row, query not in text)

    def selected_id(self):
        row = self.sub_table.currentRow()
        return (
            self.sub_table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            if row >= 0 and self.sub_table.item(row, 0)
            else None
        )

    def selection(self):
        subscriber = self.subscribers.get(self.selected_id())
        if not subscriber:
            self.footer.setText("Select a subscriber first.")
        return subscriber

    def add_subscriber(self):
        dialog = PreferencesDialog(parent=self)
        if dialog.exec():
            self.work(lambda: build().subscriptions.subscribe(dialog.value))

    def edit_subscriber(self):
        subscriber = self.selection()
        if not subscriber:
            return
        dialog = PreferencesDialog(subscriber, self)
        if dialog.exec():

            def update():
                d = build()
                with d.repo.connection(write=True) as c:
                    c.execute(
                        "UPDATE subscribers SET preferences=?,updated_at=datetime('now') WHERE id=?",
                        (dialog.value.model_dump_json(), subscriber["id"]),
                    )
                return {"message": "Preferences saved."}

            self.work(update)

    def preview(self):
        subscriber = self.selection()
        if subscriber:
            self.work(lambda: build().preview(subscriber["id"]), self.show_preview)

    def show_preview(self, result):
        dialog = QDialog(self)
        dialog.setWindowTitle("Digest preview · no email sent")
        dialog.resize(760, 720)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(result["subject"]))
        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.setHtml(result["html"])
        layout.addWidget(browser)
        self.footer.setText("Preview generated. Delivery history is unchanged.")
        dialog.exec()

    def confirm(self, title, text):
        return (
            QMessageBox.question(
                self,
                title,
                text,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )

    def test_email(self):
        s = self.selection()
        if (
            s
            and s["is_verified"]
            and s["is_active"]
            and self.confirm(
                "Send test email",
                f"Send a connection test to {s['email']}? No job delivery records will change.",
            )
        ):

            def send():
                from email.utils import make_msgid

                from notifications.security import rate_limit

                d = build()
                rate_limit(d.repo, "ui:test", 3)
                rate_limit(d.repo, "smtp:all", d.config.emails_per_minute, 60)
                outcome = d.mailer.send(
                    s["email"],
                    "[TEST] AI Job Finder",
                    "Your job notification connection is working.",
                    "<p>Your job notification connection is working.</p>",
                    make_msgid(),
                )
                return {"message": f"Test email outcome: {outcome.status}"}

            self.work(send)
        elif s and not (s["is_verified"] and s["is_active"]):
            self.footer.setText("A test email requires an active, verified subscriber.")

    def unsubscribe(self):
        s = self.selection()
        if s and self.confirm("Unsubscribe", f"Stop job alerts for {s['email']}?"):

            def stop():
                d = build()
                with d.repo.connection(write=True) as c:
                    c.execute(
                        "UPDATE subscribers SET is_active=0,token_version=token_version+1,updated_at=datetime('now') WHERE id=?",
                        (s["id"],),
                    )
                return {"message": "Subscriber deactivated."}

            self.work(stop)

    def start_service(self):
        def start():
            d = build()
            d.config.validate_service()
            if scheduler_status(d.repo)["running"]:
                return {"message": "Notification service is already running."}
            d.repo.state("stop_requested", "0")
            d.repo.state("scheduler_enabled", "1")
            root = Path(__file__).resolve().parent.parent
            with (root / "logs" / "notifications.log").open("ab") as output:
                options = (
                    {
                        "creationflags": subprocess.CREATE_NO_WINDOW
                        | subprocess.DETACHED_PROCESS
                    }
                    if os.name == "nt"
                    else {"start_new_session": True}
                )
                subprocess.Popen(
                    [sys.executable, "-m", "notifications"],
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=output,
                    **options,
                )
            return {
                "message": "Service launch requested. It will continue after the desktop app closes."
            }

        self.work(start)

    def stop_service(self):
        self.work(
            lambda: (
                build().repo.state("stop_requested", "1"),
                {
                    "message": "Graceful stop requested; any current delivery will finish."
                },
            )[1]
        )

    def send_now(self):
        if self.confirm(
            "Send digest emails",
            "Send eligible unsent jobs to all active, verified subscribers now?",
        ):
            self.work(lambda: build().run())

    def retry_failed(self):
        if self.confirm(
            "Retry temporary failures",
            "Retry eligible temporary failures whose retry delay has elapsed? Uncertain deliveries remain blocked.",
        ):
            self.work(lambda: build().run(retries_only=True))
