"""The plan language (§20.2) parsed into PlanOps by a small parser, never ``eval``.

Why: the model writes a short program that must be checkable before anything
runs, so the grammar has calls, observes, ``if``, bounded ``for``, pauses,
human steps, sub-nodes and ``done`` and nothing else. The parser accepts the
spellings small models actually write (``$r``, a missing ``call``, braces or
indentation) and refuses everything else with a message the model can act on.

Capability names become placeholder ids (:func:`name_id`) because ``CallOp``
only holds ids and the port's ``parse`` has no shortlist; the compiler swaps in
real ids.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from ..schema import (AnswerTemplate, CallOp, DoneOp, ElementDescriptor, ForEachOp, GoalRef, HumanOp, HumanStep, IfOp,
                      LiteralValue, ObserveKind, ObserveOp, PauseOp, PauseReason, PlanOp, PlanProgram, Predicate,
                      SecretRef, SubOp, VarRef, Verb, constants, template_refs)

SOURCE_MAX_CHARS = 2_000


class PlanSyntaxError(ValueError):
    def __init__(self, line: int, message: str) -> None:
        super().__init__(f"line {line}: {message}" if line else message)
        self.line = line


def name_id(name: str) -> str:
    """The placeholder id of a capability named in a plan, resolved by the compiler."""

    return "cap_" + hashlib.sha256(f"plan-name:{name}".encode()).hexdigest()[:32]


@dataclass(frozen=True)
class OpNote:
    """What the text said that the PlanOp cannot hold."""

    name: str | None = None  # the capability name written
    after: tuple[str, ...] = ()  # "<- r1": explicit data dependency
    unbounded: bool = False  # a for loop without max
    confirm: bool = False  # "pause confirm": the class comes from the next write
    bare: frozenset[str] = frozenset()  # arguments written as bare words
    message: str | None = None  # a pause question


@dataclass(frozen=True)
class ParsedPlan:
    program: PlanProgram
    notes: tuple[OpNote, ...]  # aligned with ``program.walk()``


_TOKEN = re.compile(r"""
 (?P<ws>[ \t\r]+)
|(?P<comment>(?:\#(?!\d)|//).*)
|(?P<string>"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|“[^”\n]*”)
|(?P<date>\d{4}-\d{2}-\d{2}(?![\w-])|\d{4}-(?:0[1-9]|1[0-2])(?![\w-]))
|(?P<time>\d{1,2}:\d{2}(?![\w:]))
|(?P<number>-?\d+(?:\.\d+)?(?![\w]))
|(?P<secret>(?:secret|vault|h6):[A-Za-z0-9_./-]+)
|(?P<op><-|==|!=|<=|>=|->|<|>)
|(?P<word>\$?[^\W\d][\w\-]*(?:\.[^\W\d][\w\-]*)*)
|(?P<punct>[()\[\]{},:=.$@%*/+|&!?;`~^-])
""", re.VERBOSE)


@dataclass(frozen=True)
class _Token:
    kind: str
    text: str

    def __str__(self) -> str:
        return self.text


@dataclass
class _Line:
    number: int
    indent: int
    tokens: list[_Token]

    def first(self) -> str:
        return self.tokens[0].text.lower() if self.tokens else ""

    def closes(self) -> bool:
        """A lone "end"/"endif"/"endfor" (not a variable that happens to be named so)."""

        return len(self.tokens) == 1 and self.first() in ("end", "endif", "endfor")


#: A line that starts a statement.
_STATEMENT = re.compile(r"^[ \t]*(?:[A-Za-z_]\w*[ \t]*=[ \t]*(?:call|observe|sub)\b|(?:call|observe|pause)[ \t]+[A-Za-z]|"
                        r"for[ \t]+\w+[ \t]+in\b|if[ \t].*:[ \t]*$|done\b(?=[ \t]*(?:answer=|$)))", re.M)


def _is_talk(text: str) -> bool:
    """Only sentences: each line has several words, ends like one, and holds no code."""

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return all(len(line.split()) >= 4 and line[-1] in ".!?:" and not set("=(){}") & set(line) for line in lines)


def _strip_wrapping(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    fenced = re.search(r"```[a-zA-Z0-9_-]*\n(.*?)(?:```|\Z)", text, flags=re.S)
    if fenced and fenced.group(1).strip():
        text = fenced.group(1)
    elif (start := _STATEMENT.search(text)) and (before := text[:start.start()]).strip() and _is_talk(before):
        text = text[start.start():]  # a sentence or two before the program, unfenced
    return text.replace("\ufeff", "")


def _lex(number: int, text: str) -> list[_Token]:
    tokens: list[_Token] = []
    position = 0
    while position < len(text):
        match = _TOKEN.match(text, position)
        if not match:
            raise PlanSyntaxError(number, f"unexpected character {text[position]!r}")
        position = match.end()
        kind = match.lastgroup or ""
        if kind not in ("ws", "comment"):
            tokens.append(_Token(kind, match.group()))
    return tokens


def _logical_lines(text: str) -> list[_Line]:
    lines: list[_Line] = []
    pending: _Line | None = None
    depth = 0
    for number, raw in enumerate(_strip_wrapping(text).split("\n"), 1):
        expanded = raw.expandtabs(4)
        stripped = expanded.strip()
        if not stripped or stripped.startswith(("#", "//")) and not re.match(r"#\d", stripped):
            continue
        tokens = _lex(number, stripped)
        if not tokens:
            continue
        if pending is None:
            pending = _Line(number, len(expanded) - len(expanded.lstrip(" ")), tokens)
        else:
            pending.tokens.extend(tokens)
        depth += sum(t.text in "([" for t in tokens if t.kind == "punct")
        depth -= sum(t.text in ")]" for t in tokens if t.kind == "punct")
        if depth > 0 or pending.tokens[-1].text in (",", "(", "="):
            continue
        depth = 0
        lines.append(pending)
        pending = None
    if pending is not None:
        lines.append(pending)
    return lines


def _unquote(token: str) -> str:
    body = token[1:-1]
    escapes = {"n": "\n", "t": "\t", '"': '"', "'": "'", "\\": "\\"}
    return re.sub(r"\\(.)", lambda m: escapes.get(m[1], "\\" + m[1]), body)


class _Cursor:
    def __init__(self, line: _Line) -> None:
        self.line = line
        self.tokens = line.tokens
        self.position = 0

    def peek(self, offset: int = 0) -> str:
        index = self.position + offset
        return self.tokens[index].text if index < len(self.tokens) else ""

    def peek_kind(self) -> str:
        return self.tokens[self.position].kind if self.position < len(self.tokens) else ""

    def next(self) -> _Token:
        if self.position >= len(self.tokens):
            raise PlanSyntaxError(self.line.number, "the statement ends too early")
        token = self.tokens[self.position]
        self.position += 1
        return token

    def accept(self, *texts: str) -> bool:
        if self.peek().lower() in texts:
            self.position += 1
            return True
        return False

    def expect(self, text: str) -> None:
        if not self.accept(text):
            raise PlanSyntaxError(self.line.number, f"expected {text!r} at {self.peek() or 'the end'!r}")

    def done(self) -> bool:
        return self.position >= len(self.tokens) or self.peek() == ";" and self.position == len(self.tokens) - 1

    def finish(self) -> None:
        if not self.done():
            raise PlanSyntaxError(self.line.number, f"unexpected {self.peek()!r}; one statement per line")


@dataclass
class _Parsed:
    op: PlanOp
    notes: list[OpNote] = field(default_factory=list)  # own note first, then children's (walk order)


_PAUSE_REASONS = {
    "clarification": PauseReason.CLARIFICATION, "needs_clarification": PauseReason.CLARIFICATION,
    "clarify": PauseReason.CLARIFICATION, "ask": PauseReason.CLARIFICATION,
    "financial": PauseReason.FINANCIAL, "destructive": PauseReason.DESTRUCTIVE, "send": PauseReason.SEND,
    "identity": PauseReason.IDENTITY, "secret": PauseReason.SECRET,
    "unvalidated_act": PauseReason.UNVALIDATED_ACT, "authentication": PauseReason.AUTHENTICATION,
    "human_check": PauseReason.HUMAN_CHECK,
}
_CONFIRM_WORDS = frozenset({"confirm", "confirm_write", "confirmation", "approve", "approval", "write"})
_COMPARE = {"==": "eq", "!=": "ne", "<": "lt", "<=": "le", ">": "gt", ">=": "ge", "contains": "contains"}
_STATEMENT_WORDS = "call, observe, if, else, for, pause, human, sub or done"


class _Parser:
    def __init__(self, lines: list[_Line]) -> None:
        self.lines = lines
        self.index = 0
        self.bound: set[str] = set()
        self.count = 0
        self.auto = 0

    # --- blocks --------------------------------------------------------------

    def program(self) -> list[_Parsed]:
        ops = self.block(indent=-1, depth=1, brace=False)
        while self.index < len(self.lines) and self.lines[self.index].closes():
            self.index += 1  # a closing "end" after an indented block
            ops += self.block(indent=-1, depth=1, brace=False)
        if self.index < len(self.lines):
            line = self.lines[self.index]
            raise PlanSyntaxError(line.number, f"unexpected {line.first()!r}")
        return ops

    def block(self, *, indent: int, depth: int, brace: bool) -> list[_Parsed]:
        if depth > constants.PLAN_MAX_NESTING:
            raise PlanSyntaxError(self.lines[self.index - 1].number, "blocks are nested too deeply")
        ops: list[_Parsed] = []
        first_indent: int | None = None
        while self.index < len(self.lines):
            line = self.lines[self.index]
            word = line.first()
            if word == "}":
                break
            if line.closes():
                break
            if not brace and line.indent <= indent:
                break
            if word in ("else", "otherwise", "elif"):
                break
            if first_indent is None:
                first_indent = line.indent
            elif not brace and indent >= 0 and line.indent < first_indent:
                break
            self.index += 1
            parsed = self.statement(line, depth)
            if parsed is not None:
                ops.append(parsed)
        return ops

    def body(self, header: _Line, cursor: _Cursor, depth: int) -> list[_Parsed]:
        """The block after an ``if``/``else``/``for`` header: inline, braced, indented or ``end``."""

        braced = False
        if cursor.accept(":"):
            braced = cursor.accept("{")
        elif cursor.accept("{"):
            braced = True
        else:
            cursor.accept("then")
        if not cursor.done():
            inline = self.statement(_Line(header.number, header.indent, cursor.tokens[cursor.position:]), depth)
            return [inline] if inline is not None else []
        if braced:
            ops = self.block(indent=header.indent, depth=depth + 1, brace=True)
            if self.index >= len(self.lines) or self.lines[self.index].first() != "}":
                raise PlanSyntaxError(header.number, "this block has no closing }")
            closing = self.lines[self.index]
            if len(closing.tokens) > 1:  # "} else {"
                self.lines[self.index] = _Line(closing.number, header.indent, closing.tokens[1:])
            else:
                self.index += 1
            return ops
        if self.index < len(self.lines) and self.lines[self.index].indent > header.indent:
            ops = self.block(indent=header.indent, depth=depth + 1, brace=False)
        elif any(ln.closes() for ln in self.lines[self.index:]):
            ops = self.block(indent=-1, depth=depth + 1, brace=True)
        else:
            raise PlanSyntaxError(header.number, "indent the statements that belong under this line")
        if self.index < len(self.lines) and self.lines[self.index].closes():
            self.index += 1
        return ops

    # --- statements ----------------------------------------------------------

    def statement(self, line: _Line, depth: int) -> _Parsed | None:
        self.count += 1
        if self.count > constants.PLAN_MAX_OPS:
            raise PlanSyntaxError(line.number, "the plan has too many statements")
        cursor = _Cursor(line)
        word = cursor.peek().lower()
        if word in ("pass", "{") or line.closes():
            return None
        if word == "if" and cursor.peek(1) != "=":
            cursor.next()
            return self.if_statement(line, cursor, depth)
        if word in ("for", "foreach"):
            cursor.next()
            return self.for_statement(line, cursor, depth)
        if word == "done":
            cursor.next()
            return self.done_statement(cursor)
        if word == "pause":
            cursor.next()
            return self.pause_statement(cursor)
        if word == "sub":
            cursor.next()
            node = cursor.next().text
            cursor.finish()
            return _Parsed(SubOp(node=node), [OpNote()])
        bind: str | None = None
        if cursor.peek_kind() == "word" and cursor.peek(1) == "=":
            bind = cursor.next().text.lstrip("$")
            cursor.next()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", bind):
                raise PlanSyntaxError(line.number, f"{bind!r} is not a variable name")
        word = cursor.peek().lower()
        if word == "call":
            cursor.next()
            return self.call_statement(cursor, bind)
        if word == "observe":
            cursor.next()
            return self.observe_statement(cursor, bind)
        if word == "human":
            cursor.next()
            return self.human_statement(cursor, bind)
        if cursor.peek_kind() == "word" and cursor.peek(1) == "(":
            return self.call_statement(cursor, bind)
        hint = ""
        if bind is not None:  # "total = 0": the planner tried to add up
            hint = '; there is no arithmetic: for a sum of listed figures write r2 = observe r1 : total "which figures", then write {r2}'
        raise PlanSyntaxError(line.number, f"unknown statement {line.first()!r}; use {_STATEMENT_WORDS}{hint}")

    def call_statement(self, cursor: _Cursor, bind: str | None) -> _Parsed:
        token = cursor.next()
        if token.kind != "word":
            raise PlanSyntaxError(cursor.line.number, f"expected a capability name, got {token.text!r}")
        name = token.text
        cursor.expect("(")
        args: dict[str, Any] = {}
        bare: set[str] = set()
        while not cursor.accept(")"):
            key = cursor.next()
            if key.kind not in ("word", "string") or cursor.peek() not in ("=", ":"):
                raise PlanSyntaxError(cursor.line.number, f"write arguments as name=value, not {key.text!r}")
            cursor.next()
            label = _unquote(key.text) if key.kind == "string" else key.text
            value, was_bare = self.value(cursor)
            if label in args and args[label] != value:  # a repeat of the same value says nothing new
                raise PlanSyntaxError(cursor.line.number, f"argument {label!r} is given two different values")
            args[label] = value
            if was_bare:
                bare.add(label)
            if not cursor.accept(",") and cursor.peek() != ")":
                raise PlanSyntaxError(cursor.line.number, f"expected ',' or ')' at {cursor.peek()!r}")
        after: list[str] = []
        if cursor.accept("<-"):
            while True:
                after.append(cursor.next().text.lstrip("$"))
                if not cursor.accept(","):
                    break
        cursor.finish()
        if bind:
            self.bound.add(bind)
        return _Parsed(CallOp(cap=name_id(name), args=args, bind=bind),
                       [OpNote(name=name, after=tuple(after), bare=frozenset(bare))])

    def reference(self, first: str, cursor: _Cursor) -> tuple[str, tuple[int | str, ...]]:
        parts: list[int | str] = [p for p in first.lstrip("$").split(".") if p]
        while True:
            if cursor.peek() == "[" and cursor.peek(1).lstrip("-").isdigit() and cursor.peek(2) == "]":
                cursor.next()
                index = int(cursor.next().text)
                cursor.next()
                parts.append(index)
            elif cursor.peek() == "." and cursor.peek(1):
                cursor.next()
                parts.extend(p for p in cursor.next().text.split(".") if p)
            else:
                break
        if not parts:
            raise PlanSyntaxError(cursor.line.number, "an empty reference")
        return str(parts[0]), tuple(parts[1:])

    def value(self, cursor: _Cursor) -> tuple[Any, bool]:
        """One argument value: (ArgValue, written as a bare word)."""

        if cursor.accept("$"):
            name, path = self.reference(cursor.next().text, cursor)
            return VarRef(name=name, path=path), False
        token = cursor.next()
        if token.kind == "string":
            return LiteralValue(value=_unquote(token.text)), False
        if token.kind in ("date", "time"):
            return LiteralValue(value=token.text), False
        if token.kind == "number":
            number: int | float | str = float(token.text) if "." in token.text else int(token.text)
            if isinstance(number, int) and abs(number) > 2**53 - 1:
                number = token.text
            return LiteralValue(value=number), False
        if token.kind == "secret":
            return SecretRef(handle=token.text), False
        if token.text == "[":
            items: list[Any] = []
            while not cursor.accept("]"):
                item, _ = self.value(cursor)
                if not isinstance(item, LiteralValue):
                    raise PlanSyntaxError(cursor.line.number, "lists hold plain values only")
                items.append(item.value)
                cursor.accept(",")
            return LiteralValue(value=items), False
        if token.kind != "word":
            raise PlanSyntaxError(cursor.line.number, f"expected a value, got {token.text!r}")
        lowered = token.text.lower()
        if lowered in ("true", "false"):
            return LiteralValue(value=lowered == "true"), False
        if lowered in ("null", "none"):
            return LiteralValue(value=None), False
        name, path = self.reference(token.text, cursor)
        if name.lower() in ("null", "none", "nil", "nothing"):
            return LiteralValue(value=None), False
        if name == "goal" and path:
            return GoalRef(key=".".join(map(str, path))), False
        if name in self.bound or path:
            return VarRef(name=name, path=path), False
        return LiteralValue(value=token.text), True

    def observe_statement(self, cursor: _Cursor, bind: str | None) -> _Parsed:
        question: str | None = None
        of: VarRef | None = None
        if cursor.peek_kind() == "string":
            question = _unquote(cursor.next().text)
        elif cursor.peek_kind() == "word" and cursor.peek(1) == "(":
            question = cursor.next().text.replace("_", " ")
            cursor.next()
            value, _ = self.value(cursor)
            cursor.expect(")")
            if isinstance(value, VarRef):
                of = value
                if question in ("first", "first row", "first item", "first result"):
                    of, question = VarRef(name=value.name, path=(*value.path, 0)), None
        else:
            value, _ = self.value(cursor)
            if isinstance(value, VarRef):
                of = value
            elif isinstance(value, LiteralValue) and isinstance(value.value, str):
                of = VarRef(name=value.value)
            else:
                raise PlanSyntaxError(cursor.line.number, "observe a result, e.g. observe r.items[0] : Offer")
        also: list[VarRef] = []
        while of is not None and cursor.accept(","):
            value, _ = self.value(cursor)
            if not isinstance(value, VarRef):
                raise PlanSyntaxError(cursor.line.number, "observe results, e.g. observe r1, r2 : Offer")
            also.append(value)
        expect = "value"
        if cursor.accept(":"):
            words = []
            while not cursor.done() and cursor.peek_kind() != "string":
                words.append(cursor.next().text)
            expect = "".join(words)[:64] or "value"
        if cursor.peek_kind() == "string":
            question = _unquote(cursor.next().text)
        cursor.finish()
        if bind is None:
            self.auto += 1
            bind = f"observed_{self.auto}"
        self.bound.add(bind)
        kind = ObserveKind(expect=expect, of=of, also=tuple(also), question=question)
        return _Parsed(ObserveOp(question=kind, bind=bind), [OpNote()])

    def human_statement(self, cursor: _Cursor, bind: str | None) -> _Parsed:
        verb_word = cursor.next().text.lower()
        try:
            verb = Verb(verb_word)
        except ValueError:
            raise PlanSyntaxError(cursor.line.number, f"unknown human verb {verb_word!r}") from None
        target = None
        if cursor.peek_kind() == "string":
            label = _unquote(cursor.next().text)
            role = {"type": "textbox", "choose": "combobox"}.get(verb.value, "button")
            if cursor.peek_kind() == "word" and cursor.peek().lower() in ("button", "link", "textbox", "combobox",
                                                                          "checkbox", "tab", "menuitem"):
                role = cursor.next().text.lower()
            target = ElementDescriptor(role=role, name=label)
        value = None
        if not cursor.done():
            cursor.accept("value")
            cursor.accept("=")
            arg, _ = self.value(cursor)
            if isinstance(arg, LiteralValue):
                raise PlanSyntaxError(cursor.line.number, "a typed value comes from goal.<name> or a result")
            value = arg
        cursor.finish()
        try:
            step = HumanStep(verb=verb, target=target, value=value)
            op = HumanOp(step=step, bind=bind)
        except ValidationError as exc:
            raise PlanSyntaxError(cursor.line.number, exc.errors()[0]["msg"]) from None
        if bind:
            self.bound.add(bind)
        return _Parsed(op, [OpNote()])

    def pause_statement(self, cursor: _Cursor) -> _Parsed:
        reason_word = "clarification"
        if cursor.peek_kind() == "word":
            reason_word = cursor.next().text.lower()
        cursor.accept(":")
        message = None
        if cursor.peek_kind() == "string":
            message = _unquote(cursor.next().text)
        cursor.finish()
        if reason_word in _CONFIRM_WORDS:
            return _Parsed(PauseOp(reason=PauseReason.UNVALIDATED_ACT), [OpNote(confirm=True, message=message)])
        reason = _PAUSE_REASONS.get(reason_word)
        if reason is None:
            raise PlanSyntaxError(cursor.line.number,
                                  f"unknown pause reason {reason_word!r}; use clarification \"question\"")
        return _Parsed(PauseOp(reason=reason), [OpNote(message=message)])

    def done_statement(self, cursor: _Cursor) -> _Parsed:
        cursor.accept("answer")
        cursor.accept("=")
        text = ""
        if cursor.peek_kind() == "string":
            text = _unquote(cursor.next().text)
        elif not cursor.done():
            value, was_bare = self.value(cursor)
            if isinstance(value, VarRef):
                text = "{" + _ref_text(value) + "}"
            elif isinstance(value, GoalRef):
                text = "{goal." + value.key + "}"
            else:
                raise PlanSyntaxError(cursor.line.number, "write done answer=\"...{result.field}...\"")
        cursor.finish()
        text = self.template(text)
        try:
            answer = AnswerTemplate(text=text[:SOURCE_MAX_CHARS])
        except ValidationError:
            raise PlanSyntaxError(cursor.line.number,
                                  "placeholders look like {result.field}; no expressions") from None
        return _Parsed(DoneOp(answer=answer), [OpNote()])

    def template(self, text: str) -> str:
        """Accept "{$r.x}" and bare "$r.x" (a common spelling) as "{r.x}"."""

        text = re.sub(r"\{\s*\$", "{", text)
        text = re.sub(r"(?<![{\w$])\$([A-Za-z_]\w*(?:(?:\.[A-Za-z_]\w*)|(?:\[\d+\]))*)",
                      lambda m: "{" + m[1] + "}" if m[1].split(".")[0].split("[")[0] in self.bound | {"goal"}
                      else m[0], text)
        # A brace that is not a placeholder is ordinary text.
        out, position = [], 0
        for match in re.finditer(r"\{\{|\}\}|\{[^{}]*\}|[{}]", text):
            out.append(text[position:match.start()])
            piece = match.group()
            if piece in ("{", "}"):
                piece *= 2
            elif piece.startswith("{") and piece not in ("{{",):
                try:
                    template_refs(piece)
                except ValueError:
                    piece = "{{" + piece[1:-1] + "}}"
            out.append(piece)
            position = match.end()
        out.append(text[position:])
        return "".join(out)

    # --- conditions ----------------------------------------------------------

    def condition(self, cursor: _Cursor) -> Predicate:
        clauses = [self.conjunction(cursor)]
        while cursor.accept("or", "||"):
            clauses.append(self.conjunction(cursor))
        return clauses[0] if len(clauses) == 1 else Predicate(op="or", clauses=tuple(clauses))

    def conjunction(self, cursor: _Cursor) -> Predicate:
        clauses = [self.unary(cursor)]
        while cursor.accept("and", "&&"):
            clauses.append(self.unary(cursor))
        return clauses[0] if len(clauses) == 1 else Predicate(op="and", clauses=tuple(clauses))

    def unary(self, cursor: _Cursor) -> Predicate:
        if cursor.accept("not", "!"):
            return Predicate(op="not", clauses=(self.unary(cursor),))
        if cursor.accept("("):
            inner = self.condition(cursor)
            cursor.expect(")")
            return inner
        if cursor.peek().lower() in ("empty", "not_empty"):
            op = cursor.next().text.lower()
            wrapped = cursor.accept("(")
            left, _ = self.value(cursor)
            if wrapped:
                cursor.expect(")")
            return Predicate(op=op, left=left)  # type: ignore[arg-type]
        length = cursor.peek().lower() == "len" and cursor.peek(1) == "("
        if length:
            cursor.next()
            cursor.next()
        left, _ = self.value(cursor)
        if length:
            cursor.expect(")")
        if isinstance(left, VarRef) and left.path and left.path[-1] in ("length", "size"):
            left, length = VarRef(name=left.name, path=left.path[:-1]), True
        if cursor.accept("is"):
            negated = cursor.accept("not")
            cursor.expect("empty")
            return Predicate(op="not_empty" if negated else "empty", left=left)
        operator = _COMPARE.get(cursor.peek().lower())
        if isinstance(left, VarRef) and left.path and left.path[-1] == "contains":  # "r.contains == x"
            left = VarRef(name=left.name, path=left.path[:-1])
            if operator is not None:
                cursor.next()
                right, _ = self.value(cursor)
                return Predicate(op="contains", left=left, right=right)
        if operator is None:
            if length:
                raise PlanSyntaxError(cursor.line.number, "test emptiness with empty x or not_empty x")
            return Predicate(op="eq", left=left, right=LiteralValue(value=True))
        cursor.next()
        right, _ = self.value(cursor)
        if length:
            if isinstance(right, LiteralValue) and right.value in (0, 1):
                empty = (operator, right.value) in (("eq", 0), ("lt", 1), ("le", 0))
                return Predicate(op="empty" if empty else "not_empty", left=left)
            raise PlanSyntaxError(cursor.line.number, "only emptiness of a list can be tested")
        return Predicate(op=operator, left=left, right=right)  # type: ignore[arg-type]

    # --- if / for ------------------------------------------------------------

    def if_statement(self, line: _Line, cursor: _Cursor, depth: int) -> _Parsed:
        condition = self.condition(cursor)
        before = set(self.bound)
        then = self.body(line, cursor, depth)
        then_bound = set(self.bound)
        otherwise: list[_Parsed] = []
        self.bound = set(before)
        if self.index < len(self.lines) and self.lines[self.index].first() in ("else", "otherwise", "elif"):
            branch = self.lines[self.index]
            if branch.indent <= line.indent or branch.first() == "elif":
                self.index += 1
                branch_cursor = _Cursor(branch)
                word = branch_cursor.next().text.lower()
                if word == "elif" or branch_cursor.peek().lower() == "if":
                    branch_cursor.accept("if")
                    otherwise = [self.if_statement(branch, branch_cursor, depth)]
                else:
                    otherwise = self.body(branch, branch_cursor, depth)
        if self.index < len(self.lines) and self.lines[self.index].closes() \
                and self.lines[self.index].indent == line.indent:
            self.index += 1
        self.bound = then_bound | self.bound
        notes = [OpNote()] + [n for p in then + otherwise for n in p.notes]
        return _Parsed(IfOp(cond=condition, then=tuple(p.op for p in then),
                            otherwise=tuple(p.op for p in otherwise)), notes)

    def for_statement(self, line: _Line, cursor: _Cursor, depth: int) -> _Parsed:
        wrapped = cursor.accept("(")
        item = cursor.next().text.lstrip("$")
        cursor.expect("in")
        over, _ = self.value(cursor)
        if not isinstance(over, VarRef):
            if isinstance(over, LiteralValue) and isinstance(over.value, str):
                over = VarRef(name=over.value)
            else:
                raise PlanSyntaxError(line.number, "a loop goes over a list from an earlier result")
        maximum: int | None = None
        if cursor.accept("["):  # r.items[:3]
            cursor.accept(":")
            maximum = int(cursor.next().text) if cursor.peek_kind() == "number" else None
            cursor.expect("]")
        in_parens = cursor.accept("(")
        if cursor.accept("max", "limit", ","):
            cursor.accept("max")
            cursor.accept("=", ":")
            token = cursor.next()
            if token.kind != "number":
                raise PlanSyntaxError(line.number, "max takes a number")
            maximum = int(float(token.text))
        if in_parens:
            cursor.expect(")")
        if wrapped:
            cursor.expect(")")
        if not re.fullmatch(r"[A-Za-z_]\w{0,63}", item):
            raise PlanSyntaxError(line.number, f"{item!r} is not a variable name")
        unbounded = maximum is None
        maximum = max(1, min(maximum or constants.FOREACH_MAX_ITERATIONS, constants.FOREACH_MAX_ITERATIONS))
        self.bound.add(item)
        body = self.body(line, cursor, depth)
        if not body:
            raise PlanSyntaxError(line.number, "a loop needs at least one statement under it")
        notes = [OpNote(unbounded=unbounded)] + [n for p in body for n in p.notes]
        return _Parsed(ForEachOp(over=over, item=item, body=tuple(p.op for p in body), max=maximum), notes)


def _ref_text(ref: VarRef) -> str:
    out = ref.name
    for part in ref.path:
        out += f"[{part}]" if isinstance(part, int) else f".{part}"
    return out


def parse_plan(text: str) -> ParsedPlan:
    """The program and its annotations; :class:`PlanSyntaxError` for anything outside the grammar."""

    if not text or not text.strip():
        raise PlanSyntaxError(0, "the plan is empty")
    if len(text) > 20_000:
        raise PlanSyntaxError(0, "the plan is too long")
    try:
        parsed = _Parser(_logical_lines(text)).program()
        if not parsed:
            raise PlanSyntaxError(0, "the plan has no statements")
        program = PlanProgram(ops=tuple(p.op for p in parsed), source=text.strip()[:SOURCE_MAX_CHARS])
    except ValidationError as exc:
        error = exc.errors()[0]
        raise PlanSyntaxError(0, f"{error['msg']}") from None
    except RecursionError:
        raise PlanSyntaxError(0, "the plan is nested too deeply") from None
    return ParsedPlan(program, tuple(n for p in parsed for n in p.notes))
