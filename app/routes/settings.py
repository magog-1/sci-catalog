from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.dependencies import CurrentUserDep, SessionDep, csrf_protect, require_roles
from app.models.user import UserRole
from app.routes.auth import client_ip
from app.services.metric_settings import (
    SETTING_DEFINITIONS,
    MetricSettingsError,
    load_metric_parameters,
    update_metric_settings,
)
from app.ui import render_template, set_flash

router = APIRouter(
    prefix="/admin/settings",
    tags=["settings"],
    dependencies=[Depends(require_roles(UserRole.ADMIN))],
)


def settings_context(values: dict[str, object], error: str | None = None) -> dict:
    return {
        "page_title": "Настройки расчётов",
        "definitions": SETTING_DEFINITIONS,
        "values": values,
        "error": error,
    }


@router.get("", response_class=HTMLResponse)
def settings_page(request: Request, session: SessionDep) -> HTMLResponse:
    return render_template(
        request,
        "admin/settings.html",
        settings_context(load_metric_parameters(session)),
    )


@router.post(
    "",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def update_settings(
    request: Request,
    session: SessionDep,
    actor: CurrentUserDep,
    storage_limit_gb: Annotated[str, Form()],
    dark_days: Annotated[str, Form()],
    fuzzy_title_threshold: Annotated[str, Form()],
    half_life_preprint: Annotated[str, Form()],
    half_life_article: Annotated[str, Form()],
    half_life_report: Annotated[str, Form()],
    half_life_presentation: Annotated[str, Form()],
    half_life_dataset: Annotated[str, Form()],
    half_life_other: Annotated[str, Form()],
    device_cost_rub: Annotated[str, Form()],
    device_usable_capacity_tb: Annotated[str, Form()],
    device_lifetime_years: Annotated[str, Form()],
    device_average_power_w: Annotated[str, Form()],
    pue: Annotated[str, Form()],
    days_per_month: Annotated[str, Form()],
) -> HTMLResponse | RedirectResponse:
    values = {
        "storage_limit_gb": storage_limit_gb,
        "dark_days": dark_days,
        "fuzzy_title_threshold": fuzzy_title_threshold,
        "half_life.preprint": half_life_preprint,
        "half_life.article": half_life_article,
        "half_life.report": half_life_report,
        "half_life.presentation": half_life_presentation,
        "half_life.dataset": half_life_dataset,
        "half_life.other": half_life_other,
        "device_cost_rub": device_cost_rub,
        "device_usable_capacity_tb": device_usable_capacity_tb,
        "device_lifetime_years": device_lifetime_years,
        "device_average_power_w": device_average_power_w,
        "pue": pue,
        "days_per_month": days_per_month,
    }
    try:
        changed = update_metric_settings(
            session,
            actor=actor,
            values=values,
            ip_address=client_ip(request),
        )
        session.commit()
    except MetricSettingsError as exc:
        session.rollback()
        return render_template(
            request,
            "admin/settings.html",
            settings_context(values, str(exc)),
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    set_flash(
        request,
        f"Настройки сохранены. Изменено параметров: {len(changed)}. "
        "Прежние снимки не изменены.",
    )
    return RedirectResponse("/admin/settings", status_code=status.HTTP_303_SEE_OTHER)
