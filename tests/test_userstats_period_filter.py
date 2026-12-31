"""``PeriodFilter.supports`` may only claim strings its own ``filter`` can evaluate.

A hyphen string that is not a start-end range ``filter`` can parse must fall through to the named
filters: a hyphenated campaign name (``2026-01-01``, ``Winter-2026``) or a prefixed filter with a
hyphen (``mission:foo-bar``, ``squadron:red-arrows``, ``theatre:caucasus-x``) belongs to
``CampaignFilter``/``MissionFilter``/``TheatreFilter``/``SquadronFilter``, not to ``PeriodFilter``.

These pins drive the ``supports`` predicate, the ``PeriodTransformer`` chain as the slash commands
wire it (``PeriodFilter`` first), the exact range SQL as a control, and the ``detect`` dispatcher.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from core import utils
from plugins.userstats.filter import (
    CampaignFilter,
    MissionFilter,
    PeriodFilter,
    PeriodTransformer,
    SquadronFilter,
    StatisticsFilter,
    TheatreFilter,
)

CAMPAIGNS = ["2026-01-01", "Winter-2026"]

#: Strings that contain a hyphen but are not a period range ``filter()`` can evaluate.
HYPHEN_NOT_PERIODS = (
    "2026-01-01",
    "campaign:2026-01-01",
    "mission:foo-bar",
    "squadron:red-arrows",
    "theatre:caucasus-x",
)

#: Strings ``PeriodFilter`` owns, by prefix, by name, or by a valid start-end split.
VALID_PERIODS = (
    "week",
    "all",
    "period:week",
    "20260101-20261231",
    "20260101-1 week",
)

TRANSFORMER_CHAIN = [PeriodFilter, CampaignFilter, MissionFilter, TheatreFilter, SquadronFilter]

#: The exact clauses composed for the two range forms.
RANGE_SQL = (
    "s.hop_on >= '2026-01-01 00:00:00'::TIMESTAMP "
    "AND COALESCE(s.hop_off, (now() AT TIME ZONE 'utc')) <= '2026-12-31 00:00:00'"
)
WEEK_SQL = "s.hop_on > ((now() AT TIME ZONE 'utc') - interval '1 week')"


@pytest.fixture(autouse=True)
def _campaigns(monkeypatch):
    monkeypatch.setattr(utils, "get_all_campaigns", lambda node: list(CAMPAIGNS))


@pytest.fixture
def bot():
    return SimpleNamespace(node=object())


@pytest.fixture
def interaction(bot):
    return SimpleNamespace(client=bot)


# ------------------------------------------------------------------------- 1. supports predicate

@pytest.mark.parametrize("period", HYPHEN_NOT_PERIODS)
def test_supports_rejects_hyphenated_names_it_cannot_parse(bot, period):
    assert PeriodFilter.supports(bot, period) is False


@pytest.mark.parametrize("period", VALID_PERIODS)
def test_supports_accepts_every_valid_period_form(bot, period):
    assert PeriodFilter.supports(bot, period) is True


@pytest.mark.parametrize("period", ["", None])
def test_supports_rejects_empty_or_missing(bot, period):
    assert PeriodFilter.supports(bot, period) is False


# ----------------------------------------------------------------------- 2. transformer dispatch

@pytest.mark.parametrize("period, expected", [
    ("2026-01-01", CampaignFilter),
    ("campaign:2026-01-01", CampaignFilter),
    ("Winter-2026", CampaignFilter),
    ("mission:foo-bar", MissionFilter),
    ("theatre:caucasus-x", TheatreFilter),
    ("squadron:red-arrows", SquadronFilter),
    ("week", PeriodFilter),
    ("all", PeriodFilter),
    ("period:week", PeriodFilter),
    ("20260101-20261231", PeriodFilter),
    ("20260101-1 week", PeriodFilter),
])
@pytest.mark.asyncio
async def test_transformer_routes_each_input_to_its_filter(interaction, period, expected):
    transformer = PeriodTransformer(flt=TRANSFORMER_CHAIN)
    result = await transformer.transform(interaction, period)
    assert type(result) is expected
    assert result.period == period


@pytest.mark.asyncio
async def test_transformer_keeps_the_overall_fallback_for_an_unmatched_string(interaction):
    transformer = PeriodTransformer(flt=TRANSFORMER_CHAIN)
    result = await transformer.transform(interaction, "not-a-period")
    assert type(result) is PeriodFilter
    assert result.period is None


# ----------------------------------------------------------------------------- 3. SQL controls

def test_range_filter_output_is_unchanged(bot):
    assert PeriodFilter("20260101-20261231").filter(bot) == RANGE_SQL


def test_week_filter_output_is_unchanged(bot):
    assert PeriodFilter("week").filter(bot) == WEEK_SQL


# ------------------------------------------------------------------------- 4. detect dispatcher

@pytest.mark.parametrize("period, expected", [
    ("2026-01-01", CampaignFilter),
    ("campaign:2026-01-01", CampaignFilter),
    ("Winter-2026", CampaignFilter),
    ("mission:foo-bar", MissionFilter),
    ("theatre:caucasus-x", TheatreFilter),
    ("squadron:red-arrows", SquadronFilter),
    ("week", PeriodFilter),
    ("all", PeriodFilter),
    ("period:week", PeriodFilter),
    ("20260101-20261231", PeriodFilter),
    ("20260101-1 week", PeriodFilter),
])
def test_detect_returns_the_matching_filter(bot, period, expected):
    result = StatisticsFilter.detect(bot, period)
    assert type(result) is expected


def test_detect_returns_none_for_an_unclaimed_string(bot):
    assert StatisticsFilter.detect(bot, "not-a-period") is None


# --------------------------------------------------------------------- 5. parser stays strict

def test_parse_date_still_rejects_a_hyphenated_month_day():
    with pytest.raises(ValueError):
        PeriodFilter.parse_date("01-01")
