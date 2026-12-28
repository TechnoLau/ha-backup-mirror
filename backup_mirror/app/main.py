"""Entry point for the Home Assistant Backup Mirror add-on."""

from __future__ import annotations

import logging
import os
import queue
import signal
import sys
import threading
from pathlib import Path

from mirror.config import AppConfig, load_config
from mirror.destinations.factory import make_destinations
from mirror.errors import BackupMirrorError, ConfigError, SupervisorError
from mirror.service import MirrorService
from mirror.state import StateDB
from mirror.supervisor import SupervisorClient
from mirror.webui import ControlServer

_LOGGER = logging.getLogger("backup_mirror")
VERSION = "0.3.1"


def _configure_logging(level_name: str = "info") -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
    )
    logging.getLogger("urllib3").setLevel(max(level, logging.WARNING))
    logging.getLogger("requests").setLevel(max(level, logging.WARNING))


def _cleanup_work_dir(work_dir: Path) -> None:
    """Remove leftovers from an interrupted transfer."""

    work_dir.mkdir(parents=True, exist_ok=True)
    for candidate in work_dir.glob("backup-*.tar*"):
        try:
            if candidate.is_file():
                candidate.unlink()
        except OSError as err:
            _LOGGER.warning("Konnte alte temporäre Datei %s nicht entfernen: %s", candidate, err)


def build_service(
    config: AppConfig,
    *,
    data_dir: Path,
    should_stop: threading.Event,
    commands: queue.Queue[str | None] | None = None,
    wake: threading.Event | None = None,
) -> tuple[MirrorService, StateDB, list]:
    state = StateDB(data_dir / "backup_mirror.sqlite3")
    destinations = make_destinations(config)
    source = SupervisorClient()
    service = MirrorService(
        config=config,
        source=source,
        destinations=destinations,
        state=state,
        work_dir=data_dir / "tmp",
        should_stop=should_stop.is_set,
        commands=commands,
        wake=wake,
    )
    return service, state, destinations


def main() -> int:
    _configure_logging("info")
    data_dir = Path(os.environ.get("BACKUP_MIRROR_DATA", "/data"))
    options_path = Path(os.environ.get("BACKUP_MIRROR_OPTIONS", str(data_dir / "options.json")))

    try:
        config = load_config(options_path)
    except ConfigError as err:
        _LOGGER.error("Ungültige Konfiguration: %s", err)
        return 1

    _configure_logging(config.log_level)
    _LOGGER.info("Home Assistant Backup Mirror %s", VERSION)

    stop_event = threading.Event()
    commands: queue.Queue[str | None] = queue.Queue()
    wake = threading.Event()

    def _request_stop(signum: int, _frame: object) -> None:
        _LOGGER.info("Signal %s empfangen; beende laufende Arbeiten ...", signum)
        wake.set()
        stop_event.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    state: StateDB | None = None
    destinations: list = []
    ui: ControlServer | None = None
    try:
        service, state, destinations = build_service(
            config,
            data_dir=data_dir,
            should_stop=stop_event,
            commands=commands,
            wake=wake,
        )
        ui_port = int(os.environ.get("BACKUP_MIRROR_UI_PORT", "8099"))
        ui = ControlServer(service, port=ui_port)
        ui.start()
        _cleanup_work_dir(data_dir / "tmp")
        service.run()
        return 0
    except SupervisorError as err:
        _LOGGER.error("%s", err)
        return 1
    except BackupMirrorError as err:
        _LOGGER.error("%s", err)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        if ui is not None:
            try:
                ui.close()
            except Exception:  # noqa: BLE001
                pass
        for destination in destinations:
            try:
                destination.close()
            except Exception:  # noqa: BLE001
                pass
        if state is not None:
            try:
                state.close()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    raise SystemExit(main())
