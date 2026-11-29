"""A step failure the workflow catches is replayed as that failure, never re-run."""

import subprocess
import sys
import textwrap

import pytest

from rewindable import Agent, Engine, ScriptedModel, StepFailed, call, tool
from rewindable.diff import REUSED, diff_runs


@pytest.fixture
def engine(tmp_path):
    return Engine(tmp_path / "runs.db")


class Flaky:
    """Fails while ``down``; counts every call."""

    def __init__(self, exc=ConnectionError("upstream is down")):
        self.down, self.calls, self.exc = True, 0, exc

    def __call__(self):
        self.calls += 1
        if self.down:
            raise self.exc
        return "fresh"


def approve_and_resume(engine, result, flow):
    engine.approve(result.run_id, result.waiting_for[0])
    return engine.resume(result.run_id, flow)


def test_caught_failure_is_not_re_run_on_resume(engine):
    flaky = Flaky()

    def flow(ctx):
        try:
            value = ctx.step("fetch", flaky)
        except Exception:
            value = ctx.step("fallback", lambda: "cached")
        ctx.approve("go on?")
        return value

    first = engine.run(flow)
    assert first.status == "waiting"
    step = engine.store.get_step(first.run_id, "1")
    assert (step.status, step.handled) == ("failed", True)
    assert step.failure == {"type": "builtins:ConnectionError", "message": "upstream is down"}

    flaky.down = False  # would now succeed and take the other branch, if it ran
    second = approve_and_resume(engine, first, flow)
    assert second.ok and second.output == "cached"
    assert flaky.calls == 1


def test_typed_handlers_still_match_on_replay(engine):
    flaky, caught = Flaky(), []

    def flow(ctx):
        try:
            ctx.step("fetch", flaky)
        except ConnectionError as exc:
            caught.append(exc)
            ctx.step("fallback", lambda: "cached")
        ctx.approve("go on?")
        return "ok"

    first = engine.run(flow)
    second = approve_and_resume(engine, first, flow)
    assert second.ok and flaky.calls == 1
    replayed = caught[1]
    assert isinstance(replayed, ConnectionError) and isinstance(replayed, StepFailed)
    assert f"{type(replayed).__name__}: {replayed}" == f"{type(caught[0]).__name__}: {caught[0]}"
    assert (replayed.key, replayed.name) == ("1", "fetch")


def test_uncaught_failures_still_re_run(engine):
    flaky = Flaky()

    def flow(ctx):
        return ctx.step("fetch", flaky)

    first = engine.run(flow)
    assert first.status == "failed"
    assert engine.store.get_step(first.run_id, "1").handled is False
    flaky.down = False
    assert engine.resume(first.run_id, flow).output == "fresh"
    assert flaky.calls == 2


def test_failed_parallel_branch_re_runs_and_a_handled_one_does_not(engine):
    broken, handled = Flaky(), Flaky(ValueError("bad row"))

    def careful(c):
        try:
            return c.step("parse", handled)
        except ValueError:
            return c.step("skip", lambda: "skipped")

    def flow(ctx):
        return ctx.parallel([lambda c: c.step("fetch", broken), careful])

    first = engine.run(flow)
    assert first.status == "failed"
    broken.down = handled.down = False
    second = engine.resume(first.run_id, flow)
    assert second.ok and second.output == ["fresh", "skipped"]
    assert (broken.calls, handled.calls) == (2, 1)


def test_custom_exception_from_a_script_matches_after_a_resume_elsewhere(tmp_path):
    script, marker, db = tmp_path / "billing.py", tmp_path / "charges.log", tmp_path / "runs.db"
    script.write_text(
        textwrap.dedent(
            f"""
            import sys
            from rewindable import Engine

            class Declined(Exception):
                def __init__(self, code, reason):
                    super().__init__(f"{{code}}: {{reason}}")
                    self.code = code

            def charge():
                with open({str(marker)!r}, "a") as f:
                    f.write("charge\\n")
                raise Declined(51, "insufficient funds")

            def bill(ctx):
                try:
                    ctx.step("charge", charge)
                except Declined as exc:
                    note = ctx.step("tell customer", lambda: f"declined, {{exc}}")
                ctx.approve("close the order?")
                return note

            if __name__ == "__main__":
                print(Engine(sys.argv[1]).run(bill).run_id)
            """
        )
    )
    first = subprocess.run([sys.executable, str(script), str(db)], capture_output=True, text=True, check=True)
    run_id = first.stdout.strip()

    engine = Engine(db)  # this process loads billing.py under another module name
    [key] = [s.key for s in engine.store.signals(run_id, pending_only=True)]
    engine.approve(run_id, key)
    result = engine.resume(run_id)
    assert result.ok, result.error
    assert result.output == "declined, 51: insufficient funds"
    assert marker.read_text().split() == ["charge"]


def test_sub_agent_failure_is_replayed_with_the_same_tool_result(engine):
    state, sub_calls, shown = {"down": True}, [], []

    def sub_respond(request):
        sub_calls.append(1)
        if state["down"]:
            raise ConnectionError("model down")
        return call("lookup") if len(request["messages"]) == 1 else "sub answer"

    @tool
    def lookup() -> str:
        """Look something up."""
        return "42"

    sub = Agent("sub", ScriptedModel(sub_respond), tools=[lookup])

    def sup_respond(request):
        turns = sum(1 for m in request["messages"] if m["role"] == "assistant")
        return call("sub", task="find it") if turns == 0 else "final"

    sup = Agent("sup", ScriptedModel(sup_respond), tools=[sub.as_tool()])

    def flow(ctx):
        result = sup.run(ctx, "go")
        shown.append(result.messages[2]["content"][0]["content"])
        ctx.approve("ship?")
        return result.text

    first = engine.run(flow)
    state["down"] = False
    second = approve_and_resume(engine, first, flow)
    assert second.ok, second.error
    assert len(sub_calls) == 1
    assert shown[0] == shown[1] == "ConnectionError: model down"


def test_rewind_keeps_a_handled_failure_unless_it_is_the_target(engine):
    flaky = Flaky()

    def flow(ctx):
        try:
            value = ctx.step("fetch", flaky)
        except Exception:
            value = ctx.step("fallback", lambda: "cached")
        return ctx.step("report", lambda: f"report from {value}")

    first = engine.run(flow)
    flaky.down = False

    later = engine.rewind(first.run_id, "3", flow)
    assert later.ok and later.output == "report from cached" and flaky.calls == 1
    diff = diff_runs(engine.store, first.run_id, later.run_id)
    assert [s.change for s in diff.steps[:2]] == [REUSED, REUSED]

    retried = engine.rewind(first.run_id, "1", flow)  # rewinding to the failed step retries it
    assert retried.ok and retried.output == "report from fresh" and flaky.calls == 2


def test_check_replays_a_handled_failure_and_runs_nothing(engine):
    flaky = Flaky()

    def flow(ctx):
        try:
            ctx.step("fetch", flaky)
        except ConnectionError:
            ctx.step("fallback", lambda: "cached")
        ctx.approve("go on?")

    first = engine.run(flow)
    before = engine.store.steps(first.run_id)
    flaky.down = False
    result = engine.check(first.run_id, flow)
    assert result.ok and result.resumes_at == "3"
    assert flaky.calls == 1 and engine.store.steps(first.run_id) == before


def test_journals_without_the_new_columns_open(tmp_path):
    import sqlite3

    from rewindable.store import Store

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE steps (seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, key TEXT NOT NULL,
            name TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, output TEXT, error TEXT,
            attempts INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0,
            started_at REAL NOT NULL, finished_at REAL, UNIQUE (run_id, key));
        INSERT INTO steps (run_id, key, name, kind, status, error, started_at)
            VALUES ('run_old', '1', 'fetch', 'step', 'failed', 'ConnectionError: down', 1);
        """
    )
    conn.commit()
    conn.close()
    step = Store(path).get_step("run_old", "1")
    assert (step.status, step.handled, step.failure) == ("failed", False, None)  # re-run, as before


class Wrapped(Exception):
    pass


@pytest.mark.parametrize("ending", ["finally", "reraise", "raise from"])
def test_a_failure_that_escapes_after_another_step_is_retried(engine, ending):
    flaky = Flaky()

    def flow(ctx):
        if ending == "finally":
            try:
                return ctx.step("fetch", flaky)
            finally:
                ctx.step("cleanup", lambda: "cleaned")
        try:
            return ctx.step("fetch", flaky)
        except ConnectionError as exc:
            ctx.step("alert", lambda: "paged")
            if ending == "reraise":
                raise
            raise Wrapped("fetch failed") from exc

    first = engine.run(flow)
    assert first.status == "failed"
    assert engine.store.get_step(first.run_id, "1").handled is False
    flaky.down = False
    second = engine.resume(first.run_id, flow)
    assert second.ok and second.output == "fresh" and flaky.calls == 2


def test_a_fallback_that_fails_inside_except_keeps_the_first_failure_handled(engine):
    flaky, fallback = Flaky(), Flaky(ValueError("cache empty"))

    def flow(ctx):
        try:
            return ctx.step("fetch", flaky)
        except ConnectionError:
            return ctx.step("fallback", fallback)

    first = engine.run(flow)
    assert first.status == "failed" and "cache empty" in first.error
    assert engine.store.get_step(first.run_id, "1").handled is True
    flaky.down = fallback.down = False
    second = engine.resume(first.run_id, flow)
    assert second.ok and second.output == "fresh"  # the fallback ran again, the fetch did not
    assert (flaky.calls, fallback.calls) == (1, 2)
