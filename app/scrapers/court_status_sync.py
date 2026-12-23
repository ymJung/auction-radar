"""Compatibility shim — canonical module moved to `collector.sources.courtauction`."""

from collector.sources import courtauction as _canonical

globals().update({k: v for k, v in vars(_canonical).items() if not k.startswith("__")})
