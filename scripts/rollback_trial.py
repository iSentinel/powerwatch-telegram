"""Start an older release on a copy of the database before a rollback.

A rollback keeps the current database, so the older release must be able to
work with it. This is checked in practice: the older image is started for
half a minute with a copy of the database and the settings of the running
bot. The container has no network and no passwords, so it cannot reach the
meter or Telegram. The running bot and its database are only read.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

TRIAL_SECONDS = 30
# User of the bot inside the image.
CONTAINER_USER = 10001
FENCE = "/run/svt-fence"
# The bot must run for the whole time, answer on its local page and stop
# without an error. Every step has a time limit, so the container always
# ends by itself.
TRIAL_CODE = f"""
import subprocess, sys, time, urllib.request
bot = subprocess.Popen([sys.executable, "/app/app.py", "run"])
time.sleep({TRIAL_SECONDS})
urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=5)
bot.terminate()
sys.exit(bot.wait(20))
"""
# These settings of the running bot are replaced for the trial.
TRIAL_SETTINGS = {
    "DATABASE_PATH": "/data/voltage.sqlite3",
    "HEALTH_HOST": "127.0.0.1",
    "HEALTH_PORT": "8080",
    "SVT_WRITER_FENCE_DIR": FENCE,
    "TELEGRAM_BOT_TOKEN": "0:rollback-trial",
}
# The bot keeps measurements for this many days when nothing else is set.
DEFAULT_RETENTION_DAYS = 90
# Rows that the older release must leave as they are. It may add new rows,
# delete measurements after the set number of days and update the newest
# hourly value.
KEPT_ROWS = {
    "measurements": "ts >= :oldest",
    "hourly_aggregates": "hour_ts < "
    "(SELECT MAX(hour_ts) FROM before.hourly_aggregates)",
    "outages": "1",
    "settings_audit": "1",
    "meta": "key LIKE 'telegram_setting_%' OR key = 'schema_version'",
}


def trial_settings(
    run: Callable, container: str, image: str
) -> dict[str, str]:
    """Return the settings of the running bot for the trial.

    Values that come with the image are left out, because the older image
    has its own. Passwords and tokens are left out as well.
    """

    environment = "{{json .Config.Env}}"
    current = json.loads(
        run("docker", "inspect", "--format", environment, container)
    )
    built_in = json.loads(
        run("docker", "image", "inspect", "--format", environment, image)
    )
    settings = dict(
        item.split("=", 1) for item in current if item not in built_in
    )
    return {
        name: value
        for name, value in settings.items()
        if not ("PASSWORD" in name or "TOKEN" in name)
    } | TRIAL_SETTINGS


def copy_database(database: Path, folder: Path) -> tuple[Path, Path]:
    """Make two equal copies: one to keep and one for the older release."""

    kept = folder / "before.sqlite3"
    with (
        closing(
            sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        ) as source,
        closing(sqlite3.connect(kept)) as target,
    ):
        source.backup(target)
    data = folder / "data"
    data.mkdir(mode=0o700)
    used = data / "voltage.sqlite3"
    shutil.copyfile(kept, used)
    for path in (data, used):
        shutil.chown(path, CONTAINER_USER, CONTAINER_USER)
    return kept, used


def check_kept_rows(before: Path, after: Path, days: int) -> None:
    """Raise ValueError when the older release changed the saved history.

    `days` tells how long the running bot keeps every measurement.
    """

    with closing(sqlite3.connect(after)) as db:
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("the older release damaged the database copy")
        db.execute("ATTACH ? AS before", (str(before),))
        times = {"oldest": time.time() - days * 86400}
        for table, rows in KEPT_ROWS.items():
            lost = db.execute(
                f"SELECT COUNT(*) FROM (SELECT * FROM before.{table} "
                f"WHERE {rows} EXCEPT SELECT * FROM main.{table})",
                times,
            ).fetchone()[0]
            if lost:
                raise ValueError(
                    f"the older release changed {lost} rows of {table}"
                )


def run_older_image(run: Callable, image: str, folder: Path) -> None:
    """Start the image on the copy in `folder` and wait until it ends."""

    fence = folder / "fence"
    helper = Path(__file__).with_name("prepare-writer-fence.py")
    run(
        *(sys.executable, "-B", str(helper), "--directory", str(fence)),
        # The helper creates a folder that everyone can read.
        umask=0o022,
    )
    options = (
        "docker run --rm --init --network none --read-only "
        "--tmpfs /tmp:rw,noexec,nosuid,size=16m --cap-drop ALL "
        "--security-opt no-new-privileges:true --memory 256m "
        f"--pids-limit 128 --env-file {folder / 'settings.env'} "
        f"--volume {folder / 'data'}:/data --volume {fence}:{FENCE}"
    )
    try:
        run(
            *(*options.split(), image, "python", "-c", TRIAL_CODE),
            timeout=TRIAL_SECONDS + 90,
        )
    except ValueError as error:
        raise ValueError(
            "the older release does not work with a copy of the database"
        ) from error


def start_on_copy(
    run: Callable,
    database: Path,
    container: str,
    images: tuple[str, str],
    parent: Path,
) -> None:
    """Try the older image on a copy; raise ValueError when it fails.

    `run` executes one command and raises ValueError on an error. `images`
    are the installed image and the older one. `parent` is a private folder
    of root for the temporary files, which are deleted at the end.
    """

    installed, older = images
    with tempfile.TemporaryDirectory(prefix="trial-", dir=parent) as name:
        folder = Path(name)
        before, after = copy_database(database, folder)
        settings = trial_settings(run, container, installed)
        lines = [f"{name}={value}\n" for name, value in settings.items()]
        (folder / "settings.env").write_text("".join(lines))
        run_older_image(run, older, folder)
        days = settings.get("RETENTION_DAYS", DEFAULT_RETENTION_DAYS)
        check_kept_rows(before, after, int(days))
