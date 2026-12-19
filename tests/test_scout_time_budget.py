"""Scout stops on its own clock instead of being cancelled mid-company.

A prospecting pass over thousands of companies used to run until the
heartbeat's timeout cancelled it. Cancellation landed wherever it landed —
often part-way through reading a company's site, before the "I checked this
one" marker was written — so the next cycle drew the same companies again and
the backlog never moved. Scout now watches a deadline and stops between
companies, where everything found is saved and everything read is marked.
"""

import time

from sellbird.agents import scout as scout_mod


def _bare_scout():
    """A Scout with no brain, state or config — only the timing logic."""
    return scout_mod.Scout.__new__(scout_mod.Scout)


def test_a_scout_with_no_deadline_is_never_out_of_time():
    """Nothing stops a Scout driven straight from a test or a script."""
    s = _bare_scout()
    assert s.out_of_time() is False


def test_a_deadline_in_the_future_leaves_time():
    s = _bare_scout()
    s._deadline = time.monotonic() + 60
    assert s.out_of_time() is False


def test_a_deadline_in_the_past_is_out_of_time():
    s = _bare_scout()
    s._deadline = time.monotonic() - 0.01
    assert s.out_of_time() is True


def test_the_budget_leaves_the_heartbeat_room_to_stop_cleanly():
    """Scout's own budget must expire before the heartbeat cancels it, or it
    would still be cut off mid-company and the marker still lost."""
    from sellbird import main as main_mod

    assert scout_mod.TIME_BUDGET_SECONDS < main_mod.agent_timeout("prospect")


def test_every_per_company_loop_checks_the_clock():
    """The guard has to be IN the loops that spend the time, not just defined.

    Scout's cost is per company: reading one site is up to ten requests. A
    deadline checked only between strategies would still let one backfill
    batch run far past it, so each per-company loop checks it too.
    """
    import inspect

    src = inspect.getsource(scout_mod)
    assert src.count("self.out_of_time()") >= 3, (
        "expected the clock checked in run() and in both per-company loops"
    )
    for loop in ("_prospect_via_known_companies", "_prospect_via_hunter"):
        body = inspect.getsource(getattr(scout_mod.Scout, loop))
        assert "self.out_of_time()" in body, f"{loop} never checks the clock"
