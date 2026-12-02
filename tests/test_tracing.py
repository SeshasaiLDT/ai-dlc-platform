"""AIDLC-64: one task, one trace, across API, orchestration, A2A, tools and model calls.

The execution path is the real one (planning, recovery, orchestrator, A2A client, DynamoDB
and S3 adapters). Only the remote agent and the AWS clients are controlled doubles.
"""

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest
import test_recovery
from support.operational_backend import TABLE
from test_gateway import USER, A
from test_planning import step
from test_task_execution import PEER, STEPS, World, run

from ai_dlc.adapters.observability.dynamodb import DynamoDbTraceStore
from ai_dlc.adapters.orchestrator.host import Dependencies, RuntimeApp
from ai_dlc.application.agent_harness import (
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    Invocation,
    create_agent_context,
)
from ai_dlc.application.gateway.context import AuthenticatedRuntimeSelection
from ai_dlc.application.gateway.router import GatewayTelemetryEvent
from ai_dlc.application.observability.ids import attempt_span_id, execution_span_id
from ai_dlc.application.observability.logs import GatewayLogSink, SpanLogSink, log_event
from ai_dlc.application.observability.trace_query import TraceQueryService, TraceRequest
from ai_dlc.application.observability.tracing import (
    ExecutionTraceObserver,
    InMemorySpanSink,
    Span,
    TracedModelProvider,
    TracedToolProvider,
    Tracer,
    TracingTelemetry,
)
from ai_dlc.application.workspace.ports import WorkspaceError

AID = A.initiative.id


class Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, json.loads(record.getMessage())))


def logger(name):
    handler = Lines()
    log = logging.getLogger(f"test.{name}.{id(handler)}")
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    return log, handler


class Traced:
    """The task-execution world with tracing attached the way the composition root does."""

    def __init__(self, tmp_path, monkeypatch, **options):
        self.w = World(tmp_path, monkeypatch, **options)
        self.memory = InMemorySpanSink()
        self.log, self.lines = logger("trace")
        self.store = DynamoDbTraceStore(self.w.backend.dynamodb, TABLE)
        self.tracer = Tracer(self.memory, self.store, SpanLogSink(self.log), clock=self.w.f.clock)
        self.w.f.orchestrator.tracer = self.tracer
        self.w.tasks = self.stack()

    def stack(self):
        """A fresh service stack *and* a fresh observer, as another worker process has."""
        tasks = self.w.stack()
        tasks.recovery.observers = (ExecutionTraceObserver(self.tracer),)
        return tasks

    def traces(self, tasks=None):
        tasks = tasks or self.w.tasks
        return TraceQueryService(tasks.workspaces, tasks.recovery, self.store)

    def named(self, name):
        return [span for span in self.memory.spans if span.name == name]


def by_id(spans):
    return {span.span_id: span for span in spans}


def test_a_single_task_is_one_trace_from_api_to_agent(tmp_path, monkeypatch):
    t = Traced(tmp_path, monkeypatch)
    app = RuntimeApp(
        Dependencies(
            SimpleNamespace(authenticate=lambda _: USER),
            t.w.f.orchestrator,
            workspaces=t.w.workspaces,
            tasks=t.w.tasks,
            traces=t.traces(),
            tracer=t.tracer,
        )
    )

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://host",
            headers={"Authorization": "Bearer x"},
        ) as client:

            async def post(operation, request):
                response = await client.post(
                    "/invocations", json={"operation": operation, "request": request}
                )
                assert response.status_code == 200, response.text
                return response.json(), response.headers

            workspace, headers = await post("workspace.create", {"initiative_id": AID, "name": "W"})
            assert len(headers["x-request-id"]) == 32 and len(headers["x-trace-id"]) == 32
            base = {"initiative_id": AID, "workspace_id": workspace["workspace_id"]}
            task, _ = await post("task.create", {**base, "title": "Investigate"})
            ref = {**base, "task_id": task["task_id"]}
            await post("task.submit_plan", {**ref, "steps": STEPS})
            started, start_headers = await post("task.start", ref)
            done, resume_headers = await post("task.resume", ref)
            trace, _ = await post("task.trace", ref)
            return ref, started, done, trace, start_headers, resume_headers

    ref, started, done, view, start_headers, resume_headers = run(scenario())
    trace_id = started["execution"]["trace_id"]
    execution_id = started["task"]["execution_id"]
    assert done["task"]["state"] == "completed"
    # The caller receives the execution's trace ID on every call that touches it.
    assert start_headers["x-trace-id"] == resume_headers["x-trace-id"] == trace_id

    assert (view["trace_id"], view["execution_id"], view["task_id"]) == (
        trace_id,
        execution_id,
        ref["task_id"],
    )
    assert view["correlation_id"] == ref["task_id"] and view["execution_state"] == "succeeded"
    spans = [Span.model_validate(item) for item in view["spans"]]
    assert {span.trace_id for span in spans} == {trace_id}
    assert {span.initiative_id for span in spans} == {AID}
    assert [span.start for span in spans] == sorted(span.start for span in spans)
    names = sorted(span.name for span in spans)
    assert names == sorted(
        ["execution.admitted", "execution.resume", "api.request", "api.request"]
        + ["step.attempt"] * 2
        + ["a2a.dispatch"] * 2
    )

    index = by_id(spans)
    root = next(span for span in spans if span.name == "execution.admitted")
    assert root.span_id == execution_span_id(trace_id, execution_id) and root.parent_span_id is None
    (resume,) = [span for span in spans if span.name == "execution.resume"]
    assert resume.parent_span_id == root.span_id and resume.status == "ok"
    # Spans that start at the same instant have no defined order; pair them by step.
    attempts = sorted(
        (s for s in spans if s.name == "step.attempt"), key=lambda s: s.attributes["step_id"]
    )
    assert [a.attributes["step_id"] for a in attempts] == ["inspect", "verify"]
    assert [a.attributes["capability"] for a in attempts] == ["investigation", "verification"]
    for attempt, wire in zip(attempts, t.w.f.calls, strict=True):
        assert attempt.parent_span_id == resume.span_id
        assert attempt.attributes["agent_id"] == "dynamic" and attempt.status == "ok"
        assert attempt.span_id == attempt_span_id(trace_id, attempt.task_id, 1)
        (dispatch,) = [s for s in spans if s.parent_span_id == attempt.span_id]
        assert dispatch.name == "a2a.dispatch" and dispatch.attributes["mode"] == "send"
        assert attempt.start <= dispatch.start <= dispatch.end <= attempt.end
        # The agent receives the same trace, correlation and task identifiers on the wire.
        lineage = test_recovery.json_format.MessageToDict(wire.metadata)["ai_dlc"]
        assert lineage["trace_id"] == trace_id == dispatch.trace_id
        assert lineage["correlation_id"] == dispatch.correlation_id == ref["task_id"]
        assert dispatch.task_id == attempt.task_id
        assert lineage["session_id"] == dispatch.execution_id == execution_id
        assert "parent_span_id" not in lineage  # the A2A contract is unchanged
    api = [span for span in spans if span.name == "api.request"]
    assert sorted(span.attributes["operation"] for span in api) == ["task.resume", "task.start"]
    assert all(span.parent_span_id == root.span_id for span in api)
    assert all(span.parent_span_id is None or span.parent_span_id in index for span in spans)


def test_resumed_and_retried_work_continues_the_same_lineage(tmp_path, monkeypatch):
    t = Traced(tmp_path, monkeypatch)
    ref = t.w.task(steps=[step("a"), step("b", deps=("a",))])
    t.w.f.modes.extend(["rejected", "pending"])
    run(t.w.tasks.resume(ref, USER))  # a: rejected (retry), b: blocked
    t.w.f.clock.advance(3)
    run(t.stack().resume(ref, USER))  # another worker: a retried and pending -> uncertain
    final = run(t.stack().resume(ref, USER))  # a third: reconciles a, runs b
    assert final.task.state == "completed"

    trace_id, execution_id = final.execution["trace_id"], final.task.execution_id
    spans = t.traces().task_trace(TraceRequest(**ref.model_dump(), limit=100), USER).spans
    assert {span.trace_id for span in spans} == {trace_id}
    root = execution_span_id(trace_id, execution_id)
    passes = sorted(
        (span for span in spans if span.name == "execution.resume"),
        key=lambda span: span.attributes["revision"],
    )
    assert len({span.span_id for span in passes}) == 3
    assert [span.status for span in passes] == ["error", "uncertain", "ok"]
    assert all(span.parent_span_id == root for span in passes)

    task_a = final.execution["steps"][0]["task_id"]
    first, second = (attempt_span_id(trace_id, task_a, n) for n in (1, 2))
    index = by_id(spans)
    assert (index[first].status, index[first].error_code) == ("error", "remote_rejected")
    assert index[first].attributes["retry_eligible"] is True
    assert index[first].parent_span_id == passes[0].span_id
    # The retry is a new attempt of the same step, under the pass that made it.
    assert index[second].parent_span_id == passes[1].span_id
    assert (index[second].status, index[second].attributes["outcome"]) == (
        "uncertain",
        "uncertain",
    )
    assert index[second].attributes["remote_task_id"] == "remote-2"
    # Reconciliation by a later worker hangs off the attempt it resolved: no forked trace.
    (reconcile,) = [span for span in spans if span.name == "step.reconcile"]
    assert reconcile.parent_span_id == second and reconcile.status == "ok"
    task_b = final.execution["steps"][1]["task_id"]
    dispatches = sorted(
        (s.attributes["mode"], s.parent_span_id) for s in spans if s.name == "a2a.dispatch"
    )
    assert dispatches == sorted(
        [
            ("send", first),
            ("send", second),
            ("reconcile", second),
            ("send", attempt_span_id(trace_id, task_b, 1)),
        ]
    )
    (blocked,) = [span for span in spans if span.name == "step.blocked"]
    assert blocked.error_code == "dependency_failed" and blocked.parent_span_id == passes[0].span_id

    assert t.tracer.dropped == 0 and t.w.tasks.recovery.observer_failures == 0

    # Redelivering a persisted transition yields the same span, not a duplicate.
    before = len(spans)
    for span in t.memory.spans:
        t.store.record(span)
    again = t.traces().task_trace(TraceRequest(**ref.model_dump(), limit=100), USER).spans
    assert len(again) == before


def test_failures_cancellation_and_secrets_in_spans_and_logs(tmp_path, monkeypatch):
    t = Traced(tmp_path, monkeypatch)
    ref = t.w.task(steps=[step("a"), step("b")])
    t.w.f.modes.extend(["failed", "block"])

    async def scenario():
        worker = asyncio.create_task(t.w.tasks.resume(ref, USER))
        while len(t.w.f.calls) < 2:
            await asyncio.sleep(0.001)
        await t.stack().cancel(ref, USER)
        return await asyncio.wait_for(worker, 2)

    result = run(scenario())
    assert result.execution["steps"][0]["result"]["error"]["code"] == "remote_execution_failed"
    failed = next(s for s in t.named("step.attempt") if s.attributes["step_id"] == "a")
    assert (failed.status, failed.error_code) == ("error", "remote_execution_failed")
    assert failed.duration_ms >= 0 and failed.attributes["agent_id"] == "dynamic"
    assert t.named("execution.cancel_requested")
    interrupted = next(s for s in t.named("step.attempt") if s.attributes["step_id"] == "b")
    assert interrupted.status == "uncertain"

    # Every structured log line carries the identifiers; errors are WARNING.
    assert len(t.lines.lines) == len(t.memory.spans)
    for level, line in t.lines.lines:
        assert line["trace_id"] == result.execution["trace_id"]
        assert line["span_id"] and line["initiative_id"] == AID
        assert line["correlation_id"] == ref.task_id and "duration_ms" in line
        assert level == ("WARNING" if line["status"] == "error" else "INFO")
    # Nothing sensitive reaches a span, a log line or the trace store.
    everything = json.dumps([line for _, line in t.lines.lines]) + "".join(
        span.model_dump_json() for span in t.memory.spans
    )
    stored = json.dumps(
        [
            i
            for i in t.w.backend.dynamodb._tables[TABLE]["items"].values()
            if i["entity"]["S"] == "span"
        ]
    )
    record = t.w.tasks.recovery.repository.get(result.task.execution_id, initiative_id=AID)
    for secret in ("SECRET", "example.invalid", "Bearer", USER.subject_id, "first"):
        assert secret not in everything and secret not in stored
    assert record.steps[0].attempts[0].endpoint and "endpoint" not in everything
    assert "claim_token" not in everything


def context_for(t, ref):
    task = t.w.workspaces.get_task(ref, USER)
    trusted = t.w.f.planning.contexts.resolve(
        AuthenticatedRuntimeSelection(USER, AID, "runtime", task.task_id)
    )
    return create_agent_context(
        task_id="step-task",
        session_id=task.execution_id,
        authorization=trusted.resolution.authorization,
        request_id=task.task_id,
        correlation_id=task.task_id,
        trace_id=t.w.tasks.status(ref, USER).execution["trace_id"],
        metadata={"parent_span_id": "0123456789abcdef"},
    )


def test_tool_and_model_latency_and_errors_are_attributed_to_the_trace(tmp_path, monkeypatch):
    t = Traced(tmp_path, monkeypatch)
    ref = t.w.task()
    context = context_for(t, ref)

    def result(status, code=None):
        return ExecutionResult(
            status=status,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
            output={"answer": "PRIVATE OUTPUT"} if code is None else None,
            error=ExecutionError(code=code, message="PRIVATE MESSAGE") if code else None,
        )

    class Tools:
        async def list_tools(self, *, context):
            return ({"name": "jira.search"},)

        async def invoke_tool(self, name, request, *, context):
            t.w.f.clock.advance(0.25)
            if name == "boom":
                raise RuntimeError("PRIVATE EXCEPTION")
            return result(
                ExecutionStatus.FAILED if name == "jira.fail" else ExecutionStatus.SUCCEEDED,
                "provider_execution_failed" if name == "jira.fail" else None,
            )

    class Models:
        async def invoke_model(self, role, request, *, context):
            t.w.f.clock.advance(1.5)
            return result(ExecutionStatus.FAILED, "model_budget_exhausted")

    tools, models = TracedToolProvider(Tools(), t.tracer), TracedModelProvider(Models(), t.tracer)
    request = Invocation(input={"prompt": "PRIVATE PROMPT", "token": "PRIVATE CREDENTIAL"})
    start = len(t.memory.spans)
    assert run(tools.list_tools(context=context)) == ({"name": "jira.search"},)
    assert run(tools.invoke_tool("jira.search", request, context=context)).output
    assert run(tools.invoke_tool("jira.fail", request, context=context)).error.code
    with pytest.raises(RuntimeError):
        run(tools.invoke_tool("boom", request, context=context))
    assert run(models.invoke_model("reasoning", request, context=context)).error
    telemetry = TracingTelemetry(t.tracer)
    telemetry.record_event("model.usage_recorded", context=context)
    telemetry.record_event("not a code: PRIVATE", context=context)
    telemetry.record_metric("model.tokens.input", 12.0, context=context)
    telemetry.record_error(ExecutionError(code="tool_timeout", message="PRIVATE"), context=context)

    ok, failed, crashed, model, event, error = t.memory.spans[start:]
    for span in (ok, failed, crashed, model, event, error):
        assert span.trace_id == context.trace_id and span.correlation_id == ref.task_id
        assert span.execution_id == context.session_id and span.task_id == "step-task"
        assert span.parent_span_id == "0123456789abcdef" and span.initiative_id == AID
    assert (ok.kind, ok.status, ok.attributes) == ("tool", "ok", {"tool": "jira.search"})
    assert ok.duration_ms == failed.duration_ms == 250
    assert (failed.status, failed.error_code) == ("error", "provider_execution_failed")
    assert (crashed.status, crashed.error_code) == ("error", "interrupted")
    assert (model.kind, model.duration_ms) == ("model", 1500)
    assert (model.error_code, model.attributes) == (
        "model_budget_exhausted",
        {"model_role": "reasoning"},
    )
    assert event.attributes == {"event": "model.usage_recorded"}
    assert (error.status, error.error_code) == ("error", "tool_timeout")
    assert "PRIVATE" not in "".join(span.model_dump_json() for span in t.memory.spans)
    # They are served with the task's trace.
    names = [s.name for s in t.traces().task_trace(TraceRequest(**ref.model_dump()), USER).spans]
    assert names.count("tool.invoke") == 3 and names.count("model.invoke") == 1


def test_span_attributes_are_allowlisted_and_telemetry_never_breaks_execution(
    tmp_path, monkeypatch
):
    sink = InMemorySpanSink()

    class Broken:
        def record(self, span):
            raise RuntimeError("sink down")

    t = Traced(tmp_path, monkeypatch)
    tracer = Tracer(Broken(), sink, clock=t.w.f.clock)
    now = t.w.f.clock()
    span = tracer.emit(
        trace_id="trace-1", span_id="0" * 16, name="api.request", kind="api", start=now, end=now,
        error_code="has spaces and a message",
        attributes={
            "operation": "x" * 1000, "prompt": "secret", "authorization": "Bearer abc",
            "http_status": 200, "tool": {"nested": "object"}, "retry_eligible": True,
        },
    )  # fmt: skip
    assert span.attributes == {"operation": "x" * 256, "http_status": 200, "retry_eligible": True}
    assert span.error_code is None and sink.spans == [span] and tracer.dropped == 1
    # A malformed span is dropped, not raised.
    assert (
        tracer.emit(trace_id="bad id!", span_id="x", name="n", kind="api", start=now, end=now)
        is None
    )
    with pytest.raises(ValueError):
        Span(trace_id="t", span_id="0" * 16, name="n", kind="api", start=now, end=now,
             attributes={"prompt": "x"})  # fmt: skip

    # A failing sink and a failing observer leave the task flow untouched.
    t.w.f.orchestrator.tracer = tracer

    class BadObserver:
        def execution_saved(self, before, after):
            raise RuntimeError("observer down")

    t.w.tasks.recovery.observers = (BadObserver(), ExecutionTraceObserver(tracer))
    ref = t.w.task()
    assert run(t.w.tasks.resume(ref, USER)).task.state == "completed"
    assert t.w.tasks.recovery.observer_failures > 0
    assert {s.name for s in sink.spans} >= {"execution.resume", "step.attempt", "a2a.dispatch"}


def test_trace_retrieval_is_owner_only_and_initiative_scoped(tmp_path, monkeypatch):
    t = Traced(tmp_path, monkeypatch)
    ref = t.w.task(visibility="initiative")
    idle = t.w.task(steps=None)
    run(t.w.tasks.resume(ref, USER))
    traces = t.traces()
    request = TraceRequest(**ref.model_dump(), limit=2)

    def code(call):
        with pytest.raises(WorkspaceError) as error:
            call()
        return error.value.code

    first = traces.task_trace(request, USER)
    assert len(first.spans) == 2 and first.next_cursor
    rest = traces.task_trace(
        request.model_copy(update={"cursor": first.next_cursor, "limit": 100}), USER
    )
    assert len(first.spans) + len(rest.spans) == 6 and rest.next_cursor is None
    assert code(lambda: traces.task_trace(request, PEER)) == "authorization_failed"
    assert code(lambda: traces.task_trace(TraceRequest(**idle.model_dump()), USER)) == (
        "execution_required"
    )
    foreign = request.model_copy(update={"initiative_id": "initiative-beta"})
    assert code(lambda: traces.task_trace(foreign, USER)) == "authorization_failed"
    bad = request.model_copy(update={"cursor": "bm90LWEtY3Vyc29y"})
    assert code(lambda: traces.task_trace(bad, USER)) == "invalid_cursor"
    # The same trace ID under another initiative holds nothing; unscoped spans are not stored.
    assert t.store.list("initiative-beta", first.trace_id, limit=10, cursor=None).items == ()
    now = t.w.f.clock()
    t.store.record(
        Span(trace_id=first.trace_id, span_id="f" * 16, name="x", kind="event", start=now, end=now)
    )
    assert "f" * 16 not in {
        s.span_id for s in t.store.list(AID, first.trace_id, limit=100, cursor=None).items
    }
    broken = TraceQueryService(
        traces.workspaces, traces.recovery, SimpleNamespace(list=lambda *a, **k: 1 / 0)
    )
    assert code(lambda: broken.task_trace(request, USER)) == "trace_storage_failed"
    spans = [
        i
        for i in t.w.backend.dynamodb._tables[TABLE]["items"].values()
        if i["entity"]["S"] == "span"
    ]
    assert all(int(item["expires_at"]["N"]) > now.timestamp() for item in spans)


def test_gateway_and_application_logs_carry_correlation_identifiers():
    log, lines = logger("gateway")
    GatewayLogSink(log).record(
        GatewayTelemetryEvent("corr-1", "user-1", AID, "invoke", "jira.search", "success", 42)
    )
    log_event(
        log, "task.projected", trace_id="t1", correlation_id="corr-1", initiative_id=AID,
        error_code="bad code with spaces", password="hunter2",
        attributes={"state": "completed", "secret": "x"},
    )  # fmt: skip
    (_, gateway), (_, event) = lines.lines
    assert gateway["correlation_id"] == "corr-1" and gateway["initiative_id"] == AID
    assert (gateway["tool"], gateway["outcome"], gateway["duration_ms"]) == (
        "jira.search",
        "success",
        42,
    )
    assert "user-1" not in json.dumps(gateway)
    assert event == {
        "message": "task.projected",
        "trace_id": "t1",
        "correlation_id": "corr-1",
        "initiative_id": AID,
        "state": "completed",
    }
