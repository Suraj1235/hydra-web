"""The surfaces over the core API (§22): thin adapters, no logic of their own beyond shaping results.

Why its own package: a command line, an MCP server, a batch job and the testbed
all call :mod:`hydra_aci.core.api`, so each one learns the same commands and
returns the same statuses and evidence.
"""
