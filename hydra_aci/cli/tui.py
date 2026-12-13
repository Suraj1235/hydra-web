"""The `hydra run` live panel -- a trace reader, not a dashboard.

This project's first methodology lesson is "read the trace, not the output",
and every diagnosis in its history was a manual dig through a finished
`results.jsonl`. This module is the same read, live, in five panes:

    1. the goal, the target, and where the run is (mounting / turn N / ended)
    2. WHICH LADDER RUNG is serving -- cache / api / static / reader_proxy /
       browser -- the economics of a run made visible
    3. the current step (tool, args, result status) and the last N before it
    4. THREE budget bars: steps, wall clock, and corrective driver turns -- the
       third has never been visible to anyone, which is how it came to silently
       end off-board runs
    5. the answer, the retrieved pages that back it, and the run's terminal --
       `status` / `stop_reason` / `run_status` VERBATIM from the result

THE HONESTY RULE: the panel never shows a success the runtime did not report.
Until the result arrives the terminal reads "running"; when it arrives, the
three fields are repeated word for word, even when they disagree with each
other (they have, live: `status: completed` beside `run_status: failed`).

Two layers, deliberately: `RunView` is a pure model -- events and the result
in, pane strings and bar fractions out -- and is what the tests exercise.
The `rich` rendering shell is thin and optional (`pip install hydra-aci[tui]`);
without it `hydra run` prints today's JSON and one hint line on stderr.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import sys
import time
from typing import Any
import urllib.parse

#: The five rungs of the acquisition ladder, cheapest first, as
#: `hydra_aci.data.provenance.Provenance.method` names them.
RUNGS: tuple[str, ...] = ("cache", "api", "static", "reader_proxy", "browser")

_ANSWER_LIMIT = 600
_ARGS_LIMIT = 90


# --- bars ----------------------------------------------------------------------

def bar_fraction(used: float | None, total: float | None) -> float | None:
    """`used / total` clamped to [0, 1]; ``None`` when there is no bound to fill."""
    if total is None or used is None:
        return None
    try:
        total_f = float(total)
        used_f = float(used)
    except (TypeError, ValueError):
        return None
    if total_f <= 0:
        return None
    return max(0.0, min(1.0, used_f / total_f))


def format_bar(fraction: float | None, width: int = 20) -> str:
    """A fixed-width text bar; an unbounded budget is drawn as ``[ -- ]``."""
    width = max(1, int(width))
    if fraction is None:
        inner = " -- "
        return "[" + inner.center(width)[:width] + "]" if width >= len(inner) else "[" + "-" * width + "]"
    filled = int(round(max(0.0, min(1.0, fraction)) * width))
    return "[" + "#" * filled + "." * (width - filled) + "]"


@dataclass(frozen=True)
class Budget:
    """One budget bar: what was spent against what was allowed (``None`` = unbounded)."""

    label: str
    used: float
    total: float | None
    unit: str = ""

    @property
    def fraction(self) -> float | None:
        return bar_fraction(self.used, self.total)

    def text(self, width: int = 20) -> str:
        if self.total is None:
            spent = _fmt_number(self.used) + self.unit
            return f"{self.label:<17}{format_bar(None, width)} {spent} (unbounded)"
        return (
            f"{self.label:<17}{format_bar(self.fraction, width)} "
            f"{_fmt_number(self.used)}/{_fmt_number(self.total)}{self.unit}"
        )


def _fmt_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.1f}"


# --- reading the runtime's own records --------------------------------------------

def rung_of_entry(entry: Any) -> str | None:
    """The ladder rung one history entry says served it, or ``None``.

    Reads the ladder's own `provenance.method` record wherever the runtime puts
    it -- on the entry, under `output`, or under `result` (the same walk
    `_entry_evidence_payload` in the orchestrator does). Never inferred from
    prose: a rung the runtime did not record is a rung the panel does not show.
    """
    if not isinstance(entry, Mapping):
        return None
    for holder in (entry, entry.get("output"), entry.get("result")):
        if not isinstance(holder, Mapping):
            continue
        provenance = holder.get("provenance")
        if isinstance(provenance, Mapping):
            method = provenance.get("method")
            if isinstance(method, str) and method:
                return method
    return None


def _host(url: Any) -> str:
    if not isinstance(url, str) or not url.strip():
        return ""
    return urllib.parse.urlparse(url.strip()).hostname or url.strip()


def _step_line(entry: Mapping[str, Any]) -> str:
    tool = str(entry.get("tool") or entry.get("capability_id") or "?")
    status = str(entry.get("status") or "")
    action = entry.get("action")
    args = entry.get("args") or entry.get("arguments")
    parts = [tool]
    if isinstance(action, str) and action and action != tool:
        parts.append(f"({action})")
    if isinstance(args, Mapping) and args:
        rendered = ", ".join(f"{k}={v!s}" for k, v in args.items())
        if len(rendered) > _ARGS_LIMIT:
            rendered = rendered[: _ARGS_LIMIT - 1] + "..."
        parts.append(rendered)
    if status:
        parts.append(f"-> {status}")
    return " ".join(parts)


def grounding_sources(results: Any) -> list[tuple[str, int]]:
    """``(host, chars)`` for every retrieved page that can back the answer.

    Reuses the orchestrator's own evidence collector -- the one owner of "what
    evidence backs this run" -- rather than a second opinion here.
    """
    if not isinstance(results, list) or not results:
        return []
    from ..runtime.orchestrator import _collect_synthesis_evidence

    try:
        parts = _collect_synthesis_evidence(results)
    except Exception:  # noqa: BLE001 - a panel must never take a run down
        return []
    return [(str(label), len(text)) for label, text in parts]


# --- the model ---------------------------------------------------------------------

class RunView:
    """Everything the five panes show, derived from the runtime's own records.

    Feed it the loop's `agent_loop_turn` events (`apply_event`) and the final
    `sdk.run` result (`apply_result`); read `panes()`, `budgets()` or
    `render_plain()`. Pure apart from the injectable clock.
    """

    def __init__(
        self,
        goal: str,
        target: str | None = None,
        *,
        max_steps: int | None = None,
        wall_budget_s: float | None = None,
        recent: int = 6,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.goal = str(goal or "")
        self.target = target
        self.max_steps = max_steps
        self.max_corrective_turns: int | None = None
        self.wall_budget_s = wall_budget_s
        self.recent = max(1, int(recent))
        self._clock = clock
        self._started_at = clock()
        self.phase = "mounting"
        self.steps = 0
        self.corrective_turns = 0
        self.browser_launched: bool | None = None
        self.rung: str | None = None
        self.rung_source: str = ""
        self.trace: list[Mapping[str, Any]] = []
        self.answer: str | None = None
        self.error: str | None = None
        self.terminal: dict[str, Any] | None = None
        self.grounding: list[tuple[str, int]] = []
        self.turns = 0

    # -- feeding -------------------------------------------------------------------

    def elapsed_s(self) -> float:
        return max(0.0, self._clock() - self._started_at)

    def apply_event(self, event: Mapping[str, Any]) -> None:
        """One `agent_loop_turn` event from `RuntimeOrchestrator.add_run_observer`."""
        if not isinstance(event, Mapping):
            return
        phase = str(event.get("phase") or "turn")
        if phase == "end":
            self.phase = "ended"
        else:
            self.turns += 1
            self.phase = f"turn {self.turns}"
        if isinstance(event.get("steps"), int):
            self.steps = event["steps"]
        if isinstance(event.get("max_steps"), int):
            self.max_steps = event["max_steps"]
        if isinstance(event.get("corrective_turns"), int):
            self.corrective_turns = event["corrective_turns"]
        if isinstance(event.get("max_corrective_turns"), int):
            self.max_corrective_turns = event["max_corrective_turns"]
        remaining = event.get("wall_remaining_s")
        if isinstance(remaining, (int, float)) and self.wall_budget_s is None:
            # The loop reports what is LEFT; the budget is that plus what this
            # view has already watched go by.
            self.wall_budget_s = float(remaining) + self.elapsed_s()
        if isinstance(event.get("browser_launched"), bool):
            self.browser_launched = event["browser_launched"]
        trace = event.get("trace")
        if isinstance(trace, list):
            self.trace = [e for e in trace if isinstance(e, Mapping)]
        rung = rung_of_entry(event.get("last_result"))
        if rung:
            self.rung = rung
            last = event.get("last_result")
            url = ""
            if isinstance(last, Mapping):
                args = last.get("args") or last.get("arguments")
                url = (args or {}).get("url", "") if isinstance(args, Mapping) else ""
                tool = str(last.get("tool") or "")
            else:
                tool = ""
            self.rung_source = " ".join(p for p in (tool, "->" if url else "", _host(url)) if p)
        if phase == "end":
            self._set_terminal(event)

    def apply_result(self, result: Mapping[str, Any]) -> None:
        """The final `sdk.run` result: answer, grounding and the terminal, verbatim."""
        if not isinstance(result, Mapping):
            return
        self.phase = "ended"
        if isinstance(result.get("steps"), int):
            self.steps = result["steps"]
        if isinstance(result.get("browser_launched"), bool):
            self.browser_launched = result["browser_launched"]
        trace = result.get("trace")
        if isinstance(trace, list):
            self.trace = [e for e in trace if isinstance(e, Mapping)]
        results = result.get("results")
        if isinstance(results, list):
            for entry in reversed(results):
                rung = rung_of_entry(entry)
                if rung:
                    self.rung = rung
                    args = entry.get("args") if isinstance(entry, Mapping) else None
                    url = (args or {}).get("url", "") if isinstance(args, Mapping) else ""
                    tool = str(entry.get("tool") or "") if isinstance(entry, Mapping) else ""
                    self.rung_source = " ".join(
                        p for p in (tool, "->" if url else "", _host(url)) if p
                    )
                    break
        answer = result.get("answer")
        self.answer = answer if isinstance(answer, str) else None
        error = result.get("error")
        if isinstance(error, Mapping):
            message = error.get("message") or error.get("type")
            self.error = str(message) if message else None
        elif isinstance(error, str) and error:
            self.error = error
        self.grounding = grounding_sources(results)
        self._set_terminal(result)

    def _set_terminal(self, source: Mapping[str, Any]) -> None:
        self.terminal = {
            key: source.get(key) for key in ("status", "stop_reason", "run_status")
        }

    # -- reading -------------------------------------------------------------------

    def budgets(self) -> list[Budget]:
        return [
            Budget("steps", float(self.steps), float(self.max_steps) if self.max_steps else None),
            Budget("wall", round(self.elapsed_s(), 1), self.wall_budget_s, unit="s"),
            Budget(
                "corrective turns",
                float(self.corrective_turns),
                float(self.max_corrective_turns) if self.max_corrective_turns else None,
            ),
        ]

    def pane_goal(self) -> str:
        lines = [f"goal:   {self.goal}"]
        lines.append(f"target: {self.target}" if self.target else "target: (none -- discovering)")
        lines.append(f"phase:  {self.phase}")
        return "\n".join(lines)

    def pane_rung(self) -> str:
        if self.rung:
            head = f"serving: {self.rung}"
            if self.rung_source:
                head += f"  ({self.rung_source})"
        elif self.browser_launched is True:
            head = "serving: browser  (the mount launched a browser)"
        elif self.browser_launched is False:
            head = "serving: browserless mount; no read has reported its rung yet"
        else:
            head = "serving: not yet known"
        ladder = "  ".join(
            (f"[{r}]" if r == self.rung else r) for r in RUNGS
        )
        launched = (
            "unknown" if self.browser_launched is None else str(self.browser_launched)
        )
        return f"{head}\nladder:  {ladder}\nbrowser_launched: {launched}"

    def pane_step(self) -> str:
        if not self.trace:
            return "no step executed" if self.phase == "ended" else "no step has executed yet"
        current = self.trace[-1]
        lines = [f"now:  {_step_line(current)}"]
        earlier = self.trace[:-1][-(self.recent - 1):] if self.recent > 1 else []
        if earlier:
            lines.append("last:")
            first_index = len(self.trace) - len(earlier)
            for offset, entry in enumerate(earlier):
                lines.append(f"  {first_index + offset:>3}. {_step_line(entry)}")
        return "\n".join(lines)

    def pane_budgets(self, width: int = 20) -> str:
        return "\n".join(budget.text(width) for budget in self.budgets())

    def pane_answer(self) -> str:
        lines: list[str] = []
        if self.terminal is None:
            lines.append("answer: (running)")
        else:
            if self.answer is not None and self.answer.strip():
                shown = self.answer.strip()
                if len(shown) > _ANSWER_LIMIT:
                    shown = shown[: _ANSWER_LIMIT - 1] + "..."
                lines.append(f"answer: {shown}")
            else:
                lines.append("answer: (no answer)")
            if self.error:
                lines.append(f"error:  {self.error}")
            if self.grounding:
                backed = ", ".join(f"{host} ({chars:,} chars)" for host, chars in self.grounding)
                lines.append(f"backed by: {backed}")
            else:
                lines.append("backed by: no retrieved page")
            lines.append("terminal:")
            for key in ("status", "stop_reason", "run_status"):
                lines.append(f"  {key}: {self.terminal.get(key)}")
        return "\n".join(lines)

    def panes(self) -> dict[str, str]:
        return {
            "goal": self.pane_goal(),
            "rung": self.pane_rung(),
            "step": self.pane_step(),
            "budgets": self.pane_budgets(),
            "answer": self.pane_answer(),
        }

    def render_plain(self) -> str:
        panes = self.panes()
        return "\n".join(
            [
                "GOAL", panes["goal"], "",
                "SERVING", panes["rung"], "",
                "STEP", panes["step"], "",
                "BUDGETS", panes["budgets"], "",
                "ANSWER", panes["answer"],
            ]
        )


# --- the rendering shell (optional `rich`) ------------------------------------------

_HINT = (
    "hydra run: the live panel needs `rich` (pip install \"hydra-aci[tui]\"); "
    "printing JSON instead."
)


def _stdout_is_tty() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except Exception:  # noqa: BLE001 - a closed or odd stdout is "not a tty"
        return False


def _import_rich():
    """The four names the shell uses; raises ImportError when `rich` is absent."""
    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel

    return Console, Group, Live, Panel


def _make_console():
    Console, _group, _live, _panel = _import_rich()
    return Console()


def panel_wanted(args: Any) -> bool:
    """Only when a person is looking: a TTY, no ``--json``, and `rich` importable.

    When `rich` is the only thing missing, says so ONCE on stderr -- stdout stays
    the JSON a script can parse.
    """
    if getattr(args, "json", False) or not _stdout_is_tty():
        return False
    try:
        _import_rich()
    except ImportError:
        print(_HINT, file=sys.stderr)
        return False
    return True


class _Panels:
    """A live renderable: re-reads the view on every refresh, so the wall bar moves."""

    def __init__(self, view: RunView, group: Any, panel: Any) -> None:
        self._view = view
        self._group = group
        self._panel = panel

    def __rich__(self) -> Any:
        # `Text` and not the bare string: rich reads `[static]` and `[##....]`
        # as MARKUP tags and silently deletes them -- measured, the rung marker
        # and two of the three budget bars vanished from the first render.
        from rich.text import Text

        panes = self._view.panes()

        def pane(name: str, title: str) -> Any:
            return self._panel(Text(panes[name]), title=title, title_align="left")

        return self._group(
            pane("goal", "goal"),
            pane("rung", "serving (ladder rung)"),
            pane("step", "step"),
            pane("budgets", "budgets"),
            pane("answer", "answer"),
        )


def _redacted(value: Any) -> Any:
    from ..structured_logging import redact_secrets

    return redact_secrets(value)


async def run_with_panel(
    sdk: Any, goal: str, target: str | None, **run_kwargs: Any
) -> tuple[Any, RunView]:
    """Run ``sdk.run(goal, target, **run_kwargs)`` under the live panel.

    Subscribes to the orchestrator's agent-loop events for exactly the run's
    duration and feeds them, redacted, to a `RunView`; the final result is
    applied to the same view so the last frame on screen is the honest terminal.
    Returns ``(result, view)`` -- the result untouched, for `_resolve_pending`.
    """
    _console_cls, group, live_cls, panel = _import_rich()
    console = _make_console()
    view = RunView(
        goal,
        target,
        max_steps=run_kwargs.get("max_steps"),
        wall_budget_s=run_kwargs.get("wall_budget_seconds"),
    )

    def observer(event: Mapping[str, Any]) -> None:
        if not isinstance(event, Mapping):
            return
        safe = dict(event)
        # A typed step's args can carry what was typed. Redact before showing.
        safe["trace"] = _redacted(list(event.get("trace") or []))
        safe["last_result"] = _redacted(event.get("last_result"))
        view.apply_event(safe)

    # Narrowed once and held: an SDK without an orchestrator (or one that cannot take
    # an observer) leaves this None, and the panel still renders from the final result.
    orchestrator = getattr(sdk, "orchestrator", None)
    if orchestrator is None or not hasattr(orchestrator, "add_run_observer"):
        orchestrator = None
    if orchestrator is not None:
        orchestrator.add_run_observer(observer)
    try:
        with live_cls(_Panels(view, group, panel), console=console, refresh_per_second=4):
            result = await sdk.run(goal, target, **run_kwargs)
            if isinstance(result, Mapping):
                view.apply_result(_redacted(result))
    finally:
        if orchestrator is not None:
            orchestrator.remove_run_observer(observer)
    return result, view


def print_final(view: RunView, result: Any) -> None:
    """Re-render the panel once for a result that changed after the live run ended
    (a human-approved resume)."""
    _console_cls, group, live_cls, panel = _import_rich()
    if isinstance(result, Mapping):
        view.apply_result(_redacted(result))
    _make_console().print(_Panels(view, group, panel))
