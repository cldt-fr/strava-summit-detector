"""Shared Jinja environment, with the filters the templates need."""
from __future__ import annotations

import pathlib

from fastapi.templating import Jinja2Templates

TEMPLATES_DIR = pathlib.Path(__file__).resolve().parent / "templates"
STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _asset_version() -> str:
    """Stamp derived from the newest static file, appended to asset URLs.

    Without it a deploy ships new CSS that browsers never fetch, because the
    cached copy is still considered fresh.
    """
    newest = max((p.stat().st_mtime for p in STATIC_DIR.rglob("*") if p.is_file()), default=0)
    return format(int(newest), "x")


def _km(metres: float | None) -> str:
    return "—" if metres is None else f"{metres / 1000:.1f} km"


def _m(value: float | None, unit: str = "m") -> str:
    return "—" if value is None else f"{value:.0f} {unit}"


def _date(value) -> str:
    return "—" if value is None else value.strftime("%d/%m/%Y")


def _datetime(value) -> str:
    return "—" if value is None else value.strftime("%d/%m/%Y %H:%M")


templates.env.globals["asset_v"] = _asset_version()

templates.env.filters["km"] = _km
templates.env.filters["metres"] = _m
templates.env.filters["date"] = _date
templates.env.filters["datetime"] = _datetime
