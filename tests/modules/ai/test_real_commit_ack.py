"""Real TCP loss on named transaction boundaries with independent DB reads."""

import asyncio
import hashlib
import json
import os
import signal
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.db import authorization_http
from app.db.authorization_owner import _QUARANTINED
from app.db.session import engine, is_session_quarantined
from app.modules.ai.api import confirm as confirm_module
from app.modules.ai.models.operation_log import AiOperationLog
from app.modules.ai.models.prepared_action import AiPreparedAction
from app.modules.ai.schemas.confirm import ConfirmRequest
from tests.async_signals import wait_for_signal
from tests.fixture_session import FixtureSessionLocal as AsyncSessionLocal
from tests.modules.ai.pg_fault_proxy import CommitFault, PgFaultProxy
from tests.modules.ai.test_atomic_prepared_completion import (
    assert_success,
    count_real_handler,
    observe,
)
from tests.modules.ai.test_atomic_prepared_completion import (
    completion_case as completion_case,
)
from tests.modules.ai.test_completion_recovery_transaction import running_claim
from tests.modules.ai.test_preview_atomic_completion import authenticated_actor


def observe_action_write(connection, _cursor, _sql, _parameters, context, _many):
    statement = context.compiled.statement if context.compiled else None
    table = getattr(getattr(statement, "table", None), "name", None)
    if table not in {"ai_prepared_action", "ai_operation_log"}:
        return
    if not (
        getattr(statement, "is_update", False) or getattr(statement, "is_insert", False)
    ):
        return
    for parameters in context.compiled_parameters:
        if "status" in parameters:
            connection.info[
                "test_action_commit_status"
                if table == "ai_prepared_action"
                else "test_log_commit_status"
            ] = parameters["status"]
        if table == "ai_prepared_action" and "execute_tool_name" in parameters:
            connection.info["test_action_commit_tool"] = parameters["execute_tool_name"]


def clear_action_write(connection):
    connection.info.pop("test_action_commit_status", None)
    connection.info.pop("test_log_commit_status", None)
    connection.info.pop("test_action_commit_tool", None)


def commit_status(session, action):
    # Legacy claims flush at commit; fixed owners already issued typed DML.
    # Observe successful wire statements without issuing SQL in a closed proof.
    if action in session.dirty or action in session.new:
        return action.status
    key = (
        "test_action_commit_status"
        if isinstance(action, AiPreparedAction)
        else "test_log_commit_status"
    )
    return session.connection().info.get(key, action.status)


@asynccontextmanager
async def fault_sessions(case, monkeypatch, plan, *, match=None):
    async with PgFaultProxy(engine.url.host, engine.url.port or 5432) as proxy:
        proxied = create_async_engine(
            engine.url.set(host="127.0.0.1", port=proxy.listen_port),
            poolclass=NullPool,
            connect_args={"ssl": False},
        )
        factory = async_sessionmaker(proxied, expire_on_commit=False, autoflush=False)
        monkeypatch.setattr(authorization_http, "engine", proxied)
        previous_quarantine = set(_QUARANTINED)
        faults = [CommitFault(stage, mode) for stage, mode in plan]
        remaining = list(faults)
        drivers = set()

        def locate_commit(session):
            if session.bind is not proxied.sync_engine or not remaining:
                return
            drivers.add(session.connection().connection.driver_connection)
            observed = session.connection().info.get("test_action_commit_status")
            if observed == remaining[0].stage:
                proxy.arm(
                    session.connection().connection.driver_connection.get_server_pid(),
                    remaining.pop(0),
                )
                return
            if match is not None:
                if match(session):
                    pid = session.connection().connection.driver_connection.get_server_pid()
                    proxy.arm(pid, remaining.pop(0))
                return
            action = next(
                (
                    row
                    for row in session.identity_map.values()
                    if isinstance(row, AiPreparedAction)
                    and row.action_id == case.action_id
                ),
                None,
            )
            if (
                action is not None
                and commit_status(session, action) == remaining[0].stage
            ):
                pid = session.connection().connection.driver_connection.get_server_pid()
                proxy.arm(pid, remaining.pop(0))

        event.listen(proxied.sync_engine, "begin", clear_action_write)
        event.listen(proxied.sync_engine, "after_cursor_execute", observe_action_write)
        event.listen(Session, "before_commit", locate_commit)
        try:
            yield proxy, factory, faults
        finally:
            for fault in faults:
                fault.release.set()
            await proxy.disconnect_all()
            # Test teardown closes only this proxy's owned sockets. Production
            # keeps cancellation-resistant sessions quarantined until idle;
            # cleanup completion is not part of the response-time assertion.
            for driver in drivers:
                if not driver.is_closed():
                    driver.terminate()
            for key, entry in tuple(_QUARANTINED.items()):
                if key not in previous_quarantine and not entry[1].done():
                    # The owned sockets are now closed; release a driver waiting
                    # for cancellation acknowledgement before ending this loop.
                    entry[1].cancel()
            cleanups = [
                entry[2]
                for key, entry in tuple(_QUARANTINED.items())
                if key not in previous_quarantine
            ]
            if cleanups:
                _, pending = await asyncio.wait(cleanups, timeout=5)
                assert not pending, "Transport cleanup outlived released fault"
            event.remove(Session, "before_commit", locate_commit)
            event.remove(proxied.sync_engine, "begin", clear_action_write)
            event.remove(
                proxied.sync_engine, "after_cursor_execute", observe_action_write
            )
            await proxied.dispose()


async def expire_claim(case):
    async with AsyncSessionLocal() as db, db.begin():
        await db.execute(
            update(AiPreparedAction)
            .where(
                AiPreparedAction.action_id == case.action_id,
                AiPreparedAction.status == "running",
            )
            .values(execution_lease_expires_at=func.now() - text("interval '1 second'"))
        )


async def approve_via(case, factory):
    db = factory()
    try:
        actor = await authenticated_actor(db, tenant=case.tenant)
        return await confirm_module.confirm_tool(
            ConfirmRequest(confirmation_id=case.confirmation_id, action="approve"),
            db=db,
            current_user=actor,
        )
    finally:
        # Match get_db: a detached COMMIT still owns a quarantined session.
        if not is_session_quarantined(db):
            await db.close()


def source_fingerprint():
    root = Path(__file__).resolve().parents[3]
    paths = [
        "app/modules/ai/api/confirm.py",
        "app/db/authorization_ai_owner.py",
        "app/db/authorization_lifecycle_owner.py",
        "app/modules/ai/agents/gateway/authorization_execution.py",
        "app/modules/ai/service/authorization_execution_candidate.py",
        "app/modules/system/service/authorization_ai_tool_adapter.py",
        "app/modules/ai/agents/gateway/atomic_execution.py",
        "app/modules/ai/agents/gateway/preview_execution.py",
        "app/modules/ai/agents/gateway/preview_handoff.py",
    ]
    return {
        path: hashlib.sha256((root / path).read_bytes()).hexdigest() for path in paths
    }


async def acceptance_context(case):
    async with AsyncSessionLocal() as db:
        primary = dict(
            (
                await db.execute(
                    text(
                        "SELECT current_database() AS database, pg_is_in_recovery() AS standby, "
                        "system_identifier::text FROM pg_control_system()"
                    )
                )
            )
            .mappings()
            .one()
        )
        actions = list(
            await db.scalars(
                select(AiPreparedAction)
                .where(
                    AiPreparedAction.tenant_id == case.tenant.tenant_id,
                    AiPreparedAction.conversation_id == case.conversation_id,
                )
                .order_by(AiPreparedAction.action_id)
            )
        )
        logs = list(
            await db.scalars(
                select(AiOperationLog)
                .where(
                    AiOperationLog.tenant_id == case.tenant.tenant_id,
                    AiOperationLog.conversation_id == case.conversation_id,
                )
                .order_by(AiOperationLog.log_id)
            )
        )
    return {
        "tenant_id": str(case.tenant.tenant_id),
        "actor_id": str(case.tenant.actor_user_id),
        "conversation_id": str(case.conversation_id),
        "primary": primary,
        "source_files": await asyncio.to_thread(source_fingerprint),
        "ci_sha": os.environ.get("GITHUB_SHA"),
        "actions": [
            {
                "action_id": str(a.action_id),
                "confirmation_id": a.confirmation_id,
                "tool_call_id": a.execute_tool_call_id,
                "status": a.status,
            }
            for a in actions
        ],
        "logs": [
            {
                "log_id": str(row.log_id),
                "tool_call_id": row.tool_call_id,
                "trace_id": row.trace_id,
                "tool": row.tool_name,
                "status": row.status,
            }
            for row in logs
        ],
    }


async def record(tmp_path, case, faults, state, calls, elapsed):
    (tmp_path / "transport-evidence.json").write_text(
        json.dumps(
            {
                "context": await acceptance_context(case),
                "faults": [
                    {"stage": f.stage, "mode": f.mode, "events": f.events}
                    for f in faults
                ],
                "handler_calls": len(calls),
                "handler_transactions": calls,
                "user_count": len(state["user_ids"]),
                "action_status": state["action_status"],
                "operation_status": state["operation_status"],
                "elapsed_seconds": elapsed,
            },
            indent=2,
        ),
        encoding="utf8",
    )


@pytest.mark.parametrize(
    ("plan", "reject_result", "expected", "calls"),
    [
        ([("running", "drop_before")], False, "pending_confirmation", 0),
        ([("running", "drop_after")], False, "running", 0),
        ([("succeeded", "drop_before")], False, "running", 1),
        ([("succeeded", "drop_after")], False, "succeeded", 1),
        ([("failed", "drop_before")], True, "running", 1),
        ([("failed", "drop_after")], True, "failed", 1),
        (
            [("succeeded", "drop_before"), ("failed", "drop_after")],
            False,
            "failed",
            1,
        ),
        (
            [("succeeded", "drop_before"), ("failed", "drop_before")],
            False,
            "running",
            1,
        ),
    ],
)
async def test_real_commit_loss_branches(
    completion_case, monkeypatch, tmp_path, plan, reject_result, expected, calls
):
    case = completion_case
    count_real_handler(case, monkeypatch, return_failure=reject_result)
    async with fault_sessions(case, monkeypatch, plan) as (_, factory, faults):
        started = time.monotonic()
        response = await asyncio.wait_for(approve_via(case, factory), 24)
        elapsed = time.monotonic() - started
        if len(plan) > 1:
            assert response.data.status == "running"
            assert not faults[1].reached.is_set()
            # The first unknown ACK cannot authorize immediate fencing. After
            # expiry, a separate fact-only transaction may attempt the fence.
            await expire_claim(case)
            await authorization_http.get_authorization_runtime().recovery.reconcile(
                case.confirmation_id, tenant=case.tenant
            )
        assert all(f.reached.is_set() for f in faults)
        state = await observe(case)
        await record(tmp_path, case, faults, state, case.calls, elapsed)
        assert state["action_status"] == expected
        assert len(case.calls) == calls
        if expected == "succeeded":
            assert_success(case, state)
        else:
            assert state["user_ids"] == []
            assert state["role_ids"] == []
            assert state["department_rows"] == []
        if expected in {"succeeded", "failed"}:
            assert response.data.status == (
                "running" if plan[0][0] in {"succeeded", "failed"} else expected
            )
            assert (await approve_via(case, factory)).data.status == expected
            assert len(case.calls) == calls
        else:
            assert response.data.status == "running"


@pytest.mark.parametrize("stage", ["running", "succeeded", "failed"])
async def test_silent_commit_ack_loss_has_bounded_response(
    completion_case, monkeypatch, tmp_path, stage
):
    case = completion_case
    count_real_handler(case, monkeypatch, return_failure=stage == "failed")
    async with fault_sessions(case, monkeypatch, [(stage, "hold_after")]) as (
        _,
        factory,
        faults,
    ):
        started = time.monotonic()
        request = asyncio.create_task(approve_via(case, factory))
        try:
            await faults[0].wait_for_fault(request)
            # COMMIT succeeded on PostgreSQL. The application has received
            # neither CommandComplete nor EOF, so only its own budget can end it.
            state = await observe(case)
            assert state["action_status"] == stage
            if stage == "succeeded":
                assert_success(case, state)
            else:
                assert state["user_ids"] == []
            done, _ = await asyncio.wait({request}, timeout=12)
            assert request in done, "COMMIT has no bounded response on silent ACK loss"
            assert request.result().data.status == "running"
            assert len(case.calls) == (0 if stage == "running" else 1)
            await record(
                tmp_path,
                case,
                faults,
                await observe(case),
                case.calls,
                time.monotonic() - started,
            )
        finally:
            faults[0].release.set()
            done, _ = await asyncio.wait({request}, timeout=5)
            if request not in done:
                request.cancel()
            await asyncio.wait({request}, timeout=5)


async def process_run(case, tmp_path, mode, *, proxy=None, fault=None, reject=False):
    request = {
        "mode": mode,
        "tenant_id": case.tenant.tenant_id,
        "actor_id": case.tenant.actor_user_id,
        "action_id": case.action_id,
        "confirmation_id": case.confirmation_id,
        "username": case.username,
        "stage": fault.stage if fault else None,
        "reject_result": reject,
    }
    request_path = tmp_path / f"{mode}-request.json"
    request_path.write_text(json.dumps(request), encoding="utf8")
    environment = {**os.environ, "PYTHONUNBUFFERED": "1"}
    if proxy:
        environment["DATABASE_URL"] = engine.url.set(
            host="127.0.0.1", port=proxy.listen_port
        ).render_as_string(hide_password=False)
    events = []
    ready = asyncio.Event()
    result = asyncio.Event()
    started = time.monotonic()
    with (tmp_path / f"{mode}-stderr.txt").open("wb") as errors:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.modules.ai.completion_process",
            str(request_path),
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=errors,
        )

        async def receive():
            while line := await process.stdout.readline():
                if not line.startswith(b"{"):
                    continue
                value = json.loads(line)
                value["elapsed"] = round(time.monotonic() - started, 3)
                events.append(value)
                if value["event"] == "ready":
                    ready.set()
                elif value["event"] == "result":
                    assert ready.is_set(), "Worker returned a result before ready"
                    result.set()
                elif value["event"] == "arm":
                    assert ready.is_set(), "Worker armed a fault before ready"
                    proxy.arm(value["pid"], fault)
                    process.stdin.write(b"armed\n")
                    await process.stdin.drain()

        receiver = asyncio.create_task(receive())
        killed = False
        try:
            # Cold imports, tool validation and authentication precede the
            # recovery call. EOF or a failed receiver must end either wait.
            await wait_for_signal(ready, receiver, f"{mode} worker ready", seconds=60)
            if fault:
                await wait_for_signal(
                    fault.reached, receiver, f"{fault.stage} COMMIT fault", seconds=30
                )
                assert not result.is_set(), "Worker returned before process termination"
                worker_pid = next(e["pid"] for e in events if e["event"] == "started")
                # Windows venv redirectors may have a different PID. Terminate
                # only the PID reported over this child's private stdout pipe.
                os.kill(worker_pid, signal.SIGTERM)
                killed = True
                await asyncio.wait_for(process.wait(), 10)
                fault.release.set()
            else:
                await wait_for_signal(result, receiver, "recovery result", seconds=30)
                assert await asyncio.wait_for(process.wait(), 10) == 0
            await asyncio.wait_for(receiver, 5)
        finally:
            if fault:
                fault.release.set()
            try:
                if process.returncode is None:
                    process.stdin.close()
                    process.kill()
                    await asyncio.wait_for(process.wait(), 10)
            finally:
                receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)
                (tmp_path / f"{mode}-events.json").write_text(
                    json.dumps({"killed": killed, "events": events}, indent=2),
                    encoding="utf8",
                )
    return events


@pytest.mark.parametrize("stage", ["running", "succeeded", "failed"])
@pytest.mark.parametrize("committed", [False, True])
async def test_real_process_death_then_cold_recovery(
    completion_case, tmp_path, stage, committed
):
    case = completion_case
    fault = CommitFault(stage, "hold_after" if committed else "hold_before")
    async with PgFaultProxy(engine.url.host, engine.url.port or 5432) as proxy:
        events = await process_run(
            case,
            tmp_path,
            "approve",
            proxy=proxy,
            fault=fault,
            reject=stage == "failed",
        )
    started = [e for e in events if e["event"] == "handler_started"]
    case.calls.extend((e["pid"], e["txid"]) for e in started)
    case.created_user_ids.extend(
        e["user_id"] for e in events if e["event"] == "handler_written"
    )
    assert len(case.calls) == (0 if stage == "running" else 1)
    # Time passage is a controlled DB fixture, not a lease takeover. The old
    # process is dead and all proxy connections have been closed first.
    async with AsyncSessionLocal() as db, db.begin():
        await db.execute(
            update(AiPreparedAction)
            .where(
                AiPreparedAction.action_id == case.action_id,
                AiPreparedAction.status == "running",
            )
            .values(execution_lease_expires_at=func.now() - text("interval '1 second'"))
        )
    recovered = await process_run(case, tmp_path, "recover")
    assert not any(e["event"].startswith("handler_") for e in recovered)
    disposition = next(e["disposition"] for e in recovered if e["event"] == "result")
    expected = (
        "unknown"
        if stage == "running" and not committed
        else "succeeded"
        if stage == "succeeded" and committed
        else "failed"
    )
    assert disposition == expected
    state = await observe(case)
    if expected == "succeeded":
        assert_success(case, state)
    else:
        assert state["user_ids"] == []
        assert state["action_status"] == (
            "pending_confirmation" if expected == "unknown" else "failed"
        )
    await record(tmp_path, case, [fault], state, case.calls, 0)


async def test_live_uncommitted_transaction_keeps_recovery_unknown(
    completion_case, monkeypatch, tmp_path
):
    case = completion_case
    count_real_handler(case, monkeypatch)
    async with fault_sessions(case, monkeypatch, [("succeeded", "hold_before")]) as (
        _,
        factory,
        faults,
    ):
        request = asyncio.create_task(approve_via(case, factory))
        try:
            await faults[0].wait_for_fault(request)
            started = time.monotonic()
            outcome = await confirm_module.reconcile_prepared_completion(
                case.confirmation_id, tenant=case.tenant
            )
            assert outcome.disposition == "unknown"
            assert time.monotonic() - started < 4
            state = await observe(case)
            assert state["action_status"] == state["operation_status"] == "running"
            assert state["user_ids"] == [] and len(case.calls) == 1
            await record(
                tmp_path, case, faults, state, case.calls, time.monotonic() - started
            )
        finally:
            faults[0].release.set()
            await asyncio.wait_for(request, 12)
        assert (await observe(case))["action_status"] == "running"
        await expire_claim(case)
        outcome = (
            await authorization_http.get_authorization_runtime().recovery.reconcile(
                case.confirmation_id, tenant=case.tenant
            )
        )
        assert outcome.disposition == "failed"
        assert (await observe(case))["action_status"] == "failed"
        assert len(case.calls) == 1


async def test_server_processing_commit_keeps_recovery_unknown(
    completion_case, monkeypatch, tmp_path
):
    case = completion_case
    count_real_handler(case, monkeypatch)
    # A deferred constraint executes inside server COMMIT, after all application
    # statements. A separate session holds its advisory lock as an event barrier.
    identifier = "ack_gate_" + uuid4().hex
    assert identifier.isascii() and identifier.replace("_", "").isalnum()
    async with engine.connect() as gate:
        await gate.execute(
            text("SELECT pg_advisory_lock(:key)"), {"key": case.action_id}
        )
        await gate.execute(
            text(
                "CREATE FUNCTION "
                + identifier
                + "() RETURNS trigger LANGUAGE plpgsql AS $$ "
                "BEGIN PERFORM set_config('lock_timeout', '10s', true); "
                "PERFORM pg_advisory_xact_lock(NEW.action_id); RETURN NEW; END $$"
            )
        )
        await gate.execute(
            text(
                "CREATE CONSTRAINT TRIGGER "
                + identifier
                + " AFTER UPDATE ON ai_prepared_action DEFERRABLE INITIALLY DEFERRED "
                "FOR EACH ROW WHEN (NEW.status = 'succeeded') EXECUTE FUNCTION "
                + identifier
                + "()"
            )
        )
        await gate.commit()
        try:
            async with fault_sessions(
                case, monkeypatch, [("succeeded", "hold_after")]
            ) as (_, factory, faults):
                request = asyncio.create_task(approve_via(case, factory))
                try:
                    await faults[0].wait_for_arm(request)
                    await wait_for_signal(
                        faults[0].sent, request, "COMMIT sent", seconds=5
                    )
                    pid = faults[0].backend_pid
                    async with asyncio.timeout(3):
                        while True:
                            waiting = await gate.scalar(
                                text(
                                    "SELECT wait_event FROM pg_stat_activity "
                                    "WHERE pid = :pid AND pg_backend_pid() "
                                    "= ANY(pg_blocking_pids(pid))"
                                ),
                                {"pid": pid},
                            )
                            await gate.commit()
                            if waiting == "advisory":
                                break
                            await asyncio.sleep(0.01)
                    faults[0].events.append(
                        "server_commit_waiting_on_deferred_constraint"
                    )
                    assert not faults[0].reached.is_set()
                    started = time.monotonic()
                    outcome = await confirm_module.reconcile_prepared_completion(
                        case.confirmation_id, tenant=case.tenant
                    )
                    assert outcome.disposition == "unknown"
                    assert time.monotonic() - started < 4
                    state = await observe(case)
                    assert (
                        state["action_status"] == state["operation_status"] == "running"
                    )
                    assert not state["user_ids"]
                    await gate.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": case.action_id}
                    )
                    await gate.commit()
                    await wait_for_signal(
                        faults[0].reached, request, "COMMIT acknowledged", seconds=3
                    )
                    faults[0].release.set()
                    assert (await asyncio.wait_for(request, 8)).data.status == "running"
                    state = await observe(case)
                    assert (await approve_via(case, factory)).data.status == "succeeded"
                    assert_success(case, state)
                    assert len(case.calls) == 1
                    await record(
                        tmp_path,
                        case,
                        faults,
                        state,
                        case.calls,
                        time.monotonic() - started,
                    )
                finally:
                    await gate.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": case.action_id}
                    )
                    await gate.commit()
                    faults[0].release.set()
                    await asyncio.wait_for(request, 12)
        finally:
            await gate.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": case.action_id}
            )
            await gate.execute(
                text("DROP TRIGGER IF EXISTS " + identifier + " ON ai_prepared_action")
            )
            await gate.execute(text("DROP FUNCTION IF EXISTS " + identifier + "()"))
            await gate.commit()


async def test_committed_result_stays_unknown_when_primary_unreachable(
    completion_case, monkeypatch, tmp_path
):
    case = completion_case
    count_real_handler(case, monkeypatch)
    async with fault_sessions(case, monkeypatch, [("succeeded", "hold_after")]) as (
        proxy,
        factory,
        faults,
    ):
        request = asyncio.create_task(approve_via(case, factory))
        await faults[0].wait_for_fault(request)
        proxy.unavailable = True
        faults[0].release.set()
        response = await asyncio.wait_for(request, 12)
        assert response.data.status == "running"
        assert_success(case, await observe(case))
        proxy.unavailable = False
        assert (await approve_via(case, factory)).data.status == "succeeded"
        assert len(case.calls) == 1
        await record(tmp_path, case, faults, await observe(case), case.calls, 0)


async def test_readonly_recovery_endpoint_cannot_prove_rollback(
    completion_case, monkeypatch, tmp_path
):
    case = completion_case
    claim = await running_claim(case)
    readonly = create_async_engine(
        engine.url,
        poolclass=NullPool,
        connect_args={"server_settings": {"default_transaction_read_only": "on"}},
    )
    monkeypatch.setattr(
        authorization_http,
        "engine",
        readonly,
    )
    try:
        outcome = await confirm_module.reconcile_prepared_completion(
            case.confirmation_id,
            tenant=case.tenant,
            expected_claim=claim,
            allow_fence=True,
        )
        assert outcome.disposition == "unknown"
        state = await observe(case)
        assert state["action_status"] == state["operation_status"] == "running"
        await record(tmp_path, case, [], state, case.calls, 0)
    finally:
        await readonly.dispose()
