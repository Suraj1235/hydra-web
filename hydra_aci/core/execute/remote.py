"""The API rungs: published (L4) and learned (L3) requests, GraphQL, UCP and static values.

Why this order inside one call: feasibility first (a session only the page
holds, a token nobody paired, a token source that is gone), then the policy,
then the send through egress with exactly the approved body, then the answer
judged by status, error body, shape and the values it echoes. A read retries a
lost connection once and waits out a short rate limit; a write is sent once.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin

from ..ports import (EgressError, EgressRefused, EventType, FetchRequest, FetchResponse, Purpose, VerifyContext)
from ..schema import (CheckOutcome, EffectState, Expectation, FailureClass, GraphQlBinding, HttpBinding,
                      IdentityMode, McpArg, McpBinding, Observation, Source, SourceRef, StaticBinding, Transport,
                      Trust, UcpBinding, Validator, Verdict, WallKind, WallRecord, constants, json_path_values,
                      jsonable, origin_of, schema_errors, site_key, thaw_json)
from .base import (Call, Commit, Services, StepCall, arm_read, arm_write, check_act, record_shaped, refusal,
                   release)
from .evidence import action_summary, clip
from .failures import Signs, classify, error_message, field_errors, unavailable
from .htmlread import page_spec, read_page
from .lessons import message_pattern
from .request import BuildError, BuiltRequest, build_graphql, build_http
from .types import RungResult
from .values import Shaped, extend, shape
from .verify import echo_contradictions, parse_body

__all__ = ["ApiRungs", "Infeasible", "PUBLISHED_SOURCES", "schema_problems"]

logger = logging.getLogger("hydra_aci.core.execute")

PUBLISHED_SOURCES = frozenset({Source.OPENAPI, Source.GRAPHQL, Source.MCP, Source.WEBMCP, Source.UCP})
_NEVER_READ = datetime(1970, 1, 1, tzinfo=timezone.utc)
_UCP_OPS: dict[str, tuple[str, str, str]] = {  # capability -> (method, REST path, MCP tool)
    "dev.ucp.shopping.catalog.search": ("POST", "/catalog/search", "search_catalog"),
    "dev.ucp.shopping.catalog.lookup": ("POST", "/catalog/lookup", "lookup_catalog"),
    "dev.ucp.shopping.order": ("GET", "/orders/{id}", "get_order"),
}


class Infeasible(Exception):
    """A precondition of this rung does not hold; nothing was sent (§14.3)."""

    def __init__(self, reason: str, *, drift: bool = False, wall: WallKind | None = None) -> None:
        super().__init__(reason)
        self.drift = drift
        self.wall = wall


def schema_problems(schema: Mapping[str, Any], data: Any) -> list[str]:
    """Where ``data`` breaks a published output schema; a null where a type is named is allowed."""

    if not schema:
        return []
    try:
        errors = schema_errors(thaw_json(schema), jsonable(data))
    except ValueError:
        logger.info("response too large or unreadable for a schema check")
        return []
    return [e for e in errors if "None is not of type" not in e]


def _wait_bound(services: Services, call: Call) -> float:
    options = services.options
    return options.rate_wait_attended_s if call.context.attended else options.rate_wait_unattended_s


def wall_record(services: Services, call: Call | StepCall, url: str, kind: WallKind, *,
                retry_after: float | None = None, honest: bool = True) -> WallRecord:
    now = services.clock.now()
    try:
        site = site_key(url)
    except ValueError:
        site = call.site
    return WallRecord(site=site, kind=kind, url=url if url.startswith(("http://", "https://")) else None, at=now,
                      retry_after=now + timedelta(seconds=retry_after) if retry_after else None,
                      honest_route=honest)


class ApiRungs:
    def __init__(self, services: Services) -> None:
        self.s = services

    # -- the send -----------------------------------------------------------------

    async def send(self, call: Call, request: FetchRequest, *, write: bool, session: bool,
                   result: RungResult) -> FetchResponse | RungResult:
        """One response, or the rung's failure. A write is never sent twice."""

        services, context = self.s, call.context
        safe = not write
        network = rate_tries = 0
        waited = 0.0
        while True:
            try:
                async with asyncio.timeout(call.timeout(services.clock, request.timeout_s)):
                    if session:
                        assert services.session is not None and context.page is not None
                        response = await services.session.fetch(context.page, request)
                    else:
                        response = await services.egress.fetch(request)
            except EgressRefused as error:
                result.detail = f"refused before sending: {error}"
                result.descend = not write
                result.failure = FailureClass.WALL_OR_RATE_LIMIT if "robots" in str(error) else FailureClass.UNKNOWN
                if "robots" in str(error):
                    result.wall = wall_record(services, call, request.url, WallKind.REFUSAL)
                return result
            except (EgressError, TimeoutError, OSError) as error:
                if safe and network < services.options.network_retries and call.remaining(services.clock) > 1:
                    network += 1
                    await services.recorder.emit(context, EventType.REPAIR,
                                                 "connection lost; reading once more", url=request.url)
                    continue
                result.failure = classify(Signs(lost=True))
                result.detail = f"no answer from the site: {type(error).__name__}: {error}"
                result.sent = write
                result.acted = True
                if write:
                    result.verdict = Verdict.UNSURE
                    result.descend = False
                return result
            result.acted = True
            limited = self._rate_limit(response)
            if limited is None:
                return response
            wait = limited if limited > 0 else constants.RATE_RETRY_DEFAULT_S * constants.RATE_RETRY_FACTOR ** rate_tries
            if safe and rate_tries < constants.RATE_RETRY_TRIES and waited + wait <= _wait_bound(services, call):
                await services.recorder.emit(context, EventType.WAIT, f"rate limited; waiting {wait:.0f} s",
                                             url=request.url, seconds=wait)
                await services.clock.sleep(wait)
                waited += wait
                rate_tries += 1
                continue
            result.failure = FailureClass.WALL_OR_RATE_LIMIT
            result.wall = wall_record(services, call, request.url, WallKind.RATE_LIMIT, retry_after=wait)
            result.detail = f"rate limited by the site; retry after {wait:.0f} s"
            result.descend = False  # nothing else on this site is asked meanwhile (§14.8)
            return result

    @staticmethod
    def _rate_limit(response: FetchResponse) -> float | None:
        """Seconds to wait if the response is a rate limit (0 when none was said), else None."""

        from ..resolve.walls import detect_wall

        wall = detect_wall(response.status, response.headers)
        if wall is None or wall.kind is not WallKind.RATE_LIMIT:
            return None
        return wall.retry_after_s or 0.0

    def status_failure(self, call: Call, response: FetchResponse, data: Any, result: RungResult) -> RungResult:
        """Classify a refusal the status line or a wall states."""

        from ..resolve.walls import detect_wall

        text = "" if data is not None else response.text()[:4_000]
        message = error_message(data) if data is not None else " ".join(text.split())[:500]
        wall = detect_wall(response.status, response.headers, visible_text=text, url=response.url)
        result.verdict = Verdict.FAILED
        if wall is not None:
            result.wall = wall_record(self.s, call, response.url, wall.kind, retry_after=wall.retry_after_s)
            signs = Signs(wall=wall.kind if wall.kind is not WallKind.SIGN_IN else None, status=response.status)
            result.failure = classify(signs)
        else:
            signs = Signs(status=response.status, message=message,
                          field_errors=field_errors(data, call.capability.params),
                          wrong_page=response.status in (404, 410) and data is None)
            result.failure = classify(signs)
            result.drift = response.status in (404, 410, 405) and data is None
        result.detail = f"HTTP {response.status}" + (f": {message[:300]}" if message else "")
        return result

    # -- reading the answer ---------------------------------------------------------

    def interpret(self, url: str, response: FetchResponse) -> tuple[Any, str, list[Any], str | None, WallKind | None]:
        """``(data, text, tables, problem, wall)`` of a 2xx response."""

        data = parse_body(response)
        if data is not None:
            from ..resolve.read import error_body

            problem = error_body(data)
            if isinstance(data, Mapping) and data.get("errors") and "data" in data and data.get("data") is None:
                problem = "errors and no data"
            return data, "", [], problem, None
        from ..resolve.read import StaticReader

        read = StaticReader(self.s.egress, clock=self.s.clock).interpret(url, response)
        if read.kind == "wall":
            assert read.wall is not None
            return None, "", [], read.reason, read.wall.kind
        if read.kind != "content":
            return None, "", [], f"{read.kind}: {read.reason}", None
        tables = [t for t in read.tables if t.n_rows]
        if read.data is not None:
            return read.data, read.text, tables, None, None
        return None, read.text, tables, None, None

    def shaped(self, call: Call, data: Any, text: str, tables: Sequence[Any], *, items_path: str | None) -> Shaped:
        output = call.capability.output
        if data is None and tables:
            from .tables import cap_tables, typed_table

            kept, _ = cap_tables(tables)
            typed = [typed_table(t.headers, t.rows) for t in kept]
            records = [r for t in typed for r in t.records()]
            data = {"rows": records, "tables": len(kept)}
        elif data is None:
            data = {"text": text}
        return shape(data, output, items_path=items_path)

    def shape_mismatch(self, call: Call, data: Any, shaped: Shaped) -> str | None:
        """A published contract validates; a learned command must still hold its bound fields."""

        capability = call.capability
        if data is None:
            return None
        if capability.source in PUBLISHED_SOURCES and capability.output.schema_:
            target = data
            if capability.source is Source.GRAPHQL and capability.output.source_paths:
                found = json_path_values(data, capability.output.source_paths[0])
                target = found[0] if found else None
            errors = schema_problems(capability.output.schema_, target) if target is not None else []
            return f"the answer does not match the published schema: {errors[0]}" if errors else None
        for path in capability.output.source_paths:
            if json_path_values(data, path):
                continue
            prefix = path.split("[*]", 1)[0]
            if "[*]" in path and json_path_values(data, prefix) == [[]]:
                continue
            return f"the bound field {path} is missing"
        return None

    # -- HTTP -----------------------------------------------------------------------

    async def _secrets(self, call: Call, url: str, texts: Sequence[str]) -> tuple[dict[str, str], dict[str, Any]]:
        """Vault values for handle arguments and ``{secret:...}`` slots, and the plain values."""

        secrets: dict[str, str] = {}
        values = call.values()
        try:
            for name, arg in call.args.items():
                if arg.handle is not None:
                    values[name] = (await release(self.s, arg.handle, url=url, purpose="http")).get_secret_value()
                    secrets[arg.handle] = values[name]
            from ..schema import template_placeholders

            for text in texts:
                for slot in template_placeholders(text):
                    if slot.startswith(("secret:", "vault:")) and slot not in secrets:
                        secrets[slot] = (await release(self.s, slot, url=url, purpose="http")).get_secret_value()
        except (LookupError, PermissionError) as error:
            raise Infeasible(f"the vault did not release a secret: {error}") from error
        return secrets, values

    async def derived(self, call: Call, binding: HttpBinding | GraphQlBinding, values: Mapping[str, Any],
                      url: str) -> dict[str, str]:
        """Run-time tokens from their declared source; never stored (§12.2.2)."""

        if not binding.derived:
            return {}
        from ..resolve.derived import PageSources, extract

        out: dict[str, str] = {}
        sources: PageSources | None = None
        state: Mapping[str, Any] = {}
        for spec in binding.derived:
            body = None
            if spec.origin == "response":
                assert spec.request is not None
                built = build_http(spec.request, call.capability.params, values, identity=call.capability.identity,
                                   purpose=Purpose.READ)
                producer = RungResult(Verdict.FAILED)
                response = await self.send(call, built.request, write=False, session=False, result=producer)
                if isinstance(response, RungResult) or not 200 <= response.status < 300:
                    detail = response.detail if isinstance(response, RungResult) else f"HTTP {response.status}"
                    raise Infeasible(f"the request producing {spec.name} failed: {detail}", drift=True)
                body = response.body
                sources = sources or PageSources()
            elif spec.origin == "page_state" and call.context.page is not None:
                state = await call.context.page.embedded_state()
                sources = PageSources(state=state)
            elif sources is None or not (sources.meta or sources.hidden_inputs):
                page = await self.s.egress.fetch(FetchRequest(url=origin_of(url) + "/", identity=call.capability.identity,
                                                              purpose=Purpose.READ, headers={"Accept": "text/html"}))
                sources = PageSources.from_html(page.text(), state=state)
            value = extract(spec, sources or PageSources(), response_body=body)
            if value is None or value == "[REDACTED]":
                raise Infeasible(f"the {spec.origin} source of {spec.name} no longer holds it", drift=True)
            out[spec.name] = value
        return out

    def _session_route(self, call: Call, binding: HttpBinding | GraphQlBinding) -> tuple[bool, str | None]:
        """Whether the request must go through the person's page, and the token handle if paired."""

        capability = call.capability
        handle = self.s.credentials.handle_for(capability) if self.s.credentials is not None else None
        headers = " ".join(binding.headers.values())
        has_token = handle is not None or "{secret:" in headers or "{vault:" in headers
        if capability.identity is IdentityMode.PERSON_SESSION and not has_token:
            if self.s.session is not None and call.context.page is not None:
                return True, handle
            raise Infeasible("needs the person's signed-in session, which only the page holds here",
                             wall=WallKind.SIGN_IN)
        if capability.auth.value in ("api_key", "oauth") and not has_token:
            raise Infeasible("needs a token and none is paired for this site", wall=WallKind.SIGN_IN)
        return False, handle

    def _allowed(self, call: Call, target: str, result: RungResult, *, also: frozenset[str] = frozenset()) -> bool:
        decision = check_act(self.s, call.context, side_effect=call.capability.side_effect, target=target,
                             capability=call.capability, args=call.args, validated=call.validated, also=also)
        if decision.outcome != "allow":
            result.detail, result.descend, result.refused = refusal(decision), False, True
        return decision.outcome == "allow"

    async def http(self, call: Call, binding: HttpBinding, result: RungResult) -> RungResult:
        capability = call.capability
        session, handle = self._session_route(call, binding)
        if not self._allowed(call, binding.url, result):
            return result
        texts = [binding.url, *binding.headers.values()]
        if binding.body is not None:
            texts.append(json.dumps(thaw_json(binding.body.template), default=str))
        secrets, values = await self._secrets(call, binding.url, texts)
        derived = await self.derived(call, binding, values, binding.url)
        formats = await self.s.lessons.formats(capability.site)
        options = {"derived": derived, "secrets": secrets, "formats": formats, "identity": capability.identity}
        if capability.side_effect.is_write:
            return await self._write(call, binding, values, options, session=session, handle=handle, result=result)
        if not binding.method.is_safe and not (call.validated or capability.trust is Trust.PUBLISHED):
            raise Infeasible("an unvalidated POST is not sent as a read")
        if (spec := page_spec(capability)) is not None:  # learned from the site's pages: HTML in, typed rows out
            return await read_page(self, call, binding, spec, values, options, session=session, handle=handle,
                                   result=result)
        return await self._read(call, binding, values, options, session=session, handle=handle, result=result)

    def _credentialed(self, built: BuiltRequest, handle: str | None) -> BuiltRequest:
        if handle is None or built.request.credential is not None:
            return built
        from dataclasses import replace

        return replace(built, request=replace(built.request, credential=handle))

    async def _fetch_read(self, call: Call, built: BuiltRequest, *, session: bool,
                          result: RungResult) -> FetchResponse | RungResult:
        """Send a read; a POST arms the gate for exactly this body."""

        if built.request.method in ("GET", "HEAD", "OPTIONS"):
            return await self.send(call, built.request, write=False, session=session, result=result)
        from dataclasses import replace

        read_id = f"read:{uuid.uuid4().hex}"
        gate = arm_read(self.s, call.context, read_id, url=built.request.url, data=built.body_data)
        try:
            return await self.send(call, replace(built.request, intent_id=read_id), write=False, session=session,
                                   result=result)
        finally:
            if gate is not None:
                gate.clear(read_id)

    async def _read(self, call: Call, binding: HttpBinding, values: dict[str, Any], options: dict[str, Any], *,
                    session: bool, handle: str | None, result: RungResult) -> RungResult:
        capability = call.capability
        built = self._credentialed(build_http(binding, capability.params, values, purpose=Purpose.READ, **options),
                                   handle)
        response = await self._fetch_read(call, built, session=session, result=result)
        if isinstance(response, RungResult):
            return await self._failed(call, response, built, "read")
        response, built = await self._refill(call, binding, values, options, built, response, session, handle, result)
        pagination = binding.pagination
        judged = await self._judge(call, built, response, result,
                                   items_path=pagination.items_path if pagination else None)
        if judged is None:
            return await self._failed(call, result, built, "read", response=response)
        data, shaped, check, read_at, validator = judged
        records = await self._record(call, built, response, shaped, check, read_at, validator, result, verb="call")
        if pagination is not None and result.verdict is not Verdict.FAILED:
            await self._paginate(call, binding, values, options, built, response, data, shaped, records,
                                 session=session, handle=handle, result=result)
        return result

    async def _refill(self, call: Call, binding: HttpBinding, values: dict[str, Any], options: dict[str, Any],
                      built: BuiltRequest, response: FetchResponse, session: bool, handle: str | None,
                      result: RungResult) -> tuple[FetchResponse, BuiltRequest]:
        """A rejected value with a stated format is rewritten once from its source (§14.4.2)."""

        if response.status not in (400, 422):
            return response, built
        data = parse_body(response)
        for error in field_errors(data, call.capability.params):
            if error.parameter is None or error.format is None or error.parameter not in values:
                continue
            if not self.s.ladders.allow(call.context.node_id, FailureClass.REJECTION, error.parameter):
                continue
            formats = {**options["formats"], error.parameter: error.format}
            try:
                again = self._credentialed(build_http(binding, call.capability.params, values, purpose=Purpose.READ,
                                                      **{**options, "formats": formats}), handle)
            except BuildError:
                continue
            await self.s.recorder.emit(call.context, EventType.REPAIR,
                                       f"rewriting {error.parameter} as the site asks ({error.format})")
            retry = await self._fetch_read(call, again, session=session, result=result)
            if isinstance(retry, RungResult):
                return response, built
            if 200 <= retry.status < 300:
                pattern = message_pattern(error.message, values.values())
                await self.s.lessons.error_mapping(call.capability.site, pattern, error.parameter, error.format)
                result.notes.append(f"the site asked for {error.parameter} as {error.format}; rewritten and accepted")
            return retry, again
        return response, built

    async def _judge(self, call: Call, built: BuiltRequest, response: FetchResponse, result: RungResult, *,
                     items_path: str | None) -> tuple[Any, Shaped, Any, datetime, Validator | None] | None:
        """Verdict, data and typed values of one response; None when it failed outright."""

        read_at = self.s.clock.now()
        data = parse_body(response)
        if not 200 <= response.status < 300:
            self.status_failure(call, response, data, result)
            return None
        data, text, tables, problem, wall = self.interpret(built.request.url, response)
        if wall is not None:
            result.wall = wall_record(self.s, call, response.url, wall)
            result.failure = classify(Signs(wall=wall if wall is not WallKind.SIGN_IN else None,
                                            status=response.status))
            result.detail = f"the answer is a wall, not content: {problem}"
            return None
        if problem is not None:
            message = error_message(data) if data is not None else problem
            result.failure = classify(Signs(message=message, status=response.status, wrong_page=data is None,
                                            field_errors=field_errors(data, call.capability.params)))
            result.detail = f"the server answered {response.status} with an error: {message or problem}"
            result.drift = data is None
            return None
        expected = result_expected(call)
        check = await self.s.verifier.check(expected, VerifyContext(response=response))
        result.verdict = check.verdict
        if check.verdict is not Verdict.PASSED:
            result.detail = check.detail or "the success condition did not hold"
        shaped = self.shaped(call, data, text, tables, items_path=items_path)
        mismatch = self.shape_mismatch(call, data, shaped)
        if mismatch is not None:
            result.verdict, result.detail, result.drift = Verdict.FAILED, mismatch, True
            result.failure = FailureClass.UNKNOWN
            return None
        if check.verdict is Verdict.FAILED:
            result.failure = classify(Signs(status=response.status, message=error_message(data),
                                            field_errors=field_errors(data, call.capability.params), no_effect=True))
            return None
        contradictions = echo_contradictions(shaped.row_data(), call.capability.params, call.args)
        if contradictions:
            result.verdict = Verdict.UNSURE
            result.detail = f"the site may have ignored a filter: {'; '.join(contradictions)}"
        if response.truncated:
            result.partial = "the response was cut at the size limit"
        if shaped.cut:
            result.partial = f"only {len(shaped.rows)} of {shaped.total_rows} rows were kept"
        headers = {k.lower(): v for k, v in response.headers.items()}
        validator = None
        if headers.get("etag") or headers.get("last-modified"):
            validator = Validator(etag=headers.get("etag") or None, last_modified=headers.get("last-modified") or None)
        return data, shaped, check, read_at, validator

    async def _record(self, call: Call, built: BuiltRequest, response: FetchResponse, shaped: Shaped, check: Any,
                      read_at: datetime, validator: Validator | None, result: RungResult, *, verb: str,
                      first_row: int = 0) -> list[Any]:
        fields = sorted({c.path for c in shaped.scalars} | {c.path for row in shaped.rows[:1] for c in row})
        values, rows, records = await record_shaped(
            self.s, call.context, shaped, command=call.capability, rung=result.rung or call.capability.rung,
            verb=verb, description=f"{call.capability.name} via {result.label}", args=call.args, pages=call.pages,
            source=SourceRef(url=built.record_url, archived_at=response.archived_at),
            check=CheckOutcome(post=result.verdict, expected=result_expected(call), detail=result.detail or None),
            read_at=read_at, validator=validator, status=response.status, fields=fields, first_row=first_row)
        if first_row == 0:
            result.values = values
        result.rows.extend(rows)
        result.evidence.extend(records)
        return records

    async def _failed(self, call: Call, result: RungResult, built: BuiltRequest, verb: str,
                      response: FetchResponse | None = None) -> RungResult:
        observed = None
        if response is not None:
            data = parse_body(response)
            observed = Observation(kind="response", status=response.status,
                                   value={"message": error_message(data)} if data is not None else None)
        evidence = await self.s.recorder.record(
            call.context, rung=result.rung or call.capability.rung, capability=call.capability.id,
            action=action_summary(verb, f"{call.capability.name} via {result.label}", call.args),
            source=SourceRef(url=built.record_url), observed=observed,
            check=CheckOutcome(post=result.verdict, expected=result_expected(call), detail=clip(result.detail) or None))
        result.evidence.append(evidence)
        return result

    # -- pagination -----------------------------------------------------------------

    @staticmethod
    def next_page(binding: HttpBinding, response: FetchResponse, data: Any, page: int,
                  validated: bool) -> tuple[str, dict[str, str]] | None:
        """``(url, query overrides)`` of the site's declared next page, or None when there is none."""

        pagination = binding.pagination
        assert pagination is not None
        if pagination.style == "link_header":
            header = next((v for k, v in response.headers.items() if k.lower() == "link"), "")
            for target, params in re.findall(r"<([^>]*)>([^<]*)", header):  # RFC 8288
                rel = re.search(r"\brel\s*=\s*(?:\"([^\"]*)\"|([^\s;,]+))", params, re.I)
                if rel and "next" in (rel.group(1) or rel.group(2) or "").lower().split():
                    return urljoin(response.url, target.strip()), {}
            return None
        if pagination.style in ("next_url", "cursor"):
            assert pagination.next_path is not None
            found = json_path_values(data, pagination.next_path) if data is not None else []
            value = found[0] if found else None
            if value in (None, "", False):
                return None
            if pagination.style == "next_url":
                return urljoin(response.url, str(value)), {}
            assert pagination.cursor_param is not None
            return "", {pagination.cursor_param: str(value)}
        if not validated or pagination.cursor_param is None:
            return None  # a paging parameter is used only on a validated or published command
        total = next((data[k] for k in ("total_pages", "totalPages") if isinstance(data, Mapping) and k in data), None)
        if total is not None and page >= int(total):
            return None
        return "", {pagination.cursor_param: str(page + 1)}

    async def _paginate(self, call: Call, binding: HttpBinding, values: dict[str, Any], options: dict[str, Any],
                        built: BuiltRequest, response: FetchResponse, data: Any, shaped: Shaped,
                        records: list[Any], *, session: bool, handle: str | None, result: RungResult) -> None:
        pagination = binding.pagination
        assert pagination is not None
        validated = call.validated or call.capability.trust is Trust.PUBLISHED
        step = self.next_page(binding, response, data, 1, validated)
        if step is None:
            return
        if call.pages is None:
            result.notes.append("the site has more results; only the first page was read")
            return
        limit = min(call.pages or pagination.max_pages, constants.PAGINATION_MAX_PAGES)  # 0 means all
        started = self.s.clock.monotonic()
        total_bytes = len(response.body)
        first_origin = origin_of(response.url)
        seen = {built.request.url, response.url}
        pages = 1
        stop = ""
        while step is not None:
            url, query = step
            if pages >= limit:
                stop = f"stopped at the {limit}-page limit"
            elif total_bytes >= constants.PAGINATION_MAX_BYTES:
                stop = "stopped at 8 MiB"
            elif self.s.clock.monotonic() - started >= constants.PAGINATION_MAX_S or call.remaining(self.s.clock) <= 0:
                stop = "stopped at the time limit"
            elif url and origin_of(url) != first_origin:
                stop = "the next link leaves the site"
            if stop:
                break
            try:
                current = self._credentialed(build_http(binding, call.capability.params, values, purpose=Purpose.READ,
                                                        query=query, url=url or None, **options), handle)
            except BuildError as error:
                stop = f"the next page could not be built: {error}"
                break
            if current.request.url in seen:
                stop = "the next link repeats a page already read"
                break
            seen.add(current.request.url)
            page_result = RungResult(Verdict.FAILED, rung=result.rung, label=result.label)
            fetched = await self._fetch_read(call, current, session=session, result=page_result)
            if isinstance(fetched, RungResult):
                stop = f"a page failed: {fetched.detail}"
                result.wall = result.wall or fetched.wall
                break
            judged = await self._judge(call, current, fetched, page_result, items_path=pagination.items_path)
            if judged is None:
                stop = f"a page failed: {page_result.detail}"
                break
            data, page_shaped, check, read_at, validator = judged
            total_bytes += len(fetched.body)
            merged, new = extend(shaped, page_shaped)
            if not new:
                stop = "a page held no new records"
                break
            from dataclasses import replace

            fresh = replace(merged, scalars=(), rows=merged.rows[len(shaped.rows):],
                            keys=merged.keys[len(shaped.keys):], items=merged.items[len(shaped.items):])
            page_result.verdict = page_result.verdict if page_result.verdict is not Verdict.FAILED else Verdict.PASSED
            await self._record(call, current, fetched, fresh, check, read_at, validator, page_result, verb="call",
                               first_row=len(shaped.rows))
            result.rows.extend(page_result.rows)
            result.evidence.extend(page_result.evidence)
            if page_result.verdict is Verdict.UNSURE:
                result.verdict, result.detail = Verdict.UNSURE, page_result.detail
            shaped, response, pages = merged, fetched, pages + 1
            step = self.next_page(binding, response, data, pages, validated)
        count = len(shaped.rows)
        if stop:
            result.partial = f"{count} rows from {pages} pages; {stop}"
        else:
            result.notes.append(f"complete: {count} rows from {pages} pages")

    # -- writes -----------------------------------------------------------------------

    async def _write(self, call: Call, binding: HttpBinding, values: dict[str, Any], options: dict[str, Any], *,
                     session: bool, handle: str | None, result: RungResult) -> RungResult:
        """A write the policy lets run without a pause: ledgered, sent once, judged, never re-done."""

        if self.s.ledger is None:
            result.detail, result.descend = "a write needs the effect ledger, and none is configured", False
            result.refused = True
            return result
        commit = Commit(self.s, call)
        prior = await commit.prior()
        if prior is not None and prior.state is not EffectState.FAILED:
            return await already_committed(self.s, call, prior, result)
        built = self._credentialed(build_http(binding, call.capability.params, values, purpose=Purpose.WRITE,
                                              intent_id=commit.intent_id, **options), handle)
        try:
            await commit.put(EffectState.ATTEMPTING)
        except Exception as error:  # noqa: BLE001 - a refused ledger write means nothing may be sent
            result.detail, result.descend = f"the effect ledger refused the send: {error}", False
            return result
        gate = arm_write(self.s, call.context, commit.intent_id, method=built.request.method, url=built.request.url,
                         data=built.body_data)
        try:
            response = await self.send(call, built.request, write=True, session=session, result=result)
        finally:
            if gate is not None:
                gate.clear(commit.intent_id)
        if isinstance(response, RungResult):
            result.descend = False
            await commit.put(EffectState.UNCONFIRMED if result.sent else EffectState.FAILED)
            return await self._failed(call, result, built, "commit")
        result.sent, result.descend = True, False
        judged = await self._judge(call, built, response, result, items_path=None)
        if judged is None:
            refused = 400 <= response.status < 500 and response.status not in (408, 409)
            if refused:
                result.sent = False  # the site said no: nothing landed
                await commit.put(EffectState.FAILED)
            else:
                result.verdict = Verdict.UNSURE
                result.detail += "; the write may have landed: read it back before anything else"
                await commit.put(EffectState.UNCONFIRMED)
            return await self._failed(call, result, built, "commit", response=response)
        data, shaped, check, read_at, validator = judged
        records = await self._record(call, built, response, shaped, check, read_at, validator, result, verb="commit")
        if result.verdict is Verdict.PASSED:
            await commit.put(EffectState.CONFIRMED, read_back=records[0].id)
        else:
            await commit.put(EffectState.UNCONFIRMED)
            result.detail += "; read the write back before anything else"
        return result

    # -- GraphQL ------------------------------------------------------------------------

    async def graphql(self, call: Call, binding: GraphQlBinding, result: RungResult) -> RungResult:
        capability = call.capability
        session, handle = self._session_route(call, binding)
        effect = capability.side_effect
        if not self._allowed(call, binding.endpoint, result):
            return result
        secrets, values = await self._secrets(call, binding.endpoint, list(binding.headers.values()))
        derived = await self.derived(call, binding, values, binding.endpoint)
        formats = await self.s.lessons.formats(capability.site)
        if effect.is_write:
            return await self._graphql_write(call, binding, values, derived, secrets, formats, session, handle, result)
        if not (call.validated or capability.trust is Trust.PUBLISHED):
            raise Infeasible("an unvalidated GraphQL POST is not sent as a read")
        overrides: dict[str, Any] = {}
        shaped: Shaped | None = None
        pages = 0
        while True:
            built = self._credentialed(build_graphql(
                binding, capability.params, values, derived=derived, secrets=secrets, formats=formats,
                identity=capability.identity, overrides=overrides), handle)
            page_result = result if pages == 0 else RungResult(Verdict.FAILED, rung=result.rung, label=result.label)
            response = await self._fetch_read(call, built, session=session, result=page_result)
            if isinstance(response, RungResult):
                if pages:
                    result.partial = f"{len(shaped.rows) if shaped else 0} rows from {pages} pages; {response.detail}"
                    return result
                return await self._failed(call, response, built, "call")
            data = parse_body(response)
            errors = data.get("errors") if isinstance(data, Mapping) else None
            judged = await self._judge(call, built, response, page_result, items_path=None)
            missing = errors and self._graphql_target_missing(call, data)
            if judged is None or missing:
                if errors:
                    page_result.verdict = Verdict.FAILED
                    self._graphql_errors(call, page_result, errors, binding.endpoint)
                if pages:
                    result.partial = f"{len(shaped.rows) if shaped else 0} rows from {pages} pages; {page_result.detail}"
                    return result
                return await self._failed(call, page_result, built, "call", response=response)
            data, page_shaped, check, read_at, validator = judged
            if errors:
                message = error_message({"errors": errors})
                page_result.partial = f"the server reported errors beside the data: {message}"
            if shaped is None:
                shaped = page_shaped
                await self._record(call, built, response, shaped, check, read_at, validator, page_result, verb="call")
            else:
                merged, new = extend(shaped, page_shaped)
                if not new:
                    result.partial = f"{len(shaped.rows)} rows from {pages} pages; a page held no new records"
                    return result
                from dataclasses import replace

                fresh = replace(merged, scalars=(), rows=merged.rows[len(shaped.rows):],
                                keys=merged.keys[len(shaped.keys):], items=merged.items[len(shaped.items):])
                page_result.verdict = Verdict.PASSED
                await self._record(call, built, response, fresh, check, read_at, validator, page_result, verb="call",
                                   first_row=len(shaped.rows))
                result.rows.extend(page_result.rows)
                result.evidence.extend(page_result.evidence)
                shaped = merged
            result.partial = result.partial or page_result.partial
            pages += 1
            cursor = self._relay_cursor(data, binding)
            if cursor is None:
                return result
            if call.pages is None:
                result.notes.append("the site has more results; only the first page was read")
                return result
            if pages >= min(call.pages or constants.PAGINATION_DEFAULT_PAGES, constants.PAGINATION_MAX_PAGES):
                result.partial = f"{len(shaped.rows)} rows from {pages} pages; stopped at the page limit"
                return result
            overrides = {"after": cursor}

    @staticmethod
    def _relay_cursor(data: Any, binding: GraphQlBinding) -> str | None:
        if "$after" not in binding.document or not isinstance(data, Mapping):
            return None
        for info in json_path_values(data, "$.data.*.pageInfo"):
            if isinstance(info, Mapping) and info.get("hasNextPage") and info.get("endCursor"):
                return str(info["endCursor"])
        return None

    @staticmethod
    def _graphql_target_missing(call: Call, data: Any) -> bool:
        paths = call.capability.output.source_paths
        if not isinstance(data, Mapping) or not paths:
            return False
        return all(v is None for v in json_path_values(data, paths[0]))

    def _graphql_errors(self, call: Call, result: RungResult, errors: Any, endpoint: str) -> None:
        codes = {str((e.get("extensions") or {}).get("code", "")).upper()
                 for e in errors if isinstance(e, Mapping)}
        message = error_message({"errors": errors})
        if codes & {"UNAUTHENTICATED", "FORBIDDEN"}:
            result.wall = wall_record(self.s, call, endpoint,
                                      WallKind.SIGN_IN if "UNAUTHENTICATED" in codes else WallKind.REFUSAL)
            result.failure = FailureClass.WRONG_STATE
        elif "BAD_USER_INPUT" in codes:
            result.failure = FailureClass.REJECTION
        elif unavailable(message):
            result.failure = FailureClass.GOAL_UNMET
        else:
            result.failure = result.failure or FailureClass.UNKNOWN
        result.detail = f"GraphQL errors: {message}"

    async def _graphql_write(self, call: Call, binding: GraphQlBinding, values: dict[str, Any],
                             derived: dict[str, str], secrets: dict[str, str], formats: dict[str, str],
                             session: bool, handle: str | None, result: RungResult) -> RungResult:
        if self.s.ledger is None:
            result.detail, result.descend = "a write needs the effect ledger, and none is configured", False
            result.refused = True
            return result
        commit = Commit(self.s, call)
        prior = await commit.prior()
        if prior is not None and prior.state is not EffectState.FAILED:
            return await already_committed(self.s, call, prior, result)
        built = self._credentialed(build_graphql(
            binding, call.capability.params, values, derived=derived, secrets=secrets, formats=formats,
            identity=call.capability.identity, purpose=Purpose.WRITE, intent_id=commit.intent_id), handle)
        try:
            await commit.put(EffectState.ATTEMPTING)
        except Exception as error:  # noqa: BLE001
            result.detail, result.descend = f"the effect ledger refused the send: {error}", False
            return result
        gate = arm_write(self.s, call.context, commit.intent_id, method="POST", url=built.request.url,
                         data=built.body_data)
        try:
            response = await self.send(call, built.request, write=True, session=session, result=result)
        finally:
            if gate is not None:
                gate.clear(commit.intent_id)
        result.descend = False
        if isinstance(response, RungResult):
            await commit.put(EffectState.UNCONFIRMED if result.sent else EffectState.FAILED)
            return await self._failed(call, result, built, "commit")
        result.sent = True
        judged = await self._judge(call, built, response, result, items_path=None)
        data = parse_body(response)
        errors = data.get("errors") if isinstance(data, Mapping) else None
        if judged is None or errors:
            result.verdict = Verdict.UNSURE if judged is not None or response.status >= 500 else Verdict.FAILED
            if errors:
                self._graphql_errors(call, result, errors, binding.endpoint)
            await commit.put(EffectState.UNCONFIRMED if result.verdict is Verdict.UNSURE else EffectState.FAILED)
            return await self._failed(call, result, built, "commit", response=response)
        data, shaped, check, read_at, validator = judged
        records = await self._record(call, built, response, shaped, check, read_at, validator, result, verb="commit")
        if result.verdict is Verdict.PASSED:
            await commit.put(EffectState.CONFIRMED, read_back=records[0].id)
        else:
            await commit.put(EffectState.UNCONFIRMED)
        return result

    # -- UCP --------------------------------------------------------------------------------

    async def ucp(self, call: Call, binding: UcpBinding, result: RungResult) -> RungResult:
        """Call one capability of a business profile over its declared transport (§12.1.1)."""

        capability = call.capability
        if capability.side_effect.is_write:
            result.detail, result.descend = "a UCP cart or checkout write goes through the write protocol", False
            result.refused = True
            return result
        operation = _UCP_OPS.get(binding.capability)
        if operation is None:
            raise Infeasible(f"no operation is defined for {binding.capability}")
        if not self.s.options.ucp_agent_profile:  # required on every UCP request (REST header and MCP meta)
            raise Infeasible("UCP needs this agent's profile URL (ucp_agent_profile), and none is configured")
        manifest = await self.s.egress.fetch(FetchRequest(url=binding.manifest, headers={"Accept": "application/json"},
                                                          purpose=Purpose.DISCOVERY))
        document = parse_body(manifest)
        endpoint = self._ucp_endpoint(document, binding)
        if manifest.status != 200 or endpoint is None:
            raise Infeasible("the business profile no longer offers this capability", drift=True)
        decision = check_act(self.s, call.context, side_effect=capability.side_effect, target=endpoint,
                             capability=capability, args=call.args, validated=call.validated,
                             also=frozenset({origin_of(endpoint)}))
        if decision.outcome != "allow":
            result.detail, result.descend, result.refused = refusal(decision), False, True
            return result
        values = call.values()
        method, path, tool = operation
        if binding.transport is Transport.MCP:
            return await self._ucp_mcp(call, binding, endpoint, tool, values, result)
        if binding.transport is not Transport.REST:
            raise Infeasible(f"the {binding.transport.value} transport is not supported")
        url = endpoint.rstrip("/") + path
        if "{id}" in url:
            if not values.get("id"):
                raise BuildError("an order needs its id")
            from urllib.parse import quote

            url = url.replace("{id}", quote(str(values["id"]), safe=""))
        body = self._ucp_body(binding.capability, values) if method == "POST" else None
        headers = {"Accept": "application/json", "Request-Id": uuid.uuid4().hex,
                   "UCP-Agent": f'profile="{self.s.options.ucp_agent_profile}"'}
        if body is not None:
            headers["Content-Type"] = "application/json"
        pages = 0
        shaped: Shaped | None = None
        while True:
            data_bytes = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
            built = BuiltRequest(request=FetchRequest(url=url, method=method, headers=headers, body=data_bytes,
                                                      identity=capability.identity, purpose=Purpose.READ),
                                 body_data=body, record_url=url)
            page_result = result if pages == 0 else RungResult(Verdict.FAILED, rung=result.rung, label=result.label)
            response = await self._fetch_read(call, built, session=False, result=page_result)
            if isinstance(response, RungResult):
                if pages:
                    result.partial = f"stopped after {pages} pages: {response.detail}"
                    return result
                return await self._failed(call, response, built, "call")
            data = parse_body(response)
            business = self._ucp_outcome(data)
            if business is not None and pages == 0:
                page_result.failure = business[0]
                page_result.detail = f"the shop answered: {business[1]}"
                return await self._failed(call, page_result, built, "call", response=response)
            judged = await self._judge(call, built, response, page_result, items_path="$.products")
            if judged is None:
                if pages:
                    result.partial = f"stopped after {pages} pages: {page_result.detail}"
                    return result
                return await self._failed(call, page_result, built, "call", response=response)
            data, page_shaped, check, read_at, validator = judged
            if shaped is None:
                shaped = page_shaped
                await self._record(call, built, response, shaped, check, read_at, validator, page_result, verb="call")
            else:
                merged, new = extend(shaped, page_shaped)
                if not new:
                    break
                from dataclasses import replace

                fresh = replace(merged, scalars=(), rows=merged.rows[len(shaped.rows):],
                                keys=merged.keys[len(shaped.keys):], items=merged.items[len(shaped.items):])
                page_result.verdict = Verdict.PASSED
                await self._record(call, built, response, fresh, check, read_at, validator, page_result, verb="call",
                                   first_row=len(shaped.rows))
                result.rows.extend(page_result.rows)
                result.evidence.extend(page_result.evidence)
                shaped = merged
            pages += 1
            paging = data.get("pagination") if isinstance(data, Mapping) else None
            if not (isinstance(paging, Mapping) and paging.get("has_next_page") and paging.get("cursor")):
                return result
            if call.pages is None:
                result.notes.append("the shop has more results; only the first page was read")
                return result
            if pages >= min(call.pages or constants.PAGINATION_DEFAULT_PAGES, constants.PAGINATION_MAX_PAGES):
                break
            assert body is not None
            body = {**body, "pagination": {**body.get("pagination", {}), "cursor": paging["cursor"]}}
        result.partial = f"{len(shaped.rows)} rows from {pages} pages; stopped at the page limit"
        return result

    @staticmethod
    def _ucp_endpoint(document: Any, binding: UcpBinding) -> str | None:
        ucp = document.get("ucp") if isinstance(document, Mapping) else None
        if not isinstance(ucp, Mapping):
            return None
        services = ucp.get("services")
        capabilities = ucp.get("capabilities")
        if not isinstance(services, Mapping) or not isinstance(capabilities, Mapping) \
                or binding.capability not in capabilities:
            return None
        name = max((s for s in services if binding.capability == s or binding.capability.startswith(f"{s}.")),
                   key=len, default=None)
        for entry in services.get(name) or () if name else ():
            if isinstance(entry, Mapping) and entry.get("transport") == binding.transport.value \
                    and isinstance(entry.get("endpoint"), str):
                return str(entry["endpoint"])
        return None

    @staticmethod
    def _ucp_body(capability: str, values: Mapping[str, Any]) -> dict[str, Any]:
        if capability.endswith("catalog.search"):
            body = {"query": values.get("query")} if values.get("query") else {}
            body |= {k: values[k] for k in ("filters", "context") if values.get(k)}
            return body
        return {k: v for k, v in values.items() if k in ("ids", "filters", "context")}

    @staticmethod
    def _ucp_outcome(data: Any) -> tuple[FailureClass, str] | None:
        """A business error inside a 200: UCP says to check messages before anything else."""

        if not isinstance(data, Mapping):
            return None
        ucp = data.get("ucp")
        status = ucp.get("status") if isinstance(ucp, Mapping) else None
        errors = [m for m in data.get("messages") or () if isinstance(m, Mapping) and m.get("type") == "error"]
        if status != "error" and not errors:
            return None
        text = "; ".join(f"{m.get('code', '')}: {m.get('content', '')}" for m in errors) or "error"
        failure = FailureClass.GOAL_UNMET if unavailable(text) or "out_of_stock" in text else FailureClass.REJECTION
        return failure, text[:500]

    async def _ucp_mcp(self, call: Call, binding: UcpBinding, endpoint: str, tool: str,
                       values: Mapping[str, Any], result: RungResult) -> RungResult:
        if self.s.mcp is None:
            raise Infeasible("no MCP caller is configured")
        arguments: dict[str, Any] = {"meta": {"ucp-agent": {"profile": self.s.options.ucp_agent_profile}}}
        if tool == "get_order":
            arguments["id"] = values.get("id")
        else:
            arguments["catalog"] = self._ucp_body(binding.capability, values)
        reply = await self.s.mcp.call_endpoint(endpoint, tool, arguments, intent_id=None,
                                               identity=call.capability.identity,
                                               timeout_s=call.timeout(self.s.clock))
        response = FetchResponse(status=200 if not reply.is_error else 500, url=endpoint,
                                 headers={"content-type": "application/json"},
                                 body=json.dumps(reply.structured if reply.structured is not None
                                                 else {"text": reply.text}).encode())
        built = BuiltRequest(request=FetchRequest(url=endpoint), body_data=None, record_url=endpoint)
        if reply.refused or reply.lost or reply.auth_required:
            result.detail = reply.detail or "the shop's MCP endpoint did not answer"
            result.failure = FailureClass.LOSS if reply.lost else FailureClass.UNKNOWN
            return await self._failed(call, result, built, "call")
        business = self._ucp_outcome(reply.structured)
        if business is not None:
            result.failure, result.detail = business[0], f"the shop answered: {business[1]}"
            return await self._failed(call, result, built, "call", response=response)
        judged = await self._judge(call, built, response, result, items_path="$.products")
        if judged is None:
            return await self._failed(call, result, built, "call", response=response)
        data, shaped, check, read_at, validator = judged
        await self._record(call, built, response, shaped, check, read_at, validator, result, verb="call")
        return result

    # -- MCP ------------------------------------------------------------------------------------

    async def mcp(self, call: Call, binding: McpBinding, result: RungResult) -> RungResult:
        """A tool of an admitted server, judged by its structured output (§12.1)."""

        capability = call.capability
        if self.s.mcp is None:
            raise Infeasible("no MCP caller is configured")
        server = await self.s.servers.get_server(binding.server) if self.s.servers is not None else None
        if server is None or not server.artifact.startswith(("http://", "https://")):
            raise Infeasible("the server is not admitted (or is not an HTTP server)")
        if server.revoked:
            result.detail, result.descend = "the server was revoked", False
            return result
        if not self._allowed(call, server.artifact, result, also=frozenset({origin_of(server.artifact)})):
            return result
        arguments: dict[str, Any] = {}
        for param in capability.params:
            bound = call.args.get(param.name)
            if bound is None:
                continue
            if bound.handle is not None:
                raise Infeasible("a tool never receives a secret")
            for ref in param.maps_to:
                if isinstance(ref, McpArg):
                    arguments[ref.name] = jsonable(bound.value)
        commit = None
        if capability.side_effect.is_write:
            if self.s.ledger is None:
                result.detail, result.descend = "a write needs the effect ledger, and none is configured", False
                return result
            commit = Commit(self.s, call)
            prior = await commit.prior()
            if prior is not None and prior.state is not EffectState.FAILED:
                return await already_committed(self.s, call, prior, result)
            try:
                await commit.put(EffectState.ATTEMPTING)
            except Exception as error:  # noqa: BLE001
                result.detail, result.descend = f"the effect ledger refused the send: {error}", False
                return result
        built = BuiltRequest(request=FetchRequest(url=server.artifact), body_data=None, record_url=server.artifact)
        reply = await self.s.mcp.call(binding.server, binding.tool, arguments,
                                      intent_id=commit.intent_id if commit else None,
                                      identity=capability.identity, timeout_s=call.timeout(self.s.clock))
        result.acted = not reply.refused
        verb = "commit" if commit else "call"
        if reply.refused or reply.auth_required or reply.lost:
            if commit is not None:
                result.descend = False
                await commit.put(EffectState.UNCONFIRMED if reply.lost else EffectState.FAILED)
            result.detail = reply.detail or "the tool could not be called"
            if reply.lost:
                result.failure = FailureClass.LOSS
                if commit is not None:
                    result.verdict, result.sent = Verdict.UNSURE, True
                    result.detail += "; the write may have landed: read it back before anything else"
            elif reply.auth_required:
                result.failure = FailureClass.WRONG_STATE
                result.wall = wall_record(self.s, call, server.artifact, WallKind.SIGN_IN)
            else:
                result.failure = FailureClass.UNKNOWN
                result.drift = "changed" in reply.detail
            return await self._failed(call, result, built, verb)
        data = reply.structured
        if data is None and reply.text:
            try:
                data = json.loads(reply.text)
            except ValueError:
                data = {"text": reply.text}
        response = FetchResponse(status=500 if reply.is_error else 200, url=server.artifact,
                                 headers={"content-type": "application/json"},
                                 body=json.dumps(jsonable(data)).encode())
        if commit is not None:
            result.sent, result.descend = True, False
        if reply.is_error:
            message = reply.text or error_message(data)
            result.failure = classify(Signs(message=message, field_errors=field_errors(data, capability.params),
                                            status=400 if field_errors(data, capability.params) else None))
            result.detail = f"the tool reported an error: {message[:500]}"
            if commit is not None:
                result.verdict = Verdict.UNSURE
                result.detail += "; read the write back before anything else"
                await commit.put(EffectState.UNCONFIRMED)
            return await self._failed(call, result, built, verb, response=response)
        check = await self.s.verifier.check(result_expected(call), VerifyContext(response=response))
        result.verdict = check.verdict
        if check.verdict is not Verdict.PASSED:
            result.detail = check.detail
        if capability.output.schema_ and reply.structured is not None:
            errors = schema_problems(capability.output.schema_, reply.structured)
            if errors:
                result.verdict, result.drift = Verdict.FAILED, True
                result.failure = FailureClass.UNKNOWN
                result.detail = f"the result does not match the tool's output schema: {errors[0]}"
                if commit is not None:
                    result.verdict = Verdict.UNSURE
                    await commit.put(EffectState.UNCONFIRMED)
                return await self._failed(call, result, built, verb, response=response)
        shaped = shape(data, capability.output)
        result.data = data
        contradictions = echo_contradictions(shaped.row_data(), capability.params, call.args)
        if contradictions and commit is None:
            result.verdict = Verdict.UNSURE
            result.detail = f"the server may have ignored a filter: {'; '.join(contradictions)}"
        records = await self._record(call, built, response, shaped, check, self.s.clock.now(), None, result,
                                     verb=verb)
        if reply.next_cursor:
            result.notes.append("the tool has more results; only the first page was read")
        if commit is not None:
            if result.verdict is Verdict.PASSED:
                await commit.put(EffectState.CONFIRMED, read_back=records[0].id)
            else:
                await commit.put(EffectState.UNCONFIRMED)
        return result

    # -- static -----------------------------------------------------------------------------

    async def static(self, call: Call, binding: StaticBinding, result: RungResult) -> RungResult:
        """A value held with the command: read when it was discovered, not now."""

        capability = call.capability
        read_at = (capability.validation.validated_at or capability.provenance.discovered_at or _NEVER_READ)
        data = thaw_json(binding.value)
        body = json.dumps(jsonable(data)).encode()
        url = capability.provenance.interface or f"https://{capability.site}/"
        response = FetchResponse(status=200, url=url, headers={"content-type": "application/json"}, body=body)
        check = await self.s.verifier.check(result_expected(call), VerifyContext(response=response))
        result.verdict, result.acted = check.verdict, True
        if check.verdict is not Verdict.PASSED:
            result.detail = check.detail
        shaped = shape(data, capability.output)
        built = BuiltRequest(request=FetchRequest(url=url), body_data=None, record_url=url)
        await self._record(call, built, response, shaped, check, read_at, None, result, verb="read")
        result.notes.append("a value held with the command, not read from the site now")
        return result


def result_expected(call: Call) -> Expectation:
    """The command's postcondition with references resolved (a response status by default)."""

    from .verify import resolve_expectation

    expect = call.capability.expected
    if not expect.exact_parts():
        for condition in call.capability.post:
            if condition.expect is not None and condition.expect.is_exact:
                expect = condition.expect
                break
    return resolve_expectation(expect, call.args)


async def already_committed(services: Services, call: Call, prior: Any, result: RungResult) -> RungResult:
    """An intent found in the ledger is not sent again; what happened to it is reported."""

    result.sent, result.descend, result.acted = True, False, False
    if prior.state is EffectState.CONFIRMED:
        result.verdict = Verdict.PASSED
        result.notes.append(f"already committed as {prior.intent_id}; not sent again")
    else:
        result.verdict = Verdict.UNSURE
        result.failure = FailureClass.LOSS
        result.detail = (f"an earlier send of this write is {prior.state.value}; read the site back before anything "
                         "else. Nothing was sent now")
    evidence = await services.recorder.record(
        call.context, rung=result.rung or call.capability.rung, capability=call.capability.id,
        action=action_summary("commit", "not sent: already in the effect ledger", call.args),
        check=CheckOutcome(post=result.verdict, detail=clip(result.detail or result.notes[-1])))
    result.evidence.append(evidence)
    return result
