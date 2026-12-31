"""Warn the administrators before the disk with the database is full.

`DiskSpace` is a part of the `Monitor` class of `app.py`, kept in its own
file. On a full disk the bot cannot save measurements and stops, so nobody
would be told. The warning comes while there is still time to free space.
"""

from __future__ import annotations

import shutil
import time

from loguru import logger

from telegram_i18n import tr

MEGABYTE = 1024 * 1024
# Enough for several months of measurements and for the cleaning of the
# database, which needs room for a second copy of it.
LOW_SPACE_MB = 300
CHECK_SECONDS = 3600.0
# While the space is low, repeat the warning once a day.
REPEAT_SECONDS = 24 * 3600.0


class DiskSpace:
    """The free space check of `Monitor`."""

    def maybe_warn_disk_space(self) -> None:
        """Check the free space once an hour and warn when it is low."""

        now = time.monotonic()
        if now < self.next_disk_check:
            return
        self.next_disk_check = now + CHECK_SECONDS
        folder = self.storage.path.parent
        free_mb = shutil.disk_usage(folder).free // MEGABYTE
        if free_mb >= LOW_SPACE_MB:
            return
        logger.warning("Only {} MB are free in {}", free_mb, folder)
        if not self.telegram.enabled:
            return
        self.next_disk_check = now + REPEAT_SECONDS
        text = tr(self.language, "disk_space_low", free=free_mb)
        self.send_admin_alert(text, "Disk space")
