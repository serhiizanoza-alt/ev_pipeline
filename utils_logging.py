"""
utils_logging.py — shared logger factory for the EV pricing pipeline.

Writes to both stdout and a timestamped file under logs/.
"""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone
from pathlib import Path


def setup_logger(
    name: str,
    log_dir: str | Path = "logs",
    level: int = logging.INFO,
    console: bool = True,
) -> logging.Logger:
    """
    Return a configured logger that writes to <log_dir>/<name>_<ts>.log
    and optionally to stdout.

    Args:
        name:    logger / file prefix
        log_dir: directory for log files (created if missing)
        level:   root log level
        console: add a StreamHandler to stdout
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    log_file = log_dir / f"{name}_{ts}.log"

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)-8s] %(name)s — %(message)s",
        datefmt="%H:%M:%S",
    )

    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.handlers.clear()          # prevent duplicates on re-import

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.setLevel(level)
    logger.addHandler(fh)

    if console:
        # Wrap stdout with UTF-8 recoding so Unicode box-drawing chars
        # don't crash on Windows terminals that default to cp1251 / cp1252.
        import io
        utf8_stdout = io.TextIOWrapper(
            sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True
        ) if hasattr(sys.stdout, "buffer") else sys.stdout
        ch = logging.StreamHandler(utf8_stdout)
        ch.setFormatter(fmt)
        ch.setLevel(level)
        logger.addHandler(ch)

    logger.info("Logging to %s", log_file)
    return logger
