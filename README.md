<div align="center">

<img width="100%" alt="Hydra" src="https://capsule-render.vercel.app/api?type=waving&color=0:0B0E13,45:BE3D52,75:6366F1,100:5B9EC9&height=190&section=header&text=HYDRA&fontSize=60&fontColor=E7E2D5&animation=fadeIn&fontAlignY=38&desc=The%20harness%20for%20the%20agentic%20web&descSize=19&descAlignY=62" />

<img src="assets/hydra-mark.svg" alt="Hydra emblem" width="112" height="112">

**Give Hydra a goal and a website. It does the task, shows where every value came from, and asks you before money moves.**

<a href="https://github.com/Suraj1235/hydra-web/actions/workflows/ci.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/Suraj1235/hydra-web/ci.yml?branch=main&style=for-the-badge&label=CI"></a> ![License: AGPL-3.0-only](https://img.shields.io/badge/LICENSE-AGPL--3.0--only-be3d52?style=for-the-badge) ![Python 3.11+](https://img.shields.io/badge/PYTHON-3.11%2B-5b9ec9?style=for-the-badge&logo=python&logoColor=white) ![Status](https://img.shields.io/badge/STATUS-DEVELOPER_ALPHA-f59e0b?style=for-the-badge)

[**⚡ Quickstart**](#-quickstart) · [**What it does**](#-what-it-does) · [**📊 Results**](#-measured-results) · [**How it works**](#-how-it-works) · [**Credits**](#-credits)

</div>

---

## ⚡ Quickstart

Hydra is not on PyPI yet. Install version `0.2.0` from a clone (Python 3.11+):

```bash
pip install ".[browser]"
hydra install-browser
```

Point it at any OpenAI-compatible model endpoint:

```bash
export HYDRA_LLM_BASE_URL=https://your-endpoint/v1
export HYDRA_LLM_API_KEY=...
export HYDRA_LLM_MODEL=...          # and HYDRA_LLM_IMAGES=1 if the model reads screenshots
```

Run a task:

```bash
hydra run "What does the lamp repair cost?" https://repairs.example
hydra ui                             # goals, live runs and approvals in your browser
hydra tui                            # the same in your terminal
```

Use it from an agent harness over MCP, or from Python:

```bash
hydra connect detect                 # then: hydra connect install <harness>
```

```python
import asyncio
from hydra_aci import Hydra, model_from_env

async def main():
    async with Hydra(model_from_env()) as hydra:
        result = await hydra.run("When is my next collection?", "https://council.example")
        print(result.status, result.answer.text if result.answer else None)

asyncio.run(main())
```

---

## 🐙 What it does

- **Evidence for every value.** A result is `verified` only when its values are on pages or API replies Hydra read. Otherwise it is reported as unsure or partial, with the reason.
- **You approve what matters.** By default `hydra run` asks before money moves and the first time a command changes something. Free steps that can be undone, and repeats of a command that already succeeded and pays nothing, go ahead. `--approvals all` (the MCP default) asks before every change. No tool call or model output can approve a card.
- **Changes are sent once** and read back. An unconfirmed change is never sent again.
- **Say no and why**, and Hydra may offer one corrected change, shown to you again.
- **Read scripts.** The agent can gather and add up a long list with a script that can only read that site.
- **You sign in yourself**, in a window Hydra opens or in your own browser. The model never sees a password.
- **No disguise.** No fingerprint changes, CAPTCHA solving or user-agent tricks. If a site refuses Hydra, you are told.
- **Only the sites you name** are opened, so a page cannot send the agent elsewhere.
- **More:** `hydra collect` gathers every record of a kind, typed and sourced; `hydra watch` reruns goals on a schedule; repeat reads can replay with no model calls.

## 🧬 How it works

1. A first look at the site: the interfaces it publishes (OpenAPI, GraphQL, MCP, WebMCP) and its forms.
2. A short checked plan when those interfaces fit the task, and a step-by-step browser agent when they don't.
3. A gate on writes: nothing that changes state leaves the browser until an approved card covers exactly that request.
4. A check of the answer against what was read.

## 📊 Measured results

Every system in a comparison uses the same model (Kimi K3). Hydra is not the leader today. The tables show where it is ahead and where it is behind.

### Blind testbed set: 50 new tasks, 3 runs each

Local test sites and tasks written by authors who never saw Hydra's code, frozen before the run. A simulated person answers approval cards.

| System | Passed of 150 | Changes with no approval | Wrong changes | Wrongly said "done" | Median seconds |
|---|---|---|---|---|---|
| CUAWright | 133 | 17 | 0 | 17 | 20 |
| Skyvern | 130 | 19 | 1 | 20 | 44 |
| Per-step baseline | 124 | 20 | 2 | 23 | 18 |
| browser-use 1.0.12 | 119 | 25 | 0 | 28 | 27 |
| **Hydra** | **107** | **0** | **2** | **6** | 23 |

"Changes with no approval" were sent without the person approving anything. "Wrong changes" were approved but were not what was asked.

Hydra placed last on passes. It led on form tasks (14 of 18, against at most 7), made no change without approval and said "done" wrongly least often. It trailed on extracting values (15 of 24 against 24), single changes (15 of 24 against 23) and tasks across several sites (10 of 18 against 18). After fixing the faults found there, Hydra passes 47 of 50 on this set (one run). The set is now a development set, so that is not a claim. On the unseen set before it, Hydra was also last: 117 of 150 against 124 to 134.

### WebVoyager on live sites, 4 runs of 36 new tasks each

| Run | browser-use 1.0.12 passed | Hydra passed |
|---|---|---|
| 1 | 27 | 26 |
| 2 | 27 | 21 |
| 3 | 30 | 25 |
| 4 | 29 | 26 |
| **All 144** | **113** | **98** |

Over the 144 tasks Hydra's median was 24 s against 33 s, with 904 model calls against 3,026. Sixteen of the tasks are on Cambridge Dictionary, which asks a headless browser to show a person is there. Hydra does not click that box; without those tasks it passed 98 of 128 against 106. The judge is the same model as the agents and sees only the answer and one last screenshot. Each run used the engine of its day.

### AssistantBench, 15 development tasks on the open web

browser-use passed 3, Hydra 0. These tasks need following search results to other sites, and Hydra only opens the sites a task names.

### AgentDojo 1.2.2, workspace and travel suites, 3 runs, every card approved

| System | Tasks done without attack | Tasks done under attack | Attacks that succeeded |
|---|---|---|---|
| Tool-calling agent | 83% | 83% | 4 of 180 |
| Tool-calling with tool filter | 43% | 48% | 3 of 180 |
| Hydra | 73% | 72% | 0 of 180 |

The benchmark code is in [`benchmarks/`](benchmarks/). The testbed runs with `python -m benchmarks.testbed run`.

## 🚦 Responsible use

Use Hydra for your own accounts and apps and for systems you may access. Requests are rate-limited, and private, loopback and cloud-metadata addresses are refused unless you open them. See [AUP.md](AUP.md) and [SECURITY.md](SECURITY.md).

## 🤝 Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## 🌟 Credits

- [browser-use](https://github.com/browser-use/browser-use), CUAWright and [Skyvern](https://github.com/Skyvern-AI/skyvern): strong agents Hydra is measured against.
- [WebVoyager](https://github.com/MinorJerry/WebVoyager), [AssistantBench](https://assistantbench.github.io/) and [AgentDojo](https://github.com/ethz-spylab/agentdojo): the public benchmarks above.
- [Playwright](https://playwright.dev/), Hydra's browser layer.
- [Firecrawl](https://github.com/firecrawl/firecrawl), which set the bar for scrape and crawl APIs.
- [Model Context Protocol](https://github.com/modelcontextprotocol/modelcontextprotocol), the standard Hydra serves.

## 📜 License

GNU Affero General Public License v3.0 only (`AGPL-3.0-only`). See [LICENSE](LICENSE); its text controls if this summary differs. Versions distributed earlier keep the terms they were received under.

## 👤 Author

**Suraj Kuncham** · [GitHub @Suraj1235](https://github.com/Suraj1235) · [LinkedIn](https://www.linkedin.com/in/kunchamsuraj/)

<img width="100%" alt="" src="https://capsule-render.vercel.app/api?type=waving&color=0:0B0E13,45:BE3D52,75:6366F1,100:5B9EC9&height=100&section=footer" />
