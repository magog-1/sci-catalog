from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.department import Department
from app.models.metric import MetricScopeType, MetricSnapshot
from app.services.metrics import get_latest_snapshot, list_metric_snapshots


def _chart_history(history: list[MetricSnapshot]) -> dict[str, Any]:
    return {
        "labels": [
            item.calculated_at.strftime("%d.%m.%Y %H:%M") for item in history
        ],
        "toxicity": [item.metrics["integral"]["toxicity"] for item in history],
        "volume_gb": [item.metrics["raw"]["total_gb"] for item in history],
    }


def dashboard_context(session: Session) -> dict[str, Any]:
    snapshot = get_latest_snapshot(session, MetricScopeType.SYSTEM)
    history = list(
        reversed(
            list_metric_snapshots(
                session, scope_type=MetricScopeType.SYSTEM, limit=20
            )
        )
    )
    departments = list(
        session.scalars(select(Department).order_by(Department.name, Department.id))
    )
    department_snapshots = []
    for department in departments:
        department_snapshot = get_latest_snapshot(
            session, MetricScopeType.DEPARTMENT, department.id
        )
        if department_snapshot is not None:
            department_snapshots.append((department, department_snapshot))

    chart_data: dict[str, Any] | None = None
    if snapshot is not None:
        raw = snapshot.metrics["raw"]
        normalized = snapshot.metrics["normalized"]
        chart_data = {
            "history": _chart_history(history),
            "components": {
                "labels": ["Объём", "Избыточность", "Актуальность", "Качество"],
                "values": [
                    normalized["volume"],
                    normalized["redundancy"],
                    normalized["relevance"],
                    normalized["quality"],
                ],
            },
            "departments": {
                "labels": [department.name for department, _ in department_snapshots],
                "values": [
                    item.metrics["raw"]["total_gb"]
                    for _, item in department_snapshots
                ],
            },
            "diagnostics": {
                "labels": [
                    "Неосновные дубликаты",
                    "Старые версии",
                    "Тёмные данные",
                    "Архивные данные",
                ],
                "values": [
                    raw["duplicate_bytes"],
                    raw["old_version_bytes"],
                    raw["dark_bytes"],
                    raw.get("archived_bytes"),
                ],
            },
        }
    return {
        "snapshot": snapshot,
        "history": history,
        "department_snapshots": department_snapshots,
        "chart_data": chart_data,
    }
