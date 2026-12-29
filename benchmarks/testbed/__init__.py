"""A local web world and evaluation harness for web agents.

The package never imports ``hydra_aci``: the system under test is an adapter (see
``benchmarks.testbed.runner.adapter``), so the harness judges any agent the same way.
"""

HARNESS_VERSION = "1.0.0"
