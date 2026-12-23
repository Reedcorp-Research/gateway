"""Fail-closed error bodies per docs/fleet-gateway-schemas.md §3.1."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class GatewayError(Exception):
    """A fail-closed condition. Rendered as the JSON shape defined in §3.1."""

    status: int
    code: str
    message: str
    model: str | None = None

    def body(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        # §3.1: `model` is present only when the error pertains to a specific model id.
        if self.model is not None:
            error["model"] = self.model
        return {"error": error}


def unknown_model(model: str) -> GatewayError:
    return GatewayError(404, "unknown_model", f"No model registered for id '{model}'", model)


def stream_unsupported() -> GatewayError:
    return GatewayError(400, "stream_unsupported", "stream: false is not supported")


def history_tool_denied(model: str, reason: str) -> GatewayError:
    return GatewayError(400, "history_tool_denied", f"history tool denied: {reason}", model)


def invalid_manifest(message: str, model: str | None = None) -> GatewayError:
    return GatewayError(400, "invalid_manifest", message, model)


def reload_in_progress() -> GatewayError:
    return GatewayError(409, "reload_in_progress", "A reload is already running")


def upstream_auth_unavailable(model: str | None = None) -> GatewayError:
    return GatewayError(502, "upstream_auth_unavailable", "Missing or invalid bearer", model)


def rotation_failed() -> GatewayError:
    return GatewayError(500, "rotation_failed", "Key rotation could not complete atomically")


def bundle_rejected(message: str) -> GatewayError:
    return GatewayError(400, "bundle_rejected", message)


def manifest_unavailable(message: str = "Cannot read manifests") -> GatewayError:
    return GatewayError(503, "manifest_unavailable", message)


def upstream_error(model: str | None = None, status: int | None = None) -> GatewayError:
    message = f"Upstream returned HTTP {status}" if status is not None else "Upstream returned an error"
    return GatewayError(502, "upstream_error", message, model)


def upstream_unavailable(model: str | None = None, message: str = "No upstream configured") -> GatewayError:
    return GatewayError(502, "upstream_unavailable", message, model)


def skill_denied(model: str | None = None, names: list[str] | None = None) -> GatewayError:
    message = ", ".join(names or [])
    return GatewayError(400, "skill_denied", message, model)


def model_disabled(model: str) -> GatewayError:
    return GatewayError(503, "model_disabled", f"Model '{model}' is in maintenance mode", model)


def model_busy(model: str) -> GatewayError:
    return GatewayError(503, "model_busy", f"In-flight limit reached for model '{model}'", model)


def reload_timeout() -> GatewayError:
    return GatewayError(503, "reload_timeout", "New request waited more than 200 ms for reload")
