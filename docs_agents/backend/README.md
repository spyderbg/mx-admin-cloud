# Backend — Agent Documentation Index

> Owner role: **backend** (`backend/**` except `backend/data/**`, `docs_agents/backend/**`; v4 §3) · Default runner: Claude Code · Verified at commit `e2ddd9c` · evidence tags: **[V]** executed, **[S]** source-read, **[U]** unverified — see [discovery](../discovery/README.md)
> Pre-existing backend docs (preserved, not replaced): [`backend/README.md`](../../backend/README.md), [`backend/CLAUDE.md`](../../backend/CLAUDE.md), [`backend/code_improvements.md`](../../backend/code_improvements.md), [`backend/docs/openapi.yaml`](../../backend/docs/openapi.yaml) (stale snapshot)

## Layout

| Page | Covers |
| --- | --- |
| [`api/`](api/README.md) + [`api/openapi.yaml`](api/openapi.yaml) | App composition, auth/users/common endpoints, internal jobs/services endpoints, DI dependencies (17 operations) |
| [`core/`](core/README.md) | Settings, core models, logging client, pipeline (disabled), job store |
| [`security/`](security/README.md) | JWT, roles, users DB, insecure defaults |
| [`services/<name>/`](#service-catalog) | One README + generated `openapi.yaml` per service package (74 operations) |

## The service/provider model in one paragraph

Each service package under `backend/src/services/` may export:

- `SERVICE_CLASS` — a `Service` subclass;
- `SERVICE_NAME`;
- `SERVICE_ACCEPT_CRITERIA` — the config subdirectory plus validate/build hooks.

`ServiceRegistry` discovers these packages with `pkgutil`. `ServiceRegistryBuilder` turns each `backend/config/<subdir>/*.json` file into a `ServiceProvider` envelope, which a per-service `ServiceProviderFactory` materializes into a concrete provider class registered at import time. Providers are then sorted by priority and dispatched with `ALL_PROVIDERS` or `FIRST_SUCCESS` according to `backend/config/_service_strategies.json`. Config changes are hot-reloaded. Details: [architecture §4](../architecture/README.md#4-service-and-provider-model-sv).

Each package's `__init__.py` is also its public facade (`__all__`): other services import only from it, and every concrete provider is its own package under `providers/`. The rules and their automated check are in [`backend/CLAUDE.md`](../../backend/CLAUDE.md) ("Service and provider encapsulation").

## Service catalog

| Service | Registered | Provider contract | Implemented providers | Instances (active/total) | Strategy | Ops | Tests |
| --- | --- | --- | --- | --- | --- | --- | --- |
| [`configuration`](services/configuration/README.md) | yes | `ConfigurationProvider` | 1 (runtime-wired) | 1/1 | — | 16 | 105 |
| [`content`](services/content/README.md) | yes | `ContentProvider` | 1 | 1/1 | FIRST_SUCCESS | 37 | 474 |
| [`evaluation`](services/evaluation/README.md) | **no** | `STTProvider` (STT backends); `EvaluationServiceProvider` unused, not ABC | 3 STT backends | — | — | 2 | 19 |
| [`logging`](services/logging/README.md) | yes | `LoggingServiceProvider` | 1 | 2/3 | ALL_PROVIDERS | 8 | 14 |
| [`text_to_image`](services/text_to_image/README.md) | yes | `TextToImageProvider` | 5 | 1/5 | FIRST_SUCCESS | 3 | 121 |
| [`text_to_speech`](services/text_to_speech/README.md) | yes | `TTSProvider` | 5 | 2/6 | FIRST_SUCCESS | 3 | 48 |
| [`text_translation`](services/text_translation/README.md) | yes | `TextTranslationServiceProvider` | 3 | 4/7 | FIRST_SUCCESS | 3 | 35 |
| [`voice_optimization`](services/voice_optimization/README.md) | yes | `AudioOptimizerBase` (not ABC) | 2 | 3/3 | ALL_PROVIDERS | 2 | **0** |

Totals **[V]**:

- 8 service packages, 7 registered;
- 21 provider classes (18 configured service providers + 3 evaluation STT backends), 26 configured instances;
- 74 service operations + 17 API-layer operations = 91 runtime operations;
- 816 service tests (tables above), plus `api` 88, `core` 13 and shared `services/__tests__/test_provider_strategy.py` 21 = 938 tests.

## API ownership

The generated documents assign every runtime operation by the **module that defines its endpoint**: `src.services.<name>.*` → that service; `src.api.*` and `src.main` → API layer. There are no unowned or doubly owned operations **[V]**. Contract authority and pipeline: [`../architecture/api-contracts.md`](../architecture/api-contracts.md).

```bash
python scripts/export_openapi.py --docs-agents          # regenerate docs_agents/backend/**/openapi.yaml
python scripts/export_openapi.py --docs-agents --check  # fail on drift
python scripts/check_docs_agents.py                     # links, inventories, OpenAPI structure, drift
```

## Running backend checks

| Check | Command (from `backend/`) | Baseline |
| --- | --- | --- |
| Tests | `../.venv/bin/python -m pytest -q -p no:cacheprovider` | 919 passed, 1 warning **[V]** |
| Lint | `../scripts/lint_python.sh backend` (works from any directory; see [Python lint](#python-lint)) | no message, exit status 0 **[V]** (Issue #108; Pylint 4.1.3) |
| Compile | `../.venv/bin/python -m compileall -q src` | OK **[V]** |

Never run tests against the real `content/`, `data/` or `backend/data/`. Phase 0 ran them in an isolated `git archive` export. Known leak: `test_content_filesystem_item_images.py` writes lock files into the real content tree (discovery F-5).

### Python lint

`scripts/lint_python.sh` is the canonical Pylint command for the backend and the Feature Coordinator (Issue #108). Use it instead of calling Pylint by hand: whatever the caller's working directory, Pylint always runs in the same controlled environment.

```bash
scripts/lint_python.sh                       # every scope, from the repository root
scripts/lint_python.sh backend               # one scope; several may be named, they always run in the order below
../scripts/lint_python.sh backend            # from backend/: any path to the script works, from any directory
bash scripts/lint_python.sh coordinator      # with bash explicitly; sh and zsh are refused (exit status 32)
scripts/lint_python.sh --python /path/to/venv/bin/python coordinator coordinator-tests
scripts/lint_python.sh --help
```

| Scope | Working directory | `--rcfile` | `PYTHONPATH` | Linted |
| --- | --- | --- | --- | --- |
| `coordinator` | `<repo>` | `<repo>/.pylintrc` | `<repo>` | `--ignore=tests feature_coordinator` |
| `coordinator-tests` | `<repo>/feature_coordinator/tests` | `<repo>/.pylintrc` | `<repo>` | `./*.py`, in byte order |
| `backend` | `<repo>/backend` | `<repo>/backend/pyproject.toml` | `<repo>/backend/src` | `src/` |

- **What is fixed.** `<repo>` is derived from the script's own location. Each scope runs in its own working directory, because an explicit `--rcfile` alone is not enough: Pylint classifies imports and prints paths relative to the working directory (from the repository root, for example, the Coordinator's test helper modules count as third-party and C0411 appears). Pylint runs under `env -i` with only `PATH=/usr/local/bin:/usr/bin:/bin`, a temporary empty `HOME` (an absolute path, removed afterwards; a relative `TMPDIR` is resolved against the caller's directory), `LANG=C.UTF-8`, `PYTHONHASHSEED=0`, `PYTHONDONTWRITEBYTECODE=1` and the scope's `PYTHONPATH`, and always with `--score=n`.
- **Interpreter.** `--python PYTHON` takes a path (relative to the caller's directory) or a command name on `PATH`. Without it the script uses `<repo>/.venv/bin/python` if that exists, else `python3` from `PATH`. Pylint must already be installed for that interpreter: the script installs nothing. The temporary `HOME` hides user-site packages (`pip install --user`), so use a virtual environment's interpreter. The `backend` scope also needs the backend dependencies (`backend/requirements.txt`), or Pylint reports import errors.
- **What the caller still decides.** The interpreter, and with it the Pylint version (above), and what Bash does before the script's first line runs (`BASH_ENV`, exported functions). The script normalizes the shell state it depends on, which a caller can pass in through the environment: tracing and verbose input are switched off on its second line (so `SHELLOPTS=xtrace` shows at most that line); `errexit`, `noglob` and `keyword` (`SHELLOPTS`); `dotglob`, `failglob`, `nocaseglob`, `nullglob`, `nocasematch` and `xpg_echo` (`BASHOPTS`); `CDPATH`, `GLOBIGNORE`, `GLOBSORT` and the locale. It is not a sandbox.
- **Output.** Lines that start with `## ` name the Pylint, astroid and Python versions, each scope's command (with `<repo>` for the repository root) and each scope's exit status. Pylint's own report is in between. Compare outputs only between runs of the same Pylint version.
- **Exit status.** The bitwise OR of the scopes' Pylint exit statuses, so Pylint's bit mask keeps its meaning: 1 fatal, 2 error, 4 warning, 8 refactor, 16 convention, 32 usage error. A finding in one scope never stops the others. A wrapper usage error (an unknown argument, an unusable interpreter, Pylint not installed, a shell other than bash) also exits 32. A status that Pylint does not produce (above 63, e.g. after a signal) stops the run, and the script returns it unchanged.
- **Result** **[V]** (Issue #108; Pylint 4.1.3, Python 3.12): `coordinator` 6 × R0401 (exit status 8), `coordinator-tests` 9 × C0116 and 4 × C1803 (16), `backend` no message (0); overall exit status 24. Output and exit status are byte-identical from the repository root, from `feature_coordinator/tests` and from a directory outside the repository, also with inherited `SHELLOPTS`/`BASHOPTS` (tracing aside), a relative `TMPDIR` and another locale. Pylint 4.0.8 runs the script too.
- **Not by hand.** `feature_coordinator/tests` has no `__init__.py`, so Pylint started there without `--rcfile` finds no configuration and falls back to its default of 1000 lines per module (C0302) instead of the 3000 of D-30.
- `scripts/validate.sh` and `scripts/validate_build.py` keep their own backend Pylint run, from `backend/` with an explicit `--rcfile=<repo>/backend/pyproject.toml`. They also create virtual environments and install dependencies ([automation](../automation/README.md)).

## Verified findings relevant to Backend work (not fixed in Phase 1)

| ID | Finding | Page |
| --- | --- | --- |
| F-1 | `POST /internal/generate` raises `NameError`; `core/pipeline.py` is commented out | [api](api/README.md), [core](core/README.md) |
| F-4 | `evaluation` unregistered; copy-pasted provider contract | [evaluation](services/evaluation/README.md) |
| F-5 | Test writes lock files into real `content/` | [content](services/content/README.md#testing) |
| F-11 | `TTSProvider` docstring claims an `is_active` override that does not exist | [text_to_speech](services/text_to_speech/README.md#service-interface--serviceprovider-contract) |
| F-12 | `AudioOptimizerBase` and `EvaluationServiceProvider` use `@abstractmethod` without `ABC` | [voice_optimization](services/voice_optimization/README.md), [evaluation](services/evaluation/README.md) |
| F-13 | `VoiceOptimizationService.optimize()` has no callers | [voice_optimization](services/voice_optimization/README.md) |
| F-14 | `core/log_client.py` imports `src.services.logging.routes` (beyond the documented exception) | [core](core/README.md#verified-boundary-deviation) |
| F-15 | Credential variable for TTS instances derives from the config file name (`elevenlabs_slow.json` → `ELEVENLABS_SLOW_API_KEY`) | [text_to_speech](services/text_to_speech/README.md#implemented-providers) |
| SEC-1..5, SEC-8 | Insecure defaults, tracked DBs, path parameters in request bodies | [security](security/README.md) |
