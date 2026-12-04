import atexit
import os
from pathlib import Path
import shutil
import tempfile

# #188: one temp root for the whole suite, removed when the suite process exits. The tests call mkdtemp some 290 times
# and most never clean up; with the stop gate running the suite after every task the Air's $TMPDIR reached 1.14 M
# entries, slow enough that `ls` ran past two minutes (docs/POSTMORTEM-AIR-OVERLOAD-2026-12-02.md §4). Rather than
# chase every call site (and every future one), the default temp dir of this process AND of every child it starts
# (TMPDIR in the environment: the fake CLIs, the nested suites, python -c helpers) is a fresh directory under the
# machine's temp dir, and that one directory is deleted at exit, after failures too (atexit runs on sys.exit and on
# an uncaught exception; not on SIGKILL, which leaves the root for the next run's eye, never silently). This must
# come before the first mkdtemp below so the module-level fixtures land inside it as well.
#
# The root's name is short on purpose: a unix socket path is capped at 104 bytes on macOS (sun_path) and the host's
# $TMPDIR (/var/folders/xx/.../T) already costs about 50 of them, so the root adds one segment of prefix + mkdtemp's
# 8 characters + '/', 12 at most. HOST_TMP is kept as the OS gives it (not realpath'd: /private/var/... is longer).
HOST_TMP = tempfile.gettempdir()           # the machine's temp dir as the suite started (the only place the root may be)
SUITE_TMP_PREFIX = "cs-"
SUITE_TMP_ROOT = tempfile.mkdtemp(prefix=SUITE_TMP_PREFIX, dir=HOST_TMP)
tempfile.tempdir = SUITE_TMP_ROOT          # every mkdtemp / mkstemp / TemporaryDirectory / NamedTemporaryFile of this process
os.environ["TMPDIR"] = SUITE_TMP_ROOT      # ... and of every process it starts (Python's gettempdir reads TMPDIR first)
_SUITE_PID = os.getpid()


def remove_tmp_root(root: str, host_tmp: str = HOST_TMP) -> bool:
    """Delete `root`, but only a directory this suite could have created: a real directory (never a symlink, never
    followed) directly inside `host_tmp`, named with SUITE_TMP_PREFIX. Anything else is left alone and False returned;
    never raises (a cleanup must not turn a passed suite into a traceback). Nothing outside the root is ever touched."""
    try:
        parent = os.path.dirname(os.path.realpath(root))
        if os.path.realpath(host_tmp) != parent or os.path.dirname(root) != host_tmp:
            return False
        if not os.path.basename(root).startswith(SUITE_TMP_PREFIX):
            return False
        if os.path.islink(root) or not os.path.isdir(root):
            return False
        shutil.rmtree(root, ignore_errors=True)        # a file a straggling child holds open still goes with the directory
        return not os.path.lexists(root)
    except OSError:
        return False


def _cleanup_suite_tmp() -> None:
    # Only the process that made the root removes it: a forked child that exits through sys.exit runs these handlers
    # too, and must not pull the root from under the suite still running in its parent.
    if os.getpid() == _SUITE_PID:
        remove_tmp_root(SUITE_TMP_ROOT)


atexit.register(_cleanup_suite_tmp)
SUITE_TMP_CLEANUP_REGISTERED = True

# #88: isolate before importing any router module: core caches TABLES at import.
# paths.tables_dir documents CORTADOS_ROUTER_TABLES. Copy shipped data, excluding
# every local tables/ entry in .gitignore; never read accounts/addresses/keywords
# from this checkout. No git executable is needed (git archive works too).
_SUITE_CONFIG = Path(tempfile.mkdtemp(prefix="cortados-test-config-"))
_SOURCE_TABLES = Path(__file__).resolve().parents[1] / "tables"
_SUITE_TABLES = _SUITE_CONFIG / "tables"
shutil.copytree(_SOURCE_TABLES, _SUITE_TABLES, ignore=shutil.ignore_patterns(
    "accounts.json", "resources.json", "s1-endpoints.json", "sensitive-keywords.txt",
    "raw", "__pycache__", "*.pyc", "*.db", "*.safetensors", ".venv*",
))
os.environ["CORTADOS_ROUTER_TABLES"] = str(_SUITE_TABLES)

# Empty overrides preserve the absent/default behavior; an explicitly missing
# S1 endpoints/resources file would instead raise. New names shadow legacy aliases.
os.environ["CORTADOS_S1_ENDPOINTS"] = ""  # tables/s1-endpoints.json, now absent in the clean copy
os.environ["CORTADOS_S1_ENDPOINT"] = ""  # no host-selected entry in that map
os.environ["CORTADOS_S1_URL"] = ""  # no inherited remote scorer endpoint
os.environ["CORTADOS_LOCAL_RESOURCES_CONFIG"] = ""  # resources.json; no nodes or referenced gate tokens/keywords
os.environ["CORTADOS_ROUTING_TABLE"] = ""  # use the shipped routing-table.json, not an inherited override

# Each default below otherwise reads a private file outside CORTADOS_HOME.
# Missing paths are intentional: config-specific tests supply their own fixtures.
for _name, _file in {
    "CORTADOS_EXEC_HOSTS_FILE": "exec-hosts.json",  # ~/.config/cortados execution hosts
    "CORTADOS_PROVIDER_CLIENTS": "clients.json",  # ~/.config/cortados scoped client credentials
    "CORTADOS_BOT_TOKEN_FILE": "bot-gateway-token",  # inherited bot credential path
    "CORTADOS_PROVIDER_TOKEN_FILE": "provider-token",  # ~/.config/cortados provider credential
    "CORTADOS_PROVIDER_URL_FILE": "provider-url",  # ~/.config/cortados provider address
    "CORTADOS_CONNECTORS_MCP_CONFIG": "connectors.mcp.json",  # ~/.config/cortados connector definitions
    "CORTADOS_OFFICE_SALT_FILE": "office-salt",  # ~/.config/cortados private session hashing salt
    "CORTADOS_HEARTBEAT_CONFIG": "heartbeat.json",  # ~/.config/cortados heartbeat/token configuration
    "CORTADOS_LOCAL_GATE_TOKEN_FILE": "local-gate-token",  # ~/.config/cortados gate credential
}.items():
    os.environ[_name] = str(_SUITE_CONFIG / _file)

# local_backend.load treats an explicitly missing file as an error. A minimal
# Ollama fixture preserves the unconfigured backend instead of reading the owner's
# ~/.config/cortados/local-backend.json (the MLX example would change behavior).
(_SUITE_CONFIG / "local-backend.json").write_text('{"backend": "ollama"}\n')
os.environ["CORTADOS_LOCAL_BACKEND_CONFIG"] = str(_SUITE_CONFIG / "local-backend.json")

# #126 review round 6: every gate a test starts (a vllm-mlx text node) takes its epoch from a throwaway file, never the
# node's own ~/.config/cortados/local-gate-epoch (cortados_router/local_gate.py next_epoch).
os.environ["CORTADOS_LOCAL_GATE_EPOCH_FILE"] = os.path.join(tempfile.mkdtemp(prefix="cortados-test-epoch-"),
                                                            "local-gate-epoch")

# #114: no test reads the owner's API credit grants file or sees a real credit key. The config points at a throwaway
# path that does not exist (the lane is off unless a test writes its own), and any credit key in the environment the
# suite was started from is removed before a test runs.
os.environ["CORTADOS_API_CREDIT_CONFIG"] = os.path.join(tempfile.mkdtemp(prefix="cortados-test-api-credit-"),
                                                        "api-credit.json")
for _name in [n for n in os.environ if n.startswith("CORTADOS_ANTHROPIC_API_KEY")]:
    del os.environ[_name]

# Codex transcripts (cortados_router/provider/transcripts.py) are on by default in production and would be written
# under $CORTADOS_HOME, which defaults to the owner's real ~/.cortados. Off for the suite; tests/test_transcripts.py
# turns them on per test with a throwaway CORTADOS_HOME.
os.environ["CORTADOS_TRANSCRIPTS"] = "0"

# Nested child tasks (docs/NESTED-TASKS.md): a task's depth is read from the nearest child-task runner among the caller's
# process ancestors. When the suite itself runs inside a child task, that runner is the real one: only runners under the
# test's own tasks dir count here, and the child's own claim variables are removed, so an in-process start_task is a
# depth-0 start as it is on the owner's machine.
from cortados_router import child_tasks as _child_tasks  # noqa: E402

_child_tasks.ANCESTRY_SCOPE = "tasks_dir"
for _name in ("CORTADOS_TASK_ID", "CORTADOS_TASK_DEPTH", "CORTADOS_TASK_DELEGATE"):
    os.environ.pop(_name, None)

# Fix round 4 (review r4): child_tasks.tasks_dir() follows CORTADOS_TASKS_DIR (else ~/.config/cortados/tasks), NOT
# CORTADOS_HOME, so a test that set only CORTADOS_HOME once wrote a task dir into the owner's real tasks root. The suite
# gets its own throwaway tasks root, and a guard: any tasks dir under the real home's ~/.config or ~/.cortados (the
# real HOME as the suite started, before any test patches HOME) raises instead of being used. Tested in
# tests/test_child_tasks.py (TestTasksDirGuard).
REAL_HOME = os.path.realpath(os.path.expanduser("~"))
FORBIDDEN_ROOTS = tuple(os.path.join(REAL_HOME, x) for x in (".config", ".cortados"))
os.environ["CORTADOS_TASKS_DIR"] = tempfile.mkdtemp(prefix="cortados-test-tasks-")
_unguarded_tasks_dir = _child_tasks.tasks_dir


def _guarded_tasks_dir() -> str:
    d = _unguarded_tasks_dir()
    real = os.path.realpath(d)
    if any(real == r or real.startswith(r + os.sep) for r in FORBIDDEN_ROOTS):
        raise AssertionError(f"test isolation: tasks dir {d} is under the real home; set CORTADOS_TASKS_DIR to a "
                             "throwaway dir in the test")
    return d


_child_tasks.tasks_dir = _guarded_tasks_dir

# #76: the connector broker's audit state. paths.py refuses its production paths whenever unittest is loaded; the suite's
# default is this throwaway pair (tests/test_connector_broker_audit.py PathsGuard).
from cortados_router.broker import paths as _broker_paths  # noqa: E402

_broker_paths.OVERRIDE = (os.path.join(tempfile.mkdtemp(prefix="cortados-test-broker-root-"), "db"),
                          tempfile.mkdtemp(prefix="cortados-test-broker-state-"))

# #171: no test opens a vendor CLI. scarcity.current() starts a background `/usage` probe of claude / codex /
# cursor-agent / agy (the owner's REAL subscriptions) whenever the reading on disk is "due", and a throwaway
# CORTADOS_HOME is always due; core.resolve reads it on every scored decision (core._pool_size, _expected_loss_pct,
# headroom_pct_for), so tests/test_router.py and tests/test_provider_routing.py opened the real CLIs unless the shell
# happened to set the switch. Set, not setdefault: the environment the suite was started from cannot turn it back on.
# Tests that need the refresh scheduled (tests/test_local_resources.py, tests/test_resources.py, tests/test_usage.py)
# patch it "on" per test with scarcity.sample replaced. Guard test: tests/test_scarcity_guard.py.
os.environ["CORTADOS_SCARCITY_REFRESH"] = "off"

# Belt and braces for the same rule: even a test that turns the refresh on, or calls a sampler directly, must not reach
# a vendor CLI. Replacing an attribute of `cortados_router.scarcity` is NOT enough: core loads scarcity.py by file path
# as a second module object (core._scarcity_module, name cortados_router_scarcity), tests/test_router.py loads core
# itself by file path (a third copy), and each copy has its own tui_capture / SAMPLERS. What every copy shares is the
# `pty` module: scarcity.tui_capture's `pty.fork()` is the one PTY spawn of all four vendor probes (claude, codex,
# cursor-agent, agy; agy's `prepare` only resolves the binary and env, the spawn is the same fork), so the guard lives
# there. It lets through only what the suite made itself: a CLI under the temp dir (the fake agy / codex scripts of
# tests/test_agy_lane.py, tests/test_router_usage_capture.py) or the Python interpreter; a bare `claude`, `cursor-agent`,
# a codex inside an app bundle or any binary outside the temp dir raises AssertionError naming this rule, and the argv
# is recorded in VENDOR_SPAWN_REFUSED for the guard test. A pty.fork from anywhere but tui_capture is refused too (no
# other PTY spawn exists in the package; a new one must declare itself). Not covered on purpose: agy_isolation.run_models
# (`agy models`, subprocess.run) is reached only by bin/refresh-inventory.sh and by tests running fakes, never by a
# refresh. The managed local telemetry refresh (scarcity._sample_local_managed, no vendor CLI) is untouched.
import pty as _pty  # noqa: E402
import sys as _sys  # noqa: E402

_real_pty_fork = _pty.fork
VENDOR_SPAWN_REFUSED = []     # argv[0] of every refused spawn, in order
_FAKE_CLI_ROOTS = tuple(os.path.realpath(p) for p in (SUITE_TMP_ROOT, HOST_TMP, "/tmp"))   # #188: the suite root first


def _is_test_fake(argv0) -> bool:
    """Only the suite's own fakes run: the interpreter, or an absolute path under the temp dir."""
    argv0 = str(argv0)
    if argv0 == _sys.executable:
        return True
    if not os.path.isabs(argv0):
        return False
    real = os.path.realpath(argv0)
    return any(real.startswith(root + os.sep) for root in _FAKE_CLI_ROOTS)


def _guarded_pty_fork():
    caller = _sys._getframe(1)
    argv = caller.f_locals.get("argv") if caller.f_code.co_name == "tui_capture" else None
    argv0 = str(argv[0]) if isinstance(argv, (list, tuple)) and argv else f"<pty.fork from {caller.f_code.co_name}>"
    if not _is_test_fake(argv0):
        VENDOR_SPAWN_REFUSED.append(argv0)
        raise AssertionError(f"test isolation: pty.fork would open {argv0!r}; a vendor CLI's /usage probe reads the "
                             "owner's real subscription (#171). Tests run fake CLIs under the temp dir only; a usage "
                             "refresh in a test must replace scarcity.sample (CORTADOS_SCARCITY_REFRESH is off suite-wide).")
    return _real_pty_fork()


_pty.fork = _guarded_pty_fork

# The stateless vendor lanes' switches (cortados_router/provider/vendor_lanes_config.py) default to the owner's real
# ~/.config/cortados/vendor-lanes.json; with the cursor lane switched on there, five tests of
# tests/test_provider_routing.py failed on the Air (seen while fixing #171). The suite reads a throwaway path that does
# not exist (every lane off, "config-missing"); tests/test_vendor_lanes_routing.py points it at its own file per test.
os.environ["CORTADOS_VENDOR_LANES_CONFIG"] = os.path.join(tempfile.mkdtemp(prefix="cortados-test-vendor-lanes-"),
                                                          "vendor-lanes.json")

# Container PRD stage 2a: no test runs a real `docker`. Every docker call goes through cortados_router/isolation.py,
# whose docker_bin() takes CORTADOS_DOCKER_BIN first and, while unittest is loaded, refuses an unset value or a binary
# outside tests/fixtures and the temp dir (AssertionError naming "test isolation"). Set, not setdefault: the
# environment the suite was started from cannot point it at a real docker. Guard test: tests/test_isolation.py
# (DockerBinTests).
os.environ["CORTADOS_DOCKER_BIN"] = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "fake-docker")
