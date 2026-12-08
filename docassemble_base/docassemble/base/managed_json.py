"""Shared JSON response serialization without application/runtime dependencies."""
from collections.abc import Mapping
from datetime import datetime
from typing import Any


def json_response_payload(value: Any) -> Any:
    """Copy typed service data to wire values only at JSON response/evidence IO."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {key: json_response_payload(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_response_payload(item) for item in value]
    return value
