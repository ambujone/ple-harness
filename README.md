# ple-harness

An agent harness for long engineering tasks. A model works for hours with
shell and file tools, and the harness keeps it on track: it budgets the time,
checks the files the task asks for before the model stops, and saves partial
work when time runs out.

It runs tasks from the [PLE](https://github.com/google-research/ple) engineering
benchmark and is built on that kit's `custom-openai` sample, with three general
additions in `gate.py`. None of them knows any task: they read the paths the
task's instruction names and check the files at those paths by their format.

- **Time cap.** The run stops itself after 5 hours, or 4 hours when the task
  serves project applications over MCP (`CAP_SEC` and `CAP_APPS_SEC` under
  `env:` in `submission.yaml` change this). The cap moves the session deadline,
  so the sample's wrap-up and retry budgeting follow it.
- **Deliverable gate.** After 15 model turns or a fifth of the time, whichever
  comes first, and again at 50% and 85%, any named output that is still
  missing, broken or unfilled is reported to the model with a request to write
  a complete first version now. Unfilled means a workbook sheet or CSV with
  only a header row, or a document with almost no text, also inside a zip.
  After the run, a missing `.zip` is packed from the files beside it and a
  missing `.md` or `.txt` gets the final message, so the grader always has a
  file. If the model never wrote a final message, the harness writes one from
  its file check.
- **Final check.** When the model says it is done, it gets one round to check
  its files against the deliverables the task states, with a file check of the
  named paths (archive contents included). A second round runs only if that
  check still finds a problem.

`serve.py` also keeps retrying a failed model call every 5 minutes until the
deadline is near, instead of giving up after a fixed count, since the free
Gemini API refuses requests (429 and 503) for minutes at busy times. A 429 for
a daily quota, or with a retry delay of an hour or more, ends the work at once
and goes to the wrap-up instead. A 429 with a shorter retry delay is retried
after that delay.

For endpoints with small token quotas, two settings under `env:` in
`submission.yaml` keep each call small:

- `COMPACT_AT_TOKENS` is the prompt budget in tokens (default 150000). Above it,
  old tool results are cut first, oldest first, and then older turns are
  replaced by the model's own notes. The system prompt, the task and the latest
  turns stay. Each tool result is clipped to about a quarter of the budget.
  Below 50,000 (or under a per-minute quota) older turns are instead replaced by
  a list of their tool calls, without a model call, and the system prompt asks
  the model to keep its findings in a notes file.
- `INPUT_TOKENS_PER_MINUTE` (default no limit) makes each call wait until the
  prompts sent in the last minute leave room for it.

A 429 for a per-minute input-token quota sets the pacing limit to the quota's
size and the budget to three quarters of it, so a run without these settings
adapts after its first refusal.

## Model

`submission.yaml` declares `google-cloud/gemini-4-hydrogen`. For local and CI
runs without a Google Cloud project, `dev/proxy/start.sh` serves the same model
names from the Gemini API with `GEMINI_API_KEY`, using the kit's proxy
callbacks:

```bash
export GEMINI_API_KEY=... MODEL_PROXY_KEY=$(openssl rand -hex 24)
dev/proxy/start.sh <path to the kit clone> &
export MODEL_PROXY_URL=http://localhost:4000 JUDGE_MODEL=gemini-4-hydrogen
```

## Tests

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python -m unittest discover tests
```

The tests run the gate's container scripts with the local `python3` and drive
`serve.solve` with a scripted model. They need no model, key or Docker.

`.github/workflows/dev-task.yml` runs dev tasks on GitHub Actions, one task per
job, and uploads each run folder encrypted, without the task folders the eval
downloads (`dev/archive.sh`). The harness model and the judge model are chosen
separately, so the judge does not share the harness model's quota. The
`compact_at` and `tokens_per_minute` inputs set the two settings above.

The free Gemini tier is too small for a full task. It allows
`gemini-3.8-flash` and `gemini-4-hydrogen` 20 requests a day each, and a task
takes 100 or more. `gemma-4-26b` has no daily cap we have hit, but it refuses
any minute with more than 16,000 input tokens, so it needs `compact_at` 12000
and `tokens_per_minute` 15000.

## License

Apache 2.0. `serve.py` and `taskbridge.py` come from the kit (Copyright 2026
Google LLC). See [LICENSE](LICENSE).
