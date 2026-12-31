# P46 - Submit Once: Never Resubmit a Paid Request

**References**
- **Trunk:** [PROJECTS.md](../PROJECTS.md)
- **Related:** [P44](P44-perplexity-agent-api.md), which made Perplexity background creation single-attempt.
- **External:** the workaround this replaces, `scripts/doxa_no_retry.py` in smorinlabs/rs-launch-blueprint

**Status:** `[x]` Implemented; ships in the next release after merge.

**Goal:** A supported option that sends each paid create request at most once.
A retry after an ambiguous timeout can start and bill a second job.

- `[execution] submit_once`, a boolean, default `false`. Default behavior is unchanged.
- Covers every create path of every provider, including retries inside the
  OpenAI and google-genai libraries, and the interactive clarification request.
- The free check is `doxa config get execution.submit_once --layer defaults`, which
  fails on a version without the option, followed by the same command without
  `--layer`. The second command alone is not enough: an older version echoes an
  unsupported `submit_once = true` from the user's file.

**Design decisions**
- A config key only. Profiles and `--config` cover one-off use, so there is no
  new CLI flag or environment variable.
- `execution.retry_attempts` was not reused. Nothing reads it, so wiring it up
  would change behavior for anyone who has edited it.
- A non-boolean value is an error, because config validation only warns.
- Gemini Deep Research refuses to submit when the library's retry switch is
  missing (google-genai before 2.9.0).

**Out of scope**
- Retries of status checks, which do not create jobs.
- An idempotency key for create requests.

## Tests and tasks

- [x] [P46-TS01] Count create requests at a stub transport for all nine paths,
      after a timeout, a connection error and a 503, with the option on and off.
- [x] [P46-TS02] Status checks keep their retries; request bodies are unchanged.
- [x] [P46-TS03] Non-boolean values and an unsupported google-genai fail before submission.
- [x] [P46-T01] Add the config key and pass it to providers in `create_provider()`.
- [x] [P46-T02] Honor it in OpenAI, Perplexity, Gemini and interactive clarification.
- [x] [P46-T03] Document the option, the default request counts and the provider convention.
