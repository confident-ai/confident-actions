<img src="assets/confident-actions-banner-radial-4s.svg" alt="Confident Actions — a glowing celestial mechanism in a magical observatory" width="100%" />

# confident-actions

GitHub automation for Confident AI: set up tracing with the `confident-trace`
package, run evaluation and risk gates on pull requests, and investigate risk
regressions with optional code scanning.

## What it does

- **Tracing setup:** opens a pull request that instruments your application with
  `confident-trace` so you can send traces to Confident AI.
- **PR evaluation gates:** runs your application against a pinned dataset, submits
  its outputs to Confident AI for scoring, and reports results as PR checks.
- **PR risk gates:** replays a frozen red-team attack suite against your application
  and reports the results through Confident AI.
- **Optional code scanning:** scans the PR diff for vulnerability types that
  regressed in the risk gate and adds findings to the pull request.

## Tracing setup

When you connect a repository during Confident AI onboarding, the tracing automation:

1. Accesses it with a **short-lived token scoped to just that one repository**.
2. Detects your framework and model setup and adds tracing with `confident-trace`,
   using supported automatic or native integrations, with custom spans where needed.
3. Opens a **pull request** for you to review and merge.

### Run tracing setup on your own repo (self-serve)

Prefer to run it yourself instead of the hosted onboarding flow? This repo also ships a
self-serve workflow, `add-tracing.md`, that runs the same agent against **your** repo and
opens a tracing PR — no GitHub App and no callback, just the built-in `GITHUB_TOKEN`. All
you need is [`gh-aw`](https://github.com/github/gh-aw) and an `ANTHROPIC_API_KEY`; it runs
on GitHub Actions.

```bash
gh extension install github/gh-aw
gh aw add https://github.com/confident-ai/confident-actions/blob/main/.github/workflows/add-tracing.md
gh aw secrets set ANTHROPIC_API_KEY --value "sk-ant-..."
gh aw run add-tracing
```

Or try it against your repo in a throwaway sandbox first (nothing installed, no changes made):

```bash
gh aw trial https://github.com/confident-ai/confident-actions/blob/main/.github/workflows/add-tracing.md --clone-repo your-org/your-repo --dry-run
```

## PR evaluation and risk gates

`actions/eval-gate` is the composite action behind Confident's PR Eval Gate: on every
pull request it replays the gates configured for the repository (metric evals over a
pinned dataset and/or a frozen red-team attack suite) through your `confident_eval.py`
(or `confident_eval.ts`),
submits the outputs, and Confident scores them and posts the check-runs. Confident's
setup flow (Integrations → PR Eval Gate) opens a setup PR that adds the
`confident_eval.py` callback and the CI workflow that uses this action.

A repository connected with `deepeval link-ci --dataset` instead of the GitHub App has no
app to post check-runs, so Confident asks the action to wait: the step polls for the
verdict and fails when the gate fails, which makes the workflow job itself the check. A
neutral verdict (for example, no baseline on the default branch yet) doesn't fail it. If
no verdict arrives within `CONFIDENT_GATE_MAX_WAIT_MINUTES` (default `30`, read from the
step's or job's `env:`), the step fails rather than let an unscored change through.

### What `run()` returns

Return your app's output as a string, or as a deepeval `Turn(role="assistant", content=...)` to
also send `tools_called` and `retrieval_context`. For a single-turn dataset, the golden's own
retrieval context is used when the `Turn` has none, and its expected tools are always sent.
`run()` may be `async`.

### TypeScript apps

For an app in TypeScript or JavaScript, export `run` from a `confident_eval.ts` (or `.js`) at the
root of your repository. It's used when there is no `confident_eval.py`:

```typescript
import { agent } from "./src/agent";

export async function run(input: string): Promise<string> {
  return await agent(input);
}
```

- Set up Node.js and install your dependencies before this action. It runs the file with
  [`tsx`](https://tsx.is), so it needs no build step.
- To send `toolsCalled` and `retrievalContext` as well, return a deepeval `Turn`, or an object
  with `role: "assistant"` and `content`.
- For a multi-turn dataset, the conversation is the second argument:
  `run(input, { turns, threadId })`.
- Traces aren't linked to test cases yet.

### Multi-turn datasets

When the repository's dataset is multi-turn, the action simulates a conversation for every
golden. Confident plays the user, with your project's simulation model, and your `run()`
replies as your app:

```python
def run(input, turns, thread_id):
    return my_app.chat(message=input, session_id=thread_id)
```

- `input` is the simulated user's latest message.
- `turns` is the conversation so far, including that message. Each turn has a `role` and
  `content`.
- `thread_id` identifies the conversation, for apps that keep their own history.

Declare at least one of `turns` and `thread_id`, or your app can't follow the conversation.
This is deepeval's `model_callback`, so you can reuse one. Your app needs a Python-callable
`run()`; deepeval itself is optional.

Up to 5 conversations run at once. Set `CONFIDENT_GATE_MAX_CONCURRENT_CONVERSATIONS` in the
step's or job's `env:` to change that, or to `1` if your app can't take parallel calls. If
`run()` raises, the whole check fails. The conversations update live in the test run on
Confident AI while CI simulates them.

### Traces

If your app sends traces with `confident-trace`, the action links each one to the test case it
came from, or to the exact reply in a multi-turn conversation. You can then open the trace from
the test run. There is nothing to configure when `run()` calls your app in the same process: the
action already passes your `CONFIDENT_API_KEY` to it.

Metrics that need `tools_called` or `retrieval_context` read them from the trace when `run()`
didn't return them. The check waits for those traces, up to about 5 minutes if one never arrives.

- **Your app runs somewhere else.** Add `test_case_id` and `turn_id` to `run()`, send them along
  with the request, and set them where the app is traced. For a single-turn dataset,
  add only `test_case_id`.

  ```python
  def run(input, turns, thread_id, test_case_id, turn_id):
      return call_my_service(input, thread_id, test_case_id, turn_id)

  # In your service
  with confident_trace.trace_context(test_case_id=test_case_id, turn_id=turn_id):
      ...
  ```

- **You don't use Confident's default trace endpoint**, for example because you self-host. Set
  `CONFIDENT_OTEL_ENDPOINT` in the step's or job's `env:`.

Traces from the risk gate aren't linked.

### Code scan (optional)

When the risk gate regresses and the action's step `env:` carries a `CONFIDENT_SCAN_API_KEY`
(the setup PR wires it there, so the key is not exposed to your install or app steps), the
action waits for Confident's verdict, scans the PR's diff with
[DeepTeam](https://github.com/confident-ai/deepteam) for the vulnerability types that
regressed, and Confident posts the findings as inline review comments plus a
"Problematic code" section on the risk-gate check. Without the secret the step exits
immediately and the gate behaves exactly as before.

- Fail-open: the scan step always exits 0 and never changes the gate's result.
- DeepTeam is installed into an isolated virtualenv under the runner's temp directory,
  never into your app's environment. Needs Python 3.10–3.13 on the runner.
- Only findings leave the runner; your code does not.

`env:` variables the step reads (set them on the action's step, or at job level):

| Variable | Default | Description |
|---|---|---|
| `CONFIDENT_SCAN_API_KEY` | — | Enables the scan. An OpenAI key by default. Read only from this name, so your app's own `OPENAI_API_KEY` is never spent on scanning. |
| `CONFIDENT_SCAN_PROVIDER` | Built-in OpenAI judge (leave unset) | Leave unset to use DeepTeam's built-in OpenAI judge, or set to `codex`, `claude-code`, or `cursor`. The key above is passed to whichever provider you pick. |
| `CONFIDENT_SCAN_MODEL` | provider default | Model override for the chosen provider. |
| `CONFIDENT_SCAN_MIN_SEVERITY` | `low` | Report findings at or above this severity. |
| `CONFIDENT_SCAN_MAX_WAIT_MINUTES` | `30` | How long to wait for the verdict before giving up. |
