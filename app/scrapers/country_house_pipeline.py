"""Compatibility shim — canonical module moved to `collector.jobs.country_house`."""

from collector.jobs import country_house as _canonical

globals().update({k: v for k, v in vars(_canonical).items() if not k.startswith("__")})
