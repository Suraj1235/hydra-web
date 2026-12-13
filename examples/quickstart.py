"""
Hydra quickstart — synthesize callable tools from any public website.

Run:
    pip install -e .
    python examples/quickstart.py

The script navigates to DuckDuckGo, compiles the accessibility tree into a
typed tool schema, and prints the resulting tool list — no credentials needed.
"""

import asyncio
import os

# Windows: Playwright requires the ProactorEventLoop
if os.name == 'nt':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from hydra_aci.sdk import HydraSDK
from hydra_aci.config import HydraConfig


async def main() -> None:
    config = HydraConfig(headless=True)
    sdk = HydraSDK(config=config)

    print("Hydra quickstart: synthesizing tools from https://duckduckgo.com …")

    result = await sdk.execute(
        target="duckduckgo.com",
        goal="list available interactive elements",
        mode="stealth",
    )

    print(f"\nSession : {result['session_id']}")
    print(f"Status  : {result['status']}")
    print(f"Tools generated: {result['tools_generated']}")
    print("\nTrace:")
    for step in result.get("trace", []):
        print(f"  [{step['status']}] {step['tool']}")


if __name__ == "__main__":
    asyncio.run(main())
