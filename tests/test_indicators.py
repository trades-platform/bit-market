import numpy as np
import pandas as pd

from app.services.indicators import get_engine, indicator_column


def test_engine_computes_sma_column():
    df = pd.DataFrame({"close": np.arange(1, 31, dtype=float)})
    get_engine().sma(df, period=5)
    col = indicator_column("sma", period=5)
    assert col == "sma_5"
    assert col in df.columns
    # SMA of the last 5 values (26..30) == 28.0
    assert df[col].iloc[-1] == 28.0


def test_indicator_column_resolves_template():
    assert indicator_column("sma", period=20) == "sma_20"


def test_engine_is_shared_singleton():
    assert get_engine() is get_engine()
