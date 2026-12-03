"""
agent/tests/test_main_timer.py — the test coverage for `agent/main.py`'s hourly
periodic-sync timer, the autostart checkbox, and the protocol-too-old
except clause.

Two testing techniques, chosen per what each test actually needs to prove:

  - `_FakeRoot` (a plain stand-in for `tk.Tk()`, never a real Tcl interpreter) drives
    `AgentWindow.__init__`'s real startup sequence for the tests that need to prove
    something about THAT sequence (the first-tick delay, the startup autostart
    self-check). `_build_widgets`/`_render` are monkeypatched to no-ops for these —
    real widget construction needs a genuine Tcl interpreter this fake root does not
    provide, and neither test is about widgets.
  - `AgentWindow.__new__(AgentWindow)` (bypassing `__init__` entirely) is used for the
    tests that exercise exactly one method in isolation (`_on_periodic_tick`,
    `_on_autostart_toggled`, `_run_sync_worker`) — no window construction, no config
    I/O, no terminal discovery, just the one behaviour under test.
"""
from __future__ import annotations

import queue

import pytest

from agent import (
    api_client,
    autostart,
    config_store,
    constants,
    main,
    mt5_bridge,
    sync,
    terminal_discovery,
    ui_state,
)


class _FakeRoot:
    """
    A stand-in for `tk.Tk()`, used only to drive `AgentWindow.__init__`'s startup
    sequence deterministically without a real Tcl interpreter. `after` records every
    `(delay_ms, callback)` pair it is given, in call order, so a test can assert on the
    exact schedule without a real event loop ever running.
    """

    def __init__(self) -> None:
        self.after_calls: "list[tuple[int, object]]" = []

    def title(self, *_args: object, **_kwargs: object) -> None:
        pass

    def geometry(self, *_args: object, **_kwargs: object) -> None:
        pass

    def minsize(self, *_args: object, **_kwargs: object) -> None:
        pass

    def protocol(self, *_args: object, **_kwargs: object) -> None:
        pass

    def after(self, delay_ms: int, callback: object) -> None:
        self.after_calls.append((delay_ms, callback))


def _make_bare_window(*, sync_in_flight: bool = False) -> "tuple[main.AgentWindow, _FakeRoot]":
    """
    Builds an `AgentWindow` WITHOUT running `__init__` at all — no config I/O, no
    terminal discovery, no widgets. Only the attributes the method under test actually
    reads are set. Used for tests that exercise exactly one method in isolation.
    """
    window = main.AgentWindow.__new__(main.AgentWindow)
    fake_root = _FakeRoot()
    window.root = fake_root
    window._sync_in_flight = sync_in_flight
    window._queue = queue.Queue()
    return window, fake_root


# ---------------------------------------------------------------------------
# "The periodic timer is scheduled with a delay equal to the sync-interval
#  constant expressed in milliseconds — the first tick is an hour after
#  launch, not at launch."
# "Startup calls the autostart path-repair function exactly once, and never
#  the enable function."
# ---------------------------------------------------------------------------


def test_first_tick_scheduled_with_interval_delay_and_startup_repairs_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main.AgentWindow, "_build_widgets", lambda self: None)
    monkeypatch.setattr(main.AgentWindow, "_render", lambda self: None)
    monkeypatch.setattr(config_store, "load_token", lambda: None)
    monkeypatch.setattr(terminal_discovery, "find_terminal_path", lambda: None)

    repair_calls: "list[None]" = []
    monkeypatch.setattr(
        autostart, "repair_autostart_path", lambda: repair_calls.append(None) or "repaired"
    )
    create_calls: "list[None]" = []
    monkeypatch.setattr(autostart, "enable_autostart", lambda: create_calls.append(None))

    fake_root = _FakeRoot()
    window = main.AgentWindow(fake_root)  # type: ignore[arg-type]

    # Computed from the import, never a literal repeated here — per the plan's own
    # acceptance criterion.
    expected_delay_ms = constants.SYNC_INTERVAL_SECONDS * 1000
    periodic_calls = [
        (delay, callback)
        for delay, callback in fake_root.after_calls
        if callback == window._on_periodic_tick
    ]
    assert periodic_calls == [(expected_delay_ms, window._on_periodic_tick)]

    assert repair_calls == [None]
    assert create_calls == []


# ---------------------------------------------------------------------------
# "A tick arriving while a sync is already in flight performs no sync and
#  starts no thread, and reschedules itself."
# "The timer reschedules itself after every tick, whether or not that tick
#  ran a sync."
# ---------------------------------------------------------------------------


def test_tick_while_sync_in_flight_skips_sync_and_reschedules() -> None:
    window, fake_root = _make_bare_window(sync_in_flight=True)

    refresh_calls: "list[None]" = []
    window._on_refresh_clicked = lambda: refresh_calls.append(None)  # type: ignore[method-assign]

    window._on_periodic_tick()

    assert refresh_calls == []  # no sync started
    expected_delay_ms = constants.SYNC_INTERVAL_SECONDS * 1000
    assert fake_root.after_calls == [(expected_delay_ms, window._on_periodic_tick)]


# ---------------------------------------------------------------------------
# "A tick arriving when idle triggers exactly one sync run through the same
#  path the refresh control uses."
# ---------------------------------------------------------------------------


def test_tick_when_idle_triggers_refresh_path_exactly_once() -> None:
    window, fake_root = _make_bare_window(sync_in_flight=False)

    refresh_calls: "list[None]" = []
    window._on_refresh_clicked = lambda: refresh_calls.append(None)  # type: ignore[method-assign]

    window._on_periodic_tick()

    assert refresh_calls == [None]
    expected_delay_ms = constants.SYNC_INTERVAL_SECONDS * 1000
    assert fake_root.after_calls == [(expected_delay_ms, window._on_periodic_tick)]


# ---------------------------------------------------------------------------
# "The timer runs regardless of whether autostart is enabled."
# ---------------------------------------------------------------------------


def test_periodic_tick_never_reads_autostart_state() -> None:
    """
    `_on_periodic_tick`/`_schedule_periodic_sync` must never branch on
    `_autostart_var` or call any `agent.autostart` function — the timer's only
    dependency is `_sync_in_flight`. Proven by simply never setting
    `window._autostart_var` at all and calling the tick twice (idle, then again
    while `_sync_in_flight` is manually flipped True): neither call raises
    `AttributeError`, which it would if either method read that attribute.
    """
    window, _fake_root = _make_bare_window(sync_in_flight=False)
    window._on_refresh_clicked = lambda: None  # type: ignore[method-assign]

    window._on_periodic_tick()  # idle tick
    window._sync_in_flight = True
    window._on_periodic_tick()  # in-flight tick

    assert not hasattr(window, "_autostart_var")


# ---------------------------------------------------------------------------
# "Toggling the autostart control on calls the enable function exactly once;
#  toggling it off calls the disable function exactly once."
# ---------------------------------------------------------------------------


class _FakeBooleanVar:
    def __init__(self, value: bool) -> None:
        self._value = value

    def get(self) -> bool:
        return self._value

    def set(self, value: bool) -> None:
        self._value = value


def test_autostart_toggle_on_calls_enable_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    window, _fake_root = _make_bare_window()
    window._autostart_var = _FakeBooleanVar(True)  # type: ignore[attr-defined]

    create_calls: "list[None]" = []
    remove_calls: "list[None]" = []
    monkeypatch.setattr(autostart, "enable_autostart", lambda: create_calls.append(None))
    monkeypatch.setattr(autostart, "disable_autostart", lambda: remove_calls.append(None))
    monkeypatch.setattr(autostart, "autostart_enabled_for_this_exe", lambda: True)

    window._on_autostart_toggled()

    assert create_calls == [None]
    assert remove_calls == []


def test_autostart_toggle_off_calls_disable_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    window, _fake_root = _make_bare_window()
    window._autostart_var = _FakeBooleanVar(False)  # type: ignore[attr-defined]

    create_calls: "list[None]" = []
    remove_calls: "list[None]" = []
    monkeypatch.setattr(autostart, "enable_autostart", lambda: create_calls.append(None))
    monkeypatch.setattr(autostart, "disable_autostart", lambda: remove_calls.append(None))
    monkeypatch.setattr(autostart, "autostart_enabled_for_this_exe", lambda: False)

    window._on_autostart_toggled()

    assert remove_calls == [None]
    assert create_calls == []


# ---------------------------------------------------------------------------
# "A protocol-too-old error raised during a sync run dispatches the
#  protocol-too-old event, and does not fall into the generic error clause."
# ---------------------------------------------------------------------------


def test_run_sync_worker_dispatches_protocol_too_old_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_protocol_error(_client: object, _report: object, **_kwargs: object) -> None:
        raise api_client.AgentProtocolError("the server refused this build's protocol version")

    monkeypatch.setattr(sync, "run_sync", _raise_protocol_error)

    window, _fake_root = _make_bare_window()
    window._run_sync_worker(client=object())  # type: ignore[arg-type]

    events: "list[object]" = []
    while True:
        try:
            events.append(window._queue.get_nowait())
        except queue.Empty:
            break

    assert len(events) == 2
    assert isinstance(events[0], ui_state.ProtocolTooOldEvent)
    assert isinstance(events[1], main._SyncFinishedSentinel)
    # Proves the branch returned early rather than falling through to the
    # generic (sync.SyncAbortedError, AgentApiError) clause, which would have
    # pushed a RunFinishedEvent instead.
    assert not any(isinstance(event, ui_state.RunFinishedEvent) for event in events)


# ---------------------------------------------------------------------------
# 260925-k6y — every worker exit path pushes exactly one sentinel, and a whole-run
# failure becomes a visible RunFailedEvent instead of an endless spinner.
# ---------------------------------------------------------------------------


def _drain(window: "main.AgentWindow") -> "list[object]":
    events: "list[object]" = []
    while True:
        try:
            events.append(window._queue.get_nowait())
        except queue.Empty:
            return events


def _run_worker_raising(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> "list[object]":
    def _raise(_client: object, _report: object, **_kwargs: object) -> None:
        raise exc

    monkeypatch.setattr(sync, "run_sync", _raise)
    window, _fake_root = _make_bare_window()
    window._run_sync_worker(object())  # type: ignore[arg-type]
    return _drain(window)


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (
            mt5_bridge.TerminalUnresponsiveError("hung", waited_seconds=90, elevation_mismatch=True),
            ui_state.RUN_ERROR_TERMINAL_UNRESPONSIVE,
        ),
        (
            mt5_bridge.TerminalUnresponsiveError("still", still_blocked_from_previous=True),
            ui_state.RUN_ERROR_TERMINAL_STILL_BLOCKED,
        ),
        (sync.TerminalLaunchError("refused"), ui_state.RUN_ERROR_LAUNCH_FAILED),
        (sync.SyncAbortedError("init failed"), ui_state.RUN_ERROR_TERMINAL_FAILED),
        (api_client.AgentApiError("502"), ui_state.RUN_ERROR_SERVER),
        (RuntimeError("unexpected"), ui_state.RUN_ERROR_INTERNAL),
    ],
)
def test_worker_failure_pushes_run_failed_then_exactly_one_sentinel(
    monkeypatch: pytest.MonkeyPatch, exc: BaseException, kind: str
) -> None:
    events = _run_worker_raising(monkeypatch, exc)

    assert len(events) == 2
    assert isinstance(events[0], ui_state.RunFailedEvent)
    assert events[0].kind == kind
    assert isinstance(events[1], main._SyncFinishedSentinel)


def test_worker_unresponsive_carries_elevation_and_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _run_worker_raising(
        monkeypatch,
        mt5_bridge.TerminalUnresponsiveError("hung", waited_seconds=91, elevation_mismatch=True),
    )
    assert events[0].elevation_mismatch is True
    assert events[0].waited_seconds == 91


def test_worker_success_pushes_run_finished_then_one_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "run_sync", lambda _c, _r, **_k: sync.RunSummary(total=1, succeeded=1))
    window, _fake_root = _make_bare_window()
    window._run_sync_worker(object())  # type: ignore[arg-type]
    events = _drain(window)

    assert len(events) == 2
    assert isinstance(events[0], ui_state.RunFinishedEvent)
    assert isinstance(events[1], main._SyncFinishedSentinel)


# ---------------------------------------------------------------------------
# 260925-k6y Task 2 — run start, cancel, stage forwarding, verified autostart box
# ---------------------------------------------------------------------------


class _FakeButton:
    def __init__(self) -> None:
        self.configs: "list[dict[str, object]]" = []

    def config(self, **kwargs: object) -> None:
        self.configs.append(kwargs)


class _ThreadRecorder:
    """Stands in for threading.Thread: records construction and start order."""

    instances: "list[_ThreadRecorder]" = []

    def __init__(self, target=None, args=(), daemon=None) -> None:  # type: ignore[no-untyped-def]
        self.target = target
        self.args = args
        self.started = False
        _ThreadRecorder.instances.append(self)

    def start(self) -> None:
        self.started = True
        _TIMELINE.append("thread.start")


_TIMELINE: "list[str]" = []


def test_refresh_dispatches_run_started_before_thread_start_with_fresh_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading as real_threading

    _TIMELINE.clear()
    _ThreadRecorder.instances.clear()
    monkeypatch.setattr(main.threading, "Thread", _ThreadRecorder)

    window, _fake_root = _make_bare_window()
    window.state = ui_state.UiState(screen=ui_state.SCREEN_READY)
    window._client = object()  # type: ignore[assignment]
    window._refresh_button = _FakeButton()  # type: ignore[attr-defined]
    window._cancel_event = None
    dispatched: "list[object]" = []

    def _dispatch(event: object) -> None:
        dispatched.append(event)
        _TIMELINE.append(type(event).__name__)

    window._dispatch = _dispatch  # type: ignore[method-assign]

    window._on_refresh_clicked()

    assert _TIMELINE == ["RunStartedEvent", "thread.start"]
    thread = _ThreadRecorder.instances[0]
    cancel_event = thread.args[1]
    assert isinstance(cancel_event, real_threading.Event)
    assert not cancel_event.is_set()
    assert window._cancel_event is cancel_event

    # A second run gets a NEW event.
    window._sync_in_flight = False
    window._on_refresh_clicked()
    assert _ThreadRecorder.instances[1].args[1] is not cancel_event


def test_cancel_sets_the_event_and_dispatches_cancel_requested() -> None:
    import threading as real_threading

    window, _fake_root = _make_bare_window(sync_in_flight=True)
    window._cancel_event = real_threading.Event()
    dispatched: "list[object]" = []
    window._dispatch = dispatched.append  # type: ignore[method-assign]

    window._on_cancel_clicked()

    assert window._cancel_event.is_set()
    assert len(dispatched) == 1
    assert isinstance(dispatched[0], ui_state.CancelRequestedEvent)


def test_worker_forwards_stage_progress_and_success_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_run_sync(_client, _report, *, report_stage=None, cancel_event=None):  # type: ignore[no-untyped-def]
        report_stage(sync.StageProgress(sync.STAGE_CONNECT, sync.STAGE_IN_PROGRESS, elapsed_seconds=4))
        return sync.RunSummary(total=3, succeeded=2, failed=1)

    monkeypatch.setattr(sync, "run_sync", _fake_run_sync)
    window, _fake_root = _make_bare_window()
    window._run_sync_worker(object(), None)  # type: ignore[arg-type]
    events = _drain(window)

    assert isinstance(events[0], ui_state.StageProgressEvent)
    assert events[0].stage == ui_state.STAGE_CONNECT
    assert events[0].elapsed_seconds == 4
    finished = events[1]
    assert isinstance(finished, ui_state.RunFinishedEvent)
    assert (finished.succeeded, finished.failed) == (2, 1)
    assert finished.finished_at_label
    assert isinstance(events[2], main._SyncFinishedSentinel)
    assert len(events) == 3


def test_worker_cancelled_pushes_run_cancelled_then_one_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _run_worker_raising(monkeypatch, sync.SyncCancelledError("cancelled"))
    assert len(events) == 2
    assert isinstance(events[0], ui_state.RunCancelledEvent)
    assert isinstance(events[1], main._SyncFinishedSentinel)


# ---------------------------------------------------------------------------
# quick 260925-qhs — one-shot startup sync, «Алготрейдинг» mapping
# ---------------------------------------------------------------------------


def test_init_schedules_exactly_one_startup_sync_and_one_periodic_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main.AgentWindow, "_build_widgets", lambda self: None)
    monkeypatch.setattr(main.AgentWindow, "_render", lambda self: None)
    monkeypatch.setattr(config_store, "load_token", lambda: None)
    monkeypatch.setattr(terminal_discovery, "find_terminal_path", lambda: None)
    monkeypatch.setattr(autostart, "repair_autostart_path", lambda: "no autostart value")

    fake_root = _FakeRoot()
    window = main.AgentWindow(fake_root)  # type: ignore[arg-type]

    startup = [c for c in fake_root.after_calls if c[1] == window._on_startup_sync]
    periodic = [c for c in fake_root.after_calls if c[1] == window._on_periodic_tick]
    assert startup == [(constants.STARTUP_SYNC_DELAY_SECONDS * 1000, window._on_startup_sync)]
    assert periodic == [(constants.SYNC_INTERVAL_SECONDS * 1000, window._on_periodic_tick)]
    assert constants.STARTUP_SYNC_DELAY_SECONDS < constants.SYNC_INTERVAL_SECONDS


def test_startup_sync_when_idle_refreshes_once_and_schedules_nothing() -> None:
    window, fake_root = _make_bare_window(sync_in_flight=False)
    refresh_calls: "list[None]" = []
    window._on_refresh_clicked = lambda: refresh_calls.append(None)  # type: ignore[method-assign]

    window._on_startup_sync()

    assert refresh_calls == [None]
    assert fake_root.after_calls == []


def test_startup_sync_while_a_sync_is_in_flight_does_nothing() -> None:
    window, fake_root = _make_bare_window(sync_in_flight=True)
    refresh_calls: "list[None]" = []
    window._on_refresh_clicked = lambda: refresh_calls.append(None)  # type: ignore[method-assign]

    window._on_startup_sync()

    assert refresh_calls == []
    assert fake_root.after_calls == []


def test_worker_maps_algo_trading_suspected_to_its_own_run_error(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _run_worker_raising(monkeypatch, sync.AlgoTradingSuspectedError("ipc timeout", error_code=-10005))

    assert len(events) == 2
    assert isinstance(events[0], ui_state.RunFailedEvent)
    assert events[0].kind == ui_state.RUN_ERROR_ALGO_TRADING
    assert events[0].kind != ui_state.RUN_ERROR_TERMINAL_FAILED
    assert isinstance(events[1], main._SyncFinishedSentinel)


def test_worker_report_forwards_algo_trading_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_run_sync(_client, report, *, report_stage=None, cancel_event=None):  # type: ignore[no-untyped-def]
        report(
            sync.AccountProgress(
                account_id=None, mt_login=None, phase=sync.PHASE_TERMINAL_CHECK, algo_trading_allowed=False
            )
        )
        return sync.RunSummary()

    monkeypatch.setattr(sync, "run_sync", _fake_run_sync)
    window, _fake_root = _make_bare_window()
    window._run_sync_worker(object(), None)  # type: ignore[arg-type]
    events = _drain(window)

    assert isinstance(events[0], ui_state.AccountProgressEvent)
    assert events[0].algo_trading_allowed is False


def test_autostart_toggle_shows_the_verified_state_not_the_requested_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window, _fake_root = _make_bare_window()
    window._autostart_var = _FakeBooleanVar(True)  # type: ignore[attr-defined]
    monkeypatch.setattr(autostart, "enable_autostart", lambda: None)  # "succeeded"
    monkeypatch.setattr(autostart, "autostart_enabled_for_this_exe", lambda: False)

    window._on_autostart_toggled()

    assert window._autostart_var.get() is False


# ---------------------------------------------------------------------------
# «Синхронизировать» pressed on the site — the short poll (GET /api/agent/sync-request)
# ---------------------------------------------------------------------------


class _PollClient:
    def __init__(self, answer: object) -> None:
        self.answer = answer

    def fetch_sync_request(self) -> bool:
        if isinstance(self.answer, BaseException):
            raise self.answer
        return bool(self.answer)


def test_site_poll_yes_queues_the_site_request_then_the_finished_marker() -> None:
    window, _root = _make_bare_window()
    window._site_poll_worker(_PollClient(True))  # type: ignore[arg-type]
    events = _drain(window)
    assert events == [main._SiteSyncRequested(), main._SitePollFinished()]


def _site_request_window(*, in_flight: bool, finished_ago: "float | None") -> "tuple[main.AgentWindow, list[str]]":
    window, _root = _make_bare_window(sync_in_flight=in_flight)
    window._last_sync_finished_at = None if finished_ago is None else main.time.monotonic() - finished_ago
    calls: "list[str]" = []
    window._on_refresh_clicked = lambda: calls.append("sync")  # type: ignore[method-assign]
    return window, calls


def test_site_request_runs_a_sync_when_idle_and_no_recent_sync() -> None:
    for finished_ago in (None, constants.RECENT_SYNC_SKIP_SECONDS + 1):
        window, calls = _site_request_window(in_flight=False, finished_ago=finished_ago)
        window._on_site_sync_requested()
        assert calls == ["sync"]


def test_site_request_is_skipped_while_a_sync_runs_or_right_after_one() -> None:
    for in_flight, finished_ago in ((True, None), (False, 10.0)):
        window, calls = _site_request_window(in_flight=in_flight, finished_ago=finished_ago)
        window._on_site_sync_requested()
        assert calls == []


def test_sync_finished_marker_records_when_the_run_ended() -> None:
    window, _root = _make_bare_window(sync_in_flight=True)
    window._last_sync_finished_at = None
    window._evaluate_attention = lambda: None  # type: ignore[method-assign]
    window._queue.put(main._SyncFinishedSentinel())
    window._poll_queue()
    assert window._sync_in_flight is False
    assert window._last_sync_finished_at is not None


def test_sync_interval_is_one_day_and_silence_threshold_three_days() -> None:
    assert constants.SYNC_INTERVAL_SECONDS == 24 * 60 * 60
    assert constants.AGENT_SILENCE_THRESHOLD_HOURS == 72


def test_site_poll_no_or_failure_queues_only_the_finished_marker() -> None:
    for answer in (False, api_client.AgentApiError("down", status_code=503), api_client.AgentUnauthorizedError("x", status_code=401)):
        window, _root = _make_bare_window()
        window._site_poll_worker(_PollClient(answer))  # type: ignore[arg-type]
        assert _drain(window) == [main._SitePollFinished()]


def test_site_poll_tick_starts_one_thread_only_when_paired_idle_and_no_poll_out(monkeypatch: pytest.MonkeyPatch) -> None:
    _ThreadRecorder.instances.clear()
    _TIMELINE.clear()
    monkeypatch.setattr(main.threading, "Thread", _ThreadRecorder)

    window, root = _make_bare_window()
    window._client = object()  # type: ignore[assignment]
    window._site_poll_in_flight = False
    window._on_site_poll_tick()
    assert len(_ThreadRecorder.instances) == 1 and window._site_poll_in_flight
    window._on_site_poll_tick()  # a poll is still out → no second thread
    assert len(_ThreadRecorder.instances) == 1

    window._site_poll_in_flight = False
    window._sync_in_flight = True  # a sync is running → no poll
    window._on_site_poll_tick()
    window._sync_in_flight = False
    window._client = None  # not paired → no poll
    window._on_site_poll_tick()
    assert len(_ThreadRecorder.instances) == 1
    # Always reschedules itself, at the constant's interval.
    assert [d for d, _cb in root.after_calls] == [main._SITE_POLL_INTERVAL_MS] * 4
    assert main._SITE_POLL_INTERVAL_MS == constants.SITE_SYNC_POLL_SECONDS * 1000
