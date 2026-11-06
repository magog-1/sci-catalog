from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_session_factory
from app.models.category import Category
from app.models.department import Department

DEPARTMENTS = (
    ("Вычислительные методы", "Исследования вычислительных методов и моделирования."),
    ("Физика и астрономия", "Исследования физики, астрономии и смежных областей."),
    ("Биоинформатика", "Исследования биологических данных и вычислительной биологии."),
    ("Анализ данных", "Исследования анализа данных и машинного обучения."),
)
CATEGORIES = (
    ("Препринт", Decimal("5"), "Научный препринт."),
    ("Опубликованная статья", Decimal("5"), "Опубликованная научная статья."),
    ("Отчёт", Decimal("2"), "Научный или технический отчёт."),
)


def seed_catalog(session: Session) -> tuple[int, int]:
    created_departments = 0
    for name, description in DEPARTMENTS:
        if session.scalar(select(Department.id).where(Department.name == name)) is None:
            session.add(Department(name=name, description=description))
            created_departments += 1

    created_categories = 0
    for name, half_life_years, description in CATEGORIES:
        if session.scalar(select(Category.id).where(Category.name == name)) is None:
            session.add(
                Category(
                    name=name,
                    description=description,
                    half_life_years=half_life_years,
                )
            )
            created_categories += 1
    return created_departments, created_categories


def main() -> None:
    with get_session_factory()() as session:
        with session.begin():
            departments, categories = seed_catalog(session)
    print(
        f"Справочники обновлены: добавлено отделов — {departments}, "
        f"категорий — {categories}."
    )


if __name__ == "__main__":
    main()
