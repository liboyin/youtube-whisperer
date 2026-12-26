# Writing tests

[WORKFLOW.md](../WORKFLOW.md#tests) and [AGENTS.md](../AGENTS.md#tests) own the testing rules. This file owns the conventions that apply them. [README Testing](../README.md#testing) owns how the suite and the gates run.

## Layout and naming

- Tests mirror the package: `tests/test_<module>.py` tests `youtube_whisperer/<module>.py`.
- Tests of everything outside the package live under `tests/tooling/`. These are the shell tools in `scripts/`, the dev container, the Compose files, the network guard and the shared fixtures.
- Import the module under test as `import youtube_whisperer.my_module as testee`. Call it as `testee.function_name`, and patch its attributes with `patch.object(testee, 'attribute', ...)`.
- A standalone script MAY be loaded by file path as `testee`, with the same conventions.
- Order the test functions to match the order of the functions in the source file.
- A test name describes the protected behavior. Each test keeps a one-line docstring.
- Comments explain non-obvious reasons or trade-offs.

Shared fixtures live in `conftest.py` files:

- `tests/conftest.py` installs the [network guard](#network), and owns test threads and loopback servers.
- `tests/conftest.py` also refuses `os._exit` in every test (`process_exits`). Take a deliberate attempt with `process_exits.take()`.
- `tests/tooling/conftest.py` builds the owned subprocess environment for the tests of shell tools.

Helper modules for tests with a real process:

- `tests/fake_services.py` imitates the collector and a transcriber at the revisions that it names. Compare it with a service when that service changes its API.
- `tests/coordinator_process.py` starts, ends and calls a coordinator on test-owned storage.
- `tests/quick_coordinator.py` is the real entry point with short pauses.

## Owned state

- Use test-owned state for filesystem paths, environment variables, settings and service clients.
- Prefer fixtures that own their teardown, such as `tmp_path` and `monkeypatch`.
- Snapshot and restore only the state that the test owns.
- Do not seed real configuration to prove that the code does not access it.
- Leave no files, environment variables or streams behind.
- Close what a test opens. The context manager of an `sqlite3` connection commits but does not close. Use `contextlib.closing` or an explicit `close()`.
- The application reads the environment only in `config.py`. Give every other component explicit settings.

## Network

Every test runs under the network guard in `tests/network_guard.py`.

- The autouse fixture `network_refusals` in `tests/conftest.py` installs the guard for each test and removes it afterwards.
- The guard allows only loopback: `127.0.0.0/8`, `::1` and `localhost`.
- For any other destination, a connection, a datagram or a name lookup raises `ExternalNetworkError`, which is an `OSError`. The error names the destination.
- The code under test may swallow that error. Therefore each refused attempt also fails the test at teardown.

**Deliberate refusals.**

- A test that refuses on purpose calls `network_refusals.take()`. The guard's own tests do this.
- If an assertion can fail before that call, call it in a `finally`. The failed assertion then stays the test's only failure.
- For a destination that must reach nothing, use a reserved one: `192.0.2.1` (RFC 5737) or a name under `.invalid` (RFC 2606). These reach nothing even under a mutant of the guard.

**Limits of the guard.**

- It does not cover native code that opens its own sockets.
- It does not cover child processes, such as the shell scripts under test and the Compose CLI. Give these a stub, or an input that needs no network.

## Threads, servers and asynchronous work

- Start background threads with the `owned_threads` fixture, and loopback servers with `loopback_server`. Both are in `tests/conftest.py`.
- The teardown of these fixtures stops and joins everything within a bound, also after a failure. This includes a server's request handlers. The teardown fails the test if anything survives.
- If a fixture cannot own a thread, stop and join the thread in a `finally`, and assert that it is not alive.
- A shared asynchronous resource or a process-global double needs five things: ownership by one test, synchronized access, cancellation, quiescence, and local accounting for late work.
- These guarantees hold after timeouts and failures too. A completion signal alone does not prove that callbacks or background work have stopped.

## Time

- If only time can falsify a property, a bounded wall-time assertion is permitted. A thread-safe wake-up and a capped wait are examples.
- Bound the assertion well below the duration that the defect would cause, and explain the bound in a comment.
- Pair the assertion with explicit completion signals wherever they exist.
- An injected clock must never drive a deadline that the code waits out on a real clock, as asyncio's waits do. A clock that does not advance in real time makes that wait endless.

## Coverage

- An exclusion from coverage needs a narrow rationale and an end-to-end smoke check. Validate the check whenever the exclusion changes.
- The location of a directory alone does not justify the exclusion of application logic.
- Record each manual check that was not performed as a limitation.
