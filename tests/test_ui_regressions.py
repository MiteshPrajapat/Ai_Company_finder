"""Offline regression coverage; databases and external workers are isolated."""

import os
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from database.database import Database
from database.models import Company, Contact, Job, SearchSession
from database.repositories import (
    CompaniesRepository, ContactsRepository, JobsRepository, SearchesRepository,
)
from ui.export_dialog import ExportDialog
from ui.main_window import MainWindow
from ui.results_widget import ResultsWidget
from workers.search_worker import SearchWorkflowWorker


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def export_data(tmp_path):
    db = Database(str(tmp_path / "export.db"))
    repos = SimpleNamespace(
        companies_repo=CompaniesRepository(db), jobs_repo=JobsRepository(db),
        contacts_repo=ContactsRepository(db), search_id=None,
    )
    for number in range(2):
        sid = SearchesRepository(db).create(SearchSession(city=f"City {number}"))
        cid = repos.companies_repo.upsert(Company(
            name=f"Company {number}", normalized_name=f"company {number}",
            company_key=f"company-{number}", search_id=sid,
        ))
        repos.jobs_repo.upsert(Job(company_id=cid, title="Developer", job_url=f"https://example.com/{number}"))
        repos.contacts_repo.upsert(Contact(company_id=cid, email=f"hr{number}@example.com"))
        repos.search_id = sid
    yield repos
    db.close()


def test_master_export_includes_related_records_and_respects_search(export_data):
    records = ExportDialog._export_records(export_data, 1)
    assert [r["record_type"] for r in records] == ["company", "job", "contact"]
    assert records[1]["company_id"] == records[0]["id"] == records[2]["company_id"]
    assert len(ExportDialog._export_records(export_data, 3)) == 1
    assert len(ExportDialog._export_records(export_data, 4)) == 1
    export_data.search_id = None
    assert len(ExportDialog._export_records(export_data, 1)) == 6


def test_company_badges_sort_numerically_and_keep_actions_bound(qapp):
    widget = ResultsWidget()
    widget.load_companies([
        Company(id=1, name="Two", job_count=2),
        Company(id=2, name="Ten", job_count=10),
    ])
    widget.table.sortItems(8, Qt.SortOrder.DescendingOrder)
    assert widget.table.item(0, 1).text() == "Ten"
    assert widget.table.item(0, 8).text() == ""
    assert "10" in widget.table.cellWidget(0, 8).text()
    widget.has_jobs_check.setChecked(True)
    widget._refresh_table()
    assert widget.table.item(0, 1).text() == "Ten"
    widget.close()


def test_workmode_filter_matches_displayed_remote_type(qapp):
    # Construct only the page under test; do not start notification workers.
    window = MainWindow.__new__(MainWindow)
    from PyQt6.QtWidgets import QMainWindow
    QMainWindow.__init__(window)
    window.all_jobs_data = []
    page = window._create_all_jobs_page()
    window.all_jobs_data = [Job(title="Remote job", remote_type="Remote", work_mode=None)]
    window.jobs_workmode_filter.setCurrentText("Remote")
    assert window.jobs_table.rowCount() == 1
    window.jobs_workmode_filter.setCurrentText("Hybrid")
    assert window.jobs_table.rowCount() == 0
    page.deleteLater()
    window.deleteLater()


@pytest.mark.parametrize("cancelled", [False, True])
def test_worker_cleanup_precedes_outcome_and_cancel_is_not_error(qapp, monkeypatch, cancelled):
    browser = Mock()
    manager = Mock()
    if cancelled:
        manager.run_full_workflow.side_effect = RuntimeError("Browser closed")
    else:
        manager.run_full_workflow.return_value = []
    monkeypatch.setattr("workers.search_worker.BrowserManager", Mock(return_value=browser))
    monkeypatch.setattr("workers.search_worker.WorkflowManager", Mock(return_value=manager))
    push = Mock()
    monkeypatch.setattr("notifications.push.push_jobs", push)
    worker = SearchWorkflowWorker(SearchSession())
    worker._is_stopped = cancelled
    outcomes = []
    worker.workflow_finished.connect(lambda result: outcomes.append(("finished", browser.close.called)))
    worker.error_occurred.connect(lambda error: outcomes.append(("error", browser.close.called)))
    worker.run()
    assert outcomes == [("finished", True)]
    assert push.call_count == (0 if cancelled else 1)


def test_running_worker_cannot_be_replaced():
    window = SimpleNamespace(current_worker=Mock(), status_bar=Mock())
    window.current_worker.isRunning.return_value = True
    assert MainWindow._can_start_workflow(window) is False


def test_stopped_workflow_keeps_partial_progress():
    window = SimpleNamespace(
        current_worker=SimpleNamespace(_is_stopped=True), session_badge=Mock(),
        status_bar=Mock(), active_search_session=SearchSession(id=4),
        searches_repo=Mock(), page_history=Mock(), progress_widget=Mock(),
    )
    MainWindow._on_workflow_finished(window, [])
    window.session_badge.setText.assert_called_once_with("STOPPED")
    window.searches_repo.update_status.assert_called_once_with(4, "STOPPED")
    window.progress_widget.update_progress.assert_not_called()


def test_resumed_workflow_updates_history_on_success():
    window = SimpleNamespace(
        current_worker=SimpleNamespace(_is_stopped=False), session_badge=Mock(),
        status_bar=Mock(), active_search_session=SearchSession(id=4, status="STOPPED"),
        searches_repo=Mock(), page_history=Mock(), progress_widget=Mock(),
    )
    MainWindow._on_workflow_finished(window, [])
    window.searches_repo.update_status.assert_called_once_with(4, "COMPLETED")
    window.page_history.reload_history.assert_called_once()
