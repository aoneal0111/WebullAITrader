"""Production composition for the existing Webull execution broker."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlparse

from app.configuration.models import TradingEnvironment
from app.live_execution.webull_adapter import WebullAdapter
from app.live_scanner.transport import ReceiveTransportAdapter
from app.webull.configuration import (
    ReconnectPolicy,
    RetryPolicy,
    WebSocketSettings,
    WebullConfiguration,
)
from app.webull.http_client import WebullHttpClient, create_official_trade_client
from app.webull.client_factories import (
    TradingClientFactory,
    market_data_configuration,
    trading_configuration,
)
from app.webull.request_audit import (
    RequestIsolationGuard,
    RequestService,
)
from app.webull.logging import StructuredLogger
from app.webull.rate_limits import DeterministicRateLimiter, RateLimit
from app.webull.market_event_parser import WebullMarketEventParser
from app.webull.sdk_streaming_adapter import (
    WebullMarketSubscription,
    WebullStreamingCredentials,
    create_official_market_subscription,
    create_official_stream_backend,
)
from app.webull.stream_endpoint import select_official_sdk_stream_endpoint
from app.webull.transport import WebullBrokerTransport
from app.webull.websocket_client import WebullWebSocketClient


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def monotonic_decimal() -> Decimal:
    return Decimal(str(time.monotonic()))


def sleep_decimal(seconds: Decimal) -> None:
    time.sleep(float(seconds))


class ConsoleSink:
    def emit(self, record: object) -> None:
        print(record, flush=True)

def _cfg(section, legacy):
    return section if section is not None else legacy



def build_webull_broker(
    configuration,
    *,
    request_guard: RequestIsolationGuard | None = None,
    pr163_read_only_recovery: bool = False,
) -> WebullAdapter:
    """Build the existing execution broker, or an explicitly GET-only PAPER diagnostic.

    Recovery inspection must not create or imply a production mutation lease.
    The opt-in boundary is enforced at both transport dispatch and SDK POST.
    """

    if type(pr163_read_only_recovery) is not bool:
        raise ValueError("PR163 recovery transport mode must be boolean")
    trading = trading_configuration(configuration)
    if pr163_read_only_recovery and (
        configuration.environment is not TradingEnvironment.PAPER
        or trading.environment is not TradingEnvironment.PAPER
        or getattr(configuration, "live_trading_enabled", None) is not False
        or trading.api_base_url.rstrip("/") != "https://api.sandbox.webull.com"
    ):
        raise ValueError("PR163_READ_ONLY_RECOVERY_REQUIRES_PAPER_SANDBOX")
    recovery_options = (
        {"pr163_read_only_recovery": True} if pr163_read_only_recovery else {}
    )

    transport_logger = StructuredLogger(ConsoleSink())
    isolation = request_guard or RequestIsolationGuard(
        trading, market_data_configuration(configuration)
    )
    webull_configuration = WebullConfiguration(
        api_endpoint=trading.api_base_url.rstrip("/"),
        account_id=trading.account_id,
        timeout_seconds=Decimal("10"),
        retry_policy=RetryPolicy(
            maximum_attempts=3,
            initial_backoff_seconds=Decimal("1"),
            multiplier=Decimal("2"),
            maximum_backoff_seconds=Decimal("5"),
        ),
        reconnect_policy=ReconnectPolicy(
            maximum_attempts=3,
            backoff_seconds=Decimal("1"),
        ),
        websocket=WebSocketSettings(
            endpoint=trading.stream_url,
        ),
    )

    limiter = DeterministicRateLimiter(
        RateLimit(
            requests=10,
            window_seconds=Decimal("1"),
        ),
        monotonic_decimal,
        sleep_decimal,
    )

    trade_client = TradingClientFactory(
        trading, create_official_trade_client
    ).create(
        timeout_seconds=webull_configuration.timeout_seconds
    )

    http_client = WebullHttpClient(
        trade_client=trade_client,
        limiter=limiter,
        logger=transport_logger,
        request_guard=isolation,
        request_identity=isolation.identity(RequestService.TRADING),
        endpoint=trading.api_base_url,
        **recovery_options,
    )

    transport = WebullBrokerTransport(
        webull_configuration,
        http_client,
        None,
        transport_logger,
        utc_now,
        **recovery_options,
    )

    return WebullAdapter(transport)


def build_webull_market_data_stream(
    configuration,
    *,
    request_guard: RequestIsolationGuard | None = None,
    subscription_factory: Callable[
        [], WebullMarketSubscription
    ] | None = None,
    backend_factory: Callable[..., object] = create_official_stream_backend,
    client_factory: Callable[..., object] = WebullWebSocketClient,
    session_id_factory: Callable[[], str] = lambda: (
        f"atlas-{uuid.uuid4().hex}"
    ),
    clock: Callable[[], datetime] = utc_now,
) -> ReceiveTransportAdapter | None:
    """Build the existing official Webull streaming stack when enabled."""

    if not configuration.market_data_streaming_enabled:
        return None
    market_data = market_data_configuration(configuration)
    if not market_data.api_key.strip() or not market_data.api_secret.strip():
        return None
    isolation = request_guard or RequestIsolationGuard(
        trading_configuration(configuration), market_data
    )
    stream_identity = isolation.identity(RequestService.MARKET_DATA)
    isolation.record(
        stream_identity,
        endpoint=market_data.stream_url,
        capability_result="STREAM_CLIENT_REQUESTED",
    )
    credentials = WebullStreamingCredentials(
        app_key=market_data.api_key,
        app_secret=market_data.api_secret,
        session_id=session_id_factory(),
    )
    stream_endpoint = select_official_sdk_stream_endpoint(
        market_data.stream_url
    )
    api_endpoint = urlparse(market_data.api_base_url)
    stream_logger = StructuredLogger(ConsoleSink())
    stream_logger.log(
        "stream_configuration",
        "selected",
        configured_stream_url=stream_endpoint.configured_stream_url,
        mqtt_host=stream_endpoint.mqtt_host,
        mqtt_port=stream_endpoint.mqtt_port,
        transport=stream_endpoint.transport,
        tls_enable=stream_endpoint.tls_enable,
        websocket_path=stream_endpoint.websocket_path,
        mqtt_protocol="MQTTv3.1.1",
        callback_api="legacy-v1",
        clean_session=True,
        keepalive_seconds=60,
        selection="official-sdk-2.0.14-default",
        market_data_environment=market_data.environment.value,
        trading_environment=configuration.environment.value,
    )
    try:
        backend = backend_factory(
            credentials,
            (
                create_official_market_subscription(clock=clock)
                if subscription_factory is None
                else subscription_factory()
            ),
            receive_timeout_seconds=1.0,
            http_host=api_endpoint.hostname,
            mqtt_host=stream_endpoint.mqtt_host,
            mqtt_port=stream_endpoint.mqtt_port,
            tls_enable=stream_endpoint.tls_enable,
            transport=stream_endpoint.transport,
            websocket_path=stream_endpoint.websocket_path,
        )
    except Exception:
        isolation.record(
            stream_identity,
            endpoint=market_data.stream_url,
            capability_result="STREAM_CLIENT_FAILED",
        )
        raise
    isolation.record(
        stream_identity,
        endpoint=market_data.stream_url,
        capability_result="STREAM_CLIENT_CREATED",
    )
    client = client_factory(
        backend,
        WebullMarketEventParser(clock=utc_now),
        ReconnectPolicy(
            maximum_attempts=configuration.stream_reconnect_attempts,
            backoff_seconds=(
                configuration.stream_reconnect_backoff_seconds
            ),
        ),
        sleep_decimal,
        stream_logger,
    )
    return ReceiveTransportAdapter(client)


__all__ = [
    "build_webull_broker",
    "build_webull_market_data_stream",
]











