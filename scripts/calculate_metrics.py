import argparse
import uuid

from app.database import get_session_factory
from app.models.user import User
from app.services.metrics import MetricServiceError, create_metric_snapshots


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Создание согласованных снимков метрик системы и отделов."
    )
    parser.add_argument("--actor-id", required=True, type=uuid.UUID)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    with get_session_factory()() as session:
        actor = session.get(User, args.actor_id)
        if actor is None or not actor.is_active:
            raise SystemExit("Инициатор должен быть активным steward или admin.")
        try:
            with session.begin():
                snapshots = create_metric_snapshots(session, actor=actor)
        except MetricServiceError as exc:
            raise SystemExit(str(exc)) from exc
        system_metrics = snapshots[0].metrics
        print(
            f"Создано снимков: {len(snapshots)}; "
            f"активных объектов: {system_metrics['raw']['object_count']}; "
            f"байт: {system_metrics['raw']['total_bytes']}; "
            f"T: {system_metrics['integral']['toxicity']}."
        )


if __name__ == "__main__":
    main()
