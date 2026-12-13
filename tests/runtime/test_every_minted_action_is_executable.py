"""A tool that exists right up until it is used.

MEASURED (SW-DATA41): ``download_file`` is minted by Head 2's AXTree compiler
(``head2_compiler.py``'s ``_h2_link_tool``), accepted into a ``BrowserBinding``
by ``runtime/bindings.py``'s ``_BROWSER_ACTIONS`` -- so it compiles into a real,
offered, choosable tool -- and then::

    {'success': False, 'error': 'Unknown action: download_file'}

``ActionExecutor.execute`` had no branch for it. The driver had already spent a
turn choosing it before anything could tell it the tool was not real.

This is the SECOND time this class has bitten (the first was a missing
``_BROWSER_ACTIONS`` entry), so the second test here is the CLASS guard rather
than a per-action regression: every action name the system can mint into a
callable tool must have a dispatch branch in ``ActionExecutor.execute``. It
reads the dispatch chain from the AST, so it cannot be satisfied by a handler
that exists but is never routed to.
"""

from __future__ import annotations

import ast
import inspect
import pathlib
import types
from typing import Any, Dict, List, Set
from unittest.mock import AsyncMock, MagicMock

import pytest

from hydra_aci import action_executor as action_executor_module
from hydra_aci.action_executor import ActionExecutor
from hydra_aci.heads.head2_compiler import AXTreeCompiler
from hydra_aci.heads.head4_schema import _CONTROL_PRIMITIVE_TOOLS
from hydra_aci.runtime.bindings import _BROWSER_ACTIONS as BINDABLE_ACTIONS


def _dispatched_actions() -> Set[str]:
    """Every action literal ``ActionExecutor.execute`` actually branches on.

    Parsed from the source rather than imported from a table: the defect is
    precisely that a name can be present in every declaration table and still
    have no branch, so the branch itself is the only trustworthy evidence.
    """
    source = pathlib.Path(
        inspect.getsourcefile(action_executor_module) or ""
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)
    execute = next(
        node
        for class_node in ast.walk(tree)
        if isinstance(class_node, ast.ClassDef) and class_node.name == "ActionExecutor"
        for node in class_node.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "execute"
    )
    found: Set[str] = set()
    for node in ast.walk(execute):
        if not isinstance(node, ast.Compare):
            continue
        if not (isinstance(node.left, ast.Name) and node.left.id == "action"):
            continue
        for operator, comparator in zip(node.ops, node.comparators):
            if not isinstance(operator, (ast.Eq, ast.In)):
                continue
            for constant in ast.walk(comparator):
                if isinstance(constant, ast.Constant) and isinstance(
                    constant.value, str
                ):
                    found.add(constant.value)
    return found


def _mintable_actions() -> Set[str]:
    """Every action name that can become a tool the driver is allowed to pick."""
    minted: Set[str] = set(BINDABLE_ACTIONS)
    minted.update(
        str((tool.get("meta") or {}).get("action") or "")
        for tool in _CONTROL_PRIMITIVE_TOOLS
    )
    compiled = AXTreeCompiler().compile_capabilities(
        {
            "simplified": {
                "role": "RootWebArea",
                "name": "Reports",
                "children": [
                    {
                        "role": "form",
                        "name": "search",
                        "children": [
                            {"role": "textbox", "name": "Query"},
                            {"role": "button", "name": "Submit"},
                        ],
                    },
                    {
                        "role": "link",
                        "name": "Download report",
                        "url": "https://example.com/files/report.pdf",
                    },
                    {
                        "role": "link",
                        "name": "About us",
                        "url": "https://example.com/about",
                    },
                ],
            }
        },
        namespace="example.com",
    )
    minted.update(
        str((capability.get("meta") or {}).get("action") or "")
        for capability in compiled
    )
    minted.discard("")
    return minted


@pytest.mark.asyncio
async def test_download_file_is_not_an_unknown_action() -> None:
    """The measured symptom: the compiler mints it, the executor rejects it."""
    executor = ActionExecutor(MagicMock())
    result = await executor.execute(
        None,
        {
            "action": "download_file",
            "name": "download_report",
            "target_name": "Download report",
            "role": "link",
            "source_head": "H2",
            "source_type": "download",
            "side_effect_class": "read",
        },
        {},
        "session-download",
    )

    assert result.get("error") != "Unknown action: download_file"
    # It is a browser action, so with no page it must say so -- the same
    # honest refusal every other browser action gives, not a phantom tool.
    assert "requires an active page" in str(result.get("error"))


def test_every_mintable_action_has_an_executor_branch() -> None:
    """The class guard: nothing may be offerable without being executable."""
    unreachable = sorted(_mintable_actions() - _dispatched_actions())

    assert not unreachable, (
        "these actions compile into callable tools but ActionExecutor.execute "
        f"has no branch for them: {unreachable}. Either wire the action end to "
        "end or stop minting it."
    )


def test_download_file_is_declared_a_browser_action_by_the_executor() -> None:
    """Being dispatched is not enough: the page guard, the H7 checkpoint and
    the download-evidence attach all key off the executor's own set."""
    assert "download_file" in action_executor_module._BROWSER_ACTIONS


def test_h2_mints_a_download_capability_that_carries_its_own_target() -> None:
    """The producer named in the defect report must emit something RUNNABLE.

    ``target_name`` used to be dropped by the canonical-IR projection
    (``capabilities._redaction_safe_meta``), so the compiled download capability
    reached the executor with nothing to resolve -- the same "exists right up
    until it is used" failure one seam further on.
    """
    compiled = AXTreeCompiler().compile_capabilities(
        {
            "simplified": {
                "role": "RootWebArea",
                "name": "Reports",
                "children": [
                    {
                        "role": "link",
                        "name": "Download report",
                        "url": "https://example.com/files/report.pdf",
                    }
                ],
            }
        },
        namespace="example.com",
    )
    download = next(cap for cap in compiled if cap["source_type"] == "download")
    meta = download["meta"]

    assert meta["action"] == "download_file"
    assert meta["target_name"] == "Download report"
    # ...and the redacted href handle, so a capability that kept no plaintext
    # URL can still name its own link exactly.
    assert meta["identity"]["path"] == "/files/report.pdf"
    assert meta["identity"]["url_hash"]


# --------------------------------------------------------------------------
# Success is the FILE ARRIVING, not the click dispatching. Each test below is
# a way the action could have reported success over a file that never came.
# --------------------------------------------------------------------------


class _Transfer:
    """Minimal stand-in for FileTransferManager's executor-facing surface."""

    def __init__(self, records: List[Dict[str, Any]], on_click: Any = None) -> None:
        self._records = records
        self._on_click = on_click

    async def install(self, page: Any) -> None:
        return None

    def artifacts(self) -> Dict[str, List[Dict[str, Any]]]:
        return {"browser_downloads": [dict(item) for item in self._records]}

    async def drain(self, timeout: float) -> None:
        return None


def _executor_with(session: Dict[str, Any]) -> ActionExecutor:
    sdk = types.SimpleNamespace(
        kernel=types.SimpleNamespace(sessions={"s": session}),
        config=types.SimpleNamespace(
            click_delay=0.0, download_action_drain_timeout_seconds=1.0
        ),
    )
    return ActionExecutor(sdk)


def _page() -> Any:
    page = MagicMock()
    page.url = "https://example.com/reports"
    page.evaluate = AsyncMock(return_value=[])
    return page


@pytest.mark.asyncio
async def test_download_file_refuses_when_the_run_has_no_download_sink() -> None:
    """With no sink the file is discarded, so clicking and reporting success
    would be a claim over nothing."""
    executor = _executor_with({"camouflage": MagicMock()})

    result = await executor.execute(
        _page(),
        {"action": "download_file", "name": "download_report", "target_name": "Report"},
        {},
        "s",
    )

    assert result["success"] is False
    assert "no download directory" in result["error"]


@pytest.mark.asyncio
async def test_download_file_fails_when_the_click_starts_no_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A link that renders a page is not a download."""
    executor = _executor_with(
        {"camouflage": MagicMock(), "file_transfer": _Transfer([])}
    )
    monkeypatch.setattr(
        ActionExecutor, "_DOWNLOAD_START_DEADLINE_SECONDS", 0.05, raising=False
    )
    monkeypatch.setattr(
        ActionExecutor,
        "_click",
        AsyncMock(return_value={"success": True, "details": "Clicked 'Report'"}),
    )

    result = await executor.execute(
        _page(),
        {"action": "download_file", "name": "download_report", "target_name": "Report"},
        {},
        "s",
    )

    assert result["success"] is False
    assert "started no download" in result["error"]


@pytest.mark.asyncio
async def test_download_file_never_reports_an_earlier_steps_file_as_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The silent-wrongness half: a step that downloaded nothing must not
    inherit a completed file some earlier step produced."""
    earlier = tmp_path / "already-downloaded.pdf"
    earlier.write_bytes(b"%PDF-1.7\nreal enough")
    stale = {
        "browser_download": True,
        "completed": True,
        "path": str(earlier),
        "suggested_filename": earlier.name,
    }
    executor = _executor_with(
        {"camouflage": MagicMock(), "file_transfer": _Transfer([stale])}
    )
    monkeypatch.setattr(
        ActionExecutor, "_DOWNLOAD_START_DEADLINE_SECONDS", 0.05, raising=False
    )
    monkeypatch.setattr(
        ActionExecutor,
        "_click",
        AsyncMock(return_value={"success": True, "details": "Clicked 'Report'"}),
    )

    result = await executor.execute(
        _page(),
        {"action": "download_file", "name": "download_report", "target_name": "Report"},
        {},
        "s",
    )

    assert result["success"] is False
    assert "browser_downloads" not in result
    assert str(earlier) not in str(result)


@pytest.mark.asyncio
async def test_download_file_fails_when_the_transfer_starts_but_never_lands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A begun-but-unfinished transfer leaves nothing to read, so it is a
    failed action -- not a success with no file behind it."""
    records: List[Dict[str, Any]] = []
    transfer = _Transfer(records)

    async def _click_that_starts_a_download(self, page, meta, session_id=""):
        records.append(
            {
                "browser_download": True,
                "completed": False,  # save timed out / was cancelled
                "path": None,
                "suggested_filename": "report.pdf",
            }
        )
        return {"success": True, "details": "Clicked 'Report'"}

    monkeypatch.setattr(ActionExecutor, "_click", _click_that_starts_a_download)
    executor = _executor_with({"camouflage": MagicMock(), "file_transfer": transfer})

    result = await executor.execute(
        _page(),
        {"action": "download_file", "name": "download_report", "target_name": "Report"},
        {},
        "s",
    )

    assert result["success"] is False
    assert "never finished" in result["error"]


@pytest.mark.asyncio
async def test_a_redacted_download_capability_can_still_name_its_own_link() -> None:
    """H2 deliberately keeps no plaintext URL -- only ``identity.url_hash``.

    The href is the only unambiguous handle on WHICH file to fetch (a page can
    offer six links all reading "Download"), so the hash has to be usable. The
    AXTree may have recorded the RELATIVE attribute while the DOM reports the
    resolved absolute one, which is why both forms are compared.
    """
    import hashlib

    relative = "/files/report.pdf"
    calls: List[Any] = []

    async def evaluate(script: Any, *args: Any) -> Any:
        calls.append(args)
        if "getAttribute" in str(script):
            return [
                ["https://example.com/other.pdf", "/other.pdf"],
                ["https://example.com/files/report.pdf", relative],
            ]
        return True

    page = MagicMock()
    page.evaluate = evaluate
    executor = ActionExecutor(MagicMock())

    selector = await executor._download_link_selector(
        page,
        url_hash=hashlib.sha256(relative.encode("utf-8")).hexdigest(),
    )

    assert selector == '[data-hydra-download="1"]'
    # ...and it stamped the SECOND anchor, not the first one it saw.
    assert calls[-1] == (1,)
