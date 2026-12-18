from threading import RLock
from time import sleep
from typing import TypedDict

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from psycopg.rows import dict_row
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from eduweave import workflow_store as store
from eduweave.agent_models import ModelRateLimited
from eduweave.course_permissions import (
    CourseManagementDenied,
    CourseNotFound,
    require_course_access,
)
from eduweave.workflow_models import approvals


class StopExecution(RuntimeError):
    pass


class FencedSaver(PostgresSaver):
    """Commit each checkpoint under the same lease check as the business writes."""

    def __init__(self, connection, run_id, token):
        super().__init__(connection)
        self.run_id = run_id
        self.token = token
        self.access = RLock()

    def get_tuple(self, config):
        with self.access:
            return super().get_tuple(config)

    def write(self, method, *args, **kwargs):
        with self.access, self.conn.transaction():
            row = self.conn.execute(
                "SELECT status, lease_token, lease_until FROM public.workflow_runs "
                "WHERE id = %s FOR UPDATE",
                (self.run_id,),
            ).fetchone()
            instant = self.conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
            if (
                not row
                or row["status"] != "RUNNING"
                or row["lease_token"] != self.token
                or row["lease_until"] <= instant
            ):
                raise store.LeaseLost
            return method(*args, **kwargs)

    def put(self, config, checkpoint, metadata, new_versions):
        def save():
            saved = super(FencedSaver, self).put(config, checkpoint, metadata, new_versions)
            self.conn.execute(
                "UPDATE public.workflow_runs SET checkpoint_id = %s WHERE id = %s",
                (saved["configurable"]["checkpoint_id"], self.run_id),
            )
            return saved

        return self.write(save)

    def put_writes(self, config, writes, task_id, task_path=""):
        return self.write(super().put_writes, config, writes, task_id, task_path)


class DemoState(TypedDict, total=False):
    prepared: dict
    decision: dict
    output: dict


def node_runner(engine, run, token):
    def node(key, calculate):
        number, already, previous = store.begin_node(engine, run.id, token, key)
        if previous is not None:
            return previous
        if number is None:
            raise StopExecution
        try:
            result = calculate(already)
        except TimeoutError:
            store.finish_node(
                engine, run.id, token, key, number, already, retry_error="node_timeout"
            )
            raise StopExecution from None
        except ModelRateLimited:
            store.finish_node(
                engine, run.id, token, key, number, already, retry_error="model_rate_limited"
            )
            raise StopExecution from None
        store.finish_node(engine, run.id, token, key, number, already, result)
        return result

    return node


def demo_graph(engine, run, token, saver):
    node = node_runner(engine, run, token)

    def prepare(_state):
        return {"prepared": node("prepare:0", lambda _: {"label": run.input["label"]})}

    def review(_state):
        decision = interrupt({"gate_key": store.GATE_KEY})
        return {"decision": node(store.GATE_KEY, lambda _: {"decision": decision})}

    def finish(state):
        def calculate(already):
            mode = run.input["mode"]
            if (
                mode == "retry_once"
                and already == 0
                and run.resume_count == 0
                or mode == "recover"
                and run.resume_count == 0
            ):
                raise TimeoutError
            if mode == "slow_finish":
                sleep(5)
            return {"label": state["prepared"]["label"], "completed": True}

        return {"output": node("finish:0", calculate)}

    builder = StateGraph(DemoState)
    builder.add_node("prepare", prepare)
    builder.add_node("review", review)
    builder.add_node("finish", finish)
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "review")
    builder.add_edge("review", "finish")
    builder.add_edge("finish", END)
    return builder.compile(checkpointer=saver)


def interrupted(state):
    return any(task.interrupts for task in state.tasks)


def fail_owned(engine, run_id, token, code):
    try:
        with engine.begin() as conn:
            run = store.owned(conn, run_id, token)
            store.active_attempts(conn, run_id, "FAILED", code)
            store.transition(conn, run, "FAILED", error_code=code, recoverable=False)
    except (store.LeaseLost, store.RunNotFound):
        return


def execute(engine, run_id):
    from eduweave import authoring

    try:
        token = store.claim(engine, run_id)
    except store.RunNotFound:
        return
    if token is None:
        return
    try:
        with engine.connect() as conn:
            run = store.load(conn, run_id)
            gate = run.current_node if run.definition == store.AUTHORING else store.GATE_KEY
            decision = conn.scalar(
                select(approvals.c.action).where(
                    approvals.c.run_id == run_id,
                    approvals.c.gate_key == gate,
                )
            )
        if run.definition == store.AUTHORING:
            authoring.check_run(engine, run)
        elif run.definition != store.DEFINITION:
            fail_owned(engine, run_id, token, "unknown_definition")
            return
        url = engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
        with psycopg.connect(
            url,
            autocommit=True,
            row_factory=dict_row,
            connect_timeout=3,
            options="-c search_path=workflow_checkpoint",
        ) as conn:
            saver = FencedSaver(conn, run_id, token)
            if run.definition == store.AUTHORING:
                app = authoring.build_graph(engine, run, node_runner(engine, run, token), saver)
            else:
                app = demo_graph(engine, run, token, saver)
            config = {"configurable": {"thread_id": str(run_id)}}
            state = app.get_state(config)
            if state.created_at is None:
                app.invoke({}, config)
                state = app.get_state(config)
            elif state.next and not interrupted(state):
                app.invoke(None, config)
                state = app.get_state(config)
            if interrupted(state) and decision == "approve":
                command = (
                    authoring.gate_revision(gate) if run.definition == store.AUTHORING else decision
                )
                app.invoke(Command(resume=command), config)
                state = app.get_state(config)
        with engine.begin() as conn:
            run = store.owned(conn, run_id, token)
            require_course_access(conn, run.actor_id, run.course_id, manage=True)
            if interrupted(state) and decision is None:
                key = (
                    authoring.gate_key(state.values["revision"])
                    if run.definition == store.AUTHORING
                    else store.GATE_KEY
                )
                store.transition(conn, run, "WAITING_FOR_APPROVAL", current_node=key)
            elif not state.next and run.definition == store.AUTHORING:
                authoring.publish(conn, run, state.values["approved_revision"])
            elif not state.next and state.values.get("output"):
                store.transition(conn, run, "COMPLETED")
            else:
                store.transition(
                    conn, run, "FAILED", error_code="graph_incomplete", recoverable=False
                )
    except (store.LeaseLost, store.RunNotFound, StopExecution):
        return
    except (CourseNotFound, CourseManagementDenied):
        fail_owned(engine, run_id, token, "authorization_or_binding_changed")
    except authoring.AuthoringConflict as error:
        fail_owned(engine, run_id, token, error.code)
    except (SQLAlchemyError, psycopg.Error):
        raise
    except Exception:
        fail_owned(engine, run_id, token, "internal_error")
        raise
