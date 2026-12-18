"""Prices follow the model (sre_agent/settings.py)."""

import pytest
from pydantic import ValidationError

from sre_agent.settings import TOKEN_PRICES, Settings

LARGE, SMALL = "openai.gpt-oss-120b-1:0", "openai.gpt-oss-20b-1:0"


@pytest.fixture(autouse=True)
def nothing_set_outside(monkeypatch):
    for name in ("SRE_MODEL_ID", "SRE_INPUT_PRICE", "SRE_OUTPUT_PRICE"):
        monkeypatch.delenv(name, raising=False)


def settings(**given) -> Settings:
    return Settings(_env_file=None, **given)


def test_the_large_model_is_the_default_at_its_sydney_prices():
    found = settings()
    assert (found.model_id, found.input_price, found.output_price) == (LARGE, 0.1545, 0.618)


def test_naming_the_small_model_alone_brings_its_prices(monkeypatch):
    monkeypatch.setenv("SRE_MODEL_ID", SMALL)
    found = settings()
    assert (found.input_price, found.output_price) == (0.0721, 0.309)


def test_a_price_given_outright_wins_over_the_list():
    assert settings(model_id=SMALL, input_price=1.0).prices(SMALL) == (1.0, 0.309)


def test_a_model_without_known_prices_must_be_given_them():
    with pytest.raises(ValidationError, match="SRE_INPUT_PRICE and SRE_OUTPUT_PRICE"):
        settings(model_id="openai.another-model")
    given = settings(model_id="openai.another-model", input_price=1.0, output_price=2.0)
    assert given.prices("openai.another-model") == (1.0, 2.0)


def test_each_investigation_is_costed_at_its_own_model_s_prices():
    large = settings()
    assert large.dollars(SMALL, 1_000_000, 1_000_000, 0) == pytest.approx(0.0721 + 0.309)
    assert large.dollars(LARGE, 1_000_000, 1_000_000, 1_000_000) == pytest.approx(0.1545 + 0.618 + 0.02)
    # The stand-in model of an investigation the test suite planted gets the configured model's prices,
    # and a count not yet recorded counts as none.
    assert large.prices("none") == (0.1545, 0.618)
    assert large.dollars("none", None, None, None) == 0


def test_every_known_price_is_per_million_tokens_with_output_dearer():
    assert all(0 < given < made < 1 for given, made in TOKEN_PRICES.values())
