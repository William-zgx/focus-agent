from __future__ import annotations

import importlib.util
import json
import math
import sys
import types
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).parents[1] / ".focus_agent/skills/china-stock-analysis/scripts"


def _load_script(module_name: str, filename: str):
    spec = importlib.util.spec_from_file_location(module_name, _SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


entrypoint = _load_script("stock_analysis_entrypoint", "run_analysis.py")


def test_highlights_match_child_output_schemas(tmp_path):
    financial_path = tmp_path / "financial_analysis.json"
    valuation_path = tmp_path / "valuation.json"
    financial_path.write_text(
        json.dumps(
            {
                "score": 88,
                "anomalies": {"risk_level": "中"},
                "profitability": {"assessment": "盈利能力良好"},
            }
        ),
        encoding="utf-8",
    )
    valuation_path.write_text(
        json.dumps(
            {
                "summary": {
                    "平均内在价值": 12.5,
                    "当前价格": 10.0,
                    "投资结论": "仅供研究参考",
                }
            }
        ),
        encoding="utf-8",
    )

    assert entrypoint._highlights(
        financial_analysis_path=financial_path,
        valuation_path=valuation_path,
    ) == {
        "financial_score": 88,
        "financial_risk_level": "中",
        "financial_profitability_assessment": "盈利能力良好",
        "valuation_intrinsic_value": 12.5,
        "valuation_current_price": 10.0,
        "valuation_recommendation": "仅供研究参考",
    }


def test_highlights_omit_unavailable_values(tmp_path):
    financial_path = tmp_path / "financial_analysis.json"
    valuation_path = tmp_path / "valuation.json"
    financial_path.write_text("{}", encoding="utf-8")
    valuation_path.write_text('{"summary": {}}', encoding="utf-8")

    assert (
        entrypoint._highlights(
            financial_analysis_path=financial_path,
            valuation_path=valuation_path,
        )
        == {}
    )


def test_financial_analyzer_handles_none_and_zero_metrics():
    module = _load_script("china_stock_financial_analyzer", "financial_analyzer.py")
    analyzer = module.FinancialAnalyzer(
        {
            "code": "600519",
            "basic_info": {"name": "测试股"},
            "financial_indicators": [
                {
                    "日期": "2025-12-31",
                    "净资产收益率": 0.0,
                    "资产负债率": None,
                    "流动比率": 0.0,
                    "速动比率": None,
                    "应收账款周转天数": None,
                    "存货周转天数": "--",
                    "总资产周转率": 0.0,
                    "销售净利率": 0.0,
                    "权益乘数": 2.0,
                    "净利润增长率": 0.0,
                },
                {
                    "日期": "2024-12-31",
                    "净资产收益率": 5.0,
                },
            ],
            "financial_data": {
                "cash_flow": [{"经营活动产生的现金流量净额": 0.0}],
                "income_statement": [{"净利润": 100.0}],
            },
        }
    )

    solvency = analyzer.analyze_solvency()
    operation = analyzer.analyze_operation()
    profitability = analyzer.analyze_profitability()
    anomalies = analyzer.detect_anomalies()
    summary = analyzer.generate_summary(level="standard")

    assert len(solvency["risks"]) == 1
    assert "流动比率偏低 (0.00)" in solvency["risks"][0]
    assert len(operation["observations"]) == 1
    assert "总资产周转率较低 (0.00)" in operation["observations"][0]
    assert "ROE低于10%" in profitability["assessment"]
    assert any(sig["type"] == "现金流与利润背离" for sig in anomalies["signals"])
    assert summary["dupont"]["driver"] == "ROE驱动因素较为均衡"


def test_valuation_calculator_pe_ttm_fallback_valid_capex_and_r_le_tg():
    module = _load_script("china_stock_valuation_calculator", "valuation_calculator.py")
    calculator = module.ValuationCalculator(
        {
            "code": "600519",
            "basic_info": {"name": "测试股", "pb": 3.2, "total_shares": "1000"},
            "price": {"latest_price": 100.0},
            "valuation": {
                "latest": {"pe_ttm": 20.0, "pb": 9.9},
                "pe_ttm_percentile": 25.0,
                "pb_percentile": 50.0,
            },
            "financial_indicators": [{"净利润增长率": 0.0}],
            "financial_data": {
                "cash_flow": [
                    {
                        "经营活动产生的现金流量净额": 1000.0,
                        "购建固定资产、无形资产和其他长期资产支付的现金": 200.0,
                    }
                ]
            },
        }
    )

    relative = calculator.relative_valuation()
    assert relative["current_valuation"]["PE_TTM"] == 20.0
    assert relative["current_valuation"]["PB"] == 3.2
    assert relative["comparison"]["PE历史分位数"] == 25.0
    assert relative["comparison"]["基于PE的合理价格"] == 200.0

    dcf = calculator.dcf_valuation(discount_rate=10, terminal_growth=3)
    assert "error" not in dcf
    assert "warnings" not in dcf
    assert dcf["calculation"]["当前年化FCF"] == 800.0
    assert dcf["calculation"]["预计增长率"] == 0.0
    assert dcf["per_share_value"] is not None

    invalid_dcf = calculator.dcf_valuation(discount_rate=3, terminal_growth=3)
    assert "error" in invalid_dcf
    assert invalid_dcf["intrinsic_value"] is None


def test_valuation_calculator_skips_periods_with_unusable_capex():
    module = _load_script("china_stock_valuation_calculator", "valuation_calculator.py")
    calculator = module.ValuationCalculator(
        {
            "financial_indicators": [{"净利润增长率": 0.0}],
            "financial_data": {
                "cash_flow": [
                    {
                        "经营活动产生的现金流量净额": 1000.0,
                        "购建固定资产、无形资产和其他长期资产支付的现金": 200.0,
                    },
                    {
                        "经营活动产生的现金流量净额": 1000.0,
                        "购建固定资产、无形资产和其他长期资产支付的现金": None,
                    },
                    {
                        "经营活动产生的现金流量净额": 2000.0,
                        "购建固定资产、无形资产和其他长期资产支付的现金": "invalid",
                    },
                ]
            },
        }
    )

    dcf = calculator.dcf_valuation(discount_rate=10, terminal_growth=3)

    assert "error" not in dcf
    assert dcf["calculation"]["当前年化FCF"] == 800.0
    assert dcf["warnings"] == ["已跳过 2 个现金流期间：经营现金流或资本开支缺失或无法解析"]


def test_valuation_calculator_rejects_data_without_usable_ocf_and_capex():
    module = _load_script("china_stock_valuation_calculator", "valuation_calculator.py")
    calculator = module.ValuationCalculator(
        {
            "financial_data": {
                "cash_flow": [
                    {
                        "经营活动产生的现金流量净额": 1000.0,
                        "购建固定资产、无形资产和其他长期资产支付的现金": None,
                    },
                    {
                        "经营活动产生的现金流量净额": 2000.0,
                        "购建固定资产、无形资产和其他长期资产支付的现金": "invalid",
                    },
                    {
                        "经营活动产生的现金流量净额": None,
                        "购建固定资产、无形资产和其他长期资产支付的现金": 100.0,
                    },
                ]
            }
        }
    )

    dcf = calculator.dcf_valuation(discount_rate=10, terminal_growth=3)

    assert dcf["error"] == "现金流数据不足：无同时具有有效经营现金流和资本开支的期间"
    assert dcf["intrinsic_value"] is None
    assert dcf["per_share_value"] is None
    assert "当前年化FCF" not in dcf["calculation"]


def test_stock_screener_roe_scoring_range_filter_and_dividend_filter(monkeypatch):
    class _FakeMask:
        def __init__(self, values: list[bool]):
            self.values = values

        def __and__(self, other: _FakeMask) -> _FakeMask:
            return _FakeMask([a and b for a, b in zip(self.values, other.values)])

    class _FakeSeries:
        def __init__(self, data: dict[str, object] | list[object]):
            if isinstance(data, dict):
                self._dict = dict(data)
                self.index = list(data.keys())
                self._values = list(data.values())
            else:
                self._dict = {}
                self.index = list(range(len(data)))
                self._values = list(data)

        def get(self, key: str, default: object = None) -> object:
            return self._dict.get(key, default)

        def __ge__(self, other: float) -> _FakeMask:
            return _FakeMask([not math.isnan(v) and v >= other for v in self._values])

        def __le__(self, other: float) -> _FakeMask:
            return _FakeMask([not math.isnan(v) and v <= other for v in self._values])

    class _FakeDataFrame:
        def __init__(self, rows: list[dict[str, object]]):
            self._rows = [dict(row) for row in rows]
            cols: list[str] = []
            for row in self._rows:
                for key in row:
                    if key not in cols:
                        cols.append(key)
            self.columns = cols

        def copy(self) -> _FakeDataFrame:
            return _FakeDataFrame(self._rows)

        def __getitem__(self, key):
            if isinstance(key, _FakeMask):
                assert len(key.values) == len(self._rows), "boolean mask must align with frame"
                return _FakeDataFrame([row for row, keep in zip(self._rows, key.values) if keep])
            return _FakeSeries([row.get(key) for row in self._rows])

    def _to_numeric(value, errors="raise"):
        del errors
        if isinstance(value, _FakeSeries):
            converted = []
            for item in value._values:
                try:
                    converted.append(float(item))
                except (TypeError, ValueError):
                    converted.append(float("nan"))
            return _FakeSeries(converted)
        try:
            return float(value)
        except (TypeError, ValueError):
            return float("nan")

    fake_pd = types.ModuleType("pandas")
    fake_pd.DataFrame = _FakeDataFrame
    fake_pd.Series = _FakeSeries
    fake_pd.to_numeric = _to_numeric
    fake_np = types.ModuleType("numpy")
    fake_np.nan = float("nan")
    fake_np.isnan = math.isnan
    fake_ak = types.ModuleType("akshare")

    monkeypatch.setitem(sys.modules, "pandas", fake_pd)
    monkeypatch.setitem(sys.modules, "numpy", fake_np)
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)

    module = _load_script("china_stock_screener_test", "stock_screener.py")
    screener = module.StockScreener()

    df = _FakeDataFrame(
        [
            {"代码": "000001", "市盈率-动态": 8.0, "股息率": 4.5, "ROE": 22.0},
            {"代码": "000002", "市盈率-动态": 15.0, "股息率": 3.5, "ROE": 12.0},
            {"代码": "000003", "市盈率-动态": 30.0, "股息率": 5.0, "ROE": 25.0},
            {"代码": "000004", "市盈率-动态": 12.0, "股息率": 1.0, "ROE": 18.0},
        ]
    )
    filtered = screener.apply_filters(
        df,
        {"pe_min": 10.0, "pe_max": 20.0, "dividend_min": 3.0},
    )
    assert [row["代码"] for row in filtered._rows] == ["000002"]

    high_roe_score = screener.calculate_score(_FakeSeries({"ROE": 25.0}))
    low_roe_score = screener.calculate_score(_FakeSeries({"ROE": 3.0}))
    assert high_roe_score == 65
    assert low_roe_score == 45


def test_run_analysis_cleans_stale_outputs_and_rejects_error_only_fetch(tmp_path, monkeypatch):
    (tmp_path / "financial_analysis.json").write_text(
        json.dumps({"score": 99}),
        encoding="utf-8",
    )
    (tmp_path / "valuation.json").write_text(
        json.dumps({"summary": {"当前价格": 88.0}}),
        encoding="utf-8",
    )

    def fake_run_step(name: str, command: list[str], **_kwargs):
        assert name == "fetch_stock_data"
        out_idx = command.index("--output") + 1
        Path(command[out_idx]).write_text(
            json.dumps(
                {
                    "code": "600519",
                    "basic_info": {"code": "600519", "error": "network error"},
                    "financial_data": {
                        "balance_sheet": [],
                        "income_statement": [],
                        "cash_flow": [],
                    },
                    "financial_indicators": [],
                    "valuation": {"error": "timeout"},
                    "price": {"error": "timeout"},
                    "holder": {},
                    "dividend": {"dividend_history": [], "dividend_count": 0},
                }
            ),
            encoding="utf-8",
        )
        return {"name": name, "exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(entrypoint, "_run_step", fake_run_step)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_analysis.py", "--code", "600519", "--output-dir", str(tmp_path)],
    )

    exit_code = entrypoint.main()

    assert exit_code == 1
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "failed"
    assert summary["highlights"] == {}
    assert summary["steps"][0]["exit_code"] == 1
    assert summary["steps"][1]["stderr"].startswith("Skipped:")
    assert not (tmp_path / "financial_analysis.json").exists()
    assert not (tmp_path / "valuation.json").exists()


def test_data_fetcher_cache_key_includes_years_and_skips_error_only_payload(tmp_path, monkeypatch):
    fake_pd = types.ModuleType("pandas")
    fake_pd.isna = lambda value: value is None
    fake_ak = types.ModuleType("akshare")
    monkeypatch.setitem(sys.modules, "pandas", fake_pd)
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)

    module = _load_script("china_stock_data_fetcher_test", "data_fetcher.py")
    monkeypatch.setattr(module, "__file__", str(tmp_path / "data_fetcher.py"))

    path_3y = module.get_cache_path("600519", "all", years=3)
    path_5y = module.get_cache_path("600519", "all", years=5)
    assert path_3y != path_5y
    assert not (tmp_path / ".cache").exists()

    error_only = {
        "code": "600519",
        "basic_info": {"code": "600519", "error": "boom"},
        "financial_data": {"balance_sheet": [], "income_statement": [], "cash_flow": []},
        "financial_indicators": [],
    }
    module.save_cache("600519", "all", error_only, years=5)
    assert not Path(path_5y).exists()

    valid_payload = {
        "code": "600519",
        "basic_info": {"code": "600519", "name": "贵州茅台"},
    }
    module.save_cache("600519", "all", valid_payload, years=5)
    assert module.load_cache("600519", "all", years=5) == valid_payload
    assert module.load_cache("600519", "all", years=3) is None
