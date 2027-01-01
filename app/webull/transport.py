from __future__ import annotations
from dataclasses import replace
from datetime import datetime, timezone
from app.broker_protocol.models import BrokerAccount,BrokerOrder,BrokerOrderStatus as LiveOrderStatus
from app.webull.configuration import validate_configuration
from app.webull.errors import SerializationError, ValidationError, WebullTransportError, map_error
from app.webull.health import ConnectionHealth, update_health
from app.webull.serializers import order_request_payload, parse_cash, parse_fill, parse_order, parse_position

class WebullBrokerTransport:
    def __init__(self, configuration, http_client, auth, logger, clock=lambda: datetime.now(timezone.utc), *, pr163_read_only_recovery=False):
        if type(pr163_read_only_recovery) is not bool:
            raise ValidationError("PR163 recovery transport mode must be boolean")
        self._pr163_read_only_recovery = pr163_read_only_recovery
        self.configuration = validate_configuration(configuration); self.http = http_client
        self.logger, self.clock = logger, clock; self.health = ConnectionHealth(); self._known = {}; self.__mutation_capability = None
    def bind_mutation_capability(self, capability):
        from app.broker_protocol.capability import BrokerMutationCapability
        if not isinstance(capability, BrokerMutationCapability): raise PermissionError("valid execution mutation capability is required")
        if self.__mutation_capability is not None and self.__mutation_capability is not capability: raise PermissionError("transport mutation capability is already bound")
        self.__mutation_capability = capability
    def connect(self):
        try:
            values = _items(
                self.http.get("/openapi/account/list")
            )

            account_found = any(
                str(item.get("account_id", "")).strip()
                == self.configuration.account_id.strip()
                for item in values
            )

            if not account_found:
                raise ValueError("configured account not found")

            self.health = update_health(
                self.health,
                connected=True,
                authenticated=True,
            )
            self.logger.log("connect", "succeeded")

        except Exception as exc:
            self.logger.log("connect", "failed")
            raise map_error(exc)
            
    def disconnect(self): self.health = update_health(self.health, connected=False, authenticated=False); self.logger.log("disconnect", "succeeded")
    def dispatch_submit(self, capability, order):
        self._authorize_mutation(capability)
        self._connected()
        value = self.http.post(
            "/openapi/trade/order/place",
            payload=order_request_payload(order, self.configuration.account_id, self.clock()),
        )
        result = _parse_mutation_order(value, order, self.configuration.account_id)
        self._known[order.client_order_id] = result
        return result

    def dispatch_cancel(self, capability, client_order_id):
        self._authorize_mutation(capability)
        self._connected()
        known = self._known.get(client_order_id)
        if known is None:
            raise ValidationError("known broker order identity required before cancellation")
        value = self.http.post(
            "/openapi/trade/order/cancel",
            payload={"account_id": self.configuration.account_id, "client_order_id": client_order_id},
        )
        row = _mutation_ack_row(value, self.configuration.account_id)
        broker_id, client_id, status = _explicit_order_fields(row, self.configuration.account_id)
        if (client_id != client_order_id or broker_id != known.broker_order_id
                or status not in ("CANCELLED", "CANCELED")):
            raise _unverified_ack()
        # A submission/acceptance response to a cancel is not terminal proof.
        # Retain the last known geometry and fills; updates still need reconciliation.
        result = replace(known, status=LiveOrderStatus.CANCELLED, updated_timestamp=self.clock())
        self._known[client_order_id] = result
        return result

    def dispatch_replace(self, capability, client_order_id, order):
        self._authorize_mutation(capability)
        self._connected()
        if client_order_id != order.client_order_id:
            raise ValidationError("replacement client order identity mismatch")
        payload = order_request_payload(order, self.configuration.account_id, self.clock())
        payload["modify_orders"] = payload.pop("new_orders")
        value = self.http.post("/openapi/trade/order/replace", payload=payload)
        result = _parse_mutation_order(value, order, self.configuration.account_id)
        self._known[client_order_id] = result
        return result
    def get_positions(self):
        self._connected(); values = self.http.get("/openapi/assets/positions", query={"account_id": self.configuration.account_id}); return tuple(sorted((parse_position(item) for item in _items(values)), key=lambda item: item.symbol))
    def get_orders(self):
        self._connected()
        values = self.http.get(
            "/openapi/trade/order/open",
            query={"account_id": self.configuration.account_id, "page_size": "100"},
        )
        # This legacy single-page path has no cursor-chain proof. Never
        # silently treat a v3 cursor envelope or a full legacy page as a
        # complete broker inventory for execution recovery.
        if isinstance(values, dict) and "pagination_key" in values:
            raise ValidationError("broker open-order cursor completeness unverified")
        page = _items(values)
        if len(page) >= 100:
            raise ValidationError("broker open-order page may be truncated")
        # Never synthesize client identity or lifecycle status from an open-order GET.
        # This remains an observation, not proof of authoritative reconciliation.
        for item in page:
            try:
                _explicit_order_fields(item, self.configuration.account_id)
            except SerializationError:
                raise ValidationError("PR163_OPEN_ORDER_IDENTITY_OR_STATUS_UNVERIFIED") from None
        result = tuple(sorted(
            (parse_order(item) for item in page),
            key=lambda item: item.client_order_id,
        ))
        if len({item.client_order_id for item in result}) != len(result):
            raise ValidationError("duplicate broker open-order identity")
        self._known.update((item.client_order_id, item) for item in result)
        return result
    def get_cash(self):
        self._connected(); return parse_cash(self.http.get("/openapi/assets/balance", query={"account_id": self.configuration.account_id}))
    def get_account(self):
        self._connected(); values = _items(self.http.get("/openapi/account/list")); item = next((item for item in values if str(item.get("account_id")) == self.configuration.account_id), None)
        if item is None: raise map_error(ValueError("configured account not found"))
        return BrokerAccount(_redact(self.configuration.account_id), str(item.get("account_type", item.get("account_class", "UNKNOWN"))), str(item.get("status", "UNKNOWN")))
    def get_fills(self):
        self._connected(); values = self.http.get("/openapi/trade/order/history", query={"account_id": self.configuration.account_id}); return tuple(sorted((parse_fill(item) for item in _items(values) if item.get("fill_id")), key=lambda item: (item.timestamp, item.fill_id)))
    def _connected(self):
        if not self.health.connected or not self.health.authenticated: raise map_error(ValueError("Webull transport is not connected"))
    def _authorize_mutation(self, capability):
        # A bound adapter capability is not operational recovery authority.
        # Deny before payload construction, connection checks, or SDK dispatch.
        if self._pr163_read_only_recovery:
            raise RuntimeError("PR163_BROKER_ORDER_MUTATIONS_NOT_AUTHORIZED")
        if self.__mutation_capability is None or capability is not self.__mutation_capability: raise PermissionError("execution mutation capability is required")
def _unverified_ack():
    # The outbound command may already have reached the broker. This exception
    # is deliberately non-retryable and does not represent a broker rejection.
    return SerializationError("PR163_BROKER_MUTATION_ACK_UNVERIFIED")


def _declared_value(row, keys, *, upper=False):
    values = [row[key] for key in keys if key in row]
    if not values or any(type(value) is not str or not value or value != value.strip()
                         for value in values):
        raise _unverified_ack()
    normalized = [value.upper() if upper else value for value in values]
    if len(set(normalized)) != 1:
        raise _unverified_ack()
    return normalized[0]


def _check_ack_scope(row, account_id):
    if not isinstance(row, dict) or row.get("success") is False or row.get("error"):
        raise _unverified_ack()
    if any(row[key] != account_id for key in ("account_id", "accountId") if key in row):
        raise _unverified_ack()


def _explicit_order_fields(row, account_id):
    _check_ack_scope(row, account_id)
    return (
        _declared_value(row, ("order_id", "broker_order_id", "orderId")),
        _declared_value(row, ("client_order_id", "clientOrderId")),
        _declared_value(row, ("status", "order_status"), upper=True),
    )


def _mutation_ack_row(value, account_id):
    # The permissive inventory parser supports first-item and request defaults.
    # Mutation evidence cannot rely on either: require exactly one explicit row.
    if isinstance(value, dict):
        _check_ack_scope(value, account_id)
        wrappers = [key for key in ("data", "orders", "new_orders", "modify_orders", "result")
                    if key in value]
        if len(wrappers) > 1:
            raise _unverified_ack()
        if wrappers:
            if any(key in value for key in ("order_id", "broker_order_id", "orderId",
                                            "client_order_id", "clientOrderId")):
                raise _unverified_ack()
            value = value[wrappers[0]]
    if isinstance(value, list):
        if len(value) != 1:
            raise _unverified_ack()
        value = value[0]
    _check_ack_scope(value, account_id)
    if any(key in value for key in ("data", "orders", "new_orders", "modify_orders", "result")):
        raise _unverified_ack()
    return value


def _parse_mutation_order(value, request, account_id):
    row = _mutation_ack_row(value, account_id)
    broker_id, client_id, _ = _explicit_order_fields(row, account_id)
    if client_id != request.client_order_id:
        raise _unverified_ack()
    result = parse_order(row, request)
    if (result.broker_order_id != broker_id or result.client_order_id != client_id
            or result.symbol != request.symbol.upper()
            or any(getattr(result, field) != getattr(request, field) for field in (
                "side", "order_type", "quantity", "limit_price",
                "stop_price", "time_in_force",
            ))):
        raise _unverified_ack()
    return result


def _items(value):
    if isinstance(value, list): return value
    if isinstance(value, dict):
        for key in ("data", "items", "orders", "positions", "accounts", "result"):
            if isinstance(value.get(key), list): return value[key]
    raise map_error(ValueError("expected broker list response"))
def _redact(value): return "*" * max(0, len(value) - 4) + value[-4:]

