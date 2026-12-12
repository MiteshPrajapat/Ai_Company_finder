"""Sorting data for table cells rendered with badge widgets."""

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QTableWidgetItem


class BadgeSortItem(QTableWidgetItem):
    def __lt__(self, other):
        return self.data(Qt.ItemDataRole.UserRole) < other.data(Qt.ItemDataRole.UserRole)


def set_sort_value(table, row, column, value):
    # Keep text empty so it cannot bleed through transparent badge backgrounds.
    item = BadgeSortItem()
    item.setData(Qt.ItemDataRole.UserRole, value)
    table.setItem(row, column, item)
