"""Compatibility shim — canonical module moved to `collector.jobs.residential`."""

from collector.jobs import residential as _canonical

globals().update({k: v for k, v in vars(_canonical).items() if not k.startswith("__")})
