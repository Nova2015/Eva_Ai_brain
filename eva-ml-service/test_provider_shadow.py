"""Tests for the ML-service provider shadow — JARVIS 2B.

This side WRITES to the shared provider_shadow_daily table, so the properties
guarded here are: its labels are byte-identical to the backend's (or the two
services corrupt one table), latency lands in the right bucket, a bad label is
dropped, a failed write re-buffers instead of losing counts, and the flush fires
at most once per interval and off the request thread.

No real database and no psycopg2: the writer is faked in-process.
"""

import threading

import pytest

import provider_shadow as ps


@pytest.fixture(autouse=True)
def _isolate():
    with ps._lock:
        ps._buffer.clear()
        ps._last_flush[0] = 0.0
    yield
    with ps._lock:
        ps._buffer.clear()
        ps._last_flush[0] = 0.0


# ── A: the label sets must match the backend's exactly ───────────────────────
def test_the_labels_match_the_backend_contract():
    # If either service drifts, rows from one become junk to the other's
    # summarize(). These are the exact sets in src/provider_shadow.py.
    assert ps.VALID_PROVIDERS == frozenset({
        "groq", "gemini", "openai", "openrouter", "local", "eva_local"})
    assert ps.VALID_OUTCOMES == frozenset({
        "ok", "RATE_LIMITED", "AUTH", "TIMEOUT", "MODEL_NOT_FOUND",
        "EMPTY_RESPONSE", "ERROR"})
    assert ps.VALID_LATENCY_BUCKETS == frozenset({
        "lt_500", "lt_1000", "lt_2000", "lt_5000", "gte_5000", "unknown"})
    assert ps.SERVICE == "ml" and ps.TABLE == "provider_shadow_daily"


# ── B: latency bucketing — same boundaries as the backend ────────────────────
@pytest.mark.parametrize("ms,bucket", [
    (0, "lt_500"), (499, "lt_500"),
    (500, "lt_1000"), (999, "lt_1000"),
    (1000, "lt_2000"), (1999, "lt_2000"),
    (2000, "lt_5000"), (4999, "lt_5000"),
    (5000, "gte_5000"),
])
def test_latency_lands_in_the_right_bucket(ms, bucket):
    assert ps.latency_bucket(ms) == bucket


@pytest.mark.parametrize("bad", [None, "n/a", object()])
def test_unmeasured_latency_is_unknown(bad):
    assert ps.latency_bucket(bad) == "unknown"


# ── C: observe — enum-checked, bucketed, fixed to service=ml ─────────────────
def test_observe_buffers_a_valid_call():
    assert ps.observe("groq", "ok", 350) is True
    rows = ps._drain()
    assert len(rows) == 1
    day, service, provider, outcome, bucket, count = rows[0]
    assert (service, provider, outcome, bucket, count) == ("ml", "groq", "ok", "lt_500", 1)


def test_eva_local_is_a_valid_provider():
    # Phase 2 Step 13: EVA Server Local calls are recorded through the same
    # contract, so this side must accept the label too — both services write to
    # the one provider_shadow_daily table.
    assert ps.observe("eva_local", "ok", 100) is True
    rows = ps._drain()
    assert [(r[2], r[3]) for r in rows] == [("eva_local", "ok")]


@pytest.mark.parametrize("bad", ["kimi", "vertex", "", "GROQ", "eva-local", "EVA_LOCAL"])
def test_an_unknown_provider_is_dropped(bad):
    assert ps.observe(bad, "ok", 100) is False
    assert ps._drain() == []


@pytest.mark.parametrize("bad", ["maybe", "OK", "", "the user's prompt"])
def test_an_unknown_outcome_is_dropped(bad):
    assert ps.observe("groq", bad, 100) is False
    assert ps._drain() == []


def test_repeated_calls_accumulate_in_one_cell():
    ps.observe("groq", "ok", 100)
    ps.observe("groq", "ok", 120)          # same bucket -> count 2
    ps.observe("groq", "ok", 1500)         # different bucket
    counts = {(r[2], r[3], r[4]): r[5] for r in ps._drain()}
    assert counts[("groq", "ok", "lt_500")] == 2
    assert counts[("groq", "ok", "lt_2000")] == 1


# ── D: flush — best effort, never loses counts ───────────────────────────────
def test_flush_hands_correct_rows_to_the_writer():
    ps.observe("gemini", "RATE_LIMITED", 1200)
    captured = {}
    n = ps.flush(writer=lambda rows: captured.update(rows=rows))
    assert n == 1
    assert captured["rows"][0] == (captured["rows"][0][0], "ml", "gemini",
                                   "RATE_LIMITED", "lt_2000", 1)


def test_a_failed_write_rebuffers_and_the_next_flush_recovers():
    ps.observe("openai", "TIMEOUT", 6000)

    def boom(rows):
        raise RuntimeError("db down")

    assert ps.flush(writer=boom) == 0           # write failed
    captured = {}
    assert ps.flush(writer=lambda rows: captured.update(rows=rows)) == 1
    assert captured["rows"][0][2:5] == ("openai", "TIMEOUT", "gte_5000")


def test_flush_with_an_empty_buffer_is_a_no_op():
    assert ps.flush(writer=lambda rows: pytest.fail("must not write")) == 0


# ── E: the flush timing and off-thread execution ─────────────────────────────
def test_flush_due_fires_at_most_once_per_interval():
    ps._last_flush[0] = 0.0
    base = 1_000_000.0
    assert ps.flush_due(now=base) is True                       # claims it
    assert ps.flush_due(now=base + 10) is False                 # same window
    assert ps.flush_due(now=base + ps.FLUSH_SECONDS + 1) is True  # next window


def test_maybe_flush_async_runs_the_flush_off_thread_when_due():
    ps._last_flush[0] = 0.0
    ps.observe("groq", "ok", 100)
    done = threading.Event()
    captured = {}

    def writer(rows):
        captured["rows"] = rows
        done.set()

    ps.maybe_flush_async(writer=writer)
    assert done.wait(3.0), "flush thread did not run"
    assert captured["rows"][0][2] == "groq"


def test_default_writer_inserts_over_a_dedicated_connection():
    calls = {}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            calls["closed"] = True

    def fake_connect():
        calls["connected"] = True
        return FakeConn()

    def fake_execute(cur, sql, rows, template=None):
        calls.update(sql=sql, rows=rows, template=template)

    rows = [("2026-08-14", "ml", "groq", "ok", "lt_500", 3)]
    ps._default_writer(rows, _connect=fake_connect, _execute=fake_execute)
    assert calls["connected"] and calls["closed"]                 # its own conn, closed
    assert "INSERT INTO provider_shadow_daily" in calls["sql"]
    assert calls["rows"] == rows
    assert calls["template"] == "(%s, %s, %s, %s, %s, %s)"
