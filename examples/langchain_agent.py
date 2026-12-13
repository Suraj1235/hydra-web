"""
Hydra + LangChain agent example.

This example wires Hydra-synthesized tools into a LangChain ReAct agent and
runs a simple query against DuckDuckGo.

Requirements (install separately):
    pip install -e ".[adapters]"
    pip install langchain langchain-openai langchain-core

Environment variables:
    OPENAI_API_KEY   — your OpenAI API key
    HYDRA_DEMO_PASSWORD — optional demo credential (leave unset if not needed)

Run:
    python examples/langchain_agent.py
"""

import asyncio
import os
import sys

# Windows: Playwright requires the ProactorEventLoop
if os.name == 'nt':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

# Guard: skip gracefully if LangChain is not installed
try:
    from langchain_openai import ChatOpenAI
    from langchain.agents import AgentExecutor, create_react_agent
    from langchain import hub
    LANGCHAIN_AVAILABLE = True
except ImportError:
    LANGCHAIN_AVAILABLE = False

from hydra_aci.sdk import HydraSDK
from hydra_aci.config import HydraConfig


async def build_tools(sdk: HydraSDK) -> list:
    """Use the LangChain adapter to produce tool objects for the agent."""
    # The adapter is imported lazily to avoid hard-requiring langchain at module load
    from hydra_aci.adapters.langchain_tools import get_langchain_tools
    return get_langchain_tools(sdk=sdk)


async def main() -> None:
    if not LANGCHAIN_AVAILABLE:
        print(
            "LangChain is not installed. Install it with:\n"
            "  pip install langchain langchain-openai langchain-core\n"
            "then re-run this example."
        )
        sys.exit(0)

    openai_key = os.environ.get("OPENAI_API_KEY", "")
    if not openai_key:
        print(
            "OPENAI_API_KEY is not set. Export it before running:\n"
            "  export OPENAI_API_KEY=sk-..."
        )
        sys.exit(1)

    config = HydraConfig(headless=True)
    sdk = HydraSDK(config=config)

    tools = await build_tools(sdk)
    if not tools:
        print("No tools returned by the LangChain adapter — check your Hydra install.")
        sys.exit(1)

    llm = ChatOpenAI(model="gpt-4o-mini", temperature=0)

    # Pull a standard ReAct prompt from LangChain hub
    prompt = hub.pull("hwchase17/react")

    agent = create_react_agent(llm=llm, tools=tools, prompt=prompt)
    agent_executor = AgentExecutor(agent=agent, tools=tools, verbose=True)

    query = "Search DuckDuckGo for 'AI agent frameworks 2025' and summarise the first result."
    print(f"\nRunning agent with query: {query!r}\n")
    response = await agent_executor.ainvoke({"input": query})
    print("\nAgent response:", response.get("output", response))


if __name__ == "__main__":
    asyncio.run(main())
