"""The durable execution engine: run, replay, suspend, resume and rewind workflows."""

from __future__ import annotations

import contextvars
import hashlib
import importlib
import importlib.util
import inspect
import json
import os
import socket
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import approval_code
from .errors import (
    ApprovalCodeError,
    BudgetExceeded,
    NestedStepError,
    NonDeterminismError,
    RunLocked,
    StepFailed,
    Suspended,
    Unrecorded,
    WorkflowNotFound,
)
from .store import Run, StepRecord, Store, dumps

if TYPE_CHECKING:
    from .models import Model

Workflow = Callable[..., Any]

# Timers this close to due are slept in-process instead of suspending the run.
INLINE_SLEEP_SECONDS = 1.0


@dataclass(frozen=True)
class StepInfo:
    """Where the code calling :func:`current_step` is running."""

    run_id: str
    key: str
    name: str
    attempt: int

    @property
    def idempotency_key(self) -> str:
        """Stable across retries, crashes and resumes; unique per step of a run.
        Pass it to payment, email or ticketing APIs so a re-executed step is a no-op."""
        return f"{self.run_id}:{self.key}"


_current_step: contextvars.ContextVar[StepInfo | None] = contextvars.ContextVar("rewindable_step", default=None)


def current_step() -> StepInfo | None:
    """The step currently executing in this thread, or None outside a step."""
    return _current_step.get()


@dataclass
class Budget:
    """Hard limits for one run, checked before every model call.

    Usage is counted across the whole run, including steps replayed from the
    journal, so a run cannot dodge its budget by crashing and resuming.
    """

    max_cost_usd: float | None = None
    max_tokens: int | None = None
    max_llm_calls: int | None = None

    def check(self, usage: dict) -> None:
        if self.max_cost_usd is not None and usage["cost_usd"] >= self.max_cost_usd:
            raise BudgetExceeded(f"cost ${usage['cost_usd']:.4f} reached the ${self.max_cost_usd:.4f} budget")
        tokens = usage["input_tokens"] + usage["output_tokens"]
        if self.max_tokens is not None and tokens >= self.max_tokens:
            raise BudgetExceeded(f"{tokens} tokens reached the {self.max_tokens}-token budget")
        if self.max_llm_calls is not None and usage["llm_calls"] >= self.max_llm_calls:
            raise BudgetExceeded(f"{usage['llm_calls']} model calls reached the limit of {self.max_llm_calls}")


@dataclass(frozen=True)
class Approval:
    approved: bool
    note: str = ""

    def __bool__(self) -> bool:
        return self.approved


@dataclass
class RunResult:
    run_id: str
    status: str
    output: Any = None
    error: str | None = None
    waiting_for: list[str] = field(default_factory=list)
    wake_at: float | None = None
    executed_steps: int = 0
    replayed_steps: int = 0
    saved_usd: float = 0.0
    cost_usd: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == "completed"

    def __repr__(self) -> str:
        bits = [f"run_id={self.run_id!r}", f"status={self.status!r}"]
        if self.waiting_for:
            bits.append(f"waiting_for={self.waiting_for!r}")
        if self.wake_at:
            bits.append(f"wake_in={max(0.0, self.wake_at - time.time()):.0f}s")
        if self.error:
            bits.append(f"error={self.error.strip().splitlines()[-1]!r}")
        bits.append(f"executed={self.executed_steps} replayed={self.replayed_steps}")
        return f"RunResult({', '.join(bits)})"


@dataclass(frozen=True)
class Waiting:
    """Handed to ``Engine(on_waiting=...)`` once for every signal a run starts waiting on."""

    run_id: str
    workflow: str
    key: str
    prompt: str | None
    approval: bool  # asked by ctx.approve, rather than ctx.wait_for
    requested_at: float


@dataclass
class CheckResult:
    """What :meth:`Engine.check` found when it replayed a run against the current code.

    ``outcome`` is ``ok`` (every journaled step still lines up), ``diverged`` (the
    code now calls something else at ``key``), ``failed`` (the workflow raised while
    replaying) or ``unloadable`` (the workflow can no longer be imported).
    """

    run_id: str
    workflow: str
    status: str
    outcome: str
    replayed_steps: int = 0
    resumes_at: str | None = None  # first key without a result: where a resume would continue
    next_step: str | None = None  # what the code calls there
    key: str | None = None  # where a diverged run stops matching
    journal: str | None = None
    code: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome == "ok"


class _Stats:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.executed = 0
        self.replayed = 0
        self.saved_usd = 0.0


class Context:
    """Handed to every workflow. Every call that has a side effect or costs money
    should go through it, so that it is journaled and replayed instead of repeated."""

    def __init__(self, store: Store, run: Run, *, prefix: str = "", stats: _Stats | None = None, dry: bool = False):
        self._store = store
        self._run = run
        self._prefix = prefix
        self._counter = 0
        self._counter_lock = threading.Lock()
        self._local = threading.local()
        self._stats = stats or _Stats()
        # Key of a step that just failed for real. If this context asks for another key,
        # the workflow caught the failure, and replays must raise it instead of re-running.
        self._failed: str | None = None
        # A dry replay (Engine.check) only reads the journal: the first step it has
        # no result for raises Unrecorded instead of running.
        self._dry = dry

    @property
    def run_id(self) -> str:
        return self._run.id

    @property
    def input(self) -> Any:
        return self._run.input

    # -- core step primitive -----------------------------------------------

    def _next_key(self) -> str:
        with self._counter_lock:
            self._counter += 1
            handled, self._failed = self._failed, None
            key = f"{self._prefix}{self._counter}"
        if handled:
            self._store.mark_handled(self.run_id, handled)
        return key

    def _step_failed(self, key: str, exc: BaseException, attempts: int) -> None:
        failure = {"type": f"{type(exc).__module__}:{type(exc).__qualname__}", "message": str(exc)}
        self._store.fail_step(self.run_id, key, _format_exc(exc), attempts=attempts, failure=failure)
        _tag(exc, key)
        with self._counter_lock:
            self._failed = key

    def _replay(self, key: str, name: str, kind: str):
        """Return the journaled record for ``key`` if it completed, raise its error again
        if it failed and the workflow handled that, else return None (run it)."""
        rec = self._store.get_step(self.run_id, key)
        if rec is None or not (rec.status == "completed" or (rec.status == "failed" and rec.handled)):
            return None
        if rec.name != name or rec.kind != kind:
            raise NonDeterminismError(
                f"step {key} was {rec.kind} {rec.name!r} in the journal but the code now calls"
                f" {kind} {name!r}. If you changed the workflow on purpose, rewind to step {key}.",
                key=key,
                journal=rec.name if rec.kind == kind else f"{rec.kind} {rec.name}",
                code=name if rec.kind == kind else f"{kind} {name}",
            )
        if rec.status == "failed":
            with self._stats.lock:
                self._stats.replayed += 1
            raise _tag(_replayed_failure(rec, self._run.workflow), key)
        count, cost = 1, rec.cost_usd
        if kind == "parallel":  # the group's branches are skipped along with it
            nested = self._store.subtree_usage(self.run_id, key)
            count, cost = count + nested["steps"], cost + nested["cost_usd"]
        with self._stats.lock:
            self._stats.replayed += count
            self._stats.saved_usd += cost
        return rec

    def step(
        self,
        name: str,
        fn: Callable[..., Any],
        *args: Any,
        retries: int = 0,
        backoff: float = 0.5,
        **kwargs: Any,
    ) -> Any:
        """Run ``fn(*args, **kwargs)`` once, ever, for this position in the workflow.

        The return value must be JSON-serializable; it is stored in the journal and
        returned as-is (after a JSON round trip) on every replay.
        """
        return self._execute(name, "step", fn, args, kwargs, retries=retries, backoff=backoff)

    def _execute(
        self,
        name: str,
        kind: str,
        fn: Callable[..., Any],
        args: Sequence[Any] = (),
        kwargs: dict | None = None,
        *,
        retries: int = 0,
        backoff: float = 0.5,
        accounting: Callable[[Any], dict] | None = None,
    ) -> Any:
        if getattr(self._local, "in_step", False):
            raise NestedStepError(f"step {name!r} was opened inside another step")
        key = self._next_key()
        rec = self._replay(key, name, kind)
        if rec is not None:
            return rec.output
        if self._dry:
            raise Unrecorded(key, kind, name)

        if kind == "llm":
            self.budget_check()
        self._store.begin_step(self.run_id, key, name, kind)
        attempt = 0
        while True:
            attempt += 1
            self._local.in_step = True
            token = _current_step.set(StepInfo(self.run_id, key, name, attempt))
            try:
                value = fn(*args, **(kwargs or {}))
            except Exception as exc:
                if attempt <= retries:
                    time.sleep(backoff * 2 ** (attempt - 1))
                    continue
                self._step_failed(key, exc, attempt)
                raise
            finally:
                _current_step.reset(token)
                self._local.in_step = False
            break

        # Outside the retry loop: fn already ran, and running it again (a second
        # charge, email or paid model call) cannot fix a result that is not JSON.
        try:
            output = json.loads(dumps(value))
        except Exception as exc:
            self._step_failed(key, exc, attempt)
            raise
        extra = accounting(output) if accounting else {}
        self._store.complete_step(self.run_id, key, output, attempts=attempt, **extra)
        with self._stats.lock:
            self._stats.executed += 1
        return output

    # -- model calls -------------------------------------------------------

    def llm(
        self,
        model: Model,
        *,
        messages: list[dict],
        system: str | None = None,
        tools: list[dict] | None = None,
        name: str | None = None,
        **params: Any,
    ) -> dict:
        """Call a model as a journaled step. Returns the normalized response dict:
        ``{"content": [...blocks], "stop_reason": str, "usage": {...}, "model": str}``.
        Checks the run's budget first and records tokens and cost.
        """
        request: dict[str, Any] = {"messages": messages, **params}
        if system:
            request["system"] = system
        if tools:
            request["tools"] = tools

        def accounting(response: dict) -> dict:
            usage = response.get("usage") or {}
            return {
                "input_tokens": int(usage.get("input_tokens") or 0),
                "output_tokens": int(usage.get("output_tokens") or 0),
                "cost_usd": model.cost(response),
            }

        return self._execute(
            name or f"llm:{model.name}",
            "llm",
            model.complete,
            (request,),
            retries=getattr(model, "retries", 2),
            accounting=accounting,
        )

    def budget_check(self) -> None:
        budget = self._store.get_run(self.run_id).budget
        if budget:
            Budget(**budget).check(self._store.usage(self.run_id))

    # -- signals and humans -------------------------------------------------

    def wait_for(
        self,
        signal: str,
        prompt: str | None = None,
        *,
        timeout: float | None = None,
        default: Any = None,
    ) -> Any:
        """Pause the run until ``signal`` is delivered, then return its payload.

        The first time this is reached without a payload, the run is saved as
        ``waiting`` and the process is free to exit. Deliver the payload with
        ``engine.signal(...)`` or ``rewindable signal``; the CLI and ``rewindable
        worker`` resume the run. With ``timeout`` (seconds, counted from the first
        time the run asked), ``default`` is returned if nobody answers in time.
        """
        return self._wait(signal, prompt, timeout=timeout, default=default)

    def _wait(
        self, signal: str, prompt: str | None, *, timeout: float | None, default: Any, approval: bool = False
    ) -> Any:
        name = f"signal:{signal}"
        key = self._next_key()
        rec = self._replay(key, name, "signal")
        if rec is not None:
            return rec.output
        if self._dry:
            raise Unrecorded(key, "signal", name)
        found = self._store.get_signal(self.run_id, signal)
        if found is not None and found.delivered_at is not None:
            payload = found.payload
            if (
                approval
                and not found.approved_with_code
                and approval_code.approves(payload)
                and self._store.get_setting(approval_code.SETTING) is not None
            ):
                # Approved past the code check (written to the journal directly): read it
                # as a rejection, and record that, so a replay sees the same answer.
                payload = {"approved": False, "note": "approved without the approval code"}
            return self._finish_signal(key, name, signal, payload)
        self._store.request_signal(self.run_id, signal, prompt, approval=approval)
        if timeout is None:
            raise Suspended([signal])
        requested_at = self._store.get_signal(self.run_id, signal).requested_at or time.time()
        deadline = requested_at + timeout
        if time.time() >= deadline:
            self._store.deliver_signal(self.run_id, signal, default)
            return self._finish_signal(key, name, signal, default)
        raise Suspended([signal], wake_at=deadline)

    def _finish_signal(self, key: str, name: str, signal: str, payload: Any) -> Any:
        self._store.begin_step(self.run_id, key, name, "signal")
        self._store.complete_step(self.run_id, key, payload)
        self._store.consume_signal(self.run_id, signal)
        with self._stats.lock:
            self._stats.executed += 1
        return payload

    def approve(self, question: str, *, key: str | None = None, timeout: float | None = None) -> Approval:
        """Ask a human to approve something. Suspends the run until they answer.

        ``key`` defaults to one derived from this call's position in the
        workflow, which is stable across replays. With ``timeout`` (seconds), an
        unanswered request counts as rejected once it expires.
        """
        with self._counter_lock:
            position = f"{self._prefix}{self._counter + 1}"
        payload = self._wait(
            key or f"approve-{position}",
            question,
            timeout=timeout,
            default={"approved": False, "note": "no answer before the timeout"},
            approval=True,
        )
        if isinstance(payload, dict):
            return Approval(bool(payload.get("approved")), str(payload.get("note") or ""))
        return Approval(bool(payload))

    def sleep(self, seconds: float) -> None:
        """A durable timer. Short waits sleep in-process; longer ones save the run as
        ``waiting`` with a wake-up time and let the process exit. ``rewindable worker``
        resumes it when the time comes, even after a reboot."""
        name = f"sleep:{seconds:g}s"
        key = self._next_key()
        if self._replay(key, name, "timer") is not None:
            return
        if self._dry:
            raise Unrecorded(key, "timer", name)
        rec = self._store.get_step(self.run_id, key)
        if rec is not None and rec.kind == "timer" and rec.status == "running" and isinstance(rec.output, dict):
            wake_at = float(rec.output["wake_at"])
        else:
            wake_at = time.time() + seconds
            self._store.begin_step(self.run_id, key, name, "timer")
            self._store.set_step_output(self.run_id, key, {"wake_at": wake_at})
        remaining = wake_at - time.time()
        if remaining > INLINE_SLEEP_SECONDS:
            raise Suspended([], wake_at=wake_at)
        if remaining > 0:
            time.sleep(remaining)
        self._store.complete_step(self.run_id, key, {"wake_at": wake_at})
        with self._stats.lock:
            self._stats.executed += 1

    # -- fan-out -----------------------------------------------------------

    def parallel(
        self,
        branches: Sequence[Callable[[Context], Any]],
        *,
        name: str = "parallel",
        max_workers: int | None = None,
    ) -> list[Any]:
        """Run each ``branch(ctx)`` concurrently and return their results in order.

        Every branch gets its own child context, so its steps are journaled under
        their own keys and replay independently. If one branch waits on a human,
        the others still finish and are saved before the run suspends.
        """
        if getattr(self._local, "in_step", False):
            raise NestedStepError(f"parallel {name!r} was opened inside a step")
        key = self._next_key()
        rec = self._replay(key, name, "parallel")
        if rec is not None:
            return rec.output
        if self._dry:
            return self._dry_parallel(key, name, branches)
        self._store.begin_step(self.run_id, key, name, "parallel")
        if not branches:
            self._store.complete_step(self.run_id, key, [])
            return []

        def run_branch(index: int, branch: Callable[[Context], Any]) -> Any:
            child = Context(self._store, self._run, prefix=f"{key}.{index}.", stats=self._stats)
            return json.loads(dumps(branch(child)))

        results: list[Any] = [None] * len(branches)
        waiting: list[str] = []
        wake_times: list[float] = []
        suspended = False
        errors: list[BaseException] = []
        with ThreadPoolExecutor(max_workers=max_workers or min(8, len(branches))) as pool:
            futures = [pool.submit(run_branch, i, b) for i, b in enumerate(branches)]
            for i, future in enumerate(futures):
                try:
                    results[i] = future.result()
                except Suspended as s:
                    suspended = True
                    waiting.extend(s.keys)
                    if s.wake_at is not None:
                        wake_times.append(s.wake_at)
                except BaseException as exc:  # noqa: BLE001 - re-raised below
                    errors.append(exc)
        if errors:
            self._step_failed(key, errors[0], 1)
            raise errors[0]
        if suspended:
            raise Suspended(waiting, wake_at=min(wake_times) if wake_times else None)
        self._store.complete_step(self.run_id, key, results)
        with self._stats.lock:
            self._stats.executed += 1
        return results

    def _dry_parallel(self, key: str, name: str, branches: Sequence[Callable[[Context], Any]]) -> list[Any]:
        """Replay an unfinished group's branches one by one. A resume would re-run the
        group, replaying what each branch journaled, so each branch is checked up to
        its own first unrecorded step. Only if every branch replays to its end would
        the group complete without running anything, and the replay goes on past it."""
        results: list[Any] = []
        first: Unrecorded | None = None
        for index, branch in enumerate(branches):
            child = Context(self._store, self._run, prefix=f"{key}.{index}.", stats=self._stats, dry=True)
            try:
                results.append(json.loads(dumps(branch(child))))
            except Unrecorded as stop:
                first = first or stop
        if first is not None:
            raise first
        return results

    # -- versioning ----------------------------------------------------------

    def patched(self, change_id: str) -> bool:
        """True if this run should take the new code path for ``change_id``.

        Wrap a change to a workflow that has runs in flight::

            if ctx.patched("eur-rounding"):
                total = ctx.step("total-v2", ...)
            else:
                total = ctx.step("total", ...)

        A run reaching this point for the first time records a marker step here and
        gets True. A run whose journal already has a different step at this position
        went past it on the old code, so it gets False and no key is used, which keeps
        the old path's keys where they were. Once no such run is left, delete the old
        branch but keep the call: runs that recorded the marker need it to line up.
        """
        if getattr(self._local, "in_step", False):
            raise NestedStepError(f"patched({change_id!r}) was called inside a step")
        name = f"patch:{change_id}"
        with self._counter_lock:
            key = f"{self._prefix}{self._counter + 1}"
        rec = self._store.get_step(self.run_id, key)
        if rec is not None and (rec.kind, rec.name, rec.status) != ("patch", name, "completed"):
            return False
        self._next_key()
        if rec is not None:
            self._replay(key, name, "patch")
            return True
        if self._dry:
            raise Unrecorded(key, "patch", name)
        self._store.begin_step(self.run_id, key, name, "patch")
        self._store.complete_step(self.run_id, key, True)
        with self._stats.lock:
            self._stats.executed += 1
        return True

    # -- deterministic helpers ---------------------------------------------

    def now(self) -> float:
        """Wall-clock time, recorded once so replays see the same value."""
        return self._execute("now", "step", time.time)

    def uuid(self) -> str:
        """A random id, recorded once so replays see the same value."""
        return self._execute("uuid", "step", lambda: uuid.uuid4().hex)


class Engine:
    """Entry point: starts runs, brings them back, and works through queues of them.

    Only one process drives a run at a time. A driver holds a lease that it renews
    every ``lease_ttl / 3`` seconds; if it dies, the lease lapses and any other
    process (or ``rewindable worker``) can take over.
    """

    def __init__(
        self,
        db: str | Path | None = None,
        *,
        store: Store | None = None,
        lease_ttl: float = 30.0,
        on_waiting: Callable[[Waiting], None] | None = None,
    ):
        self.store = store or Store(db)
        self.lease_ttl = lease_ttl
        # Called once per signal a run starts waiting on, after the run is saved
        # and its lease released. Errors are printed to stderr, never raised.
        self.on_waiting = on_waiting
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"

    # -- lifecycle ---------------------------------------------------------

    def run(
        self,
        workflow: Workflow,
        input: Any = None,
        *,
        run_id: str | None = None,
        budget: Budget | None = None,
    ) -> RunResult:
        """Start a new run of ``workflow`` and drive it until it completes, fails or waits."""
        run = self.store.create_run(
            workflow_ref(workflow), input, run_id=run_id, budget=asdict(budget) if budget else None
        )
        return self._drive(run, workflow)

    def submit(
        self,
        workflow: Workflow | str,
        input: Any = None,
        *,
        run_id: str | None = None,
        budget: Budget | None = None,
    ) -> str:
        """Queue a run for ``rewindable worker`` (or :meth:`work`) to pick up. Returns its id.

        ``workflow`` may be a function or a reference such as ``"pkg.module:flow"``.
        """
        ref = workflow if isinstance(workflow, str) else workflow_ref(workflow)
        run = self.store.create_run(
            ref, input, run_id=run_id, budget=asdict(budget) if budget else None, status="queued"
        )
        return run.id

    def resume(
        self,
        run_id: str,
        workflow: Workflow | None = None,
        *,
        budget: Budget | None = None,
        force: bool = False,
    ) -> RunResult:
        """Continue a run that crashed, failed or was waiting. Completed steps are
        replayed from the journal; everything after them runs for real.

        Raises :class:`RunLocked` if another live process is driving the run, unless
        ``force`` is set.
        """
        run = self.store.get_run(run_id)
        if run.status == "completed":
            return self._result(run, _Stats())
        if budget is not None:
            self.store.set_budget(run.id, asdict(budget))
            run = self.store.get_run(run.id)
        return self._drive(run, workflow or load_workflow(run.workflow), force=force)

    def rewind(
        self,
        run_id: str,
        to: str,
        workflow: Workflow | None = None,
        *,
        input: Any = ...,
        budget: Budget | None = None,
    ) -> RunResult:
        """Branch a new run that keeps every step before ``to`` and re-executes from there.

        The original run is left untouched. Typical use: a tool had a bug at step 7;
        fix the code and rewind to step 7 without paying for steps 1-6 again.
        """
        child = self.store.fork(run_id, to, input=input, budget=asdict(budget) if budget else ...)
        return self._drive(child, workflow or load_workflow(child.workflow))

    def signal(self, run_id: str, key: str, payload: Any = None, *, code: str | None = None) -> None:
        """Deliver ``payload`` to the signal ``key``. When an approval code is set, a
        payload that approves an approval (or looks like one: ``{"approved": true}``)
        needs ``code``; see :mod:`rewindable.approval_code`."""
        run = self.store.get_run(run_id)
        with_code = False
        if self.approval_code_required:
            found = self.store.get_signal(run.id, key)
            is_approval = found.approval if found else False
            looks_like_one = isinstance(payload, dict) and "approved" in payload
            if (is_approval or looks_like_one) and approval_code.approves(payload):
                self.check_approval_code(code)
                with_code = True
        self.store.deliver_signal(run.id, key, payload, approved_with_code=with_code)

    def approve(self, run_id: str, key: str, *, approved: bool = True, note: str = "", code: str | None = None) -> None:
        """Answer ``ctx.approve``. Approving needs ``code`` once an approval code is set."""
        self.signal(run_id, key, {"approved": approved, "note": note}, code=code)

    def check(self, run_id: str, workflow: Workflow | None = None) -> CheckResult:
        """Replay a run against the current code without executing anything.

        Every journaled step returns its recorded output; the first step the journal
        has no result for ends the check, since that is where a resume would carry on.
        No step function, model call, signal, timer or journal write happens. Use it
        before deploying new code to find runs it would break with
        :class:`NonDeterminismError`.
        """
        run = self.store.get_run(run_id)
        result = CheckResult(run_id=run.id, workflow=run.workflow, status=run.status, outcome="ok")
        try:
            workflow = workflow or load_workflow(run.workflow)
        except WorkflowNotFound as exc:
            result.outcome, result.error = "unloadable", str(exc)
            return result
        stats = _Stats()
        ctx = Context(self.store, run, stats=stats, dry=True)
        try:
            workflow(ctx, run.input) if _takes_input(workflow) else workflow(ctx)
        except Unrecorded as stop:
            result.resumes_at, result.next_step = stop.key, stop.name
        except NonDeterminismError as exc:
            result.outcome, result.error = "diverged", str(exc)
            result.key, result.journal, result.code = exc.key, exc.journal, exc.code
        except Exception as exc:  # noqa: BLE001 - reported, like a failed run
            result.outcome, result.error = "failed", f"{type(exc).__name__}: {exc}"
        result.replayed_steps = stats.replayed
        return result

    # -- approval code -----------------------------------------------------

    @property
    def approval_code_required(self) -> bool:
        return self.store.get_setting(approval_code.SETTING) is not None

    def check_approval_code(self, code: str | None) -> None:
        """Raise :class:`ApprovalCodeError` unless ``code`` is the approval code."""
        stored = self.store.get_setting(approval_code.SETTING)
        if stored is None:
            return
        if not code:
            raise ApprovalCodeError("approving needs the approval code")
        if not approval_code.matches(stored, code):
            raise ApprovalCodeError("wrong approval code")

    def set_approval_code(self, *, current: str | None = None) -> str:
        """Make a new approval code, store its hash and return it. Show it to a human
        once and keep it away from agents. Replacing a code needs ``current``."""
        self.check_approval_code(current)
        code = approval_code.new_code()
        self.store.set_setting(approval_code.SETTING, approval_code.digest(code))
        return code

    def clear_approval_code(self, current: str) -> None:
        """Turn the approval code off again. Needs the current code."""
        self.check_approval_code(current)
        self.store.set_setting(approval_code.SETTING, None)

    # -- workers -----------------------------------------------------------

    def ready(self) -> list[Run]:
        """Runs that should be driven now (see :meth:`Store.ready_runs`), plus runs
        left ``running`` by a process on this machine that no longer exists."""
        ready = {r.id: r for r in self.store.ready_runs(stale_after=self.lease_ttl)}
        for run in self.store.list_runs(status="running", limit=200):
            if run.id not in ready and run.lease_owner and _owner_is_dead(run.lease_owner):
                ready[run.id] = run
        return sorted(ready.values(), key=lambda r: r.created_at)

    def work(
        self,
        *,
        once: bool = False,
        poll: float = 1.0,
        stop: threading.Event | None = None,
        on_result: Callable[[RunResult], None] | None = None,
    ) -> int:
        """Drive every ready run, then keep polling for more (unless ``once``).

        Returns how many runs were driven. Safe to run several workers against one
        journal: leases make sure each run has one driver at a time.
        """
        stop = stop or threading.Event()
        driven = 0
        while not stop.is_set():
            for run in self.ready():
                if stop.is_set():
                    break
                try:
                    workflow = load_workflow(run.workflow)
                except WorkflowNotFound as exc:
                    self.store.set_status(run.id, "failed", error=str(exc))
                    continue
                try:
                    result = self._drive(self.store.get_run(run.id), workflow, force=_owner_is_dead(run.lease_owner))
                except RunLocked:
                    continue
                driven += 1
                if on_result:
                    on_result(result)
            if once:
                break
            stop.wait(poll)
        return driven

    # -- driving -----------------------------------------------------------

    def _drive(self, run: Run, workflow: Workflow, *, force: bool = False) -> RunResult:
        holder = run.lease_owner if (force or _owner_is_dead(run.lease_owner)) else None
        if not self.store.acquire_lease(run.id, self.owner, self.lease_ttl, steal_from=holder):
            current = self.store.get_run(run.id)
            raise RunLocked(f"run {run.id} is being driven by {current.lease_owner}")
        stop = threading.Event()
        heartbeat = threading.Thread(target=self._heartbeat, args=(run.id, stop), daemon=True)
        heartbeat.start()
        stats = _Stats()
        waiting_on: list[str] = []
        try:
            ctx = Context(self.store, run, stats=stats)
            self.store.set_status(run.id, "running")
            try:
                value = workflow(ctx, run.input) if _takes_input(workflow) else workflow(ctx)
                output = json.loads(dumps(value))
            except Suspended as suspended:
                self.store.set_status(run.id, "waiting", wake_at=suspended.wake_at)
                waiting_on = suspended.keys
            except Exception as exc:  # noqa: BLE001 - recorded in the journal
                # A step after the failure (a `finally:` cleanup, or `except: ...; raise`)
                # marked it handled, but it escaped: a resume should run it again.
                self.store.clear_handled(run.id, _escaped_steps(exc))
                self.store.set_status(run.id, "failed", error=_format_exc(exc))
            else:
                self.store.set_status(run.id, "completed", output=output)
        finally:
            stop.set()
            heartbeat.join()
            self.store.release_lease(run.id, self.owner)
        if waiting_on:
            self._notify(run, waiting_on)
        return self._result(self.store.get_run(run.id), stats)

    def _notify(self, run: Run, keys: list[str]) -> None:
        """Tell ``on_waiting`` about each signal the run waits on, once per signal ever.
        It runs after the lease is released, so whoever answers can resume at once."""
        if self.on_waiting is None:
            return
        for key in dict.fromkeys(keys):
            signal = self.store.get_signal(run.id, key)
            if signal is None or not signal.pending or not self.store.claim_notification(run.id, key):
                continue
            waiting = Waiting(run.id, run.workflow, key, signal.prompt, signal.approval, signal.requested_at or 0.0)
            try:
                self.on_waiting(waiting)
            except Exception as exc:  # noqa: BLE001 - a notification never fails a run
                print(f"rewindable: warning: could not notify about {run.id} {key}: {exc}", file=sys.stderr)

    def _heartbeat(self, run_id: str, stop: threading.Event) -> None:
        while not stop.wait(self.lease_ttl / 3):
            self.store.renew_lease(run_id, self.owner, self.lease_ttl)

    def _result(self, run: Run, stats: _Stats) -> RunResult:
        return RunResult(
            run_id=run.id,
            status=run.status,
            output=run.output,
            error=run.error,
            waiting_for=[s.key for s in self.store.signals(run.id, pending_only=True)],
            wake_at=run.wake_at if run.status == "waiting" else None,
            executed_steps=stats.executed,
            replayed_steps=stats.replayed,
            saved_usd=stats.saved_usd,
            cost_usd=self.store.usage(run.id)["cost_usd"],
        )


def _owner_is_dead(owner: str | None) -> bool:
    """True if ``owner`` is a process on this machine that no longer exists."""
    if not owner or os.name != "posix":
        return False
    host, _, rest = owner.partition(":")
    pid_text = rest.split(":", 1)[0]
    if host != socket.gethostname() or not pid_text.isdigit():
        return False
    pid = int(pid_text)
    if pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


# -- workflow references ------------------------------------------------------


def workflow_ref(fn: Workflow) -> str:
    """A string that lets another process import ``fn`` again: ``module:qualname``,
    or ``/path/to/script.py:qualname`` for workflows defined in a script."""
    module = getattr(fn, "__module__", None) or "__main__"
    qualname = getattr(fn, "__qualname__", getattr(fn, "__name__", "workflow"))
    if module == "__main__":
        main_file = getattr(sys.modules["__main__"], "__file__", None)
        if main_file:
            return f"{Path(main_file).resolve()}:{qualname}"
    return f"{module}:{qualname}"


def load_workflow(ref: str) -> Workflow:
    path_or_module, _, qualname = ref.rpartition(":")
    if "<locals>" in qualname:
        raise WorkflowNotFound(f"{ref} is defined inside a function; pass the workflow to resume() explicitly")
    try:
        if path_or_module.endswith(".py"):
            path = Path(path_or_module)
            module_name = _script_module(path_or_module)
            module = sys.modules.get(module_name)
            if module is None:
                spec = importlib.util.spec_from_file_location(module_name, path)
                if spec is None or spec.loader is None:
                    raise WorkflowNotFound(f"cannot load {path}")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                if str(path.parent) not in sys.path:
                    sys.path.insert(0, str(path.parent))
                try:
                    spec.loader.exec_module(module)
                except BaseException:
                    # Like a failed import: don't leave a half-run module behind for a
                    # long-lived worker or UI to keep handing out after the file is fixed.
                    del sys.modules[module_name]
                    raise
        else:
            if "" not in sys.path:
                sys.path.insert(0, "")
            module = importlib.import_module(path_or_module)
        obj: Any = module
        for part in qualname.split("."):
            obj = getattr(obj, part)
        return obj
    except WorkflowNotFound:
        raise
    except Exception as exc:
        raise WorkflowNotFound(f"cannot import workflow {ref}: {exc}") from exc


def _script_module(path: str) -> str:
    """The module name a workflow script is loaded under by :func:`load_workflow`."""
    return "rewindable_wf_" + hashlib.sha1(str(Path(path)).encode()).hexdigest()[:10]


def _tag(exc: BaseException, key: str) -> BaseException:
    """Remember on the exception which step keys it failed (a branch step and its group)."""
    try:
        exc.__dict__.setdefault("_rewindable_steps", []).append(key)
    except (AttributeError, TypeError):  # an exception object without a __dict__
        pass
    return exc


def _escaped_steps(exc: BaseException) -> list[str]:
    """Steps whose failure left the workflow as ``exc`` or its ``raise ... from`` causes.
    Not ``__context__``: a fallback that fails inside ``except`` did handle the first error."""
    keys: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        keys.extend(getattr(current, "_rewindable_steps", ()))
        current = current.__cause__
    return keys


def _replayed_failure(rec: StepRecord, workflow: str) -> StepFailed:
    """Rebuild a handled step failure: a :class:`StepFailed` that is also an instance of
    the original exception class if that class is loaded, with its name and message,
    so the same ``except`` clause catches it and ``f"{type(e).__name__}: {e}"`` matches."""
    failure = rec.failure or {}
    type_ref = str(failure.get("type") or "builtins:Exception")
    message = str(failure.get("message") or "")
    module, _, qualname = type_ref.partition(":")
    original = _loaded_exception(module, qualname, workflow)
    attrs = {"__module__": module, "__qualname__": qualname}
    try:
        cls = type(qualname.rsplit(".", 1)[-1], (StepFailed, original) if original else (StepFailed,), attrs)
        exc = cls.__new__(cls, message)  # the original's __init__ may want other arguments
    except Exception:  # noqa: BLE001 - an exception class that cannot be mixed in
        cls = type(qualname.rsplit(".", 1)[-1], (StepFailed,), attrs)
        exc = cls.__new__(cls, message)
    exc.key, exc.name, exc.error, exc.message = rec.key, rec.name, rec.error or "", message
    return exc


def _loaded_exception(module: str, qualname: str, workflow: str) -> type[Exception] | None:
    """The exception class ``module:qualname`` if its module is already imported. Names
    from the journal are only looked up, never imported. A workflow script is
    ``__main__`` when run directly and a ``rewindable_wf_*`` module when resumed."""
    candidates = [module]
    path = workflow.rpartition(":")[0]
    if path.endswith(".py") and module in ("__main__", _script_module(path)):
        candidates = [_script_module(path), "__main__"]
    for name in candidates:
        obj: Any = sys.modules.get(name)
        for part in qualname.split("."):
            obj = getattr(obj, part, None)
        if isinstance(obj, type) and issubclass(obj, Exception):
            return obj
    return None


def _takes_input(fn: Workflow) -> bool:
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return True
    positional = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    return len(positional) >= 2 or any(p.kind == p.VAR_POSITIONAL for p in params)


def _format_exc(exc: BaseException) -> str:
    return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
