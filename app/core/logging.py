import logging
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

import structlog

from app.core.config import get_settings

#: Log timestamps use Beijing time to match the scheduler's timezone, regardless
#: of the host machine's local timezone.
_LOG_TZ = ZoneInfo("Asia/Shanghai")


def _add_local_timestamp(_logger: object, _name: str, event_dict: dict) -> dict:
    event_dict["timestamp"] = datetime.now(_LOG_TZ).isoformat()
    return event_dict


def init_logging(log_file: str | None = None) -> None:
    settings = get_settings()
    # Allow callers (e.g. the dedicated scheduler process) to override the
    # destination file so separate processes don't share one log file.
    file_target = settings.log_file if log_file is None else log_file

    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        _add_local_timestamp,
    ]

    if settings.is_production:
        renderer: structlog.types.Processor = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=True)

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
        foreign_pre_chain=shared_processors,
    )

    handler = logging.StreamHandler()
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)

    if file_target:
        log_path = Path(file_target)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # Files always use the JSON renderer so they are machine-parseable,
        # independent of the console (dev colors / prod JSON).
        file_formatter = structlog.stdlib.ProcessorFormatter(
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.JSONRenderer(),
            ],
            foreign_pre_chain=shared_processors,
        )
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=settings.log_file_max_bytes,
            backupCount=settings.log_file_backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(file_formatter)
        root_logger.addHandler(file_handler)

    root_logger.setLevel(settings.log_level.upper())

    # Quiet noisy third-party loggers so debug-level runs stay readable. These
    # keep their own (higher) level while still using the root handlers above.
    for logger_name in settings.quiet_loggers:
        logging.getLogger(logger_name).setLevel(logging.WARNING)

