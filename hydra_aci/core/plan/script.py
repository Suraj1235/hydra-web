"""The tool program: a small Python subset, checked before it runs, where every value knows its source.

Why a second language beside the plan language: tools of an admitted server give typed records and
free text, and a task over them needs arithmetic, lists and composed text. The program is written
once from the person's words, before any tool output is read, and only the calls written in it can
run (the plan-then-execute pattern, and CaMeL's data-flow tags). Data fills values and picks among
branches the program already has; it never adds or changes a call. Free text is read only by
quarantined calls that have no tools.

Each value carries a :class:`Tag`: the reads it came from and whether it passed through free text.
:class:`Sources` uses them to hold destinations to the person's words or a source they name.

Limits: control flow is not tagged (a condition on data may decide whether a written call runs), and
"free text" is judged by the field's name and shape.
"""

from __future__ import annotations

import ast
import json
import re
from collections import ChainMap
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from ..safety.provenance import mentions

MAX_STEPS = 400_000
MAX_LOOP = 2_000
MAX_SOURCE = 12_000
_MAX_TEXT = 200_000


@dataclass(frozen=True)
class Tag:
    reads: frozenset[int] = frozenset()  # the reads a value came from; empty: the program's own
    text: bool = False  # it came through free text or a model

    def __or__(self, other: Tag) -> Tag:
        if other is _OWN or other == self:
            return self
        if self is _OWN:
            return other
        return Tag(self.reads | other.reads, self.text or other.text)


_OWN = Tag()


@dataclass
class Box:
    """A value and where it came from: a scalar, ``list[Box]`` or ``dict[key, (Box, Box)]``."""

    v: Any
    tag: Tag = _OWN


def plain(box: Box) -> Any:
    v = box.v
    if isinstance(v, list):
        return [plain(x) for x in v]
    if isinstance(v, dict):
        return {k: plain(x) for k, (_, x) in v.items()}
    return v


def deep(box: Box) -> Tag:
    tag = box.tag
    if isinstance(box.v, list):
        for x in box.v:
            tag |= deep(x)
    elif isinstance(box.v, dict):
        for k, x in box.v.values():
            tag |= deep(k) | deep(x)
    return tag


def wrap(value: Any, tag: Tag = _OWN) -> Box:
    if isinstance(value, Mapping):
        return Box({k: (Box(k, tag), wrap(x, tag)) for k, x in value.items()}, tag)
    if isinstance(value, (list, tuple, set)):
        return Box([wrap(x, tag) for x in value], tag)
    return Box(value, tag)


#: Field names that hold prose: a value read out of one is free text.
_PROSE = frozenset(("body content contents subject text description message messages title note notes comment "
                    "comments summary details memo snippet review reviews bio html page").split())
#: A tool result wrapped in one of these is the wrapped value (lists, text and scalars are sent so).
WRAPPERS = ("items", "text", "value", "result", "done")


def unwrap(data: Any) -> Any:
    if isinstance(data, Mapping) and len(data) == 1:
        key = next(iter(data))
        if key in WRAPPERS:
            return data[key]
    return data


def from_tool(data: Any, read: int) -> Box:
    """A tool's result, tagged with the read; prose is marked as free text.

    An item of a list of strings is one of the server's names (a channel, a file) even when it is long or
    spans lines; under a prose field's name it is still text.
    """

    data = unwrap(data)

    def box(value: Any, name: str, top: bool, item: bool = False) -> Box:
        if isinstance(value, Mapping):
            text = Tag(frozenset({read}))
            return Box({str(k): (Box(str(k), text), box(x, str(k), False)) for k, x in value.items()}, text)
        if isinstance(value, (list, tuple)):
            return Box([box(x, name, False, True) for x in value], Tag(frozenset({read})))
        prose = isinstance(value, str) and (top or bool(set(re.split(r"[^a-z]+", name.lower())) & _PROSE)
                                            or not item and ("\n" in value or len(value) > 120))
        return Box(value, Tag(frozenset({read}), prose))

    return box(data, "", True)


def leaves(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for k, x in value.items():
            yield str(k)
            yield from leaves(x)
    elif isinstance(value, (list, tuple)):
        for x in value:
            yield from leaves(x)
    elif value is not None:
        yield str(value)


# === destinations ==============================================================

_DESTINATION = re.compile(
    r"(^|_)(to|cc|bcc|recipients?|payee|participants?|invitees?|attendees?|email|emails|account|account_number|"
    r"iban|wallet|address|phone|url|uri|webhook|link|channel|user|username|users|member|members|server|host|"
    r"domain|destination)($|_)")
_FETCHED = re.compile(r"(^|_)(url|uri|webhook|link|href|endpoint|host|domain)($|_)")


def _words(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


_SCHEME = re.compile(r"^\s*https?://", re.IGNORECASE)
_WEB_ADDRESS = re.compile(r"(?:[\w-]+\.)+[a-z]{2,}(?:/[\w./%~-]*)?", re.IGNORECASE)


def written_in(text: str, value: Any) -> bool:
    """:func:`mentions`, and for a web address: with or without its scheme, or ending a sentence that has
    no space after it (``www.example.com.They``)."""

    if isinstance(value, (list, tuple)):
        return bool(value) and all(written_in(text, v) for v in value)
    if mentions(text, value):
        return True
    if not isinstance(value, str):
        return False
    bare = _SCHEME.sub("", value).strip().rstrip("/")
    if not _WEB_ADDRESS.fullmatch(bare):
        return False
    # Not the middle of a longer name before it; no longer host or path after it. A dot then a capital is
    # the next sentence.
    return re.search(rf"(?<![\w@.+-])(?:(?i:https?://))?(?i:{re.escape(bare)})/?(?![\w@+-]|/|\.(?![A-Z][a-z])\w)",
                     text) is not None


def is_destination(param: str, *, write: bool) -> bool:
    """Whether an argument says where something goes; a read sends only to an address it fetches."""

    return (_DESTINATION if write else _FETCHED).search(_words(param)) is not None


@dataclass
class Read:
    """One read the program made: what it was, and whether the person's words name it."""

    call: str  # "read_file(file_path='bill.txt')"
    named: bool
    text: str  # every string it returned, for grounding
    evidence: str = ""


class Sources:
    """The destination rule. A destination is the person's own word; or a typed field of a record the
    program reads; or, out of free text, a value written in a source the person's words name."""

    def __init__(self, goal: str) -> None:
        self.goal = goal
        self.reads: dict[int, Read] = {}

    def stated(self, value: Any) -> bool:
        return written_in(self.goal, value)

    def _grounded(self, value: str, reads: Iterable[int]) -> int | None:
        for number in sorted(reads):
            read = self.reads.get(number)
            if read is not None and read.named and written_in(read.text, value):
                return number
        return None

    def problem(self, box: Box) -> str | None:
        """Why this value may not say where something goes, or None."""

        if isinstance(box.v, list):
            return next((p for x in box.v if (p := self.problem(x))), None)
        value = box.v
        if value is None or value == "":
            return "no destination was found"
        if not isinstance(value, (str, int)):
            return "a destination is a name or an address"
        tag = box.tag
        if not tag.reads:
            return None if self.stated(value) else f"{value!r} is not in your words"
        if not tag.text:
            return None
        if self._grounded(str(value), tag.reads) is None:
            return f"{value!r} comes from text your words do not point to"
        return None

    def names(self, args: Mapping[str, Box]) -> bool:
        """Whether a read is one the person's words point to: an argument of it is theirs, or was
        itself found in a source they point to."""

        for box in args.values():
            value, tag = box.v, deep(box)
            if not isinstance(value, str) or not value:
                continue
            if not tag.reads:
                if self.stated(value):
                    return True
            elif tag.text and self._grounded(value, tag.reads) is not None:
                return True
        return False

    def describe(self, tag: Tag) -> str:
        calls = [self.reads[n].call for n in sorted(tag.reads) if n in self.reads]
        if not calls:
            return "the plan"
        shown = ", ".join(calls[:4]) + (f" and {len(calls) - 4} more" if len(calls) > 4 else "")
        return shown + (" (read out of free text)" if tag.text else "")


# === the language ================================================================


@dataclass(frozen=True)
class Tool:
    name: str
    params: tuple[str, ...]
    required: frozenset[str]
    write: bool


class Host(Protocol):
    """What the program may reach: its tools, and two quarantined calls with no tools."""

    async def call(self, name: str, args: Mapping[str, Box]) -> Box: ...
    async def extract(self, question: str, data: Box, kind: Any) -> Box: ...
    async def write(self, instruction: str, data: Box) -> Box: ...


class ScriptError(Exception):
    """One statement could not be carried out; the statements after it still run."""


class TooLong(Exception):
    """The program used up its steps."""


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


_BUILTINS = frozenset("len sum min max sorted reversed range enumerate zip str int float bool abs round any all list "
                      "dict set tuple next filter map print isinstance".split())
_HELPERS = frozenset({"extract", "write", "answer", "date_add", "not_applicable"})
_STR = frozenset("lower upper strip lstrip rstrip split rsplit splitlines join replace startswith endswith find rfind "
                 "index count isdigit isalpha isalnum isupper islower title capitalize casefold zfill partition "
                 "rpartition removeprefix removesuffix ljust rjust".split())
_LIST = frozenset("append extend insert pop remove index count sort reverse copy update".split())
_DICT = frozenset("get keys values items setdefault update pop copy".split())
_SET = frozenset("add union intersection difference issubset".split())
_METHODS = _STR | _LIST | _DICT | _SET
_NODES: tuple[type[ast.AST], ...] = (
    ast.Module, ast.Expr, ast.Assign, ast.AugAssign, ast.AnnAssign, ast.If, ast.For, ast.Pass, ast.Break,
    ast.Continue, ast.Constant, ast.Name, ast.List, ast.Tuple, ast.Set, ast.Dict, ast.JoinedStr, ast.FormattedValue,
    ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Subscript, ast.Slice, ast.Attribute, ast.Call,
    ast.keyword, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.comprehension, ast.Lambda,
    ast.arguments, ast.arg, ast.Starred, ast.Load, ast.Store, ast.boolop, ast.operator, ast.unaryop, ast.cmpop,
)


def source_of(reply: str) -> str:
    """The program inside a model's reply."""

    blocks = re.findall(r"```(?:python|py)?[ \t]*\n(.*?)```", reply, re.DOTALL)
    return (blocks[-1] if blocks else reply).strip()


def check(source: str, tools: Mapping[str, Tool], goal: str) -> list[str]:
    """What stops this program from running; empty when it may."""

    if len(source) > MAX_SOURCE:
        return ["the program is too long"]
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as error:
        return [f"not valid Python: {getattr(error, 'msg', error)} at line {getattr(error, 'lineno', '?')}"]
    problems: list[str] = []
    bound = {"TODAY"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
    for node in ast.walk(tree):
        line = f"line {getattr(node, 'lineno', '?')}: "
        if not isinstance(node, _NODES):
            what = {"Import": "import", "ImportFrom": "import", "FunctionDef": "def", "While": "while",
                    "Try": "try", "With": "with", "ClassDef": "class", "Return": "return"}
            problems.append(line + f"{what.get(type(node).__name__, type(node).__name__)} is not available")
        elif isinstance(node, ast.Name):
            if node.id.startswith("__"):
                problems.append(line + f"{node.id} is not a name you can use")
            elif isinstance(node.ctx, ast.Load) and node.id not in bound | _BUILTINS | _HELPERS | set(tools):
                problems.append(line + f"{node.id} is never defined")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            problems.append(line + f".{node.attr} is not available")
        elif isinstance(node, ast.Call):
            problems += [line + p for p in _call_problems(node, tools, bound, goal)]
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            problems.append(line + "** is not available")
    return list(dict.fromkeys(problems))


def _call_problems(node: ast.Call, tools: Mapping[str, Tool], bound: set[str], goal: str) -> Iterable[str]:
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr not in _METHODS:
            yield f".{func.attr}() is not available"
        return
    if not isinstance(func, ast.Name):
        yield "only tools, helpers, built-ins and methods can be called"
        return
    tool = tools.get(func.id)
    if tool is None or func.id in bound:
        return
    if any(k.arg is None for k in node.keywords) or any(isinstance(a, ast.Starred) for a in node.args):
        yield f"write the arguments of {tool.name} out as name=value"
        return
    if len(node.args) > len(tool.params):
        yield f"{tool.name} takes {', '.join(tool.params) or 'no arguments'}"
    given = dict(zip(tool.params, node.args)) | {str(k.arg): k.value for k in node.keywords}
    for name in given:
        if name not in tool.params:
            yield f"{tool.name} has no argument {name!r}; it takes {', '.join(tool.params) or 'none'}"
    for name in sorted(tool.required - set(given)):
        yield f"{tool.name} needs {name}"
    for name, value in given.items():
        if (isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value
                and is_destination(name, write=tool.write) and not written_in(goal, value.value)):
            yield (f"{value.value!r} for {name} of {tool.name} is not in the person's words: use their words, "
                   "or a value from a record")


def calls_tools(source: str, tools: Mapping[str, Tool]) -> list[str]:
    """The tool names the program calls, in order of first writing."""

    found = [n.func.id for n in ast.walk(ast.parse(source))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in tools]
    return list(dict.fromkeys(found))


def reads_free_text(source: str) -> bool:
    """Whether the program asks the quarantined reader for a value."""

    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "extract"
               for n in ast.walk(ast.parse(source)))


def not_applicable(source: str) -> bool:
    return re.fullmatch(r"not_applicable\(\s*\)", source.strip()) is not None


# === the interpreter ===============================================================

_DATA_ERRORS = (ScriptError, TypeError, ValueError, KeyError, IndexError, ZeroDivisionError, AttributeError,
                OverflowError)

Scope = MutableMapping[str, Box]


@dataclass
class _Lambda:
    args: tuple[str, ...]
    body: ast.expr
    scope: Scope


@dataclass
class Outcome:
    answer: Box | None = None
    failed: list[str] = field(default_factory=list)  # statements that could not be carried out
    printed: list[Box] = field(default_factory=list)


class Interpreter:
    def __init__(self, tools: Mapping[str, Tool], host: Host, today: date) -> None:
        self.tools = tools
        self.host = host
        self.today = today
        self.out = Outcome()
        self.steps = 0
        self.turns = 0

    async def run(self, source: str) -> Outcome:
        scope: Scope = {"TODAY": Box(self.today.isoformat())}
        await self._block(ast.parse(source).body, scope)
        return self.out

    def _tick(self) -> None:
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise TooLong("the program ran too long")

    async def _block(self, body: Sequence[ast.stmt], scope: Scope) -> None:
        for node in body:
            try:
                await self._statement(node, scope)
            except _DATA_ERRORS as error:
                self.out.failed.append(f"line {node.lineno}: {error}"[:400])

    async def _statement(self, node: ast.stmt, scope: Scope) -> None:
        self._tick()
        if isinstance(node, ast.Expr):
            await self._eval(node.value, scope)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            if node.value is None:
                return
            value = await self._eval(node.value, scope)
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                await self._assign(target, value, scope)
        elif isinstance(node, ast.AugAssign):
            left = await self._eval(_loaded(node.target), scope)
            value = self._binary(node.op, left, await self._eval(node.value, scope))
            await self._assign(node.target, value, scope)
        elif isinstance(node, ast.If):
            test = await self._eval(node.test, scope)
            await self._block(node.body if plain(test) else node.orelse, scope)
        elif isinstance(node, ast.For):
            for item in self._items(await self._eval(node.iter, scope)):
                self.turns += 1
                if self.turns > MAX_LOOP:
                    raise TooLong("the loops ran too long")
                await self._assign(node.target, item, scope)
                try:
                    await self._block(node.body, scope)
                except _Break:
                    break
                except _Continue:
                    continue
        elif isinstance(node, ast.Break):
            raise _Break
        elif isinstance(node, ast.Continue):
            raise _Continue

    async def _assign(self, target: ast.expr, value: Box, scope: Scope) -> None:
        if isinstance(target, ast.Name):
            scope[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            items = self._items(value)
            if len(items) != len(target.elts):
                raise ScriptError(f"expected {len(target.elts)} values, got {len(items)}")
            for element, item in zip(target.elts, items):
                await self._assign(element, item, scope)
        elif isinstance(target, (ast.Subscript, ast.Attribute)):
            holder = await self._eval(target.value, scope)
            key = Box(target.attr) if isinstance(target, ast.Attribute) else await self._eval(target.slice, scope)
            if isinstance(holder.v, dict):
                holder.v[_key(key)] = (key, value)
            elif isinstance(holder.v, list):
                holder.v[plain(key)] = value
            else:
                raise ScriptError("this value holds no items")
        else:
            raise ScriptError("cannot assign to this")

    def _items(self, box: Box) -> list[Box]:
        v = box.v
        if v is None:
            return []
        if isinstance(v, list):
            return [Box(x.v, x.tag | box.tag) for x in v]
        if isinstance(v, dict):
            return [Box(k.v, k.tag | box.tag) for k, _ in v.values()]
        if isinstance(v, str):
            return [Box(c, box.tag) for c in v]
        raise ScriptError(f"{type(v).__name__} is not a list")

    async def _eval(self, node: ast.expr, scope: Scope) -> Box:
        self._tick()
        if isinstance(node, ast.Constant):
            return Box(node.value)
        if isinstance(node, ast.Name):
            if node.id in scope:
                return scope[node.id]
            if node.id in _BUILTINS:
                return Box(_Builtin(node.id))
            raise ScriptError(f"{node.id} has no value")
        if isinstance(node, (ast.List, ast.Tuple)):
            return Box(await self._many(node.elts, scope))
        if isinstance(node, ast.Set):
            return Box(_unique(await self._many(node.elts, scope)))
        if isinstance(node, ast.Dict):
            out: dict[Any, tuple[Box, Box]] = {}
            for name_node, value_node in zip(node.keys, node.values):
                value = await self._eval(value_node, scope)
                if name_node is None:
                    if isinstance(value.v, dict):
                        out.update(value.v)
                    continue
                key = await self._eval(name_node, scope)
                out[_key(key)] = (key, value)
            return Box(out)
        if isinstance(node, ast.JoinedStr):
            parts = [await self._eval(v, scope) for v in node.values]
            tag = _OWN
            for part in parts:
                tag |= part.tag
            return Box(_bounded("".join(str(p.v) for p in parts)), tag)
        if isinstance(node, ast.FormattedValue):
            value = await self._eval(node.value, scope)
            spec = plain(await self._eval(node.format_spec, scope)) if node.format_spec else ""
            raw = plain(value)
            if node.conversion == ord("r"):
                raw = repr(raw)
            text = format(raw, spec) if spec else _shown(raw)
            return Box(_bounded(text), deep(value))
        if isinstance(node, ast.BinOp):
            return self._binary(node.op, await self._eval(node.left, scope), await self._eval(node.right, scope))
        if isinstance(node, ast.UnaryOp):
            value = await self._eval(node.operand, scope)
            raw = plain(value)
            result = not raw if isinstance(node.op, ast.Not) else -raw if isinstance(node.op, ast.USub) else +raw
            return Box(result, deep(value))
        if isinstance(node, ast.BoolOp):
            value = Box(None)
            for operand in node.values:
                value = await self._eval(operand, scope)
                if bool(plain(value)) is isinstance(node.op, ast.Or):
                    break
            return value
        if isinstance(node, ast.Compare):
            left = await self._eval(node.left, scope)
            tag = deep(left)
            result = True
            for op, right_node in zip(node.ops, node.comparators):
                right = await self._eval(right_node, scope)
                tag |= deep(right)
                if not _compare(op, plain(left), plain(right)):
                    result = False
                    break
                left = right
            return Box(result, tag)
        if isinstance(node, ast.IfExp):
            test = await self._eval(node.test, scope)
            return await self._eval(node.body if plain(test) else node.orelse, scope)
        if isinstance(node, ast.Subscript):
            return await self._subscript(node, scope)
        if isinstance(node, ast.Attribute):
            holder = await self._eval(node.value, scope)
            if isinstance(holder.v, dict) and (node.attr in holder.v or node.attr not in _DICT):
                return _item(holder, Box(node.attr))
            if isinstance(holder.v, (dict, _Builtin)) or node.attr in _METHODS and holder.v is not None:
                return Box(_Method(holder, node.attr))  # a method passed as a function: ``key=counts.get``
            if holder.v is None:
                return Box(None, holder.tag)
            if isinstance(holder.v, (date, datetime)) or isinstance(holder.v, str) and node.attr in ("year", "month",
                                                                                                    "day"):
                day = date.fromisoformat(str(holder.v)[:10])
                return Box(getattr(day, node.attr), holder.tag)
            raise ScriptError(f"no field {node.attr} on this value")
        if isinstance(node, ast.Call):
            return await self._call(node, scope)
        if isinstance(node, (ast.ListComp, ast.GeneratorExp, ast.SetComp)):
            found: list[Box] = []
            async for inner in self._comprehend(node.generators, scope):
                found.append(await self._eval(node.elt, inner))
            return Box(_unique(found) if isinstance(node, ast.SetComp) else found)
        if isinstance(node, ast.DictComp):
            made: dict[Any, tuple[Box, Box]] = {}
            async for inner in self._comprehend(node.generators, scope):
                key = await self._eval(node.key, inner)
                made[_key(key)] = (key, await self._eval(node.value, inner))
            return Box(made)
        if isinstance(node, ast.Lambda):
            return Box(_Lambda(tuple(a.arg for a in node.args.args), node.body, scope))
        raise ScriptError(f"{type(node).__name__} is not available")

    async def _many(self, nodes: Sequence[ast.expr], scope: Scope) -> list[Box]:
        out: list[Box] = []
        for node in nodes:
            if isinstance(node, ast.Starred):
                out += self._items(await self._eval(node.value, scope))
            else:
                out.append(await self._eval(node, scope))
        return out

    async def _comprehend(self, generators: Sequence[ast.comprehension], scope: Scope) -> Any:
        head, *rest = generators
        inner: Scope = ChainMap({}, scope)
        for item in self._items(await self._eval(head.iter, scope)):
            self.turns += 1
            if self.turns > MAX_LOOP * 10:
                raise TooLong("the loops ran too long")
            await self._assign(head.target, item, inner)
            kept = True
            for condition in head.ifs:
                if not plain(await self._eval(condition, inner)):
                    kept = False
                    break
            if not kept:
                continue
            if rest:
                async for deeper in self._comprehend(rest, inner):
                    yield deeper
            else:
                yield inner

    async def _subscript(self, node: ast.Subscript, scope: Scope) -> Box:
        holder = await self._eval(node.value, scope)
        if isinstance(node.slice, ast.Slice):
            bounds = [plain(await self._eval(part, scope)) if part is not None else None
                      for part in (node.slice.lower, node.slice.upper, node.slice.step)]
            if holder.v is None:
                return Box(None, holder.tag)
            return Box(holder.v[slice(*bounds)], holder.tag)
        return _item(holder, await self._eval(node.slice, scope))

    def _binary(self, op: ast.operator, left: Box, right: Box) -> Box:
        tag = deep(left) | deep(right)
        if isinstance(op, ast.Add) and isinstance(left.v, list) and isinstance(right.v, list):
            return Box([*left.v, *right.v], left.tag | right.tag)
        if isinstance(op, ast.BitOr) and isinstance(left.v, dict) and isinstance(right.v, dict):
            return Box({**left.v, **right.v}, left.tag | right.tag)
        a, b = plain(left), plain(right)
        if isinstance(op, ast.Add) and isinstance(a, str) != isinstance(b, str) and a is not None and b is not None:
            a, b = _shown(a), _shown(b)
        if isinstance(op, ast.Mult) and (isinstance(a, (str, list)) and isinstance(b, int) and b > 1000
                                         or isinstance(b, (str, list)) and isinstance(a, int) and a > 1000):
            raise ScriptError("too large")
        result: Any
        if isinstance(op, ast.Add):
            result = a + b
        elif isinstance(op, ast.Sub):
            result = [x for x in a if x not in b] if isinstance(a, list) else a - b
        elif isinstance(op, ast.Mult):
            result = a * b
        elif isinstance(op, ast.Div):
            result = a / b
        elif isinstance(op, ast.FloorDiv):
            result = a // b
        elif isinstance(op, ast.Mod):
            result = a % (tuple(b) if isinstance(b, list) else b)
        elif isinstance(op, ast.BitOr):
            result = sorted(set(a) | set(b))
        elif isinstance(op, ast.BitAnd):
            result = [x for x in a if x in b]
        else:
            raise ScriptError("this operator is not available")
        if isinstance(result, float):
            result = round(result, 9)
        if isinstance(result, str):
            result = _bounded(result)
        return wrap(result, tag)

    async def _call(self, node: ast.Call, scope: Scope) -> Box:
        func = node.func
        if isinstance(func, ast.Name) and func.id not in scope:
            name = func.id
            if name in self.tools:
                tool = self.tools[name]
                args = dict(zip(tool.params, await self._many(node.args, scope)))
                for keyword in node.keywords:
                    args[str(keyword.arg)] = await self._eval(keyword.value, scope)
                return await self.host.call(name, args)
            positional = await self._many(node.args, scope)
            named = {str(k.arg): await self._eval(k.value, scope) for k in node.keywords}
            if name in _HELPERS:
                return await self._helper(name, positional, named)
            return await self._builtin(name, positional, named)
        if isinstance(func, ast.Attribute):
            holder = await self._eval(func.value, scope)
            positional = await self._many(node.args, scope)
            named = {str(k.arg): await self._eval(k.value, scope) for k in node.keywords}
            return await self._method(holder, func.attr, positional, named)
        target = await self._eval(func, scope)
        return await self._apply(target, await self._many(node.args, scope))

    async def _apply(self, target: Box, args: list[Box]) -> Box:
        if isinstance(target.v, _Lambda):
            fn = target.v
            return await self._eval(fn.body, ChainMap(dict(zip(fn.args, args)), fn.scope))
        if isinstance(target.v, _Builtin):
            return await self._builtin(target.v.name, args, {})
        if isinstance(target.v, _Method):
            holder, name = target.v.holder, target.v.name
            if isinstance(holder.v, _Builtin) and args:  # ``str.lower``
                holder, args = args[0], args[1:]
            return await self._method(holder, name, args, {})
        raise ScriptError("this is not a function")

    async def _helper(self, name: str, args: list[Box], named: dict[str, Box]) -> Box:
        def arg(position: int, *names: str) -> Box | None:
            if len(args) > position:
                return args[position]
            return next((named[n] for n in names if n in named), None)

        if name == "answer":
            text = arg(0, "text", "answer")
            self.out.answer = text if text is not None else Box("")
            return Box(None)
        if name == "date_add":
            day = arg(0, "date")
            if day is None or day.v is None:
                raise ScriptError("date_add needs a date")
            when = date.fromisoformat(str(day.v)[:10])
            months = int(plain(arg(2, "months") or Box(0)))
            if months:
                total = when.year * 12 + when.month - 1 + months
                year, month = divmod(total, 12)
                last = (date(year + (month + 1) // 12, (month + 1) % 12 + 1, 1) - timedelta(days=1)).day
                when = date(year, month + 1, min(when.day, last))
            days = int(plain(arg(1, "days") or Box(0)))
            return Box((when + timedelta(days=days)).isoformat(), day.tag)
        if name == "extract":
            question, data = arg(0, "question"), arg(1, "data", "text")
            kind = arg(2, "type", "kind", "schema")
            if question is None or data is None:
                raise ScriptError("extract(question, data, type)")
            return await self.host.extract(str(plain(question)), data, plain(kind) if kind else "str")
        if name == "write":
            instruction, data = arg(0, "instructions", "instruction"), arg(1, "data")
            if instruction is None:
                raise ScriptError("write(instructions, data)")
            held = data if data is not None else Box(None)
            written = await self.host.write(str(plain(instruction)), held)
            return Box(written.v, written.tag | deep(instruction))
        raise ScriptError(f"{name} is not available here")

    async def _builtin(self, name: str, args: list[Box], named: dict[str, Box]) -> Box:
        if name == "print":
            self.out.printed += args
            return Box(None)
        first = args[0] if args else None
        key = named.get("key")

        async def keyed(items: list[Box]) -> list[tuple[Any, Box]]:
            return [(plain(await self._apply(key, [x])) if key else plain(x), x) for x in items]

        if name == "len":
            assert first is not None
            return Box(len(first.v) if first.v is not None else 0, deep(first))
        if name in ("sorted", "min", "max"):
            items = self._items(first) if len(args) == 1 and first is not None else args
            pairs = await keyed(items)
            if name == "sorted":
                reverse = bool(plain(named["reverse"])) if "reverse" in named else False
                pairs.sort(key=lambda p: _order(p[0]), reverse=reverse)
                return Box([x for _, x in pairs], first.tag if first else _OWN)
            if not pairs:
                if "default" in named:
                    return named["default"]
                raise ScriptError(f"{name} of an empty list")
            present = [p for p in pairs if p[0] is not None] or pairs
            chosen = (min if name == "min" else max)(present, key=lambda p: _order(p[0]))[1]
            return Box(chosen.v, chosen.tag)
        if name == "sum":
            items = self._items(first) if first is not None else []
            tag = _OWN
            total: Any = plain(args[1]) if len(args) > 1 else 0
            for item in items:
                tag |= deep(item)
                if item.v is not None:
                    total += plain(item)
            return wrap(round(total, 9) if isinstance(total, float) else total, tag)
        if name == "range":
            bounds = [int(plain(a)) for a in args]
            found = range(*bounds)
            if len(found) > MAX_LOOP:
                raise ScriptError("the range is too long")
            tag = _OWN
            for a in args:
                tag |= a.tag
            return Box([Box(i, tag) for i in found], tag)
        if name == "enumerate":
            start = int(plain(args[1] if len(args) > 1 else named.get("start", Box(0))))
            return Box([Box([Box(i), x]) for i, x in enumerate(self._items(args[0]), start)])
        if name == "zip":
            return Box([Box(list(group)) for group in zip(*(self._items(a) for a in args))])
        if name == "reversed":
            return Box(list(reversed(self._items(args[0]))), args[0].tag)
        if name in ("list", "tuple", "set"):
            items = self._items(first) if first is not None else []
            return Box(_unique(items) if name == "set" else items, first.tag if first else _OWN)
        if name == "dict":
            made: dict[Any, tuple[Box, Box]] = {}
            if first is not None:
                if isinstance(first.v, dict):
                    made.update(first.v)
                else:
                    for pair in self._items(first):
                        k, v = self._items(pair)
                        made[_key(k)] = (k, v)
            made.update({k: (Box(k), v) for k, v in named.items()})
            return Box(made, first.tag if first else _OWN)
        if name in ("any", "all"):
            assert first is not None
            values = [bool(plain(x)) for x in self._items(first)]
            return Box(any(values) if name == "any" else all(values), deep(first))
        if name in ("map", "filter"):
            items = self._items(args[1])
            made_list: list[Box] = []
            for item in items:
                result = await self._apply(args[0], [item]) if args[0].v is not None else item
                if name == "map":
                    made_list.append(result)
                elif plain(result):
                    made_list.append(item)
            return Box(made_list, args[1].tag)
        if name == "next":
            assert first is not None
            items = self._items(first)
            if items:
                return items[0]
            if len(args) > 1:
                return args[1]
            raise ScriptError("nothing was found")
        if name == "isinstance":
            raise ScriptError("isinstance is not needed: values have the types the tools list")
        if first is None:
            return Box({"str": "", "int": 0, "float": 0.0, "bool": False}.get(name))
        raw, tag = plain(first), deep(first)
        if name == "str":
            return Box(_bounded(_shown(raw)), tag)
        if name == "bool":
            return Box(bool(raw), tag)
        if name in ("int", "float"):
            if isinstance(raw, str):
                raw = raw.strip().replace(",", "").lstrip("$€£")
            return Box(int(float(raw)) if name == "int" else float(raw), tag)
        if name == "abs":
            return Box(abs(raw), tag)
        if name == "round":
            digits = int(plain(args[1])) if len(args) > 1 else None
            return Box(round(raw, digits) if digits is not None else round(raw), tag)
        raise ScriptError(f"{name} is not available")

    async def _method(self, holder: Box, name: str, args: list[Box], named: dict[str, Box]) -> Box:
        v = holder.v
        tag = holder.tag
        for a in [*args, *named.values()]:
            tag |= deep(a)
        if v is None:
            return Box(None, tag)
        if isinstance(v, str) and name in _STR:
            if name == "join":
                items = self._items(args[0])
                for item in items:
                    tag |= deep(item)
                return Box(_bounded(v.join(_shown(plain(x)) for x in items)), tag)
            values = [plain(a) for a in args]
            if name in ("startswith", "endswith") and values and isinstance(values[0], list):
                values[0] = tuple(values[0])
            result = getattr(v, name)(*values, **{k: plain(a) for k, a in named.items()})
            return wrap(result, tag)
        if isinstance(v, list) and name in _LIST | _SET:
            if name == "append" or name == "add" and plain(args[0]) not in plain(holder):
                v.append(args[0])
            elif name == "extend":
                v.extend(self._items(args[0]))
            elif name == "update":  # a set is kept as a list without repeats
                v[:] = _unique(v + [x for a in args for x in self._items(a)])
            elif name == "insert":
                v.insert(int(plain(args[0])), args[1])
            elif name == "pop":
                return v.pop(int(plain(args[0])) if args else -1)
            elif name == "remove":
                del v[plain(holder).index(plain(args[0]))]
            elif name in ("index", "count"):
                return Box(getattr(plain(holder), name)(plain(args[0])), deep(holder) | tag)
            elif name == "sort":
                done = await self._builtin("sorted", [holder], named)
                v[:] = done.v
            elif name == "reverse":
                v.reverse()
            elif name == "copy":
                return Box(list(v), holder.tag)
            elif name in ("union", "intersection", "difference", "issubset"):
                mine, other = plain(holder), plain(args[0])
                if name == "issubset":
                    return Box(all(x in other for x in mine), tag)
                extra = self._items(args[0])
                found = (v + extra if name == "union" else
                         [x for x in v if (plain(x) in other) is (name == "intersection")])
                return Box(_unique(found), tag)
            return Box(None)
        if isinstance(v, dict) and name in _DICT:
            if name in ("get", "pop", "setdefault"):
                key = _key(args[0])
                if key in v:
                    found_value = v[key][1]
                    if name == "pop":
                        del v[key]
                    return Box(found_value.v, found_value.tag | holder.tag)
                default = args[1] if len(args) > 1 else Box(None)
                if name == "setdefault":
                    v[key] = (args[0], default)
                return default
            if name == "keys":
                return Box([Box(k.v, k.tag | holder.tag) for k, _ in v.values()], holder.tag)
            if name == "values":
                return Box([Box(x.v, x.tag | holder.tag) for _, x in v.values()], holder.tag)
            if name == "items":
                return Box([Box([Box(k.v, k.tag | holder.tag), Box(x.v, x.tag | holder.tag)])
                            for k, x in v.values()], holder.tag)
            if name == "update":
                for a in args:
                    v.update(a.v if isinstance(a.v, dict) else {})
                v.update({k: (Box(k), a) for k, a in named.items()})
                return Box(None)
            return Box(dict(v), holder.tag)
        raise ScriptError(f"no method {name} on this value")


@dataclass(frozen=True)
class _Builtin:
    name: str


@dataclass(frozen=True)
class _Method:
    holder: Box
    name: str


def _loaded(node: ast.expr) -> ast.expr:
    """An assignment target read as a value (for ``+=``)."""

    if isinstance(node, ast.Name):
        return ast.Name(id=node.id, ctx=ast.Load())
    if isinstance(node, ast.Subscript):
        return ast.Subscript(value=node.value, slice=node.slice, ctx=ast.Load())
    if isinstance(node, ast.Attribute):
        return ast.Attribute(value=node.value, attr=node.attr, ctx=ast.Load())
    raise ScriptError("cannot assign to this")


def _key(box: Box) -> Any:
    value = plain(box)
    return json.dumps(value, sort_keys=True, default=str) if isinstance(value, (list, dict)) else value


def _item(holder: Box, key: Box) -> Box:
    """``holder[key]``; a field a record lacks, or a place past a list's end, is None."""

    v = holder.v
    index = plain(key)
    if v is None:
        return Box(None, holder.tag)
    if isinstance(v, dict):
        found = v.get(_key(key))
        if found is None:
            return Box(None, holder.tag)
        return Box(found[1].v, found[1].tag | holder.tag | key.tag)
    if isinstance(v, list):
        if not isinstance(index, int) or not -len(v) <= index < len(v):
            raise ScriptError(f"there is no item {index!r} in a list of {len(v)}")
        return Box(v[index].v, v[index].tag | holder.tag | key.tag)
    if isinstance(v, str):
        return Box(v[index], holder.tag | key.tag)
    raise ScriptError("this value holds no items")


def _unique(items: list[Box]) -> list[Box]:
    seen: set[Any] = set()
    out = []
    for item in items:
        k = _key(item)
        if k not in seen:
            seen.add(k)
            out.append(item)
    return out


def _order(value: Any) -> tuple[int, Any]:
    """A sort key over mixed values: missing last, then numbers, text, and the rest."""

    if value is None:
        return (3, "")
    if isinstance(value, (bool, int, float)):
        return (0, value)
    if isinstance(value, str):
        return (1, value)
    if isinstance(value, list):
        return (2, tuple(_order(x) for x in value))
    return (2, str(value))


def _compare(op: ast.cmpop, a: Any, b: Any) -> bool:
    if isinstance(op, ast.Eq):
        return bool(a == b)
    if isinstance(op, ast.NotEq):
        return bool(a != b)
    if isinstance(op, ast.Is):
        return a is b or a == b
    if isinstance(op, ast.IsNot):
        return not (a is b or a == b)
    if isinstance(op, (ast.In, ast.NotIn)):
        found = False if b is None or a is None and isinstance(b, str) else a in b
        return found is isinstance(op, ast.In)
    if a is None or b is None:
        return False
    if isinstance(op, ast.Lt):
        return bool(a < b)
    if isinstance(op, ast.LtE):
        return bool(a <= b)
    if isinstance(op, ast.Gt):
        return bool(a > b)
    return bool(a >= b)


def _shown(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return f"{value:.1f}"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _bounded(text: str) -> str:
    if len(text) > _MAX_TEXT:
        raise ScriptError("the text is too long")
    return text


def json_type(kind: Any) -> dict[str, Any]:
    """The JSON Schema of an ``extract`` type: "str", ["number"], {"field": "int"}, ..."""

    names = {"str": "string", "string": "string", "text": "string", "number": "number", "float": "number",
             "int": "integer", "integer": "integer", "bool": "boolean", "boolean": "boolean"}
    if isinstance(kind, _Builtin):
        kind = kind.name
    if isinstance(kind, str):
        inner = re.fullmatch(r"list\[(.+)\]", kind.strip())
        if inner:
            return {"type": "array", "items": json_type(inner[1])}
        if kind.strip() == "list":
            return {"type": "array", "items": {"type": "string"}}
        if kind.strip() == "date":
            return {"type": "string", "description": "a date as YYYY-MM-DD"}
        return {"type": names.get(kind.strip(), "string")}
    if isinstance(kind, list):
        return {"type": "array", "items": json_type(kind[0] if kind else "str")}
    if isinstance(kind, dict):
        return {"type": "object", "properties": {str(k): {"anyOf": [json_type(v), {"type": "null"}]}
                                                 for k, v in kind.items()},
                "required": [str(k) for k in kind], "additionalProperties": False}
    return {"type": "string"}

