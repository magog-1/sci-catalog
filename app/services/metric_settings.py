from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.metric import SystemSetting
from app.models.user import User, UserRole
from app.services.audit import record_audit

MODEL_VERSION = "1.0"
GROUP_WEIGHTS = {
    "volume": 0.25,
    "redundancy": 0.25,
    "relevance": 0.25,
    "quality": 0.25,
}
DEFAULT_METRIC_PARAMETERS: dict[str, Any] = {
    "storage_limit_gb": 5,
    "dark_days": 180,
    "fuzzy_title_threshold": 0.90,
    "half_life.preprint": 5,
    "half_life.article": 5,
    "half_life.report": 2,
    "half_life.presentation": 1,
    "half_life.dataset": 3,
    "half_life.other": 3,
    "device_cost_rub": 6000,
    "device_usable_capacity_tb": 1,
    "device_lifetime_years": 5,
    "device_average_power_w": 8,
    "pue": 1.54,
    "days_per_month": 30,
}


@dataclass(frozen=True)
class SettingDefinition:
    key: str
    label: str
    unit: str
    minimum: Decimal
    maximum: Decimal
    integer: bool = False

    @property
    def form_name(self) -> str:
        return self.key.replace(".", "_")


SETTING_DEFINITIONS = (
    SettingDefinition(
        "storage_limit_gb",
        "Предел сценария хранения",
        "ГБ",
        Decimal("0.000001"),
        Decimal("1000000000"),
    ),
    SettingDefinition(
        "dark_days",
        "Период без обращений для тёмных данных",
        "дней",
        Decimal("1"),
        Decimal("3650"),
        True,
    ),
    SettingDefinition(
        "fuzzy_title_threshold",
        "Порог сходства названий",
        "доля",
        Decimal("0.000001"),
        Decimal("1"),
    ),
    SettingDefinition(
        "half_life.preprint",
        "Полураспад актуальности препринта",
        "лет",
        Decimal("0.001"),
        Decimal("1000"),
    ),
    SettingDefinition(
        "half_life.article",
        "Полураспад актуальности статьи",
        "лет",
        Decimal("0.001"),
        Decimal("1000"),
    ),
    SettingDefinition(
        "half_life.report",
        "Полураспад актуальности отчёта",
        "лет",
        Decimal("0.001"),
        Decimal("1000"),
    ),
    SettingDefinition(
        "half_life.presentation",
        "Полураспад актуальности презентации",
        "лет",
        Decimal("0.001"),
        Decimal("1000"),
    ),
    SettingDefinition(
        "half_life.dataset",
        "Полураспад актуальности набора данных",
        "лет",
        Decimal("0.001"),
        Decimal("1000"),
    ),
    SettingDefinition(
        "half_life.other",
        "Полураспад актуальности прочих объектов",
        "лет",
        Decimal("0.001"),
        Decimal("1000"),
    ),
    SettingDefinition(
        "device_cost_rub",
        "Стоимость условного устройства",
        "руб.",
        Decimal("0.01"),
        Decimal("1000000000000"),
    ),
    SettingDefinition(
        "device_usable_capacity_tb",
        "Полезная ёмкость устройства",
        "ТБ",
        Decimal("0.000001"),
        Decimal("1000000"),
    ),
    SettingDefinition(
        "device_lifetime_years",
        "Срок службы устройства",
        "лет",
        Decimal("0.01"),
        Decimal("100"),
    ),
    SettingDefinition(
        "device_average_power_w",
        "Средняя мощность устройства",
        "Вт",
        Decimal("0.001"),
        Decimal("100000"),
    ),
    SettingDefinition("pue", "PUE", "коэффициент", Decimal("1"), Decimal("5")),
    SettingDefinition(
        "days_per_month",
        "Усреднённая длительность месяца",
        "дней",
        Decimal("1"),
        Decimal("31"),
        True,
    ),
)
DEFINITIONS_BY_KEY = {definition.key: definition for definition in SETTING_DEFINITIONS}


class MetricSettingsError(ValueError):
    pass


def ensure_metric_settings(session: Session) -> None:
    existing = set(
        session.scalars(
            select(SystemSetting.key).where(
                SystemSetting.key.in_(DEFAULT_METRIC_PARAMETERS)
            )
        ).all()
    )
    for key, value in DEFAULT_METRIC_PARAMETERS.items():
        if key not in existing:
            session.add(SystemSetting(key=key, value=value))
    session.flush()


def load_metric_parameters(session: Session) -> dict[str, Any]:
    stored = {
        setting.key: setting.value
        for setting in session.scalars(
            select(SystemSetting).where(
                SystemSetting.key.in_(DEFAULT_METRIC_PARAMETERS)
            )
        ).all()
    }
    return {**DEFAULT_METRIC_PARAMETERS, **stored}


def get_fuzzy_title_threshold(session: Session) -> float:
    return float(load_metric_parameters(session)["fuzzy_title_threshold"])


def parse_setting_values(values: dict[str, str]) -> dict[str, int | float]:
    unknown = set(values) - set(DEFINITIONS_BY_KEY)
    if unknown:
        raise MetricSettingsError("Переданы неподдерживаемые параметры.")
    missing = set(DEFINITIONS_BY_KEY) - set(values)
    if missing:
        raise MetricSettingsError("Заполните все параметры расчёта.")

    parsed: dict[str, int | float] = {}
    for key, raw_value in values.items():
        definition = DEFINITIONS_BY_KEY[key]
        try:
            value = Decimal(raw_value.strip())
        except (InvalidOperation, AttributeError) as exc:
            raise MetricSettingsError(
                f"Параметр «{definition.label}» должен быть числом."
            ) from exc
        if (
            not value.is_finite()
            or not definition.minimum <= value <= definition.maximum
        ):
            raise MetricSettingsError(
                f"Параметр «{definition.label}» должен быть в диапазоне "
                f"от {definition.minimum} до {definition.maximum}."
            )
        if definition.integer and value != value.to_integral_value():
            raise MetricSettingsError(
                f"Параметр «{definition.label}» должен быть целым числом."
            )
        parsed[key] = int(value) if definition.integer else float(value)
    return parsed


def update_metric_settings(
    session: Session,
    *,
    actor: User,
    values: dict[str, str],
    ip_address: str | None,
) -> dict[str, int | float]:
    if not actor.is_active or actor.role != UserRole.ADMIN:
        raise MetricSettingsError("Изменять настройки может только администратор.")
    parsed = parse_setting_values(values)
    current = load_metric_parameters(session)
    changed = {key: value for key, value in parsed.items() if current[key] != value}
    if not changed:
        return {}
    for key, value in changed.items():
        setting = session.get(SystemSetting, key)
        if setting is None:
            setting = SystemSetting(key=key, value=value)
            session.add(setting)
        else:
            setting.value = value
        setting.updated_by = actor.id
    record_audit(
        session,
        user_id=actor.id,
        action="settings.metrics_updated",
        entity_type="system_settings",
        details={
            "changed": {
                key: {"old": current[key], "new": value}
                for key, value in changed.items()
            }
        },
        ip_address=ip_address,
    )
    session.flush()
    return changed
