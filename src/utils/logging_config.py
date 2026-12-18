"""Logging configuration for TransTools."""

import logging
import sys
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

# Will be set after config is loaded
_logger: Optional[logging.Logger] = None


@contextmanager
def protected_diagnostic_scope() -> Iterator[None]:
    """Suppress ordinary Python logging and warning output in a protected lifetime.

    The exclusive process-lifetime caller must join its workers before exit.
    Existing handlers are left in place but normal logging calls, including
    on worker threads, are disabled; previously written records are not erased.
    This does not intercept direct handler calls, print/stderr, native code,
    or uncaught exceptions. It is not a general sandbox.
    """
    previous_disable = logging.root.manager.disable
    try:
        logging.disable(max(previous_disable, sys.maxsize))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            yield
    finally:
        logging.disable(previous_disable)


def setup_logging(
    log_level: str = "INFO",
    log_file: Optional[str] = None,
    log_console: bool = False,
) -> None:
    """Configure application logging.

    Args:
        log_level: DEBUG, INFO, WARNING, ERROR, CRITICAL
        log_file: Path to log file. If None, file logging is disabled.
        log_console: If True, also log to stderr.
    """
    # This is the legacy configuration entry. A future protected launcher
    # requires a separate reviewed logging policy, not inherited handlers.
    from config.runtime_preferences import require_legacy_configuration

    require_legacy_configuration()
    global _logger
    level = getattr(logging, log_level.upper(), logging.INFO)
    handlers: list[logging.Handler] = []

    if log_console:
        ch = logging.StreamHandler(sys.stderr)
        ch.setLevel(level)
        ch.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
        handlers.append(ch)

    if log_file:
        log_path = Path(log_file)
        if not log_path.is_absolute():
            log_path = Path.cwd() / log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setLevel(level)
        fh.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
        handlers.append(fh)

    if not handlers:
        handlers.append(logging.NullHandler())

    logging.basicConfig(level=level, handlers=handlers, force=True)
    _logger = logging.getLogger("transtools")


def get_logger(name: str) -> logging.Logger:
    """Get a logger with the given name (typically __name__).

    Args:
        name: Logger name, usually module __name__.

    Returns:
        Logger instance under transtools.{name}.
    """
    return logging.getLogger(f"transtools.{name}")
