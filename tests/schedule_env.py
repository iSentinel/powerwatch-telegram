"""Test helper: give a monitor the schedule settings of an environment."""

from __future__ import annotations

import dataclasses
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from unittest.mock import patch

import app_config


def apply_schedule_settings(monitor: object) -> None:
    """Load schedule settings from the environment into a monitor's config.

    The bot reads these settings once, at start. A test that changes the
    environment afterwards calls this to repeat that step. It works for a
    real Config and for the simple stand-in objects some tests use.
    """

    values = app_config.schedule_settings()
    if dataclasses.is_dataclass(monitor.cfg):
        monitor.cfg = dataclasses.replace(monitor.cfg, **values)
    else:
        vars(monitor.cfg).update(values)


@contextmanager
def schedule_env(monitor: object, values: Mapping[str, str]) -> Iterator[None]:
    """Run a block as if the bot had started with these environment values.

    The environment and the monitor's schedule settings are both put back
    when the block ends.
    """

    names = tuple(app_config.schedule_settings())
    saved = {name: getattr(monitor.cfg, name, None) for name in names}
    with patch.dict(os.environ, values):
        apply_schedule_settings(monitor)
        try:
            yield
        finally:
            restore_schedule_settings(monitor, saved)


def restore_schedule_settings(monitor: object, saved: dict) -> None:
    """Put back the schedule settings a monitor had before a test block."""

    if dataclasses.is_dataclass(monitor.cfg):
        known = {key: val for key, val in saved.items() if val is not None}
        monitor.cfg = dataclasses.replace(monitor.cfg, **known)
        return
    for name, value in saved.items():
        if value is None:
            vars(monitor.cfg).pop(name, None)
        else:
            setattr(monitor.cfg, name, value)
