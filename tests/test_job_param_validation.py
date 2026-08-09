"""Job params are checked when the row is saved, by the job's own rules.

Before this, `validate_job_definition` checked the job name, code, frequency,
trigger and channels and then accepted whatever JSON `params` held. A bad value
was stored happily and surfaced at the next fire as one `error` row in
`job_runs` -- a place nobody looks until they wonder why an alert never came.
"""

import pytest
from sqlalchemy import delete

from app.crud.exceptions import ValidationError
from app.crud.scheduled_job import create_job, update_job
from app.models.scheduled_job import ScheduledJob
from app.services.scheduler.registry import job_registry

_TRIGGER = {"trigger_kind": "fixed_time", "trigger_params": {"time": "15:00"}}


@pytest.fixture(autouse=True)
async def _clean():
    from app.core.database import async_session, init_db
    from app.services.scheduler.channels import bootstrap_channels
    from app.services.scheduler.jobs import bootstrap_jobs

    bootstrap_jobs()
    bootstrap_channels()
    await init_db()
    async with async_session() as db:
        await db.execute(delete(ScheduledJob))
        await db.commit()


async def _save(db, **kw):
    return await create_job(
        db, name="probe", frequency="1d", channels=["db"], **_TRIGGER, **kw
    )


@pytest.mark.parametrize(
    ("job_name", "code", "params", "expected"),
    [
        ("ma_streak", "588000", {"side": "sideways"}, "must be one of below/above"),
        ("ma_streak", "588000", {"ma_period": 0}, "`ma_period` must be >= 1"),
        ("ma_streak", "588000", {"hit_range": [10, 2]}, "1 <= lo <= hi"),
        ("boll_band_touch", "588000", {"tolerance": 3.0}, "`tolerance` must be within"),
        ("boll_band_touch", "588000", {"period": 1}, "`period` must be >= 2"),
        ("boll_band_touch", "588000", {"std": 0}, "`std` must be > 0"),
        ("ma_streak", None, {}, "requires a `code` or a group"),
        ("ma_streak", "588000", {"group_id": 9}, "not both"),
    ],
)
async def test_bad_params_are_refused_on_save(job_name, code, params, expected):
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError, match=expected):
            await _save(db, job_name=job_name, code=code, params=params)


async def test_the_message_names_the_field_the_job_named():
    """Surfaced verbatim: a generic schema complaint would not say what to fix."""
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError) as exc:
            await _save(db, job_name="ma_streak", code="1", params={"side": "up"})
    assert "`side`" in str(exc.value) and "got 'up'" in str(exc.value)


async def test_valid_params_still_save():
    from app.core.database import async_session

    async with async_session() as db:
        job = await _save(
            db, job_name="ma_streak", code="588000",
            params={"side": "above", "ma_period": 20, "hit_range": [2, 10]},
        )
        assert job.params["side"] == "above"


async def test_a_job_without_rules_is_unaffected():
    """No validator means nothing to call -- rules are not invented for it."""
    from app.core.database import async_session

    assert job_registry.get("cache_a_share_klines").validate_params is None
    async with async_session() as db:
        job = await _save(db, job_name="cache_a_share_klines", code=None,
                          params={"seed_bars": -1})
        assert job.params["seed_bars"] == -1


async def test_an_update_is_validated_against_the_merged_params():
    """An edit must be checked against what will be stored, not what was."""
    from app.core.database import async_session

    async with async_session() as db:
        job = await _save(db, job_name="ma_streak", code="588000",
                          params={"side": "below"})
        with pytest.raises(ValidationError, match="must be one of below/above"):
            await update_job(db, job, params={"side": "sideways"})


async def test_the_job_still_checks_at_run_time():
    """A row can be edited straight into the database, so the save check is not
    trusted as the only one."""
    import pandas as pd

    from app.core.config import get_settings
    from app.services.scheduler.context import JobContext
    from app.services.scheduler.jobs.ma_streak import ma_streak

    class _Kline:
        async def fetch(self, *a, **k):
            return pd.DataFrame({"close": [10.0] * 30})

    ctx = JobContext(db=None, kline=_Kline(), settings=get_settings())
    with pytest.raises(ValueError, match="must be one of below/above"):
        await ma_streak(ctx, None, code="X", frequency="1d", side="sideways")


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"ma_period": None}, "invalid params"),       # int(None) -> TypeError
        ({"hit_range": 5}, "invalid params"),          # not subscriptable
        ({"hit_range": [1]}, "invalid params"),        # IndexError
    ],
)
async def test_malformed_params_are_a_rejection_not_a_crash(params, expected):
    """`params` is a free-form JSON column, so the validator is handed whatever
    the client sent. A validator written against sane input raises whatever
    Python raises -- TypeError, IndexError, a keyword collision -- and all of it
    means "these params cannot be used", not "the server broke"."""
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError, match=expected):
            await _save(db, job_name="ma_streak", code="588000", params=params)


async def test_a_rule_violation_keeps_the_job_s_own_wording():
    """Only the unexpected shapes get a prefix; a plain rule violation should
    still read as the rule."""
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError) as exc:
            await _save(db, job_name="ma_streak", code="1", params={"ma_period": 0})
    assert str(exc.value) == "`ma_period` must be >= 1"


# --- unknown parameter names --------------------------------------------------
#
# A misspelt key is the same failure as a bad value and quieter: the job's `**_`
# swallows it, the declared default is used, and the operator sees a healthy row
# configured with something they did not choose.


@pytest.mark.parametrize(
    "params",
    [
        {"ma_perod": 5},      # transposed letters
        {"nonsense": 1},      # not a parameter at all
        {"code": "X"},        # a row column, not a param -- would collide
        {"frequency": "1d"},  # ditto
    ],
)
async def test_unknown_param_names_are_refused(params):
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError, match="unknown params"):
            await _save(db, job_name="ma_streak", code="588000", params=params)


async def test_the_rejection_lists_what_is_accepted():
    """Naming the accepted keys is the point: a typo is only obvious next to the
    word it was meant to be."""
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError) as exc:
            await _save(db, job_name="ma_streak", code="1", params={"ma_perod": 5})
    assert "ma_perod" in str(exc.value) and "ma_period" in str(exc.value)


async def test_an_undeclared_but_accepted_param_still_works():
    """`codes` is read by the job but has no ParamField -- it is a hand-written
    list with no widget. Checking keys against the form declarations rather than
    the validator's signature would have broken every codes-targeted row."""
    from app.core.database import async_session

    assert "codes" in job_registry.get("ma_streak").accepted_param_names()
    assert not any(p.name == "codes" for p in job_registry.get("ma_streak").params)
    async with async_session() as db:
        job = await _save(db, job_name="ma_streak", code=None,
                          params={"codes": [["cn_stock", "600000"]]})
        assert job.params["codes"] == [["cn_stock", "600000"]]


async def test_a_job_without_a_validator_accepts_any_key():
    """No rules declared, none invented -- including about key names."""
    from app.core.database import async_session

    assert job_registry.get("cache_a_share_klines").accepted_param_names() == frozenset()
    async with async_session() as db:
        job = await _save(db, job_name="cache_a_share_klines", code=None,
                          params={"whatever": 1})
        assert job.params["whatever"] == 1


@pytest.mark.parametrize("params", [[1, 2], "abc", 5, True])
async def test_params_that_are_not_an_object_are_refused(params):
    """`params` is a free-form JSON column, so it need not be an object at all.
    Checked before the key comparison, which would otherwise iterate a list or a
    string and report its elements or its characters as parameter names."""
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError, match="params must be an object"):
            await _save(db, job_name="ma_streak", code="588000", params=params)


async def test_a_row_carrying_a_key_the_job_no_longer_reads_still_runs():
    """Saving refuses unknown keys, but rows stored before it did must keep
    running: the job's `**_` still swallows them at execution time.

    The validator is the gate the run path goes through, so it is what has to
    tolerate the extra key -- refusing there would strand a row that saving would
    no longer accept but which is already scheduled.
    """
    from app.services.scheduler.jobs.ma_streak import validate

    checked = validate(code="X", frequency="1d", legacy_key=1, hit_range=(1, 100))
    assert checked["side"] == "below"


# --- declared enums are enforced ----------------------------------------------
#
# `ParamField(type="enum", options=...)` already states the allowed values -- it
# is what draws the form's `<select>` -- but nothing checked it, so a value that
# never came from the form went straight through. This is the quietest of the
# failures: `scope_type: "stock"` (for "cn_stock") becomes `WHERE type = 'stock'`,
# matches nothing, and the job reports `ok` forever without even an error row.


@pytest.mark.parametrize("job_name", ["trend_streak_scan", "ma_proximity_scan"])
async def test_a_declared_enum_is_enforced_even_without_a_validator(job_name):
    """Enforcing a declaration the job already makes is not inventing a rule."""
    from app.core.database import async_session

    assert job_registry.get(job_name).validate_params is None
    async with async_session() as db:
        with pytest.raises(ValidationError, match="`scope_type` must be one of"):
            await _save(db, job_name=job_name, code=None, params={"scope_type": "stock"})


@pytest.mark.parametrize("value", [None, ""])
async def test_an_unset_enum_is_left_to_the_job(value):
    """These params are optional; unset means "no filter", not "invalid"."""
    from app.core.database import async_session

    async with async_session() as db:
        job = await _save(db, job_name="trend_streak_scan", code=None,
                          params={"scope_type": value})
        assert job.params["scope_type"] == value


async def test_every_scope_type_is_declared_the_same_way():
    """Two jobs declared it as free text while two declared it as an enum, so the
    same parameter was a dropdown in one form and a typo waiting to happen in
    another -- and only half of them could be checked."""
    declarations = {
        name: field
        for name in job_registry.list_names()
        for field in job_registry.get(name).params
        if field.name == "scope_type"
    }
    assert declarations, "expected several jobs to accept scope_type"
    assert all(f.type == "enum" and f.options for f in declarations.values())
