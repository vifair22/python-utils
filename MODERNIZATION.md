# Modernization backlog

python-utils is the original Python application framework. Its lessons-learned C
successor, `c-utils` (git.airies.net/vifair22/c-utils), has since evolved cleaner
contracts. This file records the gaps worth porting back, so the work is not lost.
Reference implementation: the `c-utils` public headers (`include/cutils/*.h`).

## Done

- **Pushover is optional** (matches c-utils' `push.h` disabled-contract). Removed
  from `required_keys.yaml`; `push()`/`PushBuilder.send()` are safe no-ops when
  unconfigured; `AppGuard.init(enable_pushover=...)` controls the worker
  (None=auto-on-iff-creds, True=on-if-creds, False=off). Tests in `tests/test_push.py`.

## Bugs fixed

- **log_module shutdown hang (FIXED).** `LogManager.shutdown()` spun forever on
  `while not self.log_queue.empty()` if `log()` was called before `initialize()`: no
  worker thread existed to drain the queue, so a single un-drained record hung the
  interpreter at exit (repro: `python -c "from python_utils.log_module import log;
  log('hi')"`). Fix: `shutdown()` returns early when `not self._initialized` (no
  worker was started, so nothing needs draining). Regression test in
  `tests/test_log.py`.

## c-utils-parity backlog (config_module is the biggest gap)

c-utils' `config.h` is a generation ahead of python-utils' YAML-required-keys model:

- **Compiled-in per-key defaults + `required` flag.** Keys are declared in code
  (key, type, default, description, store, required) rather than a separate
  `required_keys.yaml`. A missing non-required key falls back to its default instead
  of `sys.exit(1)`. python-utils today hard-exits on any missing required key and has
  no defaults.
- **Read precedence ENV > stored value > compiled-in default.** Env-var overrides,
  snapshotted once at registration (12-factor). python-utils has no env overrides.
- **First-run behavior: EXIT vs CONTINUE.** `CFG_FIRST_RUN_CONTINUE` generates a
  template and keeps running on defaults instead of exiting. python-utils always
  writes a template and exits.
- **Two-store config:** YAML file (bootstrap/persistent) + SQLite DB
  (runtime-mutable), each key owned by exactly one store, with `config_set` /
  `config_set_db`.

## Broader c-utils features (lower priority)

- **`0600` file-permission enforcement** on config/db (AppGuard `db_mode`/
  `config_mode`), with a localized umask around DB-open for sidecar files.
- **Self-restart** (`appguard_restart`): graceful shutdown then `exec` with the
  original argv (`appguard_set_argv`).
- **systemd-native log mode** autodetected via `JOURNAL_STREAM` (no timestamp/color,
  `<N>` priority prefix), plus configurable log retention days.
- **Pushover priority levels / HTML / builder options** (`push_opts_t`).
