from __future__ import annotations

import logging

import structlog

SENSITIVE_KEYS = frozenset({"account_id", "account_number", "token", "password", "secret"})


class _WebullSdkPayloadFilter(logging.Filter):
    """Suppress SDK-originated request dumps before logging handlers format them.

    SDK exception strings can include auth headers and short-lived signatures.
    Higher-level Atlas status diagnostics remain separately available.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return not (
            record.name == "webull" or record.name.startswith("webull.")
        )


_SDK_PAYLOAD_FILTER = _WebullSdkPayloadFilter()


def _install_sdk_payload_filter() -> None:
    """Filter both inherited and SDK-local handlers; safe on repeat setup."""
    sdk_logger = logging.getLogger("webull.core.client")
    if _SDK_PAYLOAD_FILTER not in sdk_logger.filters:
        sdk_logger.addFilter(_SDK_PAYLOAD_FILTER)
    for handler in logging.getLogger().handlers:
        if _SDK_PAYLOAD_FILTER not in handler.filters:
            handler.addFilter(_SDK_PAYLOAD_FILTER)


def _redact_sensitive_fields(
    _logger: object, _method_name: str, event_dict: dict[str, object]
) -> dict[str, object]:
    for key in tuple(event_dict):
        if key.lower() in SENSITIVE_KEYS:
            event_dict[key] = "[REDACTED]"
    return event_dict


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(level=level, format="%(message)s")
    _install_sdk_payload_filter()
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _redact_sensitive_fields,
            structlog.processors.JSONRenderer(),
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
