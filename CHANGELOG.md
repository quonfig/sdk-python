# Changelog

## Unreleased

## 4.1.0 - 2026-12-17

### Added

- **Reads qf2 secrets** (post-quantum: the X-Wing KEM, X25519 plus
  ML-KEM-768; spec `project/plans/secrets-qf2-spec.md`), beside qf1. A
  `qf2:` value is decrypted with a `qf2-priv-` key from the same keyset env
  var that holds the `qf1-priv-` keys; lookup is by keyset, format and
  fingerprint, so a key of the other format is never tried. qf1 behaviour is
  unchanged. No new dependency and no raised floor: ML-KEM-768 comes from
  `cryptography` (50 or later, already the minimum). Whether this runtime can
  do X-Wing is probed once per process; where it cannot (a `cryptography`
  built against an OpenSSL without ML-KEM, say) each qf2 value fails
  `QuonfigDecryptionError` with code `unsupported_runtime`, naming what is
  missing, and qf1 values keep working. (qfg-71so0.5)

### Changed

- **A `qf2-priv-` entry in a keyset env var is now read, not skipped.** 4.0
  skipped it with a warning as a later format; now it is parsed, so a
  malformed one (a truncated paste) makes the whole keyset `keyset_invalid`,
  failing its qf1 secrets too. Check every `qf2-priv-` entry is whole
  (`qf2-priv-` plus 43 characters) before upgrading. `qf3-priv-` and later
  are still skipped with the warning. A keyset holding a qf1 and a qf2 key
  with the same fingerprint is `keyset_invalid`. (qfg-71so0.5)
- `key_not_held` messages mark each held fingerprint with its format, e.g.
  `[b3f48931 (qf1), b0e76c9b (qf2)]`. (qfg-71so0.5)

## 4.0.0 - 2026-12-14

Major release: removes the old `decryptWith` secrets format.

### BREAKING

- **`quonfig.crypto` is removed** (`encrypt`, `decrypt`,
  `generate_new_hex_key`, `generate_new_b64_key`), the helpers for the old
  `decryptWith` format, deprecated since 3.2.0. `import quonfig.crypto` now
  raises `ModuleNotFoundError`. (qfg-8seuf.29.9)
- **`Value.decrypt_with` is removed**, and the SDK no longer reads a value's
  `decryptWith` field at all. A config that still carries it has an unknown
  field, which the SDK ignores like any other: the value is served as stored
  instead of failing with `QuonfigDecryptionError`. The
  `decrypt_with_unsupported` code is gone from `QuonfigDecryptionError.code`.
  (qfg-8seuf.29.9)

### Added

- **The keyset env var may hold later-format private keys** (qf1 spec 6.2
  step 4). An entry such as `qf2-priv-...` or `qf10-priv-...` is skipped with
  one warning per parse that names only the keyset, the entry's position and
  its version (`qf1: QUONFIG_KEYSET_PROD entry 2 (qf2) is a later key
  format; skipped`), never key material. The `qf1-priv-` entries keep
  working, so one variable can hold a qf1 key and its successor. A keyset
  holding only later-format entries fails its qf1 secrets with
  `key_not_held`. Other bad entries (`qf0-priv-`, `qf01-priv-`, `QF2-PRIV-`,
  public entries, a malformed body) still make the whole keyset
  `keyset_invalid`. sdk-python 4.0.0 is the first release safe to run with a
  qf2 key in the env var. (qfg-0wbpl.5)

### Upgrade notes

- Code that imported `quonfig.crypto` must stop: those helpers only served
  the old format, which no SDK reads any more. Use qf1 secrets (`secrets/`,
  `qfg secret`, `QUONFIG_KEYSET*`).
- Code that built `Value(..., decrypt_with=...)` must drop the argument.
- A value still in the old format (carrying `decryptWith`) used to fail on
  read; it now returns its stored ciphertext as a plain value. Move such
  values to `secrets/` with `qfg secret migrate` before upgrading.

### Internal

- Integration tests regenerated from integration-test-data v2026.12.10
  (decryptWith cases dropped, qf1 future-entry vectors and pre-ready getter
  cases added); every workflow pins v2026.12.10.

## 3.2.1 - 2026-12-10

### Changed

- Faster typed reads: a flag or config read now takes about half the time it
  did in 3.2.0. On the integration-test-data bench workload (CPython 3.11,
  telemetry at default settings) a four-rule log-level lookup went from about
  9.0 us to 4.4 us (-52%) and a targeted flag that falls through to its
  default went from about 15.0 us to 6.3 us (-58%); across the log-level and
  flag-targeted cases the gain is 39% to 67%. A read also makes less than
  half as many Python-level calls (four-rule log-level lookup, catch-all
  case: 67 -> 27 with telemetry off, 76 -> 35 at default settings) and peaks
  at 1,056 bytes instead of 1,752. No behaviour or API change: returned
  values, evaluation details and telemetry payloads are unchanged, verified
  against a pinned 20,000-case golden corpus. (qfg-hcu43.7)
  - Property paths, one-of sets, regexes, weighted variants and the
    has-targeting-rules flag are derived once when a config installs, not on
    every evaluation. An invalid regex still evaluates to false and never
    fails the install.
  - The global, scoped and per-call contexts are merged per read with fewer
    Python-level steps; each named context is still copied, so a read works
    from its own snapshot. Precedence is unchanged (a per-call named context
    replaces the whole global one of the same name).
  - Context telemetry skips its locks when a read's context adds nothing new
    to the window.
  - Config reads no longer take the store lock; the evaluator reads the
    config and the environment from one install.

### Internal

- Read-path cost guard (`tests/unit/test_read_path_cost_guard.py`): pins the
  Python-level call count and tracemalloc peak of one read for the bench
  log-level and flag-targeted cases, telemetry off and on, on CPython 3.11.
  (qfg-hcu43.7)
- Weekly benchmark workflow (`.github/workflows/bench.yaml`, CI only, not
  shipped in the package): runs `scripts/bench.py` against
  integration-test-data `bench/` every Monday 10:45 UTC and on dispatch,
  uploads the JSON lines as an artifact (90 days), writes a step-summary table
  and posts the headline cases to Slack. Never a PR or required check.
  (qfg-hcu43.8)
- Golden corpus replay (`tests/golden/test_golden_corpus.py`): replays the
  20,000 cases of integration-test-data `corpus/golden-v1` through the public
  client with telemetry at default settings and pins the SHA-256 of this SDK's
  own output stream, produced on unmodified 3.2.0. Differences from the
  corpus's reference outputs are written to a report and never fail the test.
  The safety net for evaluation-path performance work. (qfg-hcu43.7)
- Benchmark runner for integration-test-data `bench/` (`scripts/bench.py`),
  emitting the JSON lines `bench/README.md` defines. Run by hand; not a CI
  gate. (qfg-hcu43.7)
- integration-test-data pin bumped to v2026.12.09 (adds `bench/` and
  `corpus/golden-v1/`; no existing case changed).

## 3.2.0 - 2026-11-30

### Added

- **qf1 secrets.** The SDK reads secrets stored in your workspace's
  `secrets/` directory in the qf1 format (the format the `qfg secret`
  commands write) and decrypts them on each get with private keys from your
  environment. You read a secret with the usual getters, for example
  `client.get_string("stripe.webhook.secret")`. (qfg-8seuf.10, qfg-8seuf,
  spec `project/plans/secrets-qf1-spec.md`)
  - Datadir mode loads `secrets/` as a fifth directory, LAST, so a secret
    shadows a document with the same key still in `configs/`. A document
    loaded from `secrets/` is a secret because of its directory. Over the
    wire, `type: "secret"` entries are accepted.
  - A secret value is `qf1:<KEYSET>:<fingerprint>:<payload>` (X25519,
    HKDF-SHA256, AES-256-GCM). It is decrypted on each get with the private
    keys in the environment variable named by `<KEYSET>`
    (`QUONFIG_KEYSET`, `QUONFIG_KEYSET_PROD`, ...: names matching
    `^QUONFIG_KEYSET(_[A-Z0-9]+)*$`). The variable holds comma-separated
    `qf1-priv-...` entries; spaces, tabs, CR and LF around entries are
    ignored. The key is picked by fingerprint, never by trying each one.
  - A missing or invalid keyset, or a key this runtime does not hold, fails
    only the values that need it, with `QuonfigDecryptionError` (default,
    `None` or raise, exactly as for any failed read). It never fails `init()`
    or stops config updates. The message starts `qf1 <class>: ` (for example
    `qf1 keyset_missing`, `qf1 key_not_held`) and names the keyset and the
    fingerprints needed and held, never key material or the value.
  - Telemetry reports a secret's evaluations with type `secret`, and its
    `selectedValue` is redacted like a confidential value (`*****` plus the
    first 5 hex characters of the MD5 of the stored ciphertext), even when
    the stored value lacks `confidential: true`.
  - `QuonfigDecryptionError` has a `code` attribute so callers can tell
    failures apart without parsing the message: the qf1 class (`malformed`,
    `unsupported_version`, `invalid_keyset_name`, `keyset_missing`,
    `keyset_invalid`, `key_not_held`, `invalid_ephemeral_key`,
    `decrypt_failed`), `unsupported_runtime` when the runtime's OpenSSL
    refuses X25519, `decrypt_with_unsupported` for a `decryptWith` value, or
    `None`. Any `decryptWith` other than absent, `null` or `""` fails.
  - An invalid keyset name in a value is never quoted in an error (only its
    length is given); a valid one is truncated to 64 characters.
  - A runtime whose OpenSSL refuses X25519 (for example a FIPS-restricted
    build) fails each secret with code `unsupported_runtime`. A file in
    `secrets/` that cannot be loaded is skipped with a warning that names the
    path and the error type only.

### Changed

- **Old-format `decryptWith` values no longer decrypt.** A value that carries
  `decryptWith` (any value other than absent, `null` or `""`, in `configs/`,
  in `secrets/` or over the wire) now fails with `QuonfigDecryptionError`
  (code `decrypt_with_unsupported`, message mentions `decryptWith`) instead
  of being decrypted with the old `QUONFIG_ENCRYPTION_KEY*` key config. As
  with any failed read, the getter returns your default, returns `None` or
  raises, per `on_no_default`. The old `ciphertext--iv--tag` decryption and
  the key-config lookup are removed. Move such values to `secrets/` with
  `qfg secret migrate`. (qfg-8seuf.10) Approved as a minor by Jeff
  (qfg-8seuf.10, 2026-11-30; prod corpus scan 2026-11-30: 0 customer
  workspaces hold decryptWith values).
- **Minimum version.** Workspaces that store secrets in `secrets/` need
  sdk-python 3.2.0 or newer, in both API (delivery) mode and datadir mode.
  Releases before 3.2.0 do not read secrets. Over the wire they return the
  raw `qf1:...` string as the value, with no error. In datadir mode they
  never open `secrets/`: a key that exists only there is missing, and a key
  still in `configs/` is served from that old copy. Upgrade every backend
  that reads secrets before adding any. (qfg-8seuf.10)

### Deprecated

- `quonfig.crypto` (`encrypt`, `decrypt`, `generate_new_hex_key`,
  `generate_new_b64_key`), the helpers for the old `decryptWith` format. They
  are unchanged in behaviour but now emit `DeprecationWarning`, and nothing
  in the SDK uses them. Removing the module is planned for a future major
  version.

### Fixed

- The Layer 2 HTTP fallback poller now runs under a restart supervisor, like
  the SSE worker. Before, an unhandled exception in the poll loop ended the
  poller thread and nothing restarted it, so a client that had fallen back to
  polling stopped receiving config updates. Now the exception is logged at
  ERROR, the loop restarts after an exponential backoff (500ms doubling to a
  30s cap, the same schedule as sdk-go), and each restart counts toward
  `quonfig_sdk_worker_restart_total{layer="2"}`. A disengage or `close()`
  during the backoff stops it for good. The chaos harness now reads this
  counter for scenario 11 instead of skipping that check. (qfg-11ct)

## 3.1.0 - 2026-10-29

### Added

- `evaluate_details(key, contexts=None)` reads a config's value in its stored
  form, for example a duration's ISO 8601 text (`"PT90S"`) exactly as stored,
  where `get_duration` returns seconds. It reads any config type with the same
  `reason`, `variant`, `flag_metadata`, error codes and telemetry as the
  `*_details` getters, and the new `EvaluationDetails.value_type` names the
  config's stored type (`None` for the typed getters and when nothing
  resolved). There is no type check. ENV_VAR provision and decryption still
  apply, and an ENV_VAR value is coerced to the config's type as in the typed
  getters. It is on `Quonfig` and `BoundQuonfig` and never raises. The
  existing getters are unchanged. It matches `evaluateDetails` in sdk-node
  2.1.0 and `evaluate_details` in sdk-ruby 2.1.0, with one difference: the
  duration text is still validated, so a malformed stored duration is
  `PARSE_ERROR` here rather than returned as stored. (qfg-177f)

### Changed

- The `*_details` getters report `error_code="PARSE_ERROR"` instead of
  `"GENERAL"` for a value that is present but cannot be parsed as its config
  type: a malformed ENV_VAR value (`"banana"` for an int config), a malformed
  stored int or double, and a malformed stored duration (all raise
  `QuonfigEnvVarCoerceError` in the plain getters). `reason="ERROR"`, the
  value (`None`) and the message are unchanged. These cases deliberately stay
  `GENERAL`: an unset ENV_VAR (`QuonfigEnvVarNotSetError`), a decryption
  failure (`QuonfigDecryptionError`) and a stringified JSON value
  (`QuonfigValueTypeError`). A wrong type stays `TYPE_MISMATCH`. OpenFeature
  providers can now pass the code straight through as `PARSE_ERROR`. The
  plain getters are unchanged. An error-path edge case, shipped as a minor per
  the SDK semver policy for malformed-value edges. (qfg-wg1n)

## 3.0.0 - 2026-10-26

The typed-getter contract (qfg-zvyy), shared by every Quonfig SDK and pinned
by the integration-test-data matrix (`getter.contract.*`, ITD
`v2026.10.23`). A typed read that cannot return a value of the getter's type
now gives you your default instead of a made-up value. sdk-go 2.0.0 is the
reference implementation.

### UPGRADE to 3.0

1. **No string coercion.** 2.x ran values through `bool()`, `str()`, `int()`
   and `float()`, so `get_bool` on a stored string `"false"` returned `True`
   (a flag meant to be OFF read as ON), `get_string` on an int returned its
   text and `get_string_list("fast")` returned `["fast"]`. In 3.0 a value of
   another type is a type mismatch: `get_bool`, `get_int`, `get_float`,
   `get_duration`, `get_string_list` and `get_json` never parse strings, and
   `get_string` reads only string and log_level configs. Store values with the
   config type you read them with.

2. **A failed read returns your default.** A type mismatch, a malformed value,
   an unset ENV_VAR or a decryption failure now:
   - returns `default` when you pass one (2.x raised `QuonfigEnvVarNotSetError`
     / `QuonfigDecryptionError` even with a default, and reported a wrong type
     as `QuonfigKeyNotFoundError`);
   - with no default, raises under `on_no_default="error"` (the default, and
     the get-or-raise form): the new `QuonfigTypeMismatchError` for a wrong
     type, `QuonfigEnvVarCoerceError` for a malformed value, and the existing
     `QuonfigEnvVarNotSetError` / `QuonfigDecryptionError`;
   - with no default under `"warn"` / `"ignore"`, returns `None`.

   `get(key, default=...)` (untyped) follows the same rule for resolution
   errors.

3. **Numbers convert only when exact.** `get_int` on a double config returns
   the value only when it is whole and within +/-(2^53-1) (`3.0` -> `3`). 2.x
   truncated (`3.9` -> `3`); 3.0 reports a type mismatch, as it does for
   `1e300`, NaN and infinities. `get_float` on an int config still works
   (`30` -> `30.0`). A bool is never a number.

4. **`is_feature_enabled` never raises.** It returns `True` only for a bool
   `True`. A missing key, a flag with no matching rule, a non-bool value
   (including the string `"true"`, which 2.x read as `True`) or any resolution
   error returns its `default` (`False`) and logs once per key. This includes
   the sticky `QuonfigInitError` of a forked child under
   `on_init_failure="fail"`; the other content reads still raise it.

5. **One WARN per key.** A failed read logs one WARN per key per client
   (`quonfig: read of '<key>' returned no value; the caller's default
   applies: ...`), naming the key and types, never the value. A missing key is
   not logged (except under `on_no_default="warn"`, as before).
   **A wrong decryption key in production now degrades to your defaults with
   these WARNs.** If that must be fatal, read the secret without a default
   under `on_no_default="error"` so the getter raises
   `QuonfigDecryptionError`.

6. **Defaults are returned unchanged.** 2.x passed `default` through the same
   coercion (`get_bool("k", default="false")` returned `True`). 3.0 returns
   exactly what you passed.

7. **`*_details` getters agree with the plain getters.** A value of another
   type is `reason="ERROR"`, `error_code="TYPE_MISMATCH"`. 2.x parsed
   `"true"`/`"false"` and numeric strings in the details getters, so
   `get_bool_details` and `get_bool` disagreed on a stored `"false"`, and
   `get_string_details` never reported a mismatch. `get_json_details` is now
   typed: a non-json config is `TYPE_MISMATCH`.

### Added

- `QuonfigTypeMismatchError` (a `QuonfigError`, importable as
  `from quonfig import QuonfigTypeMismatchError`), raised by a typed getter on
  a value of another type when there is no default and
  `on_no_default="error"`. An int too large for a float read with
  `get_float` is also a type mismatch, so it falls back to the default.

### Changed

- The typed getters implement the contract above. `QuonfigEnvVarCoerceError`
  (still a `QuonfigKeyNotFoundError` subclass) now also covers a malformed
  stored int or double, as it already did for a malformed duration
  (qfg-zqoh).
- Tests: integration-test-data pins move to `v2026.10.23` (the
  `getter.contract.*` matrix: 183 new cases through the public getters).

### Docs

- README: a typed-getter section with the full table.
- **Docs: README note on forking servers during a delivery outage (qfg-6vno.24).** Under Init failure: a forked worker rebuilds its own snapshot under the same `on_init_failure` mode, `"fail"` raises until delivery heals, `"wait"` blocks the first request, frequent recyclers should use `"continue"`, and an `init()` in Gunicorn `post_fork` must catch `QuonfigInitError`. Links to the startup-failure docs page. No code change.

## 2.1.0 - 2026-10-23

### Upgrade notes

- **UPGRADE: a forked child that cannot load a config now raises under the
  default `on_init_failure="fail"` (minor, qfg-6vno.23).** A forked child whose lazy re-initialization fails
  under the default `on_init_failure="fail"` now raises, matching a fresh boot and sdk-ruby
  (init-failure design B.3 "Fork"; qfg-6vno.23). Before, a recycled worker
  that came up during a delivery outage blocked up to `init_timeout_ms` on its
  first getter and then silently served code defaults. Now that first content
  read (`get`, `get_string`, `enabled`, `keys`, ...) raises `QuonfigInitError`,
  and every later one raises the same error without a new fetch until the
  background update channel installs a config. `*_details` getters return
  `reason="ERROR"`, `error_code="PROVIDER_NOT_READY"` instead of raising;
  `should_log`, `with_context`, `refresh` and the health accessors never
  raise it. `continue` and `wait` are unchanged, an explicit `init()` in the
  child still raises as before, and the parent is never touched. This is a
  behavior change on the default mode, approved as minor under Decision 1
  (qfg-6vno.16).
  Decided by Jeff 2026-10-22; this changes init-failure handling, not who
  matches a rule, so no prod corpus scan applies.

- **UPGRADE: size caps on delivery payloads (minor, qfg-6vno.20.4; supervisor
  contract "Rule — size caps", qfg-6vno.8).** One SSE event is capped at 4 MiB
  (4,194,304 bytes), counting every line of the event, so a multi-line `data:`
  sum is capped too. An oversized event is not a frame: the connection is a
  failed attempt (backoff grows, never `connected`, the fallback poller takes
  over), and a later keepalive-only connection does not report `connected`
  until an envelope installs. A 200 body from `/api/v2/configs` is capped at
  16 MiB (16,777,216 bytes): a `Content-Length` over it fails before reading,
  otherwise reading stops at the cap + 1, and the leg fails like a 5xx
  (nothing installed, no ETag stored). Each logs one WARN per oversized
  episode naming the source host and the cap; repeats are DEBUG. The caps are
  constants, not options.

### Changed (minor)

- A raise from a user callback is a callback error, not a worker restart
  (minor, qfg-6vno.29; supervisor contract Test 5). A caught raise from
  `on_config_update` or `on_sse_connection_state_change` is counted in the
  test-only `_chaos_diagnostics()["callback_errors"]`
  (`quonfig_sdk_callback_errors_total{callback}`, `callback` in
  `on_config_update` / `on_connection_state_change`) and no longer bumps the
  Layer 1 restart counter. Both are logged at ERROR with the traceback; an
  `on_sse_connection_state_change` raise was logged at WARNING without one.
  The diagnostics hook is not public API.

### Fixed

- The SSE parser no longer rescans the carried unterminated tail on every
  chunk, so one large event parses in linear time instead of quadratic
  (qfg-6vno.20.4).

- Getters no longer raise on malformed input (minor, error-path behavior
  change, qfg-6vno.14). A context namespace that is not a mapping (e.g.
  `contexts={"user": None}`) is ignored instead of raising `TypeError` from
  every getter; a config whose criterion has a non-string `propertyName` is
  skipped at decode with a WARN (like a malformed weight) instead of raising
  `AttributeError` for that key; and a telemetry failure (e.g. a context key
  whose `__str__` raises) can no longer escape a plain getter. Plain getters
  return the default, `*_details` keep returning their normal result.

### Tests

- The chaos harness reads every asserted value from the SDK: `connection_state()`,
  `fallback_poller_active()` and a test-only `_chaos_diagnostics()` hook (SSE
  connect attempts, Layer 1 restarts, SSE worker liveness; not public API). It no
  longer invents a `reconnecting` state, reports the layer-2 restart counter
  SKIPPED (the poller has no restart supervisor), fails on an unknown inject or
  process action, and implements the scenario 00 init-failure vocabulary. Chaos
  and failover pins move to ITD v2026.10.21.1, and CI fails when the three ITD
  refs differ (qfg-6vno.5, qfg-6vno.7).
- The chaos probe reads `sdkMetric('quonfig_sdk_callback_errors_total',
  callback=...)` from the SDK, and all ITD pins move to v2026.10.22.2 (size
  caps Test 10, callback-error Test 5, scenario 10 on the new counter, regex
  corpus cases) (qfg-6vno.29).

## 2.0.0 - 2026-10-21

### Breaking changes

- **BREAKING / UPGRADE: `init()` now blocks, and fails by default when no
  config loads (major, qfg-9p4i.8).** Spec:
  `project/plans/2026-10-05-init-failure-design.md` (sections A.3, B, C).
  - `init()` blocks until the first config loads, retrying (hedged primary +
    secondary, jittered backoff 0.5s, 1s, 2s, ... capped at 30s) for up to
    `init_timeout_ms` (default 10s). A healthy boot now waits for the first
    config (typically 100-300 ms) before `init()` returns.
  - `on_init_failure` takes `"fail"` (the new default), `"wait"` or
    `"continue"`:
    - `"fail"`: `init()` raises `QuonfigInitError` at the timeout
      (`reason="unavailable"`), or its subclass `QuonfigInitTimeoutError` when
      no leg answered at all (`reason="timeout"`). If every leg rejects the SDK
      key (401/403/404/410 from every configured leg), it raises at once with
      `reason="unauthorized"`.
    - `"wait"`: `init()` keeps blocking and retrying until a config loads.
    - `"continue"`: `init()` returns at the timeout; getters serve code
      defaults until a config loads.
  - In 1.x, `init()` returned at once and the default `"raise"` raised lazily
    from the first getter. **If you relied on `init()` never raising, either
    catch `QuonfigInitError` around `init()` or pass
    `on_init_failure="continue"`.** In every mode a client you keep after a
    caught `QuonfigInitError` keeps retrying in the background (SSE / the
    fallback poller) and heals when delivery answers.
  - **Getters never block on init.** `init()` is the only gate. A getter that
    runs before the first config (on another thread during `init()`, or after
    a caught failure) returns the caller's default at once, or applies
    `on_no_default` when there is none. `*_details` getters report
    `reason="ERROR"`, `error_code="PROVIDER_NOT_READY"`. Getters no longer
    raise `QuonfigInitTimeoutError`.
  - The 1.x spellings are deprecated aliases that log one WARN per process:
    `"raise"` means `"fail"`; `"return"` and `"return_zero_value"` mean
    `"continue"`. An unknown `on_init_failure` value now raises `ValueError`
    instead of silently selecting a mode.
  - New readiness API: `is_ready()` (a config is installed) and
    `wait_for_ready(timeout_ms=None) -> bool`. `ready()` stays as an alias of
    `is_ready()`. Under `"wait"` or `"continue"`, wire your readiness probe to
    `is_ready()`.
  - New `QuonfigInitError` base class (with `.reason` and `.leg_errors`);
    `QuonfigInitTimeoutError` now subclasses it, so existing `except
    QuonfigInitTimeoutError` blocks still catch the timeout case.
  - Logging follows the cross-SDK contract: a healthy boot logs only DEBUG;
    the first failed attempt logs one WARN, then a WARN every 5s until the
    timeout; the failure logs one ERROR naming each leg's host and error
    (never the SDK key); a client still unready after init logs a WARN every
    30s for 5 minutes, then every 5 minutes; the recovery logs a WARN. Records
    carry `event="quonfig.init.<name>"` in `extra`.
  - A forked child's first fetch applies the same `on_init_failure`. An
    explicit `init()` in the child raises like a fresh boot; the lazy rebuild
    triggered by a first getter logs the failure and serves defaults instead,
    so a logging filter never raises.
  - Superseded: the 1.x getter-side raise from qfg-9p4i.1 below.
- **Cross-SDK init conformance (qfg-9p4i.17).** The init auth set is
  401/403/404/410 from every configured leg, and the unauthorized line reports
  the primary's status. `init_timeout_ms <= 0` runs exactly one attempt, then
  applies `on_init_failure`. A second `init()` on a started client joins the
  running retry instead of starting a second SSE stream and reporter that
  `close()` did not stop. The heal line maps an unknown leg to primary, and it
  is logged before `wait_for_ready()` wakes. URL userinfo is stripped from init
  log lines and the init error. A leg whose body stalls mid-read counts as a
  hang, so an attempt that hung that way raises `reason="timeout"`.
- **Tests:** integration-test-data pin bumped to `v2026.10.20` (init-failure
  cases); generated tests regenerated.

### Fixed

- **The init deadline reason now follows the attempt in flight (qfg-9p4i.17.10,
  Decisions 7 and 10).** When `init_timeout_ms` cuts an attempt, that attempt
  decides the reason: `timeout` only if none of its legs answered. A hung retry
  after a fast 503 now raises `QuonfigInitTimeoutError`, and a first attempt
  cut while the primary had already failed fast raises `reason="unavailable"`.
  In the backoff gap the last completed attempt still decides, and no new
  attempt starts once the deadline has passed.

- **A fast boot failure now honors `on_init_failure="raise"` (patch,
  qfg-9p4i.1).** When every delivery leg failed fast at boot (connection
  refused, DNS failure, 401, 5xx), init latched with an empty store and the
  default `on_init_failure="raise"` silently served code defaults. Getters now
  raise `QuonfigInitTimeoutError` (the existing init error) at once, without
  waiting out `init_timeout_ms`, and keep raising until a config loads. The
  client keeps retrying in the background over SSE / the fallback poller; once
  a config installs, getters serve it. One ERROR is logged naming each leg's
  host and error (never the SDK key). `on_init_failure="return"` /
  `"return_zero_value"` is unchanged: it still starts on code defaults.

## 1.9.0 - 2026-10-20

### Upgrade notes

- **UPGRADE: SSE reports `connected` at the first frame, not at the 200
  response (minor, qfg-goi1.10.9 / qfg-goi1.10.44).** A stream connection now
  counts as connected, for `connection_state()`,
  `on_sse_connection_state_change`, the reconnect backoff and the fallback
  poller, only after it delivers its first valid frame: a config envelope or a
  keepalive. Before, it counted as soon as the 200 response headers arrived.
  - Against Quonfig's servers the headers and the first frame arrive together,
    so you should see no difference.
  - Behind a proxy or server that sends 200 headers early, `connected` is
    reported when the first frame arrives: at most one keepalive interval
    (30 s) later.
  - A connection that closes before any frame is now a failed attempt. The
    reconnect delay grows, `on_sse_connection_state_change` receives `error`,
    the client reports `disconnected`, and the fallback poller takes over after
    its usual threshold (at once if the stream never delivered a frame since
    boot).
  - After a connection that delivered a frame ends cleanly (a load-balancer
    recycle), `connected` is still held across the reconnect with no state
    edge, but only for one connection: if that connection ends with no frame,
    `error` is reported at once.
  - `connection_state()` no longer reports `connected` from the initial HTTP
    fetch alone while a stream is configured: it reads `initializing` until the
    stream's first frame (datadir mode is unchanged).

  Before this change, a server that answered 200 and closed at once made the
  SDK reconnect in a tight loop and keep stale config indefinitely.

### Fixed (patch)

- SSE: the reconnect backoff resets after a connection that delivered a frame
  even when that connection then dies with an IO error (a reset, a truncated
  chunk, a read timeout), not only after a clean end. Before this fix, which
  only affected the unreleased parser above, each such blip doubled the delay
  until every reconnect waited 30 s (qfg-y0lf; supervisor contract Test 2).
- Dependencies: declare `urllib3 >= 2.3`. It was already pulled in through
  `requests`, which accepts urllib3 1.21.1 and up, but the SSE parser needs
  urllib3 2.2's `read1` to see a lone keepalive at once, and `close()` needs
  2.3's `shutdown()` to close the live SSE connection. On older urllib3,
  `close()` left the SSE socket open until the next keepalive or the 60 s
  read timeout. If another dependency pins urllib3 below 2.3, the resolver
  now reports the conflict (qfg-pfmi).

### Changed (minor)

- SSE: own `text/event-stream` parser, so keepalive comments are seen (they
  mark a connection connected) and a lone keepalive on a non-chunked stream is
  read as soon as it lands. The `sseclient-py` dependency is removed.

### Tests

- Supervisor contract Test 9 (a)-(d) and the Test 2 reset rule against a local
  server (`tests/unit/test_supervisor.py`). integration-test-data pin in
  `test.yaml` bumped to v2026.10.16.4 (the `get_or_raise` init-timeout cases
  now target `http://192.0.2.1:1`; both green).

## 1.8.0 - 2026-10-16

### Upgrade notes

- **UPGRADE: retry cadence and log levels change after a rejected
  401/403/404/410 fetch cycle; a revoked key logs one config ERROR (minor,
  qfg-goi1.10.25).** The cross-SDK auth-failure rule (plan
  project/plans/2026-10-07-sdk-auth-failure-rule.md R1-R6; supervisor contract
  Test 8 in integration-test-data v2026.10.16), matching sdk-go.
  - A fallback-poll cycle (or a poll with `enable_sse=False`) in which no leg
    returned 200/304 and the primary leg returned 401, 403, 404 or 410 puts the
    client in an internal auth-failed regime. Primary 401 + secondary 503 or
    timeout enters; primary 503 + secondary 401 does not. The init fetch,
    `refresh()` and SSE never enter it, and SSE behaves as before until then.
  - While auth-failed, SSE is stopped and the fallback poller does not run.
    One probe cycle across every leg runs every 150-300s (re-drawn each time,
    `max(T, fallback_poll_interval_ms)` with SSE disabled), for as long as the
    process lives: no doubling, no latch. Before, the poller kept fetching every
    60s (~2-3 requests/min with SSE retries) with failures at DEBUG.
  - The entering cycle logs one ERROR naming the status and the primary host
    (never the key); each rejected probe logs DEBUG. The first probe with a
    valid 200 or a 304 on any leg installs, logs one INFO and restarts SSE from
    its base backoff.
  - `connection_state()` is `disconnected` while auth-failed (never
    `falling_back`) and `fallback_poller_active()` is `False`. No new state
    value or getter.

- **UPGRADE: may change who matches a targeting rule. One set of rule-operator
  semantics across the SDKs (minor, qfg-goi1.5.4).** Pinned by
  integration-test-data v2026.10.16.1 (OPERATOR EDGES block); matches sdk-go
  and the other backend SDKs. Spec: project/plans/2026-10-07-sdk-operator-semantics.md.
  Approved as a minor under Decision 1 (qfg-goi1.5, 2026-10-09).
  - **Dates: pass epoch milliseconds (a number or an all-digit string) or an
    ISO 8601 / RFC3339 string with `Z` or a numeric offset**, such as
    `2025-01-01T00:00:00Z` or `2025-01-01T09:00:00+09:00`. `PROP_BEFORE` /
    `PROP_AFTER` use that one grammar on both the context value and the rule
    value. A date-only string (`"2024-11-01"`) or an offset-less one
    (`"2024-11-01T00:00:00"`, which was read as host local time) no longer
    matches; an all-digit string context value (`"1730419200000"`) and an
    RFC3339 rule value (as written by `qfg migrate` from LaunchDarkly) now
    match. Python `datetime` / `date` objects are unchanged (a tz-naive
    datetime is still host local time).
  - **Booleans compare as `"true"` / `"false"`.** `is one of ["true"]` on a
    `True` context value now matches (it compared as `"True"` before); a
    rule written as `["True"]` to work around that stops matching.
  - **Whole-number numbers compare as plain digits** whatever their runtime
    type: `1.0` is `"1"`, `1234567.0` is `"1234567"`, `5e9` is
    `"5000000000"`.
  - **String operators (starts with / ends with / contains, hierarchical
    match) stringify a non-string context value** with the rules above
    instead of never matching: ends-with `["3"]` on `123` matches.
  - **`IN_INT_RANGE` is `[start, end)`**: the end bound is now exclusive, and
    a missing `start` or `end` is unbounded (it was read as 0). The `low` /
    `high` keys and the `[start, end]` list shape are no longer read.
  - **Semantic versions use SemVer 2.0 precedence**: `1.0.0-beta.1` is less
    than `1.0.0` and no longer equal to it; build metadata is ignored.
  - **Abbreviated versions `"2"` / `"2.1"` are read as `2.0.0` / `2.1.0`** on
    either side, so `semver equal 2.0.0` now matches `"2.0"`. A `v` prefix is
    still not a version.

- **UPGRADE: may change returned values. An ENV_VAR inside a weighted
  variant is coerced to the config's value type (minor).** A weighted
  rollout whose selected variant is
  `{"type": "provided", "source": "ENV_VAR"}` returned the raw env string,
  so `get("flag")` on an `int` config returned `"42"` and on a `bool` config
  returned `"false"` (truthy). It is now coerced like a non-weighted ENV_VAR
  value (1.7.0): `42`, `False`; a malformed value returns the caller's default
  with one warning per key. Matches sdk-go (qfg-goi1.10.6).

- **UPGRADE: may change returned values. Skip one bad config instead of the
  whole envelope; validate weights at decode; `get_json` returns a copy
  (minor, WS8).**
  - A config in an HTTP or SSE payload that fails to decode is now skipped
    with a WARN naming its key, and the rest of the payload installs. Before,
    one bad config rejected the whole payload, which blocked init or froze the
    workspace at its last good snapshot. If every config fails, the payload is
    still rejected, so it can never install as an empty workspace. Datadir
    mode already skipped a bad file. Matches sdk-go 2f6b98b.
  - A weighted value whose `weight` is not an integer (a string, float, bool
    or null) now fails that config's decode, so the config is skipped with the
    WARN above (in datadir mode, the file is skipped). Before, it installed
    and every getter for that key raised `TypeError` at evaluation time. A
    missing `weight` still counts as 0.
  - `get_json` (and `get` / `get_json_details` on a JSON config) returns a
    deep copy of a dict or list value instead of the stored object, so
    mutating a returned value no longer changes what later reads see. Each
    call now returns a new object (`is` identity differs between calls), and
    each read pays for the copy, which is noticeable on very large JSON
    values. Matches sdk-go 543ee9c (qfg-goi1.10.5).

### Other changes

- **SSE reconnect backoff caps at 30s, not 60s, matching the other SDKs
  (patch, qfg-q8lb).** Matches sdk-go `MaxDelay` and sdk-node
  `SSE_RECONNECT_MAX_DELAY_MS`, so the first reconnect after a long outage
  lands within 30s of the server returning.
- **ENV_VAR coercion error text follows the cross-SDK template (patch).** A
  malformed ENV_VAR value now raises/logs
  `environment variable "<NAME>" cannot be converted to <type> for config "<key>"`
  (was `Environment-variable value for '<key>' could not be coerced to <type>`).
  The env value itself is still never included. Pinned by
  integration-test-data v2026.10.12 (qfg-goi1.10.22).

- **Fix: `Quonfig()` no longer raises when the home directory cannot be
  determined (patch).** With no `HOME` and no password-database entry (some
  containers), `Path.home()` raised `RuntimeError` or `KeyError` while the
  client looked for the `qfg login` tokens file, so construction failed. That
  case now means "no dev context" and the client is built normally, like
  sdk-go (qfg-goi1.10.4).

- **Fix: datadir mode reads config files and `quonfig.json` as UTF-8
  (patch).** Both were opened with the locale encoding, so on Windows (cp1252)
  or under a non-UTF-8 locale a non-ASCII value (an accented string, an em
  dash) was served as mojibake, a non-ASCII environment name in
  `quonfig.json` failed validation, or an undecodable file was skipped with a
  warning. They are now always decoded as UTF-8, like sdk-node, sdk-go and the
  dev-context file (qfg-goi1.2.27).

- **Change: `should_log(logger_path=...)` no longer waits for init (minor).**
  While the HTTP init was in flight, every call waited up to
  `init_timeout_ms` (10 s by default) for the first config load, and
  `QuonfigLoggerFilter` and `QuonfigLoggerProcessor` call it on every log
  record, so every thread that logged during startup stalled. Before init
  completes the `logger_path` form now returns `True` ("no opinion", the
  record is emitted) immediately; after init the configured level applies as
  before. Typed getters and the `config_key=` form keep their blocking
  contract. Matches sdk-java (qfg-goi1.2.30).

- **Fix: example-context telemetry copies context values when it records them
  (patch, telemetry only).** The example-context collector kept the caller's
  own context dicts and serialized them later on the telemetry thread, so a
  mutation after the call changed the recorded example, and one value that
  `json.dumps` cannot encode (a `datetime`, a `uuid.UUID`, a `Decimal`, NaN)
  dropped the whole telemetry window. Values are now copied at record time:
  dicts, lists and tuples are copied; `uuid.UUID`, `Decimal` and
  `datetime`/`date`/`time` (ISO 8601) are rendered to strings, so a UUID-typed
  `key` still identifies the example. Dropped kinds (the field is omitted,
  the rest of the example is kept): NaN and Infinity floats and Decimals, a
  dict/list that closes a reference cycle, nesting deeper than 32 levels, and
  any other object type. Dict keys are rendered with `str`. Evaluation and
  context-shape telemetry are unchanged. Matches sdk-go `telemetryContextValue`
  (qfg-goi1.2.36).

- **Fix: the `decryptWith` key config is resolved for the client's
  environment (patch).** The key config named by `decryptWith` was resolved by
  taking the first valued rule across every environment, then the default,
  ignoring criteria. With a key config shaped like
  `quonfig.secrets.encryption.key` (default `ENV_VAR QUONFIG_ENCRYPTION_KEY`,
  production `ENV_VAR QUONFIG_ENCRYPTION_KEY_PROD`), a non-production client
  picked the production key and failed to decrypt, or failed outright when the
  production env var was not set on that host. The key config is now evaluated
  like any other config: the effective environment's rules first, then the
  default rules, with criteria matched against the call's contexts. A
  `decryptWith` cycle raises `QuonfigDecryptionError`. Edge note: a client
  that only worked because it picked another environment's key now fails to
  decrypt; set the env var that its own environment's rule names. Matches
  sdk-go `resolveDecryption` (qfg-goi1.2.25).

- **Chaos hygiene (none; CI only, not shipped in the package).** The chaos and
  failover-chaos workflows pin `integration-test-data` at `v2026.10.07`, equal to
  the unit/contract pin, and record the resolved `api-delivery@main` SHA in the
  run summary so a red run is reproducible. `server_metric(...)` expectations are
  now reported as SKIPPED with a reason instead of silently evaluating to 0 and
  passing: api-delivery exports metrics only by OTLP push, so the rig has nothing
  to scrape (Decision 6; covered by staging drill qfg-47c2.19 and the
  `QuonfigSubscriberLagHigh` alert). A skipped leaf is neutral in a compound, so
  the other leaves are still enforced (qfg-goi1.1.4).

## 1.7.1 - 2026-10-09

- **Chaos harness: an unknown `sdkMetric` name now fails loudly (none; test
  harness only, not shipped in the package).** The chaos probe returned 0 for
  a metric name it does not implement, so an expectation such as
  `client.sdkMetric('typo_total') == 0` passed without checking anything. The
  probe now reports the name as unknown and the expectation fails with
  `unknown sdkMetric '<name>'`, matching sdk-go. Every metric name in ITD
  v2026.10.03 is implemented, so no current scenario result changes
  (qfg-goi1.2.22).

- **Fix: SSE no longer reconnects in a tight loop after a clean close
  (patch).** When the server answered `200 text/event-stream` and then closed
  the stream cleanly (a server FIN, a load balancer recycling the
  connection), the client reconnected immediately with no delay, so a server
  that kept doing that got thousands of connections per second from one
  client. Every reconnect now waits a jittered 0.25-0.5 s first, matching
  sdk-go. A clean close does not grow the backoff, and the reconnect stays
  silent: `on_sse_connection_state_change` no longer receives a repeated
  `connected` for it (qfg-goi1.2.12).

- **Fix: a config response cut off mid-body no longer stalls the fetch
  (patch).** The body is read through urllib3, whose errors for a truncated or
  reset body (`ProtocolError`) or a stalled one (`ReadTimeoutError`) escaped
  the per-URL catch. On the hedged path the leg's worker thread died without
  reporting, so every fetch (init and each fallback-poll tick) waited out the
  full ~15 s drain budget and printed a thread traceback; on the sequential
  path the error escaped instead of failing over to the next URL. Every
  failure of a URL is now a leg error: the hedge settles at once and fires the
  secondary, and the sequential path fails over (qfg-goi1.2.13).

- **Fix: `scoped_context` is per asyncio task, not just per thread
  (patch).** The scope lived in `threading.local()`, and asyncio tasks share
  one thread, so in FastAPI/Starlette/aiohttp/Django-async handlers two
  requests whose scopes interleaved across an `await` evaluated flags with
  each other's context, and the scope restored on exit could stay installed
  on the event-loop thread for every later evaluation. The scope now lives in
  a `contextvars.ContextVar` and is restored with its token: each task sees
  only its own scope, a task created inside a scope inherits it, and sync
  threaded code behaves as before (qfg-goi1.2.13).

- **Fix: a `scoped_context` exited in a different asyncio task no longer
  raises (patch).** The `ContextVar`-based scope above restored the outer
  scope with `ContextVar.reset(token)`, which raises `ValueError: ... was
  created in a different Context` when the `with` block is entered in one
  task and exited in another: pytest-asyncio async-generator fixtures (setup
  and teardown run as separate tasks) and async generators closed from
  another task. The old `threading.local` scope exited cleanly there. The exit
  now falls back to restoring the previous scope in the exiting task, so it
  never raises (qfg-goi1.2.45).

- **Fix: a confidential or `decryptWith` variant inside a weighted rollout is
  redacted in telemetry (patch).** Redaction looked only at the outer
  `weighted_values` value, so a rollout variant marked `confidential` (or
  encrypted with `decryptWith`) reached the telemetry `selectedValue` in
  plaintext; for `decryptWith` that was the decrypted secret. The selected
  variant now decides, and it is sent as the usual `*****<hash>` form (hash of
  the stored value, i.e. the ciphertext for `decryptWith`), matching sdk-go.
  Values returned to the caller are unchanged (qfg-goi1.2.13).

- **Fix: `close()` closes the live SSE connection (patch).** `close()` only
  set the shutdown flag, so the SSE thread stayed blocked in its read and the
  delivery connection stayed open until the next event or heartbeat (~30 s)
  or the 60 s read timeout. Repeated create/close (tests, per-tenant clients)
  held that many extra connections. `close()` now closes the live stream
  response, so the connection drops and the SSE thread exits at once
  (qfg-goi1.2.13).

- **Packaging: `tenacity` and `packaging` are no longer declared
  dependencies (patch).** The SDK never imported either. If your own code
  imports them and relied on `quonfig` pulling them in, declare them in your
  project directly (qfg-goi1.2.13).

- **Docs: the README says that dev-context injection is on by default.** On a
  machine where someone ran `qfg login`, the signed-in email from
  `~/.quonfig/tokens.json` is added to every evaluation as
  `quonfig-user.email` (and so reaches telemetry example contexts); the
  README now names the two ways to turn it off (`enable_quonfig_user_context=False`,
  `QUONFIG_DEV_CONTEXT=false`). No behavior change (qfg-goi1.2.13).

## 1.7.0 - 2026-10-02

- **Fix: duration parsing ignores the caller's decimal context.** Duration
  millis were computed with `Decimal` in the caller's thread-local context, so
  a host app that lowered `decimal.getcontext().prec`, changed its rounding,
  narrowed its exponent range or trapped `Inexact`/`Rounded` got wrong millis
  (e.g. `P1DT6H2M1.5S` under `prec=6`) or a decimal exception from
  `get_duration`. The arithmetic now runs in a private context, and the
  caller's context and flags are left untouched. Related: the `P36500D` range
  check now runs before rounding to whole milliseconds, so a value just over
  the ceiling (e.g. `P36500DT0.0001S`) is rejected instead of being rounded
  down onto `P36500D`, matching sdk-go and sdk-node (qfg-2agi.11).

- **Fix: nested `scoped_context` keeps the outer scope's named contexts.** An
  inner `scoped_context` replaced the whole thread-local context, so a named
  context only the outer scope set (e.g. `team`) was lost inside the inner
  block. Nested scopes now stack by the documented rule (REPLACE_NAMED): the
  inner scope's named contexts replace the same-named outer ones wholesale,
  and the outer named contexts it does not mention survive. The outer scope is
  still restored on exit. This matches `with_context` chaining and the other
  SDKs (qfg-2agi.37).

- **Fix: stored durations use the shared ISO-8601 grammar.** A stored
  `duration` value was parsed with `isodate`, so `PT0.5H`, `P1DT`, `P1Y` and
  `-PT5S` were accepted, and anything `isodate` rejected came back as the raw
  string, which `get_duration` then fed to `float()` (so `30`, `nan` and `1e3`
  were read as seconds). Stored values now use the same grammar as ENV_VAR
  values: fractions on seconds only, at least one component, no dangling `T`,
  at most 9 fractional digits, at most `P36500D`, ASCII digits only, the
  whole string must match (a trailing newline is rejected). Milliseconds are
  exact decimal, rounded half up. A malformed stored value follows the same
  contract as a malformed ENV_VAR value: the caller's default plus one
  warning per key, `None` with no default, `QuonfigEnvVarCoerceError` with
  `on_no_default="error"`, and `reason="ERROR"` in details. The raw value is
  never logged. A number too long for exact decimal arithmetic (about 26 or
  more digits) is rejected the same way instead of raising a decimal error.
  The `isodate` dependency is removed (qfg-2agi.11).

- **Test: confidential-value redaction is guarded on the real telemetry path.**
  A new unit test drives `confidential` and `decryptWith` configs through
  `Quonfig.get` and `Quonfig.flush` and asserts the POSTed telemetry carries
  only the redacted `*****<hash>` form. No behavior change (qfg-2agi.16).

- **Fix: ENV_VAR-provided values are coerced to the config's valueType.**
  A `provided` value was returned as the raw environment string, so a `bool`
  config set to `false` read `True` from `get_bool`, `int`/`double` came back
  as strings, a `string_list` of `a,b` became `["a,b"]`, and durations were
  read with a loose parser. Values are now coerced strictly: `bool` is
  `true`/`false` (any case); `int` and `double` must be plain numbers (no
  `nan`/`inf`); `string_list` splits on commas; `duration` uses the shared
  ISO-8601 grammar (fractions on seconds only, round half up to whole ms).
  A malformed value makes the typed getter return the caller's default and
  log one warning per key (the raw value is never logged); with no default it
  returns `None`; with `on_no_default="error"` it raises the new
  `QuonfigEnvVarCoerceError` (a `QuonfigKeyNotFoundError` subclass, so
  existing handlers still catch it). `get_float` and `get_duration` now
  return the caller's default instead of `None` when parsing fails
  (qfg-2agi.18).

## 1.6.0 - 2026-09-28

Minor release: fixes (qfg-9dxb.3, qfg-9dxb.7, qfg-9dxb.9) plus a weighted-rollout behavior change (qfg-9dxb.8). No wire change, no removed API, no new dependencies.

- **Fix: a weighted rollout with no hash property reports the variant it
  served.** Such a rollout picks a random variant per evaluation, but the
  variant served and the `weighted_value_index` reported in `*_details`
  (`variant`, `flag_metadata`) and in telemetry came from two separate random
  draws, so on a 50/50 split they disagreed about half the time. The SDK now
  draws once and serves that variant. This was already present in 1.5.0
  (qfg-3ibo).
- **Fix: a weighted rollout that serves its first variant reports SPLIT.**
  The weighted value index is 0-based, but the reason check treated index 0
  as "not weighted". A user who landed in bucket 0 got telemetry reason
  STATIC and, from the `*_details` getters, `reason="STATIC"`,
  `variant="static"` and no `weighted_value_index` in `flag_metadata`. It is
  now SPLIT, `variant="split:0"`, with `weighted_value_index: 0`. The variant
  served is unchanged, and so is the telemetry wire format (qfg-stbb).
- **Behavior change: a weighted rollout that hashes on a missing property now
  serves one stable variant.** Before, an evaluation whose context lacked the
  rollout's hash property (no context, no such named context, the property not
  set, or set to `None`) got a random variant on every call. Now the SDK
  hashes an empty value instead, the same as a property set to `""`, so every
  such caller gets the same variant for that flag. A variant with weight 0 is
  not served. The `*_details` getters include `"hashPropertyMissing": True` in
  `flag_metadata` when the property is missing, and the client logs one
  warning per flag. Users whose context has the property land in the same
  variant as before. A rollout with no hash property configured still picks a
  random variant on every evaluation, unchanged.
- **A payload with no generation no longer replaces a newer config.** Before,
  a payload whose `meta.generation` was missing or 0 always installed and
  reset `held_generation()` to 0. Today api-delivery only sends generation 0
  when the serving machine's git store is damaged, so that payload could move
  the client back to old config. Now, once the client holds a real generation,
  a generation-0 payload is ignored and `held_generation()` keeps its value.
  Trade-off: while the client holds a real generation it will not take any
  generation-0 payload, even one with newer config; it updates on the next
  payload that carries a real generation higher than the one it holds. A
  client that has never held a real generation (for example one that only
  talks to `qfg serve`) still installs every payload. Datadir mode is
  unchanged.
- **A bad `200` response no longer clears your config.** Before, a `200`
  whose body was not a real config payload (for example `{}` or
  `{"error": ...}` from a misbehaving proxy or firewall) was installed as an
  empty config and every key disappeared. Now such a response, or one with
  malformed JSON, is ignored over HTTP: the client keeps its current config
  and tries your other delivery URL if one is configured. Over SSE the event
  is dropped. A payload must now include `meta` with a non-empty `version`,
  which api-delivery and `qfg serve` always send.
- **Segments that reference themselves now evaluate predictably.** A segment
  that is, directly or through a chain of other segments, `IN_SEG` /
  `NOT_IN_SEG` itself used to recurse until Python's recursion limit, and the
  answer could change with how deep the caller's stack was. The loop is now
  cut at the first repeat and the repeated reference is treated like a missing
  segment (`IN_SEG` false, `NOT_IN_SEG` true), the same as sdk-go. Segments
  without a cycle, including two segments that share a third, are unchanged.

## 1.5.0 - 2026-09-25

Minor release: telemetry transport policy (qfg-y8je.7, epic qfg-y8je). Additive
and backward-compatible: no wire change, no removed API, no new dependencies.

- **Failed telemetry is kept and resent instead of retried in place.** Before,
  a failed POST was retried 3 times with 1s/2s sleeps on the reporter thread,
  4xx included, and the window was then dropped with a WARNING. Now a batch that
  fails with a timeout, network error, 408, 429 or 5xx is kept byte-for-byte and
  resent unchanged on a later tick (never merged with newer data, so the server
  dedups a resend of a batch that did land). Resends happen no sooner than 30s
  after a failure and honor `Retry-After` up to 10 min. The retained queue is
  capped at 5 batches / 2MB / 5 min (oldest dropped; a batch larger than the
  byte cap is never kept). At most one POST is in flight.
- **401/403/404 disable telemetry for the process** with one ERROR (wrong SDK
  key or `telemetry_url`); any other 4xx drops that batch with one ERROR and
  telemetry continues.
- **Timeouts:** 5s connect/TLS (`telemetry_connect_timeout_ms`), 15s per read
  (`telemetry_timeout_ms`; was 10s).
- **Logging:** a failed POST logs at DEBUG; one WARNING when data is actually
  dropped (then a summary at most every 10 min); one INFO on recovery. Before,
  every dropped window logged a WARNING.
- **Flush interval 30s -> 60s** (`telemetry_flush_interval_ms`). Telemetry
  reaches the dashboard up to a minute after an evaluation instead of 30s.
  `flush()` still sends immediately when healthy; after a failure it respects
  the 30s floor and `Retry-After`.
- **`close()`** sends the live window once with a 5s deadline and no longer
  retries; it never blocks longer than that.
- **New: final flush at interpreter exit.** A client that is never closed now
  sends its live window from an `atexit` hook (all clients in parallel, 5s at
  most in total). Before, that window was lost. A hung telemetry endpoint can
  delay interpreter exit by up to 5s. A forked child never re-sends its
  parent's window.
- **Memory caps:** context-shape fields are now capped (10,000 per window; they
  were unbounded), and the example-context rate-limit map at 100,000 entries.
  Evaluation summaries and example contexts keep their 10,000 caps; keys
  already recorded keep counting at the cap.
- **New options** on `Quonfig(...)`: `telemetry_flush_interval_ms`,
  `telemetry_timeout_ms`, `telemetry_connect_timeout_ms`,
  `telemetry_max_retained_batches`, `telemetry_max_retained_bytes`,
  `telemetry_max_retained_age_ms`, `telemetry_max_evaluation_summaries`,
  `telemetry_max_context_shape_fields`, `telemetry_max_example_contexts`.
  `None` or a non-positive value means the default.
- `quonfig.telemetry.TelemetryReporter` gains `tick()`, `close()`,
  `debug_state()` and the keyword options above; `stop()` is a deprecated alias
  of `close()`, and `interval` (seconds) is read as the flush interval when
  `flush_interval_ms` is not given.
- `context_upload_mode` default is unchanged (`"periodic_example"`).

## 1.4.1 - 2026-09-11

Patch release. Four fixes, all backward-compatible: no new dependencies, no
API changes, nothing for callers to wire up.

- **Fix: telemetry now carries a real `instanceHash`** (qfg-58bo). The SDK
  never generated one, so every payload went out with `instanceHash: ""`.
  app-quonfig's SDK last-seen / Debugger view groups by
  `(sdk_key_id, sdk_instance_hash)`, so every Python process sharing an SDK key
  collapsed into a **single Debugger row** — a service running 8 Gunicorn
  workers showed one, where sdk-node and sdk-ruby show one per process. Each
  client now mints a UUID, so a Gunicorn (or Celery, or uWSGI) cluster shows
  one Debugger row per worker. The hash is minted when the telemetry reporter
  is built, which means a forked child re-initializing under the 1.4.0 lazy
  rebuild gets its **own** hash rather than reporting under its parent's.
- **Fix: `guardRejected` no longer counts same-generation re-delivery**
  (qfg-rr5b). This is a deliberate narrowing of what the counter means. Only a
  **strictly older** payload — a leg that tried to move the client backwards,
  which is what the `sdk_failover` signal is for — is now counted. An
  **equal-generation** re-delivery is a silent no-op: still dropped by the
  reject-older guard, still advancing the liveness stamp exactly where it did
  before, but no longer counted. Two normal server behaviors produce those
  re-deliveries — the SSE stream resends the current envelope on every connect,
  and a config poll at the same generation returns a full 200 whenever the
  per-leg ETag slot is empty (fresh transport, reconnect, new process) — so a
  healthy steady-state client reported `guardRejected` climbing from init
  onward. Nothing on the wire changed; the field simply became accurate.
  This is the Python half of a change being applied across all six backend
  SDKs (sdk-ruby ships it in 1.4.1; Go, Java, .NET and Node follow in their
  next releases), so counts may differ across languages until then.
- **Fix: `close()` no longer swallows an init timeout on a live client**
  (qfg-b8kw). 1.4.0 made `close()` latch initialization so a forked child
  closed before its first use answers defaults instantly. That ran on every
  `close()`, so on a **never-forked** client with `on_init_failure="raise"`
  whose initial fetch was still in flight, a getter parked on another thread
  unblocked and returned its default instead of waiting out `init_timeout_ms`
  and raising `QuonfigInitTimeoutError`. The latch is now scoped to the
  forked-child path: a child closed before its first use still answers
  defaults instantly; a child closed while its first-use rebuild is in flight
  now behaves like a fresh client (waits out `init_timeout_ms`, then honors
  `on_init_failure`).
- **Docs: macOS `data_dir_auto_reload` caveat** (qfg-uszg). On macOS the
  FSEvents-backed watcher (watchfiles) can report a datadir change after
  several seconds, and in some sandboxed processes not at all. Forced polling
  is not a workaround — it drops changes. Production Linux (inotify) is
  unaffected. Documented in the README's auto-reload behavior contract.

## 1.4.0 - 2026-09-11

Fork safety (qfg-lv4n.2, epic qfg-lv4n). Additive and backward-compatible; no
new dependencies, no API changes, nothing for callers to wire up.

- **Fix: the SDK now survives `os.fork()`.** Before this release a forked child
  inherited SSE, poll, telemetry and datadir-watcher threads that did not exist
  in it: the child stopped receiving config updates entirely and served
  whatever snapshot it was forked with, while `connection_state()` kept
  answering `connected` from state that belonged to the parent. This affected
  Gunicorn `--preload`, Celery's default `prefork` pool, uWSGI without
  `--lazy-apps`, and `multiprocessing` / `ProcessPoolExecutor` with the `fork`
  start method. Importing `quonfig` now installs a child-only
  `os.register_at_fork` handler. See the new "Forking servers" section in the
  README.
- **After a fork, the child re-initializes on its first use of the client,
  exactly like a newly constructed client: it fetches its own config and starts
  its own threads. It does not evaluate from the parent's snapshot.** This is
  Reforge sdk-python's design (`_reset_singleton_after_fork`, #26), where the
  hook only drops the singleton and the next `get_sdk()` builds a fresh SDK.
  The first *evaluation* in a forked child therefore pays one config fetch,
  blocking under the usual `init_timeout_ms` / `on_init_failure` rules. Content
  readers are what trigger it: `get_*`, `is_feature_enabled`, the `*_details`
  getters, `should_log`, `with_context`, `keys()`, `raw_config()`, `refresh()`,
  `update_if_staler_than()` and `flush()`.
- **The at-fork handler does no network I/O, starts no threads and takes no
  inherited lock.** At-fork handlers run on *every* fork in the process,
  including `multiprocessing` workers that never touch the SDK and the pre-exec
  child of any `subprocess` spawn that passes `preexec_fn`. A child that never
  uses the SDK now costs nothing: a `Pool(8)` of non-SDK workers adds zero
  config fetches and zero streams, where an eager rebuild added eight of each.
- **The parent process is never touched**, before or after the fork. A process
  that forks and then keeps evaluating — a Celery worker that forks inside a
  task, a master that also serves — is unaffected.
- In the child, every inherited thread, transport, SSE client, poller,
  telemetry reporter and datadir watcher is **dropped, never joined or
  closed**: those threads do not exist in the child, and the sockets still
  belong to the parent. Every lock and event the client owns is **replaced** —
  one held by a non-forking thread at fork time can never be released in the
  child.
- **`connection_state()` no longer lies in a child.** It reports
  `initializing` until the child's own first refresh succeeds.
- **Diagnostics never trigger the post-fork rebuild.** `connection_state()`,
  `ready()`, `held_generation()`, `last_successful_refresh()`,
  `resolved_from()`, `config_install_count()`, `fallback_poller_active()` and
  `sse_failed_over_to_secondary()` are diagnostic-only: in a child that has not
  read any content yet they answer the pre-start state (`initializing`,
  `False`, `0`, `None`) without starting a thread or making a request. A
  liveness probe or a metrics scrape in a forked worker cannot stand the client
  up behind you. Matches sdk-ruby.
- **`keys()` and `raw_config()` wait for the child's own fetch** rather than
  answering from the empty pre-fetch store.
- **Telemetry is no longer duplicated across a fork.** The child starts with
  empty collectors; the parent delivers the window it recorded.
- **No phantom `guardRejected` from forked workers.** Because the child starts
  from an empty store at generation zero, its first fetch is accepted by the
  reject-older guard and stamps `resolved_from()`, instead of being counted as
  a rejection against the failover signal.
- A client closed before the fork stays closed in the child; `close()` in a
  child before its first use returns instantly and later getters answer with
  their defaults rather than blocking `init_timeout_ms`. `close()` also
  serializes against a first-use rebuild, so a rebuild racing a close cannot
  leave a live telemetry thread on a closed client.
- A client constructed but never `init()`ed is not started behind the caller's
  back — but calling `init()` on it **in the child** now works, so the
  construct-in-master / `init()`-in-`post_fork` shape stands up a full client
  instead of latching an empty store.
- **Re-forking before first use is safe.** A child that forks again before
  touching the SDK hands the pending rebuild down to the grandchild, which
  rebuilds on its own first use.
- `spawn` start methods and platforms without `os.fork` are unaffected.
  `forkserver` children are forks of the forkserver process, so the handler
  runs there — a no-op unless a preloaded module built a client. Python 3.14
  makes `forkserver` the default on Linux.
- Platform notes now in the README: under **gevent** a monkey-patched parent's
  SSE greenlet keeps running in the child on the shared socket and the parent
  silently loses events, so build the client after the fork (`post_fork` /
  worker init) or skip `--preload`; **uWSGI** needs `--enable-threads` for any
  of the SDK's background threads to run; on **macOS** a forked child that
  calls the SDK can be killed by the platform (`_scproxy` via libobjc, and
  `SIGSEGV` on the first request whenever the parent held a live HTTPS
  connection at fork time — a plain `requests.get()` reproduces both with
  Quonfig absent), and `NO_PROXY` is not a reliable workaround, so build the
  client after the fork on macOS; with `data_dir_auto_reload=True` a forked
  child aborts on macOS when its watcher starts (`watchfiles` reaches FSEvents
  through the same runtime). Linux is unaffected, and the automatic rebuild is
  verified there against a live api-delivery in the default SSE mode.
- `tests/unit/test_forking.py` covers the default SSE mode: a forked child
  rebuilds on exactly one new stream of its own, a publish after the fork
  reaches both parent and child, and the parent's stream object and thread
  survive the fork untouched.
- `quonfig.datadir_watcher` imports `platform` at module scope. `watchfiles`
  imports it inside `watch()`, i.e. on the watcher thread, and a fork during
  that import left the child with a partially initialized module and no
  watcher at all.

## 1.3.0 - 2026-08-25

Lambda-friendly client options (qfg-0xj3). All three are additive and
backward-compatible; defaults are unchanged.

- **Feat: `enable_sse` constructor option (default `True`).** Pass
  `enable_sse=False` on hosts where a long-lived stream is useless or harmful
  (serverless / Lambda, short-lived batch jobs). With the fallback poller
  enabled, HTTP polling becomes the primary update channel and engages
  immediately; with both disabled, the client fetches once at init and only
  updates via `refresh()` / `update_if_staler_than()`. The chosen update
  channel is logged once at init. `connection_state()` derives from the
  liveness stamp in SSE-off mode (poll-as-primary reports `connected`, not
  `falling_back`). Mirrors sdk-node's `enableSSE`.
- **Feat: `update_if_staler_than(max_age_ms)` — non-blocking
  stale-while-revalidate refresh.** Returns `False` with zero work when the
  held config is fresher than `max_age_ms`; when stale, fires one hedged
  refresh cycle on a background daemon thread and returns `True` immediately —
  the request path never waits on the network. Staleness-triggered refreshes
  are coalesced (at most one in flight), so calling this per-request against a
  slow or down upstream cannot stack threads. A thread frozen mid-fetch by a
  serverless host completes on the next thaw; the reject-older guard makes
  late installs safe.
- **Feat: public `flush()`.** Synchronously drains and delivers all pending
  telemetry (eval summaries, context shapes, example contexts, failover
  counters). For serverless handlers: the periodic background timer does not
  fire while the execution environment is frozen, so call `flush()` before
  returning a response to deliver telemetry recorded during the request. No-op
  when telemetry is disabled; never raises. Concurrent `flush()` and
  timer-loop flushes are serialized so drained events are never sent twice,
  and a POST that exhausts its retries now logs the dropped window instead of
  failing silently.

No new dependencies.

## 1.2.1 - 2026-08-11

- **Fix: telemetry is no longer submitted without an SDK key (qfg-j001).** The
  `TelemetryReporter` was constructed whenever any collector was enabled,
  regardless of whether an SDK key was configured. On the open-source /
  no-account path — a datadir-only client, which needs no key — every
  `close()` (and every flush interval) POSTed to the telemetry endpoint with
  `Authorization: Basic base64("1:")`, an unauthenticated request the backend
  rejects and the reporter then retries with backoff. The reporter is now gated
  on SDK-key presence rather than on the mode, matching sdk-node. A datadir
  client **with** a key still emits exactly as before (the dogfood path used by
  app-quonfig and api-telemetry is unaffected), and telemetry from any keyed
  client is unchanged. No new dependencies.

## 1.2.0 - 2026-07-08

- **Fix: `last_successful_refresh()` now tracks liveness, not just installs
  (qfg-41nh.11).** The stamp is a liveness signal — the last moment the SDK
  confirmed its config source reachable and its held config current — but it
  previously advanced only on an envelope install. A healthy long-lived client
  parked on 304s (or same-generation payloads) under-reported liveness: the
  stamp froze even though every fetch succeeded. It now also advances on an HTTP
  config fetch that completed successfully WITHOUT installing (a 304 Not
  Modified, or a 200 the reject-older guard dropped as equal-or-older) and on a
  received-and-processed SSE message that was a guard no-op. Transport errors
  still never advance it. Diagnostic-only accessor; no behavior change to config
  resolution and no new dependencies. Mirrors sdk-go.
- **Feat: warn when an explicit `api_urls` disables failover (qfg-41nh.26).**
  The default (and every `QUONFIG_DOMAIN`-derived) `api_urls` list carries a
  primary and a secondary leg, and the SDK hedges/fails over between them. An
  explicit `api_urls=` with a single entry silently dropped the secondary; the
  SDK now logs a one-line `WARNING` at init pointing the caller at the fix (pass
  both a primary and a secondary URL). Behavior is otherwise unchanged; no new
  dependencies. A new README "Failover & `QUONFIG_DOMAIN`" section documents the
  URL derivation and the failover model. Mirrors sdk-go.
- **Feat: the SDK now emits failover telemetry (qfg-41nh.18).** A new
  `failover` telemetry event carries the operational counters for the
  secondary-delivery hardening: `hedgeFired` (config-fetch cycles where the
  parallel hedge fired its secondary leg), `guardRejected` (installs dropped by
  the reject-older ordering guard, on both the HTTP config-fetch path and the
  SSE message path), and `resolvedFromPrimary` / `resolvedFromSecondary` (which
  upstream leg served each successful HTTP install; SSE/datadir installs are not
  counted). The event carries no user data, rides any enabled telemetry stream
  (so a full telemetry opt-out still suppresses it), and is emitted only when at
  least one counter is non-zero in the flush window — a healthy steady-state
  client emits nothing. Wire keys are camelCase, matching sdk-go and the
  api-telemetry schema. Mirrors sdk-go's `FailoverAggregator`.

## 1.1.1 - 2026-07-03

- **Fix: per-leg config-fetch aborts are now true wall-clock deadlines
  (qfg-41nh.10).** Previously the per-leg "hard abort" was a scalar `requests`
  timeout, which only bounds connect + between-bytes gaps — a slow-drip
  upstream (one byte before every timeout tick, body never finishing) reset
  the read timer forever, wedging the hedge's result drain and with it the
  fallback-poll loop, exactly when SSE was already down (both refresh layers
  dead, zero signal). Every leg — hedged and sequential — now drains the
  response body under an explicit monotonic deadline sized from its per-URL
  budget, and the hedge drain additionally bounds its queue reads as a
  backstop, abandoning (with a warning) any leg that outlives its deadline.
  A leg's ETag is now recorded only after its body fully arrives and decodes,
  so an aborted read can no longer make the next conditional request 304
  against a payload that was never installed.
- **Fix: the fallback poller now fetches immediately on engage
  (qfg-41nh.10).** The poller only engages when SSE is already unavailable, so
  the held config is already suspect — waiting a full interval before the
  first fetch put first-data-after-SSE-loss at grace + interval (~180s with
  defaults) vs ~120s in sdk-go, which fetches on engage. The first fetch now
  fires immediately; the interval cadence follows. An engage right after init
  is harmless (per-leg ETags turn the redundant fetch into a 304).
- **Fix: `resolved_from()` is now stamped under the store lock, atomically
  with the accepted install (qfg-41nh.10).** The docstring already promised
  this; the stamp actually happened after the lock was released, so a reader
  could observe a new generation paired with a stale resolved-from index.
  `ConfigStore.update` gained an optional `on_installed` callback that runs
  under the lock only on accepted installs (additive, backward-compatible).

## 1.1.0 - 2026-07-01

- **Feat: the HTTP config-fetch is now a parallel-failover hedge (qfg-7h5d.1.14).**
  On init/refresh, the SDK fires the **primary** URL first. If it answers within
  the hedge delay (~2s) it wins and the **secondary is never contacted** (cold
  standby — a healthy system adds zero secondary load). Only if the primary is
  slow past the hedge delay **or** errors fast does the SDK *also* fire the
  secondary **in parallel** — it does not cancel the primary and does not wait
  for one-or-the-other. Each arriving leg is installed through the existing
  reject-older guard, so watermark-max falls out: a higher generation wins, a
  late older payload never regresses an established client, and a late newer
  payload heals forward. `ready()` latches on the first successful install;
  heal-forward happens after. Each leg uses its own ETag slot.
- **Feat: two additive options — `hedge_delay_ms` (default `2000`) and
  `config_fetch_hedge_abort_ms` (default `6000`).** `hedge_delay_ms` is how long
  to wait for the primary before also firing the secondary in parallel.
  `config_fetch_hedge_abort_ms` is the per-leg hard-abort deadline on the hedged
  path; it must exceed the longest healable primary latency (so a late-but-newer
  primary heals forward instead of aborting) and should be `< init_timeout_ms`
  (so the init-path heal leg is not clipped) — the client logs a warning at
  construction when `init_timeout_ms <= config_fetch_hedge_abort_ms`. The
  existing `config_fetch_timeout_ms` is unchanged (it still governs the
  sequential `fetch` path).
- **Behavioral notes (backward-compatible, minor bump).** These follow from the
  hedge and are intentional:
  - `resolved_from()` may now return `"primary"` in a fast-both topology where
    1.0.0 returned `"secondary"` (1.0.0 reached the secondary on the sequential
    failover path; the hedge keeps a fast primary on `"primary"`).
  - An extra post-`ready()` `on_config_update` callback may fire on heal-forward
    (a late-but-newer leg installs after readiness has already latched).
  - ETags are now tracked **per leg** (per base URL) rather than as a single
    shared value, so a 304 from one leg can no longer mask the other.
- **Install-guard carve-out for unversioned snapshots.** A delivery payload
  whose `generation` is absent or `<= 0` (e.g. from a server that predates the
  generation watermark) is installed by an established client rather than
  rejected as older. Defensive back-compat guard — with servers that emit true
  generations it never triggers.

## 1.0.0 - 2026-06-06

- **Stable 1.0.0 release.** The Quonfig Python SDK is now declared stable. No API or
  behavior changes from 0.0.21 — this is a coordinated 1.0.0 version stamp across
  the entire Quonfig SDK family.

## 0.0.21 - 2026-06-02

- **Dev-context injection is now default-on (qfg-bw7g.4).** `enable_quonfig_user_context` is now `Optional[bool]` (`None` = unset). When left unset it defaults to **on**, gated solely by the presence of the qfg-login tokens file; the loader no-ops without it, so this stays inert in production. Precedence: explicit `enable_quonfig_user_context` ?? `QUONFIG_DEV_CONTEXT` env (`true`/`false`) ?? `True`. Pass `enable_quonfig_user_context=False` or set `QUONFIG_DEV_CONTEXT=false` to opt out.

## 0.0.20 - 2026-05-30

- **Fix: auto-load the SDK key from `QUONFIG_BACKEND_SDK_KEY`, not `QUONFIG_SDK_KEY` (qfg-ujcq).** A bare `Quonfig()` (no `sdk_key=`) now reads the SDK key from `QUONFIG_BACKEND_SDK_KEY` — the same env var every other Quonfig SDK (go/node/ruby/java) and the `qfg run` CLI auto-load, and the var the Python docs already documented. Previously the SDK read `QUONFIG_SDK_KEY`, a python-only outlier, so `export QUONFIG_BACKEND_SDK_KEY=...` followed by `Quonfig()` silently resolved no key. Clean switch with no fallback (alpha-phase, no backward compatibility); the legacy var was never documented.

## 0.0.19 - 2026-05-29

- **Fix: per-environment overrides now apply in HTTP+SSE delivery mode; `meta.environment` is authoritative (qfg-xpln.3).** The evaluator now derives its target environment from the `meta.environment` field on the delivered config envelope rather than from any client-side setting, so per-environment rule overrides resolve correctly when the SDK runs in delivery (HTTP+SSE) mode. Previously a config's environment-specific rules could be skipped because the evaluator lacked the authoritative environment that api-delivery had already resolved.
- **Fix: explicit environment pin is datadir-only and is ignored (with a WARN) in delivery mode (qfg-pinh).** An explicit environment pin — `environment=` constructor kwarg or the `QUONFIG_ENVIRONMENT` env var — now applies only in datadir mode. In delivery mode the pin is ignored because `meta.environment` from the delivered envelope is authoritative; the SDK logs a `WARNING` when a pin is supplied in delivery mode so the misconfiguration is visible rather than silently honored.

## 0.0.18 - 2026-05-28

- **Feat: collapse `init_timeout` + `initialization_timeout_sec` into canonical `init_timeout_ms` (qfg-o8zr).** sdk-1.0 unification, Section 1. The SDK previously accepted two seconds-based init-timeout kwargs (`init_timeout: float` and `initialization_timeout_sec: float`, the latter winning); only sdk-ruby (also renamed in qfg-39za) and sdk-python were on seconds while sdk-node uses `initTimeout` (ms) and sdk-javascript uses `timeout` (ms). New canonical kwarg `init_timeout_ms: int = 10_000` (milliseconds) aligns all SDKs. The legacy `init_timeout` and `initialization_timeout_sec` kwargs are kept as deprecated aliases for one minor cycle — each emits a `DeprecationWarning` and is forwarded as `value * 1000` into `_init_timeout_ms`. The canonical kwarg wins when more than one is passed.

## 0.0.17 - 2026-05-21

- **Fix: datadir loader coerces `int`/`double` values to numbers at load time (qfg-38sf.8).** Quonfig config files store `int` and `double` value fields as JSON strings on disk (`{"type": "int", "value": "123"}`). The datadir loader previously passed these through verbatim, leaving the loaded envelope's `Value.value` as a string until downstream unwrap coercion ran. `load_datadir` now runs a recursive `coerce_numeric_values` walk over each parsed config dict before building the `ConfigResponse`, so the loaded envelope always carries real numbers — matching api-delivery and sdk-go. The walk covers default/environment rules, criteria `valueToMatch`, weighted-value arms, and variants uniformly; an unparseable numeric string is left as-is (passthrough, never raises).
- **Feat: new public `raw_config(key)` accessor on `Quonfig` (qfg-bwwj).** Returns the raw loaded `ConfigResponse` envelope for a key (pre-evaluation, pre-unwrap), or `None` if no such config is loaded. Mirrors sdk-node's `rawConfig` — intended for advanced usage and tooling that needs the on-the-wire config shape rather than a resolved value.
- **Chore: pin `integration-test-data` to `v2026.05.20` in CI and guard against stale generated tests (#22).**
- **Chore: dependency bumps.** Runtime: `requests` 2.34.1 → 2.34.2 (#19). Dev tooling: `pytest` 8.4.2 → 9.0.3 (#17, major), `mypy` 1.20.2 → 2.1.0 (#20, major). CI actions: `actions/upload-artifact` 4.6.2 → 7.0.1 (#13), `jdx/mise-action` 2.3.1 → 4.0.1 (#14), `pypa/gh-action-pypi-publish` 1.9.0 → 1.14.0 (#15), `actions/setup-go` 5.6.0 → 6.4.0 (#16).

## 0.0.16 - 2026-05-19

- **Feat: opt-in `data_dir_auto_reload` for datadir mode (qfg-mol-3gy).** Two new constructor kwargs — `data_dir_auto_reload` (default `False`) and `data_dir_auto_reload_debounce_ms` (default `200`). When enabled in datadir mode, the SDK watches the resolved datadir via [`watchfiles`](https://github.com/samuelcolvin/watchfiles) (Rust-backed `notify` wrapper) and re-runs `load_datadir` on each debounced burst, parse-then-swapping the envelope through the existing `_store.update` path and firing the existing `on_config_update` callback. Mirrors sdk-node's `dataDirAutoReload`. Behaviour contract: parse-then-swap (a mid-write JSON garble logs and is dropped — the previous envelope keeps serving and `on_config_update` does **not** fire on parse failure); graceful degrade on read-only / immutable filesystems (registration failures log a warning and continue without watching — `init()` does not raise); symlinked datadirs resolve to the real path at start time; `client.close()` signals the watcher's stop event and joins the daemon thread (≤2s). Adds `watchfiles>=0.21,<2.0` as a runtime dep.

## 0.0.15 - 2026-05-14

- **Fix: no more silent SSE reconnect on a clean `sseclient` EOF (qfg-47c2.31).** When the SSE stream closed cleanly (server-side EOF rather than a network error), the client treated it as a normal end-of-iteration and silently stopped receiving updates without re-establishing the stream or engaging the fallback poller. The stream now distinguishes a clean EOF from an intentional shutdown and reconnects, so a server-initiated stream close no longer leaves the SDK serving stale config indefinitely.
- **Feat: dev-context injection from `~/.quonfig/tokens.json` (qfg-jopa).** In local development the SDK now reads a developer context from `~/.quonfig/tokens.json` if present and merges it into evaluation context, so engineers can target themselves without wiring context through application code. No effect when the file is absent (i.e. in CI and production).
- **Breaking (build/runtime): minimum Python is now 3.10; `urllib3` bumped to 2.7.0 and `requests` to 2.34.1 (qfg-or1x).** Python 3.9 is dropped from the support matrix. This is a packaging-level change only — no SDK public API changed — but installs on Python 3.9 will no longer resolve. The `urllib3`/`requests` bumps clear CVE-2026-44431 / CVE-2026-44432, which were previously suppressed because the fixed `urllib3` requires Python ≥ 3.10.
- **Chore: cross-SDK chaos harness wired as a release gate.** The chaos harness (`scripts/run-chaos.sh`) now runs in CI: a smoke subset on every push and PR, and the full suite as a publish gate in `release.yaml`. It is skipped on Dependabot PRs, which run with a restricted token context that cannot check out the private `api-delivery` repo the harness boots against.
- **Chore: dependency bumps.** Runtime: `mmh3` 4.x → 5.2.1, `isodate` 0.6.1 → 0.7.2. Dev tooling: `ruff` 0.4 → 0.15 (formatter style rules updated; source reformatted accordingly), `pytest-cov` 5 → 7, `responses` 0.25 → 0.26. CI actions: `actions/checkout`, `actions/setup-python`, and `pypa/gh-action-pypi-publish` bumped to current major versions.

## 0.0.14 - 2026-05-11

- **Feat: `last_successful_refresh()` and `connection_state()` health primitives (qfg-47c2.15).** Two new diagnostic getters on `Quonfig`: `last_successful_refresh()` returns the wall-clock time of the most recent installed envelope (or `None` before the first install); `connection_state()` returns one of `connected` / `disconnected` / `falling_back` / `initializing`. Stamped on every install path (datadir, initial fetch, SSE event, fallback poll). No `healthy()` boolean is exposed — per the SDK hardening plan, customers will wire a binary into k8s liveness probes and amplify transient blips into restart cascades; the README documents this explicitly.
- **Feat: Layer 2 fallback HTTP polling, SSE-failure-only (qfg-47c2.8).** Replaces the previous always-on parallel poll (which doubled bandwidth and had no reconcile logic) with an on-failure-only fallback. New options: `fallback_poll_enabled` (default `True`) and `fallback_poll_interval_ms` (default 60000). The fallback poller engages when SSE fails to make its initial connection OR when SSE has been disconnected for at least 2× the poll interval (default 120s) after a successful connect; it disengages immediately on SSE recovery. Behaviour now matches sdk-node, sdk-go, and sdk-ruby — verified by the cross-SDK chaos harness (scenarios 01–06, 09, 10 pass; 07/08 are toxiproxy harness limitations; 11 is a 30-min steady-state run not invoked by default). **Behaviour change (alpha, no semver hold):** in-process bandwidth drops to one HTTP fetch per minute *only when SSE is unavailable*, rather than one per minute on top of SSE — applications that depended on the parallel reconcile path should rely on SSE for live updates.
- **Feat: `on_config_update` and `on_sse_connection_state_change` callbacks.** Two new constructor options matching sdk-go (`WithOnConfigUpdate` / `WithSSEStateCallback`) and sdk-node (`onConfigUpdate` / `onSSEConnectionStateChange`). `on_config_update` fires after each successful config install (initial fetch, datadir load, SSE event, fallback poll). `on_sse_connection_state_change` fires on every SSE state edge (`connecting` / `connected` / `error` / `disconnected`). Caller exceptions are caught by the SDK supervisor and logged at `error` level (chaos scenario 10 contract).
- **Chore: chaos harness wired in.** New `chaos/test_chaos.py` runner + `scripts/run-chaos.sh` launcher mirror sdk-node's. Excluded from default `pytest` collection via `testpaths = ["tests"]` in `pyproject.toml`; run with `./scripts/run-chaos.sh` (boots toxiproxy + api-delivery first).

## 0.0.13 - 2026-05-10

- **Feat: expose `variant` and `flag_metadata` on `EvaluationDetails` (qfg-9dbl).** OpenFeature-style evaluation details now surface the resolved variant name and any flag-level metadata, matching the sdk-node and sdk-ruby surfaces so OpenFeature provider code can read them without re-resolving the flag.
- **Feat: `IS_PRESENT` and `IS_NOT_PRESENT` targeting operators (qfg-7jnb.7).** Both take only `propertyName` (no `valueToMatch`). `IS_PRESENT` resolves the dotted path against the merged context and returns `True` iff the path resolves AND the value is not `None`. Type-agnostic — empty string `""`, `0`, and `False` all count as **present**; only `None` and missing keys (including missing nested paths) are absent. `IS_NOT_PRESENT` is the negation. Implemented in `Evaluator._criterion_matches` so the operator can see the dotted-path `found` flag, with `is not None` checks deliberately used instead of truthy-falsy `if not value:` (which would mis-classify `""`, `0`, and `False` as absent). Matches sdk-node, sdk-go, sdk-ruby wire behaviour. Closes the integration-test parity gap that left 7 pytest cases red since the operators landed in `integration-test-data`.
- **Chore: add ruff format CI gate.** CI now runs `ruff format --check` on every push so style drift can't sneak into a release. Part of the cross-repo formatter rollout (qfg-i5x5).
