"""Read and dispatch against the exact Orca runtime that owns this run."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

from materials import digest, immutable
from stage_catalog import MEASUREMENT_KINDS, MODELS, model_effort, model_route

SESSION_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def activity_ms(value):
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return int(stamp.timestamp() * 1000)
        except (ValueError, OverflowError):
            pass
    return 0


def dispatch_session(dispatch):
    pane = re.fullmatch(r"structured-agent-session-(" + SESSION_ID + r")(?::[^:]+)?",
                        dispatch.get("assigneePaneKey") or "")
    incarnation = dispatch.get("processIncarnation")
    if incarnation:
        matched = re.fullmatch(r"structured:(" + SESSION_ID + r")", incarnation)
        if matched and (not pane or matched[1] == pane[1]):
            return "orca_session_id:" + matched[1]
        return None
    return "orca_session_id:" + pane[1] if pane else None


def load(path):
    return json.loads(path.read_bytes())


def save(path, value):
    immutable(
        path, (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode()
    )


class NotSent(RuntimeError):
    pass


def orca(command, *args):
    launcher = os.environ.get("ORCA_CLI_COMMAND")
    if (
        not launcher
        or not Path(launcher).is_absolute()
        or Path(launcher).suffix.lower() in (".cmd", ".bat")
    ):
        raise NotSent(
            "The workflow requires the native CLI launcher of this Orca installation"
        )
    try:
        run = subprocess.run(
            [
                launcher,
                "orchestration",
                command,
                "--environment",
                "local",
                *args,
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=150,
            env={**os.environ, "ORCA_BACKGROUND_LAUNCH": "1"},
        )
    except (FileNotFoundError, PermissionError) as exc:
        raise NotSent(str(exc)) from exc
    return result_or_raise(run)


def result_or_raise(run):
    try:
        response = json.loads(run.stdout)
    except ValueError as exc:
        raise RuntimeError(
            (run.stderr or run.stdout or "Orca returned no receipt")[-1600:]
        ) from exc
    if not response.get("ok"):
        row = response.get("result") or {}
        if row.get("dispatchId") and row.get("taskId"):
            return row
        err = response.get("error") or {}
        data = err.get("data") or {}
        reason = err.get("message") or str(response)
        if data.get("requestSent") is False or data.get("effectsApplied") is False:
            raise NotSent(reason[:1800])
        raise RuntimeError(reason[:1800])
    return response["result"]


def start_record(receipt):
    # Keep the public chat identity, not the raw terminal capabilities from the full receipt.
    start = {
        k: receipt[k]
        for k in (
            "taskId",
            "dispatchId",
            "runId",
            "state",
            "model",
            "followUpOf",
            "delivery",
            "keptOpen",
        )
        if k in receipt
    }
    launch = receipt.get("launch")
    requested = launch.get("requested") if isinstance(launch, dict) else None
    if isinstance(requested, dict) and requested.get("model"):
        start["model"] = requested["model"]
    effects = receipt.get("effects")
    sessions = {
        e["sessionId"]
        for e in (effects if isinstance(effects, list) else [])
        if isinstance(e, dict)
        and (e.get("kind"), e.get("role")) == ("terminal", "agent")
        and re.fullmatch(SESSION_ID, e.get("sessionId") or "")
    }
    if len(sessions) == 1:
        start["session"] = "orca_session_id:" + sessions.pop()
    elif isinstance(receipt.get("session"), str) and receipt["session"]:
        start["session"] = receipt["session"]
    return start


class NativeDriver:
    def __init__(self, control, invoke=None, allow_coordinator_override=True):
        self.invoke = invoke or orca
        self.path = control / "native"
        self.path.mkdir(exist_ok=True)
        self.meta = load(control / "run-meta.json")
        self.allow_coordinator_override = allow_coordinator_override

    def coordinator_terminal(self):
        if (
            self.allow_coordinator_override
            and os.environ.get("ORCA_AI_INFRA_COORDINATOR_RUN") == self.meta["run"]
        ):
            override = (os.environ.get("ORCA_AI_INFRA_COORDINATOR_TERMINAL") or "").strip()
            if override:
                return override
        return self.meta["terminal"]

    def file(self, stage, kind):
        if not re.fullmatch("[a-zA-Z0-9_-]+", stage):
            raise ValueError("invalid stage")
        return self.path / (stage + "." + kind + ".json")

    def _unlink_error(self, error_file):
        try:
            error_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _write_error(self, error_file, request_id, exc):
        temp_path = None
        try:
            if self.path.is_symlink() or error_file.is_symlink():
                return
            payload = (
                json.dumps(
                    {"requestId": request_id, "error": str(exc)[:1800]},
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            ).encode()
            with tempfile.NamedTemporaryFile(dir=self.path, delete=False) as temp:
                temp_path = Path(temp.name)
                temp.write(payload)
                temp.flush()
            if error_file.is_symlink():
                temp_path.unlink(missing_ok=True)
                return
            os.replace(temp_path, error_file)
            temp_path = None
        except OSError:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _last_error_suffix(self, error_file, request_id):
        try:
            if error_file.is_symlink() or not error_file.is_file():
                return ""
            recorded = load(error_file)
            if (
                isinstance(recorded, dict)
                and recorded.get("requestId") == request_id
                and isinstance(recorded.get("error"), str)
                and recorded["error"].strip()
            ):
                return ". Last error: " + recorded["error"].strip()
        except (OSError, ValueError):
            pass
        return ""

    def _record_start(self, prior, error_file, receipt, *, keep_open):
        start = start_record(receipt)
        save(prior, start)
        self._unlink_error(error_file)
        if keep_open and not receipt.get("keptOpen") and self.allow_coordinator_override:
            try:
                self.invoke("worker-keep-open", "--dispatch", start["dispatchId"])
            except Exception:
                pass
        return start

    def _reconcile_unsettled(
        self, prior, error_file, body, prompt, title, follow, previous
    ):
        expected_parent = previous["dispatch"] if previous else None
        suffix = self._last_error_suffix(error_file, body["requestId"])
        result = self.invoke("request-show", "--request", body["requestId"], "--full")
        state = result.get("state") if isinstance(result, dict) else None
        if state == "completed":
            receipt = result.get("receipt")
            if isinstance(receipt, dict) and receipt.get("dispatchId") and receipt.get("taskId"):
                run_info = receipt.get("run")
                receipt_run = receipt.get("runId") or (
                    run_info.get("id") if isinstance(run_info, dict) else None
                )
                if (
                    receipt_run == self.meta["run"]
                    and receipt.get("followUpOf") == expected_parent
                ):
                    return self._record_start(
                        prior, error_file, receipt, keep_open=not previous
                    )
            raise RuntimeError(
                "Unsettled native launch; inspect request "
                + body["requestId"]
                + " (completed)"
                + suffix
            )
        if state == "pending":
            receipt = result.get("receipt")
            accepted = receipt.get("accepted") if isinstance(receipt, dict) else None
            if (
                isinstance(accepted, dict)
                and accepted.get("dispatchId")
                and accepted.get("taskId")
            ):
                exact = self.invoke(
                    "worker-show", "--dispatch", accepted["dispatchId"], "--full"
                )["dispatch"]
                if (exact["taskId"], exact["runId"], exact.get("followUpOf")) == (
                    accepted["taskId"],
                    self.meta["run"],
                    expected_parent,
                ):
                    recovered = {
                        "dispatchId": accepted["dispatchId"],
                        "taskId": accepted["taskId"],
                    }
                    if session := dispatch_session(exact):
                        recovered["session"] = session
                    return self._record_start(
                        prior, error_file, recovered, keep_open=not previous
                    )
            raise RuntimeError(
                "Unsettled native launch; inspect request "
                + body["requestId"]
                + " (pending)"
                + suffix
            )
        if state == "absent":
            tasks = self.invoke("task-list", "--run", self.meta["run"], "--full")["tasks"]
            matches = [
                j
                for j in tasks
                if j.get("dispatch_id")
                and j.get("spec") == prompt.read_text()
                and (j.get("task_title") == title or follow)
            ]
            if len(matches) == 1:
                j = matches[0]
                exact = self.invoke(
                    "worker-show", "--dispatch", j["dispatch_id"], "--full"
                )["dispatch"]
                if (exact["taskId"], exact["runId"], exact.get("followUpOf")) == (
                    j["id"],
                    self.meta["run"],
                    expected_parent,
                ):
                    recovered = {"dispatchId": j["dispatch_id"], "taskId": j["id"]}
                    if session := dispatch_session(exact):
                        recovered["session"] = session
                    return self._record_start(
                        prior, error_file, recovered, keep_open=not previous
                    )
            raise RuntimeError(
                "Unsettled native launch; inspect request "
                + body["requestId"]
                + " (absent)"
                + suffix
            )
        raise RuntimeError(
            "Unsettled native launch; inspect request "
            + body["requestId"]
            + " ("
            + str(state)
            + ")"
            + suffix
        )

    def dispatch(self, stage, route, prompt, dependencies, follow=None):
        prior = self.file(stage, "start")
        title = "AI Infra · " + stage
        spec_path = self.path.parent / "specs" / (stage + ".json")
        spec = load(spec_path) if spec_path.is_file() else None
        agent, model = model_route(self.meta, route)
        previous = self.status(follow) if follow else None
        if previous is not None:
            if previous.get("native_status") != "completed":
                raise ValueError("original Dispatch is incomplete")
            agent, model = previous.get("provider") or agent, previous["model"]
            effort = spec.get("effort") if spec is not None else previous.get("effort")
        else:
            effort = spec.get("effort") if spec is not None else model_effort(self.meta, route)
        intent = self.file(stage, "intent")
        body = {
            "stage": stage,
            "model": model,
            "provider": agent,
            "follow_up_of": follow,
            "prompt_sha256": digest(prompt.read_bytes()),
            "requestId": str(
                uuid.uuid5(uuid.NAMESPACE_URL, self.meta["run"] + "/" + stage)
            ),
        }
        if effort:
            body["effort"] = effort
        if intent.exists():
            recorded = load(intent)
            if "provider" not in recorded and agent == MODELS[route][0]:
                body.pop("provider")
            if recorded != body:
                raise ValueError("native intent changed")
        if prior.exists():
            if not intent.is_file():
                raise ValueError("native dispatch has no original intent")
            return load(prior)
        unsent = self.file(stage, "not-sent")
        error_file = self.file(stage, "error")
        if intent.exists() and not unsent.exists():
            return self._reconcile_unsettled(
                prior, error_file, body, prompt, title, follow, previous
            )
        common = [
            "--run",
            self.meta["run"],
            "--from",
            self.coordinator_terminal(),
            "--retry-request",
            body["requestId"],
        ]
        if previous:
            command = "send"
            invoke_args = [
                *common,
                "--to",
                "dispatch:" + previous["dispatch"],
                "--subject",
                title,
                "--body-file",
                str(prompt),
                "--full",
            ]
        else:
            command = "worker-start"
            args = [
                "--worktree",
                "id:" + self.meta["workspaceId"],
                "--agent",
                agent,
                "--model",
                model,
                "--spec-file",
                str(prompt),
                "--task-title",
                title,
                "--keep-open",
            ]
            launch_effort = effort or ("medium" if agent in ("codex", "claude") else None)
            if launch_effort:
                args += ["--effort", launch_effort]
            if dependencies:
                args += [
                    "--deps",
                    json.dumps([self.status(s)["task"] for s in dependencies]),
                ]
            invoke_args = [*common, *args, "--full"]
        if not intent.exists():
            save(intent, body)
        if unsent.exists():
            unsent.unlink()
        try:
            receipt = self.invoke(command, *invoke_args)
        except NotSent:
            save(unsent, body)
            self._unlink_error(error_file)
            raise
        except Exception as exc:
            self._write_error(error_file, body["requestId"], exc)
            raise
        if not receipt.get("dispatchId") or not receipt.get("taskId"):
            exc = RuntimeError(
                "Native launch has no task/dispatch. Reconcile request "
                + body["requestId"]
            )
            self._write_error(error_file, body["requestId"], exc)
            raise exc
        return self._record_start(prior, error_file, receipt, keep_open=False)

    def status(self, stage):
        completed = self.file(stage, "done")
        if completed.exists():
            return load(completed)
        start = load(self.file(stage, "start"))
        task, dispatch = start["taskId"], start["dispatchId"]
        observed = self.invoke("worker-show", "--dispatch", dispatch, "--full")
        d = observed["dispatch"]
        if not d or (d["id"], d["taskId"], d["runId"]) != (
            dispatch,
            task,
            self.meta["run"],
        ):
            raise ValueError("native dispatch identity changed")
        terminal = d.get("status")
        session = dispatch_session(d)
        if terminal in ("failed", "abandoned", "canceled", "cancelled", "stopped"):
            spec_path = self.path.parent / "specs" / (stage + ".json")
            if spec_path.is_file():
                spec = load(spec_path)
                if (spec.get("inference_engine_guardrails") is True and spec.get("execution_target_sha256")
                        and spec["kind"] in MEASUREMENT_KINDS and "technical_repair" not in spec):
                    return dict(run=self.meta["run"], stage=stage, task=task, dispatch=dispatch,
                                session=session or start.get("session") or "",
                                native_status=str(terminal), outcome="failed")
            raise RuntimeError(
                "Native Dispatch " + dispatch + " ended: " + str(terminal)
            )
        if not d.get("completedAt"):
            pending = {"state": "pending", "task": task, "dispatch": dispatch}
            if session:
                pending["session"] = session
            turn = observed.get("turnReceipt") or {}
            if not session or (turn.get("task"), turn.get("dispatch"), turn.get("session")) != (
                task, dispatch, session.removeprefix("orca_session_id:")
            ):
                turn = {}
            ended = activity_ms(turn.get("endedAt"))
            if ended and turn.get("kind") in ("waiting_worker_receipt", "provider_usage_limit"):
                pending["wait"] = {"kind": turn["kind"], "endedAt": ended}
                if turn["kind"] == "provider_usage_limit" and type(turn.get("retryAt")) is int and turn["retryAt"] > 0:
                    pending["wait"]["retryAt"] = turn["retryAt"]
            if activity := max(ended, activity_ms(d.get("updatedAt")), activity_ms(d.get("dispatchedAt"))):
                pending["lastActivityAt"] = activity
            return pending
        # Expand only on completed Dispatches, so newer unrelated mail cannot hide the receipt.
        limit = 64
        while True:
            messages = self.invoke(
                "inbox",
                "--terminal",
                "run:" + self.meta["run"],
                "--limit",
                str(limit),
                "--full",
            )["messages"]
            found = []
            for m in messages:
                if m["type"] != "worker_done":
                    continue
                p = m.get("payload") or {}
                if isinstance(p, str):
                    p = json.loads(p)
                if (p.get("taskId"), p.get("dispatchId")) == (task, dispatch):
                    found.append((m, p))
            if found:
                break
            if len(messages) < limit or limit >= 65536:
                raise RuntimeError(
                    "No matching worker_done found for completed Dispatch " + dispatch
                )
            limit *= 2
        if len(found) != 1:
            raise ValueError("ambiguous native completion")
        m, p = found[0]
        if not session:
            raise ValueError(
                "A native structured chat is required to verify author identity; inspect "
                + dispatch
            )
        job = next(
            (
                j
                for j in self.invoke("task-list", "--run", self.meta["run"])["tasks"]
                if j["id"] == task
            ),
            None,
        )
        if not job or job["status"] not in ("completed", "failed"):
            return {"state": "await_native_settlement", "session": session,
                    "lastActivityAt": activity_ms(d.get("completedAt"))}
        original = load(self.file(stage, "intent"))
        if original["follow_up_of"]:
            old = self.status(original["follow_up_of"])
            if (
                session != old["session"]
                or d.get("followUpOf") != old["dispatch"]
                or old["task"] == task
                or old["dispatch"] == dispatch
            ):
                raise ValueError("follow-up did not resume the original author")
        spec_path = self.path.parent / "specs" / (stage + ".json")
        spec_effort = load(spec_path).get("effort") if spec_path.is_file() else None
        if original.get("effort") and spec_effort and original["effort"] != spec_effort:
            raise ValueError("Native launch intent effort differs from assignment")
        expected_effort = original.get("effort") or spec_effort
        route = (observed.get("worker") or {}).get("startOptions") or {}
        launch = route.get("launch") or {}
        request = launch.get("requested") or {}
        actual = launch.get("effective") or {}
        effective = actual.get("model")
        provider = actual.get("agent")
        effective_effort = actual.get("effort")
        if original["follow_up_of"]:
            # A resumed chat may report only part of its launch settings.
            if effective is None:
                effective = old.get("resolvedModel", old["model"])
            if provider is None:
                provider = old.get("provider")
            if effective_effort is None:
                effective_effort = old.get("effort")
        expected_provider = original.get("provider") or next(
            agent for agent, model in MODELS.values() if model == original["model"]
        )
        alias = (expected_provider, original["model"]) == ("claude", "opus")
        if alias:
            selected = request.get("model")
            if selected is None:
                selected = old["model"] if original["follow_up_of"] else start.get("model")
            if selected != "opus" or request.get("agent") not in (None, "claude") or provider != "claude":
                raise ValueError("Native launch does not identify the requested Claude Code opus alias")
        elif (effective, provider) != (original["model"], expected_provider):
            raise ValueError(f"Unexpected native launch provider/model: {provider}/{effective}")
        if expected_effort and effective_effort != expected_effort:
            raise ValueError(
                f"Unexpected native launch effort: {effective_effort} (expected {expected_effort})"
            )
        row = dict(
            run=self.meta["run"],
            stage=stage,
            task=task,
            dispatch=dispatch,
            session=session,
            native_status=job["status"],
            model=original["model"],
            provider=provider,
            **({"effort": effective_effort} if expected_effort else {}),
            **({"resolvedModel": effective} if alias and effective and effective != "opus" else {}),
            follow_up_of=d.get("followUpOf"),
            mail_id=m["id"],
            outcome=p.get("outcome"),
            started_at=d.get("dispatchedAt"),
            completed_at=d["completedAt"],
        )
        save(completed, row)
        return row
