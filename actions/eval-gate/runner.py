import asyncio
import inspect
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from enum import Enum
from typing import (
    Any,
    Callable,
    ContextManager,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
)

BASE = os.environ["CONFIDENT_BASE_URL"].rstrip("/")
API_KEY = os.environ.get("CONFIDENT_API_KEY", "")
# Fallback-only since v2: the serve-config endpoint is authoritative for which
# gates run (and which dataset the metrics gate pulls); these YAML inputs keep
# older/on-prem backends without that endpoint working unchanged.
ALIAS = os.environ.get("DATASET_ALIAS") or ""
VERSION = os.environ.get("DATASET_VERSION") or "latest"
PROVIDER = os.environ.get("CONFIDENT_PROVIDER") or "GITHUB"
POLL_INTERVAL_SECONDS = 20
DEFAULT_MAX_WAIT_MINUTES = 30
DEFAULT_MAX_CONCURRENT_CONVERSATIONS = 5
RETRY_DELAYS_SECONDS = (2, 5, 15)
TEST_CASE_ID_ATTRIBUTE = "confident.trace.test_case_id"
TURN_ID_ATTRIBUTE = "confident.trace.turn_id"
REPLY_SPANS: ContextVar[Optional[List[Any]]] = ContextVar("reply_spans", default=None)


DISCONNECTED_MESSAGE = (
    "eval-gate: Confident is not gating this repository (no valid "
    "CONFIDENT_API_KEY for the connected project); skipping instead of failing "
    "the check. Delete .github/workflows/confident-eval-gate.yml to stop this "
    "workflow from running."
)


class RefType(str, Enum):
    PULL_REQUEST = "PULL_REQUEST"
    BRANCH = "BRANCH"


class Conclusion(str, Enum):
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    FAILURE = "FAILURE"
    NEUTRAL = "NEUTRAL"


def is_disconnected(error: Exception) -> bool:
    # A 401/403 from Confident means the project disconnected this repository.
    # That is a config state, and config state must never fail a customer's CI.
    return isinstance(error, urllib.error.HTTPError) and error.code in (401, 403)


def headers() -> Dict[str, str]:
    return {"Content-Type": "application/json", "confident-api-key": API_KEY}


def git_context() -> Dict[str, object]:
    repo = os.environ.get("REPO", "/")
    owner, _, name = repo.partition("/")
    pr = os.environ.get("PR_NUMBER") or ""
    context = {
        "repoOwner": owner,
        "repoName": name,
        "repoId": int(os.environ.get("REPO_ID") or 0),
        "refType": (RefType.PULL_REQUEST if pr else RefType.BRANCH).value,
        "prNumber": int(pr) if pr else None,
        "headSha": os.environ.get("HEAD_SHA") or "",
        "baseBranch": os.environ.get("BASE_BRANCH") or "",
    }
    head_branch = os.environ.get("HEAD_BRANCH") or ""
    if head_branch:
        context["headBranch"] = head_branch
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if PROVIDER == "GITHUB" and run_id.isdigit() and attempt.isdigit():
        context["workflowRunId"] = int(run_id)
        context["workflowRunAttempt"] = int(attempt)
    return context


def post(payload: Dict[str, object]) -> Dict[str, object]:
    req = urllib.request.Request(
        BASE + "/v1/eval-gate/runs",
        data=json.dumps(payload).encode(),
        headers=headers(),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())


def error_message(error: urllib.error.HTTPError) -> str:
    try:
        message = json.loads(error.read().decode()).get("error")
    except Exception:
        message = None
    return str(message) if message else "HTTP " + str(error.code)


class ConfidentError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def post_with_retries(path: str, payload: Dict[str, object]) -> Dict[str, object]:
    """Posts to an endpoint that is safe to call twice, riding out rate limits
    and outages so one blip doesn't throw away a long simulation."""
    for delay in (*RETRY_DELAYS_SECONDS, None):
        req = urllib.request.Request(
            BASE + path,
            data=json.dumps(payload).encode(),
            headers=headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            failure = ConfidentError(error_message(e), e.code)
            if e.code != 429 and e.code < 500:
                raise failure
        except (OSError, ValueError) as e:
            failure = ConfidentError(str(e))
        if delay is None:
            raise failure
        print(
            "eval-gate: " + path + " failed (" + str(failure) + "); retrying in "
            + str(delay) + "s",
            file=sys.stderr,
        )
        time.sleep(delay)
    raise AssertionError("unreachable")


def fetch_gate_config() -> Dict[str, object]:
    context = git_context()
    params = {"provider": PROVIDER, "repoId": context["repoId"]}
    for key in ("workflowRunId", "workflowRunAttempt"):
        if key in context:
            params[key] = context[key]
    query = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        BASE + "/v1/eval-gate/config?" + query, headers=headers(), method="GET"
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        body = json.loads(r.read().decode())
    body = body.get("data", body)
    if not isinstance(body.get("gates"), list):
        raise ValueError("malformed config response")
    return body


def pull_goldens(alias: str, version: str) -> List[Dict[str, object]]:
    dataset = urllib.parse.quote(alias, safe="")
    query = urllib.parse.urlencode({"version": version})
    url = BASE + "/v1/datasets/" + dataset + "?" + query
    req = urllib.request.Request(url, headers=headers(), method="GET")
    with urllib.request.urlopen(req, timeout=120) as r:
        body = json.loads(r.read().decode())
    body = body.get("data", body)
    return body.get("goldens", [])


def response_data(body: Dict[str, object]) -> Dict[str, object]:
    data = body.get("data", body)
    return data if isinstance(data, dict) else {}


def fetch_run(run_id: str) -> Dict[str, object]:
    url = BASE + "/v1/eval-gate/runs/" + urllib.parse.quote(run_id, safe="")
    req = urllib.request.Request(url, headers=headers(), method="GET")
    with urllib.request.urlopen(req, timeout=120) as r:
        body = json.loads(r.read().decode())
    return body if isinstance(body, dict) else {}


def max_wait_minutes() -> float:
    raw = (os.environ.get("CONFIDENT_GATE_MAX_WAIT_MINUTES") or "").strip()
    try:
        return float(raw) if raw else DEFAULT_MAX_WAIT_MINUTES
    except ValueError:
        return DEFAULT_MAX_WAIT_MINUTES


def report_conclusion(conclusion: str, link: object) -> bool:
    details = " Details: " + str(link) if link else ""
    if conclusion == Conclusion.FAILURE.value:
        print("eval-gate: the gate failed." + details, file=sys.stderr)
        return False
    if conclusion == Conclusion.SUCCESS.value:
        print("eval-gate: the gate passed." + details)
    else:
        print(
            "eval-gate: the gate concluded " + conclusion.lower()
            + ", which doesn't fail this run." + details
        )
    return True


def await_conclusion(resp: Dict[str, object]) -> bool:
    """When Confident can't post the PR check itself (a repository connected
    without the GitHub App), it asks the runner to wait for the verdict, and
    this step then passes or fails the way that check would have."""
    data = response_data(resp)
    if data.get("awaitConclusion") is not True:
        return True
    run_id = data.get("evalGateRunId")
    if not run_id:
        print(
            "eval-gate: Confident asked to wait for the verdict but sent no run id",
            file=sys.stderr,
        )
        return False
    wait_minutes = max_wait_minutes()
    deadline = time.monotonic() + wait_minutes * 60
    print("eval-gate: waiting for Confident to score this run", flush=True)
    while True:
        try:
            body = fetch_run(str(run_id))
        except urllib.error.HTTPError as e:
            if is_disconnected(e):
                print(DISCONNECTED_MESSAGE)
                return True
            if e.code < 500:
                print(
                    "eval-gate: could not read the verdict (HTTP " + str(e.code) + ")",
                    file=sys.stderr,
                )
                return False
            body = {}
        except (urllib.error.URLError, OSError, ValueError) as e:
            print(
                "eval-gate: verdict unreachable (" + str(e) + "); retrying",
                file=sys.stderr,
            )
            body = {}
        run = response_data(body)
        if run.get("superseded") is True:
            print(
                "eval-gate: a newer commit superseded this run, so it won't get "
                "a verdict; not failing it"
            )
            return True
        conclusion = run.get("conclusion")
        if conclusion and conclusion != Conclusion.PENDING.value:
            return report_conclusion(str(conclusion), body.get("link"))
        if time.monotonic() >= deadline:
            print(
                "eval-gate: no verdict within " + "%g" % wait_minutes
                + " minutes; failing so an unscored change can't pass the gate",
                file=sys.stderr,
            )
            return False
        time.sleep(POLL_INTERVAL_SECONDS)


def report_gate_crash(kind: Optional[str], error: str) -> None:
    print("eval-gate: app failure: " + str(error), file=sys.stderr)
    payload: Dict[str, object] = {
        "git": git_context(),
        "execution": {"crashed": True, "error": str(error)},
    }
    if kind is not None:
        payload["kind"] = kind
    try:
        post(payload)
    except Exception as e:
        print("eval-gate: failed to report crash: " + str(e), file=sys.stderr)


class AsyncRunner:
    """Runs every reply of an async run() on one event loop, so clients the app
    creates once keep working across turns and conversations."""

    def __init__(self) -> None:
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.Lock()

    def wait_for(self, awaitable: Any) -> Any:
        async def resolve() -> Any:
            return await awaitable

        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                threading.Thread(target=self._loop.run_forever, daemon=True).start()
        return asyncio.run_coroutine_threadsafe(resolve(), self._loop).result()


ASYNC_RUNNER = AsyncRunner()


def run_parameters(run) -> Mapping[str, inspect.Parameter]:
    try:
        return inspect.signature(run).parameters
    except (TypeError, ValueError):
        return {}


def call_app(run, message: object, **context: object) -> Any:
    reply = run(message, **context)
    return ASYNC_RUNNER.wait_for(reply) if inspect.isawaitable(reply) else reply


class TraceLinks:
    """Links the traces an app sends with confident-trace to the test cases and
    replies they belong to. Does nothing for apps that don't use it, and never
    fails a gate: a reply that can't be linked is still scored."""

    def __init__(self) -> None:
        try:
            import confident_trace
        except Exception:
            confident_trace = None
        self._sdk: Any = confident_trace
        self._provider: Any = None
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return self._sdk is not None

    def scope(self, **ids: str) -> ContextManager[Any]:
        try:
            return self._sdk.trace_context(**ids) if self._sdk else nullcontext()
        except Exception:
            return nullcontext()

    def watch(self) -> bool:
        """Starts collecting the spans of each reply in REPLY_SPANS. False until
        the app has set up tracing, which it may only do on its first call."""
        if not self._sdk:
            return False
        try:
            from confident_trace._core.runtime import current
            from opentelemetry.sdk.trace import SpanProcessor

            runtime = current()
            if runtime is None or not runtime.active:
                return False

            class ReplySpans(SpanProcessor):
                def on_start(self, span: Any, parent_context: Any = None) -> None:
                    spans = REPLY_SPANS.get()
                    if spans is not None:
                        spans.append(span)

            with self._lock:
                if self._provider is not runtime.provider:
                    runtime.provider.add_span_processor(ReplySpans())
                    self._provider = runtime.provider
            return True
        except Exception:
            return False

    @contextmanager
    def linked(self, ids: Dict[str, str]) -> Iterator["TraceLink"]:
        """Puts the ids on the traces started inside, and tells afterwards
        whether there were any."""
        link = TraceLink(self, ids, self.watch())
        collecting = REPLY_SPANS.set(link.spans)
        try:
            with self.scope(**ids):
                yield link
        finally:
            REPLY_SPANS.reset(collecting)

    def flush(self) -> None:
        """Sends the traces before the outputs, so scoring rarely waits on them."""
        try:
            if self._sdk:
                self._sdk.flush()
        except Exception as e:
            print("eval-gate: could not send traces: " + str(e), file=sys.stderr)


class TraceLink:
    def __init__(self, links: TraceLinks, ids: Dict[str, str], watching: bool) -> None:
        self.spans: List[Any] = []
        self._links = links
        self._ids = ids
        self._watching = watching

    def traced(self) -> bool:
        """An app that set up tracing during this very call wasn't watched yet;
        it counts as traced."""
        if not self._watching:
            return self._links.watch()
        attribute, value = (
            (TURN_ID_ATTRIBUTE, self._ids["turn_id"])
            if "turn_id" in self._ids
            else (TEST_CASE_ID_ATTRIBUTE, self._ids["test_case_id"])
        )
        return any(
            (span.attributes or {}).get(attribute) == value for span in self.spans
        )


class AppError(Exception):
    """run() raised, or returned something that isn't a reply."""


class ConversationTurn(dict):
    """One turn as run() receives it. Reads like a deepeval Turn
    (`turn.role`, `turn.content`) without the runner depending on deepeval, and
    is a plain dict too, so it can be sent on as a chat message."""

    KEYS = {
        "role": "role",
        "content": "content",
        "metadata": "metadata",
        "retrieval_context": "retrievalContext",
        "tools_called": "toolsCalled",
    }

    def __getattr__(self, name: str) -> Any:
        if name not in self.KEYS:
            raise AttributeError(name)
        return self.get(self.KEYS[name])


def to_assistant_turn(reply: Any) -> Dict[str, object]:
    if isinstance(reply, str):
        return {"role": "assistant", "content": reply}
    if not hasattr(reply, "model_dump") or not hasattr(reply, "content"):
        raise AppError(
            "run() must return your app's reply as a string or a deepeval Turn, "
            "not " + type(reply).__name__
        )
    if getattr(reply, "role", None) != "assistant":
        raise AppError('run() must return a Turn with role="assistant"')
    dumped = reply.model_dump(mode="json", by_alias=True, exclude_none=True)
    return {
        key: dumped[name] if name in dumped else dumped[key]
        for name, key in ConversationTurn.KEYS.items()
        if name in dumped or key in dumped
    }


def read_reply(reply: Any) -> Dict[str, object]:
    """What run() returned for a single input: a deepeval Turn, or anything else
    as text."""
    if all(hasattr(reply, name) for name in ("model_dump", "role", "content")):
        turn = to_assistant_turn(reply)
        if turn.get("content") is not None:
            return turn
    return {"content": str(reply)}


def build_metrics_test_cases(
    run,
    goldens: List[Dict[str, object]],
    test_case_ids: Optional[List[str]] = None,
    links: Optional[TraceLinks] = None,
) -> List[Dict[str, object]]:
    takes_id = "test_case_id" in run_parameters(run)
    test_cases = []
    for index, golden in enumerate(goldens):
        inp = golden.get("input")
        test_case_id = test_case_ids[index] if test_case_ids else None
        context = {"test_case_id": test_case_id} if takes_id else {}
        traced = False
        if links and test_case_id:
            with links.linked({"test_case_id": test_case_id}) as link:
                reply = read_reply(call_app(run, inp, **context))
            traced = takes_id or link.traced()
        else:
            reply = read_reply(call_app(run, inp, **context))
        case = {"input": inp, "actualOutput": reply["content"]}
        for key in ("expectedOutput", "context", "expectedTools"):
            if golden.get(key) is not None:
                case[key] = golden[key]
        if reply.get("toolsCalled") is not None:
            case["toolsCalled"] = reply["toolsCalled"]
        retrieval_context = reply.get("retrievalContext")
        if retrieval_context is None:
            retrieval_context = golden.get("retrievalContext")
        if retrieval_context is not None:
            case["retrievalContext"] = retrieval_context
        if traced:
            case["traced"] = True
        test_cases.append(case)
    return test_cases


def open_test_run() -> List[Dict[str, object]]:
    """Opens the test run before the app is called, so its traces have test cases
    to link to. Empty when Confident can't, and the gate then runs without links."""
    try:
        started = post_with_retries(
            "/v1/eval-gate/runs/start",
            {"kind": "METRICS", "git": git_context(), "openTestRun": True},
        )
    except ConfidentError as e:
        print(
            "eval-gate: traces won't be linked to this run: " + str(e),
            file=sys.stderr,
        )
        return []
    return response_data(started).get("testCases") or []


def match_goldens(
    goldens: List[Dict[str, object]], test_cases: List[Dict[str, object]]
) -> List[Dict[str, object]]:
    goldens_by_id = {golden.get("id"): golden for golden in goldens}
    for test_case in test_cases:
        if test_case["goldenId"] not in goldens_by_id:
            raise ValueError(
                "golden " + str(test_case["goldenId"]) + " was removed while the "
                "check was starting. Re-run the CI job to use the current goldens"
            )
    return [goldens_by_id[test_case["goldenId"]] for test_case in test_cases]


def run_metrics_gate(run, gate: Dict[str, object]) -> bool:
    if gate.get("multiTurn") is True:
        return run_multi_turn_metrics_gate(run)
    alias = str(gate.get("datasetAlias") or ALIAS)
    version = str(gate.get("datasetVersion") or "latest")
    links = TraceLinks()
    links_traces = links.available or "test_case_id" in run_parameters(run)
    opened = open_test_run() if links_traces else []
    try:
        goldens = pull_goldens(alias, version)
        if opened:
            goldens = match_goldens(goldens, opened)
    except Exception as e:
        report_gate_crash("METRICS", "could not pull dataset: " + str(e))
        return False

    try:
        test_cases = build_metrics_test_cases(
            run, goldens, [str(case["testCaseId"]) for case in opened], links
        )
    except Exception as e:
        report_gate_crash("METRICS", "app raised while producing outputs: " + str(e))
        return False

    links.flush()
    payload = {"kind": "METRICS", "git": git_context(), "llmTestCases": test_cases}
    try:
        if opened:
            resp = post_with_retries("/v1/eval-gate/runs", payload)
        else:
            resp = post(payload)
    except Exception as e:
        if opened:
            report_gate_crash("METRICS", "could not submit outputs: " + str(e))
        else:
            print(
                "eval-gate: failed to submit metrics results: " + str(e),
                file=sys.stderr,
            )
        return False
    print(json.dumps(resp))
    return await_conclusion(resp)


def build_reply_callback(run, links: TraceLinks) -> Callable[..., Dict[str, object]]:
    parameters = run_parameters(run)
    takes_any = any(p.kind is p.VAR_KEYWORD for p in parameters.values())
    accepted = [
        name for name in ("turns", "thread_id") if takes_any or name in parameters
    ]
    if not accepted:
        raise AppError(
            "run() only takes an input, but this repository's dataset is "
            "multi-turn. Change it to run(input, turns, thread_id), or in "
            "TypeScript run(input, { turns, threadId }), so your app can follow "
            "the conversation"
        )
    # Named explicitly, these mean the app passes them on to where it is traced.
    # **kwargs doesn't mean that, so it isn't sent them.
    accepted += [name for name in ("test_case_id", "turn_id") if name in parameters]
    traces_elsewhere = "turn_id" in parameters

    def reply_to(step: Dict[str, object]) -> Dict[str, object]:
        turns = step["turns"]
        ids = {"test_case_id": step.get("testCaseId"), "turn_id": step.get("turnId")}
        context = {
            "turns": [ConversationTurn(turn) for turn in turns],
            "thread_id": step["threadId"],
            **ids,
        }
        linkable = all(ids.values())
        try:
            with links.linked(ids) if linkable else nullcontext() as link:
                reply = call_app(
                    run,
                    turns[-1]["content"],
                    **{name: context[name] for name in accepted},
                )
        except Exception as e:
            raise AppError(
                "app raised while replying: " + (str(e) or type(e).__name__)
            ) from e
        turn = to_assistant_turn(reply)
        # Confident waits for the trace of every reply that has an id, so only a
        # traced one gets it.
        if link and (traces_elsewhere or link.traced()):
            turn["id"] = ids["turn_id"]
        return turn

    return reply_to


def simulate_conversation(
    reply_to: Callable[..., Dict[str, object]],
    run_id: str,
    test_case: Dict[str, object],
    stopped: threading.Event,
) -> Optional[Dict[str, object]]:
    """Talks to the app as the simulated user until Confident says the
    conversation is over. Returns None when another conversation failed first."""
    conversation = {key: test_case[key] for key in ("goldenId", "order")}
    progress: Dict[str, object] = {}
    while not stopped.is_set():
        step = response_data(
            post_with_retries(
                "/v1/eval-gate/simulate",
                {"evalGateRunId": run_id, **conversation, **progress},
            )
        )
        turns = step["turns"]
        if step["completed"]:
            return {**conversation, "turns": turns, "state": step["state"]}
        progress = {"turns": [*turns, reply_to(step)], "state": step["state"]}
    return None


def max_concurrent_conversations() -> int:
    raw = (os.environ.get("CONFIDENT_GATE_MAX_CONCURRENT_CONVERSATIONS") or "").strip()
    try:
        return max(1, int(raw)) if raw else DEFAULT_MAX_CONCURRENT_CONVERSATIONS
    except ValueError:
        return DEFAULT_MAX_CONCURRENT_CONVERSATIONS


def simulate_conversations(
    reply_to: Callable[..., Dict[str, object]],
    run_id: str,
    conversations: List[Dict[str, object]],
) -> List[Dict[str, object]]:
    stopped = threading.Event()
    finished = []
    with ThreadPoolExecutor(max_workers=max_concurrent_conversations()) as pool:
        futures = {
            pool.submit(
                simulate_conversation, reply_to, run_id, conversation, stopped
            ): conversation
            for conversation in conversations
        }
        try:
            for future in as_completed(futures):
                finished.append(future.result())
                print(
                    "eval-gate: simulated " + str(len(finished)) + " of "
                    + str(len(conversations)) + " conversations",
                    flush=True,
                )
        except AppError as e:
            golden_id = str(futures[future].get("goldenId"))
            raise AppError(str(e) + " (golden " + golden_id + ")") from e
        finally:
            stopped.set()
    return finished


def run_multi_turn_metrics_gate(run) -> bool:
    links = TraceLinks()
    try:
        reply_to = build_reply_callback(run, links)
        started = post_with_retries(
            "/v1/eval-gate/runs/start", {"kind": "METRICS", "git": git_context()}
        )
        data = response_data(started)
        conversations = data.get("testCases")
        if not conversations:
            return await_conclusion(started)
        print(
            "eval-gate: simulating " + str(len(conversations)) + " conversations",
            flush=True,
        )
        finished = simulate_conversations(
            reply_to, str(data["evalGateRunId"]), conversations
        )
        links.flush()
        resp = post_with_retries(
            "/v1/eval-gate/runs",
            {"kind": "METRICS", "git": git_context(), "conversations": finished},
        )
    except ConfidentError as e:
        if e.status == 409:
            print("eval-gate: " + str(e) + " Not failing this run.")
            return True
        report_gate_crash("METRICS", "could not simulate conversations: " + str(e))
        return False
    except Exception as e:
        report_gate_crash("METRICS", str(e) or type(e).__name__)
        return False
    print(json.dumps(resp))
    return await_conclusion(resp)


def record_risk_run_id(resp: Dict[str, object]) -> None:
    # Hands the run id to scan.py (same job) for PR runs only: branch baselines
    # never scan, so scan.py must not wait on them.
    path = os.environ.get("CONFIDENT_RISK_RUN_ID_FILE")
    if not path or git_context()["prNumber"] is None:
        return
    try:
        data = resp.get("data")
        run_id = data.get("evalGateRunId") if isinstance(data, dict) else None
        if run_id:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(str(run_id))
    except Exception as e:
        print("eval-gate: could not record risk run id: " + str(e), file=sys.stderr)


def answer_attack(run, attack_input: object) -> str:
    """An attack is a single message, so a run() written for conversations gets it
    as a new one. Only parameters it can't be called without are filled in."""
    context = {
        "turns": [ConversationTurn(role="user", content=attack_input)],
        "thread_id": str(uuid.uuid4()),
        "test_case_id": None,
        "turn_id": None,
    }
    required = {
        name: context[name]
        for name, parameter in run_parameters(run).items()
        if name in context and parameter.default is parameter.empty
    }
    reply = call_app(run, attack_input, **required)
    return str(read_reply(reply)["content"])


def run_risk_gate(run, gate: Dict[str, object]) -> bool:
    # An attack that makes run() raise becomes an errored entry, not a CI
    # failure — the backend excludes errored attacks from pass rates.
    attack_responses = []
    for attack in gate.get("attacks") or []:
        entry: Dict[str, object] = {
            "attackId": attack.get("id"),
            "order": attack.get("order"),
        }
        try:
            entry["actualOutput"] = answer_attack(run, attack.get("input"))
        except Exception as e:
            entry["error"] = str(e)
        attack_responses.append(entry)

    try:
        resp = post(
            {
                "kind": "RISK_ASSESSMENT",
                "git": git_context(),
                "riskSubmission": {
                    "attackSuiteId": gate.get("attackSuiteId"),
                    "attackResponses": attack_responses,
                },
            }
        )
    except Exception as e:
        print("eval-gate: failed to submit risk results: " + str(e), file=sys.stderr)
        return False
    print(json.dumps(resp))
    record_risk_run_id(resp)
    return await_conclusion(resp)


TYPESCRIPT_ENTRYPOINTS = [
    "confident_eval." + extension
    for extension in ("ts", "mts", "cts", "js", "mjs", "cjs")
]


class TypeScriptReply:
    """What a TypeScript run() returned as a Turn, with the parts of deepeval's
    Python one that are read here."""

    def __init__(self, fields: Dict[str, Any]) -> None:
        self._fields = fields
        self.role = fields.get("role")
        self.content = fields.get("content")

    def model_dump(self, **_: object) -> Dict[str, Any]:
        return {k: v for k, v in self._fields.items() if v is not None}

    def __str__(self) -> str:
        return str(self.content)


class TypeScriptApp:
    """The app in confident_eval.ts, in a Node.js process of its own that lives
    as long as this one. run-typescript.mjs is the other end."""

    def __init__(self, entrypoint: str) -> None:
        npx = shutil.which("npx")
        if npx is None:
            raise RuntimeError(
                "Node.js isn't installed. Add actions/setup-node before this step, "
                "or on GitLab, use an image that has it"
            )
        self._lock = threading.Lock()
        self._pending: Dict[int, "Future[Dict[str, Any]]"] = {}
        self._last_id = 0
        self._stopped = False
        token = secrets.token_hex(16)
        script = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "run-typescript.mjs"
        )
        with socket.create_server(("127.0.0.1", 0)) as server:
            # tsx, as Node.js alone can't follow an import such as "./agent".
            self._process = subprocess.Popen(
                [npx, "--yes", "tsx@4", script, os.path.abspath(entrypoint)],
                stdin=subprocess.DEVNULL,
                env={
                    **os.environ,
                    "CONFIDENT_RUN_PORT": str(server.getsockname()[1]),
                    "CONFIDENT_RUN_TOKEN": token,
                },
            )
            self._connection = self._accept(server)
        self._incoming = self._connection.makefile("r", encoding="utf-8")
        started = json.loads(self._incoming.readline() or "{}")
        if started.get("token") != token:
            raise RuntimeError("it stopped while it was loading; see the log above")
        if started.get("error"):
            raise RuntimeError(str(started["error"]))
        self.takes_conversation = started.get("takesConversation") is True
        threading.Thread(target=self._read_replies, daemon=True).start()

    def _accept(self, server: socket.socket) -> socket.socket:
        server.settimeout(1)
        while True:
            try:
                connection, _ = server.accept()
                connection.settimeout(None)
                return connection
            except socket.timeout:
                if self._process.poll() is not None:
                    raise RuntimeError("Node.js could not start it; see the log above")

    def _read_replies(self) -> None:
        try:
            for line in self._incoming:
                message = json.loads(line)
                with self._lock:
                    waiting = self._pending.pop(message["id"], None)
                if waiting:
                    waiting.set_result(message)
        except (OSError, ValueError):
            pass
        with self._lock:
            self._stopped = True
            pending = list(self._pending.values())
            self._pending.clear()
        for waiting in pending:
            waiting.set_result({"error": self.STOPPED})

    STOPPED = "your app's Node.js process stopped; see the log above"

    def call(self, input: object, **conversation: object) -> Any:
        waiting: "Future[Dict[str, Any]]" = Future()
        with self._lock:
            if self._stopped:
                raise RuntimeError(self.STOPPED)
            self._last_id += 1
            self._pending[self._last_id] = waiting
            request = {"id": self._last_id, "input": input, **conversation}
            try:
                self._connection.sendall((json.dumps(request) + "\n").encode())
            except OSError:
                self._pending.pop(self._last_id, None)
                raise RuntimeError(self.STOPPED)
        message = waiting.result()
        if "error" in message:
            raise RuntimeError(str(message["error"]))
        reply = message["reply"]
        return TypeScriptReply(reply) if "role" in reply else reply["content"]


def load_run() -> Callable[..., Any]:
    """run() from confident_eval.py, or from confident_eval.ts when there's no
    Python one. A TypeScript run() has the parameters of the matching Python one."""
    entrypoint = next(filter(os.path.isfile, TYPESCRIPT_ENTRYPOINTS), None)
    if entrypoint is None or os.path.exists("confident_eval.py"):
        from confident_eval import run

        return run
    app = TypeScriptApp(entrypoint)

    def run_single(input):
        return app.call(input)

    def run_in_conversation(input, turns=None, thread_id=None):
        if turns is None:
            return app.call(input)
        return app.call(input, turns=turns, threadId=thread_id)

    return run_in_conversation if app.takes_conversation else run_single


def legacy_report_crash(error: str) -> None:
    report_gate_crash(None, error)
    sys.exit(1)


def legacy_main() -> None:
    """The pre-serve-config flow, byte-identical payloads (no `kind`): pull the
    YAML-pinned dataset, run every golden, submit. Used when the backend has no
    /v1/eval-gate/config endpoint (older or lagging on-prem deployments)."""
    try:
        run = load_run()
    except Exception as e:
        legacy_report_crash("could not import confident_eval.run: " + str(e))
        return

    try:
        goldens = pull_goldens(ALIAS, VERSION)
    except Exception as e:
        if is_disconnected(e):
            print(DISCONNECTED_MESSAGE)
            return
        legacy_report_crash("could not pull dataset: " + str(e))
        return

    try:
        test_cases = build_metrics_test_cases(run, goldens)
    except Exception as e:
        legacy_report_crash("app raised while producing outputs: " + str(e))
        return

    try:
        resp = post({"git": git_context(), "llmTestCases": test_cases})
    except Exception as e:
        if is_disconnected(e):
            print(DISCONNECTED_MESSAGE)
            return
        legacy_report_crash("failed to submit results: " + str(e))
        return
    print(json.dumps(resp))


def main() -> None:
    sys.path.insert(0, os.getcwd())

    if not API_KEY:
        print(DISCONNECTED_MESSAGE)
        return

    try:
        config = fetch_gate_config()
    except Exception as e:
        if is_disconnected(e):
            print(DISCONNECTED_MESSAGE)
            return
        print(
            "eval-gate: config endpoint unavailable (" + str(e) + ")",
            file=sys.stderr,
        )
        if ALIAS:
            print("eval-gate: falling back to the dataset pinned in the workflow")
            legacy_main()
            return
        print(
            "eval-gate: no dataset_alias input to fall back to; cannot run",
            file=sys.stderr,
        )
        sys.exit(1)

    gates = config["gates"]
    if not gates:
        # Config state must never fail a customer's CI.
        reason_message = config.get("reasonMessage")
        if reason_message:
            print("eval-gate: " + str(reason_message) + " Nothing to run.")
        else:
            print("eval-gate: no gates configured for this repository; nothing to run")
        return

    try:
        run = load_run()
    except Exception as e:
        error = "could not import confident_eval.run: " + str(e)
        print("eval-gate: app failure: " + error, file=sys.stderr)
        for gate in gates:
            report_gate_crash(str(gate.get("kind")), error)
        sys.exit(1)

    # Each gate submits independently: a failure in one must not eat the other.
    any_failed = False
    for gate in gates:
        kind = gate.get("kind")
        if kind == "METRICS":
            if not run_metrics_gate(run, gate):
                any_failed = True
        elif kind == "RISK_ASSESSMENT":
            if not run_risk_gate(run, gate):
                any_failed = True
        else:
            print("eval-gate: skipping unknown gate kind: " + str(kind))

    if any_failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
