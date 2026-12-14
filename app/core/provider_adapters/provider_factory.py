"""Compatibility import path for the factory (upstream module name)."""

from app.core.provider_adapters.factory import (
    ADAPTERS,
    DEFAULT_BASE_URLS,
    DEFAULT_MODELS,
    ClientFactory,
    build_provider,
    create_provider,
)

__all__ = [
    "ADAPTERS",
    "DEFAULT_BASE_URLS",
    "DEFAULT_MODELS",
    "ClientFactory",
    "build_provider",
    "create_provider",
]
