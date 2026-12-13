import os
import asyncio
import logging

# Windows asyncio policy fix for Playwright — must be set before any loop is created
if os.name == 'nt':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from hydra_aci.sdk import HydraSDK
from hydra_aci.config import HydraConfig

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')


async def run_demo():
    print("==================================================")
    print("   PROJECT HYDRA: Universal Web Integration       ")
    print("==================================================")
    print("Initializing Hydra SDK...\n")

    # Use config instead of hardcoded paths
    config = HydraConfig(headless=False)

    target_url = "duckduckgo.com"
    goal = "type 'AI agent hands' in search box"

    print(f"Target: {target_url}")
    print(f"Goal: '{goal}'")
    print("Mode: stealth\n")
    print("Executing...\n")

    # Read the demo password from the environment rather than embedding it in source.
    # Set HYDRA_DEMO_PASSWORD before running, e.g.:
    #   export HYDRA_DEMO_PASSWORD=mysecret   (Linux/macOS)
    #   $env:HYDRA_DEMO_PASSWORD="mysecret"   (Windows PowerShell)
    credentials = {
        "password": os.environ.get("HYDRA_DEMO_PASSWORD", ""),
    }

    try:
        sdk = HydraSDK(config=config)
        result = await sdk.execute(
            target=target_url,
            goal=goal,
            mode="stealth",
            credentials=credentials,
        )

        print("\n==================================================")
        print("   EXECUTION COMPLETE                             ")
        print("==================================================")
        print(f"Session ID: {result['session_id']}")
        print(f"Status: {result['status']}")
        print(f"JIT Tools Generated: {result['tools_generated']}")

        print("\nExecution Trace:")
        for step in result['trace']:
            print(f"  - [{step['status']}] {step['tool']}")

        print("\nDemo finished successfully.")

    except Exception as e:
        print(f"\nExecution failed: {e}")
        logging.exception("Detailed error trace:")


if __name__ == "__main__":
    try:
        asyncio.run(run_demo())
    except KeyboardInterrupt:
        print("\nDemo aborted by user.")
