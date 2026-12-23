"""Compatibility shim — canonical module moved to `collector.sources.pipeline`."""

from collector.sources import pipeline as _canonical

globals().update({k: v for k, v in vars(_canonical).items() if not k.startswith("__")})
