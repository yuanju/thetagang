import asyncio
import logging
import math
import random
import signal
from asyncio import Future
from datetime import date, datetime
from typing import Any, Coroutine, Dict, List, Optional, Tuple, cast
from  common.print import print_ding_orders

import numpy as np
from ib_async import (
    AccountValue,
    PortfolioItem,
    Ticker,
    util,
)
from ib_async.contract import Contract, Option, Stock
from ib_async.ib import IB
from ib_async.order import LimitOrder
from rich.console import Group, Console
from rich.panel import Panel
from rich.table import Table

from thetagang import log
from thetagang.config import (
    CANONICAL_STAGE_ORDER,
    DEFAULT_RUN_STRATEGIES,
    Config,
    RunConfig,
    enabled_stage_ids_from_run,
    stage_enabled_map_from_run,
)
from thetagang.db import DataStore
from thetagang.fmt import dfmt, ffmt, ifmt, pfmt
from thetagang.ibkr import (
    IBKR,
    IBKRRequestTimeout,
    RequiredFieldValidationError,
    TickerField,
)
from thetagang.orders import Orders
from thetagang.strategies import (
    EquityStrategyDeps,
    OptionsStrategyDeps,
    PostStrategyDeps,
    run_equity_rebalance_stages,
    run_option_management_stages,
    run_option_write_stages,
    run_post_stages,
)
from thetagang.strategies.equity import EquityRebalanceService, RegimeRebalanceService
from thetagang.strategies.equity_engine import EquityRebalanceEngine
from thetagang.strategies.options import OptionsManageService, OptionsWriteService
from thetagang.strategies.options_engine import OptionsStrategyEngine
from thetagang.strategies.post_engine import PostStrategyEngine
from thetagang.strategies.regime_engine import RegimeRebalanceEngine
from thetagang.strategies.runtime_services import (
    EquityRuntimeServiceAdapter,
    OptionsRuntimeServiceAdapter,
    resolve_symbol_configs,
)
from thetagang.trades import Trades
from thetagang.trading_operations import (
    OptionChainScanner,
    OrderOperations,
)
from thetagang.util import (
    account_summary_to_dict,
    get_short_positions,
    midpoint_or_market_price,
    portfolio_positions_to_dict,
    position_pnl,
    would_increase_spread,
)
from .ding import send_markdown

from .options import option_dte

from rich import print
from rich.pretty import Pretty

# Turn off some of the more annoying logging output from ib_async
#logging.getLogger("ib_async.ib").setLevel(logging.ERROR)
#logging.getLogger("ib_async.wrapper").setLevel(logging.CRITICAL)
#logging.getLogger("ib_async.wrapper").setLevel(logging.ERROR)

console = Console()

class PortfolioManager:
    @staticmethod
    def get_close_price(ticker: Ticker) -> float:
        """Get the close price from ticker, falling back to market price if close is NaN.
            攻取标的收盘价，如果没有收盘价，就取当前市场价
        This handles the ib_async v2.0.1 change where ticker.close defaults to NaN.
        """
        return ticker.close if not util.isNan(ticker.close) else ticker.marketPrice()

    def __init__(
        self,
        config: Config,
        ib: IB,
        completion_future: Future[bool],
        dry_run: bool,
        data_store: Optional[DataStore] = None,
        run_stage_flags: Optional[Dict[str, bool]] = None,
        run_stage_order: Optional[List[str]] = None,
    ) -> None:
        self.account_number = config.runtime.account.number
        self.config = config
        self.data_store = data_store
        self.ibkr = IBKR(
            ib,
            config.runtime.ib_async.api_response_wait_time,
            config.runtime.orders.exchange,
            data_store=data_store,
        )
        self.completion_future = completion_future
        self.has_excess_calls: set[str] = set()
        self.has_excess_puts: set[str] = set()
        self.orders: Orders = Orders()
        self.trades: Trades = Trades(self.ibkr, data_store=data_store)
        self.target_quantities: Dict[str, int] = {}
        self.qualified_contracts: Dict[int, Contract] = {}
        self.dry_run = dry_run
        self.last_untracked_positions: Dict[str, List[PortfolioItem]] = {}
        self.order_ops = OrderOperations(
            config=self.config,
            account_number=self.account_number,
            orders=self.orders,
            data_store=self.data_store,
        )
        self.options_runtime_services = OptionsRuntimeServiceAdapter(
            get_symbols_fn=lambda: self.get_symbols(),
            get_primary_exchange_fn=lambda symbol: self.get_primary_exchange(symbol),
            get_buying_power_fn=lambda account_summary: self.get_buying_power(
                account_summary
            ),
            get_maximum_new_contracts_for_fn=(
                lambda symbol, primary_exchange, account_summary: (
                    self.get_maximum_new_contracts_for(
                        symbol, primary_exchange, account_summary
                    )
                )
            ),
            get_write_threshold_fn=lambda ticker, right: self.get_write_threshold(
                ticker, right
            ),
            get_close_price_fn=lambda ticker: self.get_close_price(ticker),
        )
        self.equity_runtime_services = EquityRuntimeServiceAdapter(
            get_primary_exchange_fn=lambda symbol: self.get_primary_exchange(symbol),
            get_buying_power_fn=lambda account_summary: self.get_buying_power(
                account_summary
            ),
            midpoint_or_market_price_fn=lambda ticker: self.midpoint_or_market_price(
                ticker
            ),
        )
        self.option_scanner = OptionChainScanner(
            config=self.config, ibkr=self.ibkr, order_ops=self.order_ops
        )
        self.options_engine = OptionsStrategyEngine(
            config=self.config,
            ibkr=self.ibkr,
            option_scanner=self.option_scanner,
            order_ops=self.order_ops,
            services=self.options_runtime_services,
            target_quantities=self.target_quantities,
            has_excess_puts=self.has_excess_puts,
            has_excess_calls=self.has_excess_calls,
            qualified_contracts=self.qualified_contracts,
        )
        self.regime_engine = RegimeRebalanceEngine(
            config=self.config,
            ibkr=self.ibkr,
            order_ops=self.order_ops,
            data_store=self.data_store,
            get_primary_exchange=self.get_primary_exchange,
            get_buying_power=self.get_regime_buying_power,
            now_provider=lambda: datetime.now(),
        )
        self.equity_engine = EquityRebalanceEngine(
            config=self.config,
            ibkr=self.ibkr,
            order_ops=self.order_ops,
            services=self.equity_runtime_services,
            regime_engine=self.regime_engine,
        )
        self.post_engine = PostStrategyEngine(
            config=self.config,
            ibkr=self.ibkr,
            order_ops=self.order_ops,
            option_scanner=self.option_scanner,
            orders=self.orders,
            qualified_contracts=self.qualified_contracts,
        )
        if run_stage_flags is None:
            default_run = RunConfig(strategies=DEFAULT_RUN_STRATEGIES)
            self.run_stage_flags = stage_enabled_map_from_run(default_run)
            self.run_stage_order = enabled_stage_ids_from_run(default_run)
        else:
            self.run_stage_flags = dict(run_stage_flags)
            self.run_stage_order = [
                stage_id
                for stage_id in CANONICAL_STAGE_ORDER
                if self.run_stage_flags.get(stage_id, False)
            ]
        if run_stage_order is not None:
            self.run_stage_order = list(run_stage_order)
            enabled_set = set(self.run_stage_order)
            self.run_stage_flags = {
                stage_id: (stage_id in enabled_set)
                for stage_id in CANONICAL_STAGE_ORDER
            }

    def stage_enabled(self, stage_id: str) -> bool:
        return bool(self.run_stage_flags.get(stage_id, False))

    def _options_strategy_deps(self, enabled_stages: set[str]) -> OptionsStrategyDeps:
        return OptionsStrategyDeps(
            enabled_stages=enabled_stages,
            write_service=cast(OptionsWriteService, self.options_engine),
            manage_service=cast(OptionsManageService, self.options_engine),
        )

    def _sync_options_engine_state(self) -> None:
        self.options_engine.target_quantities = self.target_quantities
        self.options_engine.has_excess_puts = self.has_excess_puts
        self.options_engine.has_excess_calls = self.has_excess_calls

    def _equity_strategy_deps(self, enabled_stages: set[str]) -> EquityStrategyDeps:
        return EquityStrategyDeps(
            enabled_stages=enabled_stages,
            regime_rebalance_enabled=bool(
                self.config.strategies.regime_rebalance.enabled
            ),
            regime_service=cast(RegimeRebalanceService, self.equity_engine),
            rebalance_service=cast(EquityRebalanceService, self.equity_engine),
        )

    def _post_strategy_deps(self, enabled_stages: set[str]) -> PostStrategyDeps:
        return PostStrategyDeps(
            enabled_stages=enabled_stages,
            service=self.post_engine,
        )

    def get_short_calls(
        self, portfolio_positions: Dict[str, List[PortfolioItem]]
    ) -> List[PortfolioItem]:
        return self.get_short_contracts(portfolio_positions, "C")

    def get_short_puts(
        self, portfolio_positions: Dict[str, List[PortfolioItem]]
    ) -> List[PortfolioItem]:
        return self.get_short_contracts(portfolio_positions, "P")

    def _regime_rebalance_symbols(self) -> set[str]:
        regime_rebalance = self.config.strategies.regime_rebalance
        if not regime_rebalance.enabled:
            return set()
        return set(regime_rebalance.symbols)

    def options_trading_enabled(self) -> bool:
        regime_rebalance = self.config.strategies.regime_rebalance
        return not (regime_rebalance.enabled and regime_rebalance.shares_only)

    def get_short_contracts(
        self, portfolio_positions: Dict[str, List[PortfolioItem]], right: str
    ) -> List[PortfolioItem]:
        ret: List[PortfolioItem] = []
        for symbol in portfolio_positions:
            ret = ret + get_short_positions(portfolio_positions[symbol], right)
        return ret

    async def put_is_itm(self, contract: Contract) -> bool:
        return await self.options_engine.put_is_itm(contract)

    def position_can_be_closed(self, position: PortfolioItem, table: Table) -> bool:
        return self.options_engine.position_can_be_closed(position, table)

    def put_can_be_closed(self, put: PortfolioItem, table: Table) -> bool:
        return self.options_engine.put_can_be_closed(put, table)

    async def put_can_be_rolled(self, put: PortfolioItem, table: Table) -> bool:
        return await self.options_engine.put_can_be_rolled(put, table)

    async def call_is_itm(self, contract: Contract) -> bool:
        return await self.options_engine.call_is_itm(contract)

    def call_can_be_closed(self, call: PortfolioItem, table: Table) -> bool:
        return self.options_engine.call_can_be_closed(call, table)

    async def call_can_be_rolled(self, call: PortfolioItem, table: Table) -> bool:
        return await self.options_engine.call_can_be_rolled(call, table)

    def get_symbols(self) -> List[str]:
        return list(self.config.portfolio.symbols.keys())

    def filter_positions(
        self, portfolio_positions: List[PortfolioItem]
    ) -> List[PortfolioItem]:
        filtered_positions, _ = self.partition_positions(portfolio_positions)
        return filtered_positions

    def partition_positions(
        self, portfolio_positions: List[PortfolioItem]
    ) -> Tuple[List[PortfolioItem], List[PortfolioItem]]:
        symbols = self.get_symbols()
        tracked_positions: List[PortfolioItem] = []
        untracked_positions: List[PortfolioItem] = []
        for item in portfolio_positions:
            if item.account != self.account_number or item.position == 0:
                continue
            if (
                item.contract.symbol in symbols
                or item.contract.symbol == "VIX"
                or item.contract.symbol
                == self.config.strategies.cash_management.cash_fund
            ):
                tracked_positions.append(item)
            else:
                untracked_positions.append(item)
        return (tracked_positions, untracked_positions)

    async def get_portfolio_positions(self) -> Dict[str, List[PortfolioItem]]:
        attempts = 3
        symbols = set(self.get_symbols())
        self.last_untracked_positions = {}

        for attempt in range(1, attempts + 1):
            try:
                await self.ibkr.refresh_account_updates(self.account_number)
            except IBKRRequestTimeout as exc:
                if attempt == attempts:
                    log.warning(
                        (
                            f"Attempt {attempt}/{attempts}: {exc}. "
                            "Proceeding without a fresh account update snapshot."
                        )
                    )
                else:
                    log.warning(
                        f"Attempt {attempt}/{attempts}: {exc}. Retrying account update request..."
                    )
                    await asyncio.sleep(1)
                    continue

            portfolio_positions = self.ibkr.portfolio(account=self.account_number)
            # 这里的filtered_position是指被追踪的持仓
            filtered_positions, untracked_positions = self.partition_positions(
                portfolio_positions
            )
            portfolio_by_symbol = portfolio_positions_to_dict(filtered_positions)
            self.last_untracked_positions = portfolio_positions_to_dict(
                untracked_positions
            )
            filtered_conids = {item.contract.conId for item in filtered_positions}

            if portfolio_by_symbol:
                # Still verify against the latest positions snapshot to ensure we didn't
                # lose any holdings in the portfolio view.
                try:
                    positions_snapshot = await self.ibkr.refresh_positions()
                except IBKRRequestTimeout as exc:
                    log.warning(
                        f"Attempt {attempt}/{attempts}: {exc}. Retrying positions snapshot request..."
                    )
                    if attempt == attempts:
                        raise
                    await asyncio.sleep(1)
                    continue

                tracked_positions = [
                    pos
                    for pos in positions_snapshot
                    if pos.account == self.account_number
                    and (
                        pos.contract.symbol in symbols
                        or pos.contract.symbol == "VIX"
                        or pos.contract.symbol
                        == self.config.strategies.cash_management.cash_fund
                    )
                    and pos.position != 0
                ]
                # 从这里可以看出self.ibkr.portfolio中的数据可能是不全的，self.ibkr.refresh_positions中的数据是全的，参见: [[obsidian://open?vault=mine&file=ib.portfolio()%20vs%20ib.positions()]]
                missing_positions = [
                    pos
                    for pos in tracked_positions
                    if pos.contract.conId not in filtered_conids
                ]

                if not missing_positions:
                    return portfolio_by_symbol

                missing_symbols = ", ".join(
                    sorted({pos.contract.symbol for pos in missing_positions})
                )
                log.warning(
                    (
                        f"Attempt {attempt}/{attempts}: Portfolio snapshot is missing "
                        f"{len(missing_positions)} of {len(tracked_positions)} tracked "
                        f"positions (symbols: {missing_symbols}). Waiting briefly before retrying..."
                    )
                )
                await asyncio.sleep(1)
                continue

            try:
                positions_snapshot = await self.ibkr.refresh_positions()
            except IBKRRequestTimeout as exc:
                log.warning(
                    f"Attempt {attempt}/{attempts}: {exc}. Retrying positions snapshot request..."
                )
                if attempt == attempts:
                    raise
                await asyncio.sleep(1)
                continue

            tracked_positions = [
                pos
                for pos in positions_snapshot
                if pos.account == self.account_number
                and (
                    pos.contract.symbol in symbols
                    or pos.contract.symbol == "VIX"
                    or pos.contract.symbol
                    == self.config.strategies.cash_management.cash_fund
                )
                and pos.position != 0
            ]

            if not tracked_positions:
                return portfolio_by_symbol

            log.warning(
                (
                    f"Attempt {attempt}/{attempts}: IBKR reported {len(tracked_positions)} "
                    "tracked positions but returned an empty portfolio snapshot. "
                    "Waiting briefly before retrying..."
                )
            )
            await asyncio.sleep(1)

        raise RuntimeError(
            "Failed to load IBKR portfolio positions after multiple attempts. "
            "Aborting run to avoid trading on incomplete data."
        )

    def initialize_account(self) -> None:
        self.ibkr.set_market_data_type(self.config.runtime.account.market_data_type)

        if self.config.runtime.account.cancel_orders:
            # Cancel any existing orders
            open_trades = self.ibkr.open_trades()
            for trade in open_trades:
                if not trade.isDone() and (
                    trade.contract.symbol in self.get_symbols()
                    or (
                        self.config.strategies.vix_call_hedge.enabled
                        and trade.contract.symbol == "VIX"
                    )
                    or (
                        self.config.strategies.cash_management.enabled
                        and trade.contract.symbol
                        == self.config.strategies.cash_management.cash_fund
                    )
                ):
                    log.warning(
                        f"{trade.contract.symbol}: Canceling order {trade.order}"
                    )
                    self.ibkr.cancel_order(trade.order)

    async def summarize_account(
        self,
    ) -> Tuple[
        Dict[str, AccountValue],
        Dict[str, List[PortfolioItem]],
    ]:

        account_summary = await self.ibkr.account_summary(self.account_number)
        account_summary = account_summary_to_dict(account_summary)


        if "NetLiquidation" not in account_summary:
            raise RuntimeError(
                f"Account number {self.config.runtime.account.number} appears invalid (no account data returned)"
            )

        # table = Table(title="Account summary")
        # table.add_column("Item")
        # table.add_column("Value", justify="right")
        # table.add_row(
        #     "NetLiquidation 净清算价值", dfmt(account_summary["NetLiquidation"].value, 0)
        # )
        # # 账户在不违反保证金规则的情况下，可用于新交易或提取的备用购买力或现金数额
        # table.add_row(
        #     "ExcessLiquidity 超额流动性", dfmt(account_summary["ExcessLiquidity"].value, 0)
        # )
        # # 初始保证金要求， 它是指根据监管规定（如美国的T+1保证金规则），在建立一个新的杠杆头寸（例如融资买入股票或卖出裸期权）时，您首次必须存入的最低资金额度。这个额度通常是交易金额的一个特定百分比。
        # table.add_row("InitMarginReq 初始保证金要求", dfmt(account_summary["InitMarginReq"].value, 0))
        # # Full Maintenance Margin Requirement 的缩写，中文翻译为 全额维持保证金要求。
        # # 它是指根据Regulation T (T条例) 的标准计算出的维持保证金要求。T条例是美国联邦储备委员会制定的法规，规定了在普通经纪账户中融资交易的标准保证金比例（通常是50%）
        # table.add_row(
        #     "FullMaintMarginReq 全额维持保证金要求", dfmt(account_summary["FullMaintMarginReq"].value, 0)
        # )
        # # 账户在不存入额外资金或不平仓现有头寸的情况下，能调动的“总弹药量”，
        # table.add_row("BuyingPower 购买力", dfmt(account_summary["BuyingPower"].value, 0))
        # table.add_row("TotalCashValue 总现金", dfmt(account_summary["TotalCashValue"].value, 0))
        # # 缓冲比率， Cushion 衡量的是您账户的超额流动性 (Excess Liquidity) 相对于您当前持仓总价值的占比
        # table.add_row("Cushion", pfmt(account_summary["Cushion"].value, 0))
        # table.add_section()
        # table.add_row(
        #     "Target buying power usage 目标购买力使用", dfmt(self.get_buying_power(account_summary), 0)
        # )
        table = Table(title="账户摘要 Account Summary")
        table.add_column("项目", style="cyan")
        table.add_column("值", justify="right", style="green")
        key_names = {
            "NetLiquidation": "净资产 (NetLiquidation)",
            "TotalCashValue": "现金价值 (TotalCashValue)",
            "BuyingPower": "购买力 (BuyingPower)",
            "ExcessLiquidity": "剩余流动性 (ExcessLiquidity)",
            "Cushion": "缓冲 (Cushion)",
            "InitMarginReq": "初始保证金 (InitMarginReq)",
            "MaintMarginReq": "维持保证金 (MaintMarginReq)",
            "UnrealizedPnL": "未实现盈亏 (UnrealizedPnL)",
            "RealizedPnL": "已实现盈亏 (RealizedPnL)",
            "DividendBalance": "股息余额 (DividendBalance)",
            "AccruedCash": "应计现金 (AccruedCash)",
            "AvailableFunds": "可用资金 (AvailableFunds)",
            "FullInitMarginReq": "完整初始保证金 (FullInitMarginReq)",
            "FullMaintMarginReq": "完整维持保证金 (FullMaintMarginReq)",
            "GrossPositionValue": "持仓总值 (GrossPositionValue)",
            "NetOptionValue": "期权净值 (NetOptionValue)",
            "Leverage": "杠杆率 (Leverage)",
            "EquityWithLoanValue": "含贷款股权价值 (EquityWithLoanValue)",
        }

        for key, value in account_summary.items():
            name = key_names.get(key, key)
            try:
                # 尝试转换为数字
                num_value = float(value.value)
                display_value = f"{num_value:,.2f}"
            except (ValueError, TypeError):
                display_value = str(value.value)

            table.add_row(name, display_value)

        log.print(table)

        portfolio_positions = await self.get_portfolio_positions()
        untracked_positions = self.last_untracked_positions
        if self.data_store:
            self.data_store.record_account_snapshot(account_summary)
            combined_positions: Dict[str, List[PortfolioItem]] = dict(
                portfolio_positions
            )
            for symbol, positions in untracked_positions.items():
                if symbol in combined_positions:
                    combined_positions[symbol].extend(positions)
                else:
                    combined_positions[symbol] = positions
            self.data_store.record_positions_snapshot(combined_positions)

        position_values: Dict[int, Dict[str, str]] = {}

        async def is_itm(portfolioItem: PortfolioItem) -> str:
            if isinstance(portfolioItem.contract, Option):
                if portfolioItem.contract.right.startswith("C") and await self.call_is_itm(
                    portfolioItem.contract
                ):
                    return "✔️"
                if portfolioItem.contract.right.startswith("P") and await self.put_is_itm(
                    portfolioItem.contract
                ):
                    return "✔️"
            return ""

        async def load_position_task(portfolioItem: PortfolioItem) -> None:
            qty = portfolioItem.position
            if isinstance(qty, float):
                qty_display = ifmt(int(qty)) if qty.is_integer() else ffmt(qty, 4)
            else:
                qty_display = ifmt(int(qty))
            position_values[portfolioItem.contract.conId] = {
                "qty": qty_display,
                "mktprice": dfmt(portfolioItem.marketPrice),
                "avgprice": dfmt(portfolioItem.averageCost),
                "value": dfmt(portfolioItem.marketValue, 0),
                "cost": dfmt(portfolioItem.averageCost * portfolioItem.position, 0),
                "unrealized": dfmt(portfolioItem.unrealizedPNL, 0),
                "p&l": pfmt(position_pnl(portfolioItem), 1),
                "itm?": await is_itm(portfolioItem),
            }
            if isinstance(portfolioItem.contract, Option):
                position_values[portfolioItem.contract.conId]["avgprice"] = dfmt(
                    portfolioItem.averageCost / float(portfolioItem.contract.multiplier)
                )
                position_values[portfolioItem.contract.conId]["strike"] = dfmt(
                    portfolioItem.contract.strike
                )
                position_values[portfolioItem.contract.conId]["dte"] = str(
                    option_dte(portfolioItem.contract.lastTradeDateOrContractMonth)
                )
                position_values[portfolioItem.contract.conId]["exp"] = str(
                    portfolioItem.contract.lastTradeDateOrContractMonth
                )

        tasks: List[Coroutine[Any, Any, None]] = []
        for _, positions in portfolio_positions.items():
            for position in positions:
                tasks.append(load_position_task(position))
        for _, positions in untracked_positions.items():
            for position in positions:
                tasks.append(load_position_task(position))
        await log.track_async(tasks, "Loading portfolio positions...")

        table = Table(
            title="Portfolio positions",
            collapse_padding=True,
        )
        table.add_column("Symbol")
        table.add_column("R")
        table.add_column("Qty", justify="right")
        table.add_column("MktPrice", justify="right")
        table.add_column("AvgPrice", justify="right")
        table.add_column("Value", justify="right")
        table.add_column("Cost", justify="right")
        table.add_column("Unrealized P&L", justify="right")
        table.add_column("P&L", justify="right")
        table.add_column("Strike", justify="right")
        table.add_column("Exp", justify="right")
        table.add_column("DTE", justify="right")
        table.add_column("ITM?")

        def getval(col: str, conId: int) -> str:
            return position_values[conId][col]

        def add_symbol_positions(symbol: str, positions: List[PortfolioItem]) -> None:
            table.add_row(symbol)
            sorted_positions = sorted(
                positions,
                key=lambda p: (
                    option_dte(p.contract.lastTradeDateOrContractMonth)
                    if isinstance(p.contract, Option)
                    else -1
                ),  # Keep stonks on top
            )

            for pos in sorted_positions:
                conId = pos.contract.conId
                if isinstance(pos.contract, Stock):
                    table.add_row(
                        "",
                        "S",
                        getval("qty", conId),
                        getval("mktprice", conId),
                        getval("avgprice", conId),
                        getval("value", conId),
                        getval("cost", conId),
                        getval("unrealized", conId),
                        getval("p&l", conId),
                    )
                elif isinstance(pos.contract, Option):
                    table.add_row(
                        "",
                        pos.contract.right,
                        getval("qty", conId),
                        getval("mktprice", conId),
                        getval("avgprice", conId),
                        getval("value", conId),
                        getval("cost", conId),
                        getval("unrealized", conId),
                        getval("p&l", conId),
                        getval("strike", conId),
                        getval("exp", conId),
                        getval("dte", conId),
                        getval("itm?", conId),
                    )

        first = True
        for symbol, position in portfolio_positions.items():
            if not first:
                table.add_section()
            first = False
            add_symbol_positions(symbol, position)


        if untracked_positions:
            table.add_section()
            table.add_row("Not tracked")
            table.add_section()
            first_untracked = True
            for symbol, position in untracked_positions.items():
                if not first_untracked:
                    table.add_section()
                first_untracked = False
                add_symbol_positions(symbol, position)

        log.print(table)

        return (account_summary, portfolio_positions)

    async def manage(self) -> None:
        had_error = False
        try:
            if self.data_store:
                self.data_store.record_event("run_start", {"dry_run": self.dry_run})
            # 设置market_data_type + 取消所配置的股票代码所属的订单(如果配置了取消)
            self.initialize_account()
            (account_summary, portfolio_positions) = await self.summarize_account()

            options_enabled = self.options_trading_enabled()
            enabled_stages = set(self.run_stage_order)
            stage_index = {
                stage_id: idx for idx, stage_id in enumerate(self.run_stage_order)
            }
            close_stage_handled = False
            options_disabled_notice_logged = False
            positions_might_be_stale = False # 持仓数据可能已过时

            write_stage_ids = {"options_write_puts", "options_write_calls"}
            management_stage_ids = {"options_roll_positions", "options_close_positions"}
            post_stage_ids = {"post_vix_call_hedge", "post_cash_management"}
            option_stage_ids = write_stage_ids | management_stage_ids
            refresh_before_stage_ids = management_stage_ids | post_stage_ids # 更新阶段id

            #预管理阶段id，如果做了这些操作，用户的持仓数据就可能已发生了变化
            pre_management_trade_stage_ids = {
                "options_write_puts",
                "options_write_calls",
                "equity_regime_rebalance",
                "equity_buy_rebalance",
                "equity_sell_rebalance",
            }

            for stage_id in self.run_stage_order:
                if stage_id in option_stage_ids and not options_enabled:
                    if not options_disabled_notice_logged:
                        log.notice(
                            "Regime rebalancing shares-only enabled; skipping option writes and rolls."
                        )
                        options_disabled_notice_logged = True
                    continue

                if stage_id in refresh_before_stage_ids and positions_might_be_stale:
                    portfolio_positions = await self.get_portfolio_positions()
                    positions_might_be_stale = False

                if stage_id in write_stage_ids:
                    # 运行卖期权阶段, 这里只生成订单，不会产生实际交易挂单
                    await run_option_write_stages(
                        self._options_strategy_deps({stage_id}),
                        account_summary,
                        portfolio_positions,
                        options_enabled,
                    )
                elif stage_id == "options_roll_positions":
                    if (
                        "options_close_positions" in enabled_stages
                        and stage_index[stage_id]
                        < stage_index["options_close_positions"]
                    ):
                        # 运行期权管理 哪些要平仓，哪些要期权轮转（Roll）(期权轮转是指将即将到期的期权合约平仓，同时开仓相同标的的新期权合约)
                        # tip: 一个是直接平仓，持仓变为0;一个是先平仓再开新仓位，保持持仓。
                        await run_option_management_stages(
                            self._options_strategy_deps(
                                {"options_roll_positions", "options_close_positions"}
                            ),
                            account_summary,
                            portfolio_positions,
                            options_enabled,
                        )
                        close_stage_handled = True
                    else:
                        await run_option_management_stages(
                            self._options_strategy_deps({"options_roll_positions"}),
                            account_summary,
                            portfolio_positions,
                            options_enabled,
                        )
                elif stage_id == "options_close_positions":
                    if close_stage_handled:
                        continue
                    await run_option_management_stages(
                        self._options_strategy_deps({"options_close_positions"}),
                        account_summary,
                        portfolio_positions,
                        options_enabled,
                    )
                elif stage_id in {
                    "equity_regime_rebalance",
                    "equity_buy_rebalance",
                    "equity_sell_rebalance",
                }:
                    await run_equity_rebalance_stages(
                        self._equity_strategy_deps({stage_id}),
                        account_summary,
                        portfolio_positions,
                    )
                elif stage_id in post_stage_ids:
                    await run_post_stages(
                        self._post_strategy_deps({stage_id}),
                        account_summary,
                        portfolio_positions,
                    )

                if stage_id in pre_management_trade_stage_ids:
                    positions_might_be_stale = True

            if self.dry_run:
                log.warning("Dry run enabled, no trades will be executed.")

                self.orders.print_summary()
            else:
                # 如果非dry-run模式，提交订单
                self.submit_orders()

                try:
                    await self.ibkr.wait_for_submitting_orders(self.trades.records())
                except RuntimeError as exc:
                    # DAY orders can remain working at the broker after submission.
                    # Keep running and let later status checks/logs report open orders.
                    log.warning(f"Order submission wait timed out: {exc}")

                # 在订单提交后，经过一段延迟，重新获取市场价格，缩窄买卖价差（tighten spread），提高成交概率。
                await self.adjust_prices()

                try:
                    await self.ibkr.wait_for_submitting_orders(self.trades.records())
                except RuntimeError as exc:
                    log.warning(f"Post-adjust order submission wait timed out: {exc}")
                working_statuses = {"PendingSubmit", "PreSubmitted", "Submitted"}
                incomplete_trades = [
                    trade
                    for trade in self.trades.records()
                    if trade and not trade.isDone()
                ]
                still_working = [
                    trade
                    for trade in incomplete_trades
                    if getattr(trade.orderStatus, "status", "") in working_statuses
                ]
                unexpected_state = [
                    trade for trade in incomplete_trades if trade not in still_working
                ]
                filled_state = [
                    trade for trade in incomplete_trades if getattr(trade.orderStatus, "status", "") in {"Filled"}
                ]
                open_orders = ", ".join(
                    f"{trade.contract.symbol} (OrderId: {trade.order.orderId}, status={getattr(trade.orderStatus, 'status', 'UNKNOWN')})"
                    for trade in still_working
                )
                if open_orders:
                    log.info(
                        "Run completed with working submitted orders still open at broker: "
                        f"{open_orders}"
                    )
                    send_markdown(print_ding_orders([trade for trade in still_working], "已提交订单"))
                if filled_state:
                    send_markdown(print_ding_orders([trade for trade in filled_state], "已成交订单"))
                if unexpected_state:
                    unexpected_orders = ", ".join(
                        f"{trade.contract.symbol} (OrderId: {trade.order.orderId}, status={getattr(trade.orderStatus, 'status', 'UNKNOWN')})"
                        for trade in unexpected_state
                    )
                    log.warning(
                        "Run completed with non-working incomplete orders at broker: "
                        f"{unexpected_orders}"
                    )
            # Cya = See ya = See you
            log.info("ThetaGang is done, shutting down! Cya next time. :sparkles:")
        except:
            had_error = True
            log.error("ThetaGang terminated with error...")
            raise

        finally:
            if(self.dry_run):
                if self.data_store:
                    self.data_store.record_event("run_end", {"success": not had_error})
                self.completion_future.set_result(True)
                return
            self.completion_future.set_result(True)
            # console.print(f"[bold green]订单状态监控中 (按 Ctrl+C 退出)...[/bold green]\n")
            # # 等待中断信号
            # shutdown_event = asyncio.Event()
            # def shutdown_handler():
            #     console.print("\n[bold yellow]收到退出信号，正在关闭...[/bold yellow]")
            #     shutdown_event.set()
            # loop = asyncio.get_running_loop()
            # loop.add_signal_handler(signal.SIGINT, shutdown_handler)
            # loop.add_signal_handler(signal.SIGTERM, shutdown_handler)
            # await shutdown_event.wait()
            # self.completion_future.set_result(True)

    async def showPortfolio(self):
        # print(Pretty(self.ibkr.ib.wrapper, expand_all=True, indent_guides=True, max_length=5))
        # print('init')
        (account_summary, portfolio_positions) = await self.summarize_account()


    async def check_puts(
        self, portfolio_positions: Dict[str, List[PortfolioItem]]
    ) -> Tuple[List[Any], List[Any], Group]:
        return await self.options_engine.check_puts(portfolio_positions)

    async def check_calls(
        self, portfolio_positions: Dict[str, List[PortfolioItem]]
    ) -> Tuple[List[Any], List[Any], Group]:
        return await self.options_engine.check_calls(portfolio_positions)

    # 获取最大新合约数(受maximum_new_contracts_percent限制)
    async def get_maximum_new_contracts_for(
        self,
        symbol: str,
        primary_exchange: str,
        account_summary: Dict[str, AccountValue],
    ) -> int:
        total_buying_power = self.get_buying_power(account_summary)
        # 新合约最大购买力 = 账户总购买力 * maximum_new_contracts_percent(目前是5%)
        # 这样做的好处是: 一次不要写超过这个数量的合约。这有助于通过随着时间的推移（可能还有到期）分散合约布局来避免聚集，以保护自己免受大幅波动的影响。
        max_buying_power = (
            self.config.strategies.wheel.defaults.target.maximum_new_contracts_percent
            * total_buying_power
        )
        ticker = await self.ibkr.get_ticker_for_stock(
            symbol,
            primary_exchange,
        )
        price = midpoint_or_market_price(ticker)
        return max([1, round((max_buying_power / price) // 100)])

    async def check_for_uncovered_positions(
        self,
        account_summary: Dict[str, AccountValue],
        portfolio_positions: Dict[str, List[PortfolioItem]],
    ) -> Tuple[Table, List[Tuple[str, str, int, int]]]:
        self._sync_options_engine_state()
        return await self.options_engine.check_for_uncovered_positions(
            account_summary, portfolio_positions
        )

    async def write_calls(self, calls: List[Any]) -> None:
        self._sync_options_engine_state()
        await self.options_engine.write_calls(calls)

    async def write_puts(
        self, puts: List[Tuple[str, str, int, Optional[float]]]
    ) -> None:
        self._sync_options_engine_state()
        await self.options_engine.write_puts(puts)

    def get_primary_exchange(self, symbol: str) -> str:
        return self.config.portfolio.symbols[symbol].primary_exchange

    def _buying_power_with_margin(
        self, account_summary: Dict[str, AccountValue], margin_usage: float
    ) -> int:
        return math.floor(float(account_summary["NetLiquidation"].value) * margin_usage)

    def _resolve_margin_usage(self, resolver_name: str) -> float:
        fallback_raw = self.config.runtime.account.margin_usage
        fallback = (
            float(fallback_raw)
            if isinstance(fallback_raw, (int, float))
            and not isinstance(fallback_raw, bool)
            else 1.0
        )
        resolver = getattr(self.config, resolver_name, None)
        if not callable(resolver):
            return fallback
        try:
            resolved = resolver()
        except Exception:
            return fallback
        if isinstance(resolved, bool) or not isinstance(resolved, (int, float)):
            return fallback
        return float(resolved)

    def get_wheel_buying_power(self, account_summary: Dict[str, AccountValue]) -> int:
        margin_usage = self._resolve_margin_usage("wheel_margin_usage")
        return self._buying_power_with_margin(account_summary, margin_usage)

    def get_regime_buying_power(self, account_summary: Dict[str, AccountValue]) -> int:
        margin_usage = self._resolve_margin_usage("regime_margin_usage")
        return self._buying_power_with_margin(account_summary, margin_usage)

    def get_buying_power(self, account_summary: Dict[str, AccountValue]) -> int:
        return self.get_wheel_buying_power(account_summary)

    def midpoint_or_market_price(self, ticker: Ticker) -> float:
        return float(midpoint_or_market_price(ticker))

    def format_weight_info(
        self,
        symbol: str,
        position_values: Dict[str, float],
        weight_base_value: float,
    ) -> Tuple[str, str]:
        symbol_configs = resolve_symbol_configs(
            self.config, context="portfolio weight formatting"
        )
        return self.options_engine.format_weight_info(
            symbol, position_values, weight_base_value, symbol_configs
        )

    async def check_if_can_write_puts(
        self,
        account_summary: Dict[str, AccountValue],
        portfolio_positions: Dict[str, List[PortfolioItem]],
    ) -> Tuple[Table, Table, List[Tuple[str, str, int, Optional[float]]]]:
        self._sync_options_engine_state()
        return await self.options_engine.check_if_can_write_puts(
            account_summary, portfolio_positions
        )

    async def _get_regime_proxy_series(
        self,
        symbols: List[str],
        lookback_days: int,
        cooldown_days: int,
        weights_override: Optional[Dict[str, float]] = None,
    ) -> Tuple[List[date], List[float], Dict[str, List[float]]]:
        return await self.regime_engine._get_regime_proxy_series(
            symbols, lookback_days, cooldown_days, weights_override
        )

    async def _get_regime_aligned_closes(
        self,
        symbols: List[str],
        lookback_days: int,
        cooldown_days: int,
    ) -> Tuple[List[date], Dict[str, List[float]]]:
        return await self.regime_engine._get_regime_aligned_closes(
            symbols, lookback_days, cooldown_days
        )

    async def _get_last_regime_rebalance_time(
        self, symbols: List[str]
    ) -> Optional[datetime]:
        return await self.regime_engine._get_last_regime_rebalance_time(symbols)

    def _cooldown_elapsed(self, last_rebalance: datetime, cooldown_days: int) -> bool:
        return self.regime_engine._cooldown_elapsed(last_rebalance, cooldown_days)

    async def check_regime_rebalance_positions(
        self,
        account_summary: Dict[str, AccountValue],
        portfolio_positions: Dict[str, List[PortfolioItem]],
    ) -> Tuple[Table, List[Tuple[str, str, int]]]:
        return await self.regime_engine.check_regime_rebalance_positions(
            account_summary, portfolio_positions
        )

    async def execute_regime_rebalance_orders(
        self, orders: List[Tuple[str, str, int]]
    ) -> None:
        await self.equity_engine.execute_regime_rebalance_orders(orders)

    async def check_buy_only_positions(
        self,
        account_summary: Dict[str, AccountValue],
        portfolio_positions: Dict[str, List[PortfolioItem]],
    ) -> Tuple[Table, List[Tuple[str, str, int]]]:
        return await self.equity_engine.check_buy_only_positions(
            account_summary, portfolio_positions
        )

    async def execute_buy_orders(self, buy_orders: List[Tuple[str, str, int]]) -> None:
        await self.equity_engine.execute_buy_orders(buy_orders)

    async def check_sell_only_positions(
        self,
        account_summary: Dict[str, AccountValue],
        portfolio_positions: Dict[str, List[PortfolioItem]],
    ) -> Tuple[Table, List[Tuple[str, str, int]]]:
        return await self.equity_engine.check_sell_only_positions(
            account_summary, portfolio_positions
        )

    async def execute_sell_orders(
        self, sell_orders: List[Tuple[str, str, int]]
    ) -> None:
        await self.equity_engine.execute_sell_orders(sell_orders)

    async def close_puts(self, puts: List[PortfolioItem]) -> None:
        await self.options_engine.close_puts(puts)

    async def roll_puts(
        self,
        puts: List[PortfolioItem],
        account_summary: Dict[str, AccountValue],
    ) -> List[PortfolioItem]:
        return await self.options_engine.roll_puts(puts, account_summary)

    async def close_calls(self, calls: List[PortfolioItem]) -> None:
        await self.options_engine.close_calls(calls)

    async def roll_calls(
        self,
        calls: List[PortfolioItem],
        account_summary: Dict[str, AccountValue],
        portfolio_positions: Dict[str, List[PortfolioItem]],
    ) -> List[PortfolioItem]:
        return await self.options_engine.roll_calls(
            calls, account_summary, portfolio_positions
        )

    async def close_positions(self, right: str, positions: List[PortfolioItem]) -> None:
        await self.options_engine.close_positions(right, positions)

    async def roll_positions(
        self,
        positions: List[PortfolioItem],
        right: str,
        account_summary: Dict[str, AccountValue],
        portfolio_positions: Optional[Dict[str, List[PortfolioItem]]] = None,
    ) -> List[PortfolioItem]:
        return await self.options_engine.roll_positions(
            positions, right, account_summary, portfolio_positions
        )

    async def do_vix_hedging(
        self,
        account_summary: Dict[str, AccountValue],
        portfolio_positions: Dict[str, List[PortfolioItem]],
    ) -> None:
        await self.post_engine.do_vix_hedging(account_summary, portfolio_positions)

    def calc_pending_cash_balance(self) -> float:
        return self.post_engine.calc_pending_cash_balance()

    async def do_cashman(
        self,
        account_summary: Dict[str, AccountValue],
        portfolio_positions: Dict[str, List[PortfolioItem]],
    ) -> None:
        await self.post_engine.do_cashman(account_summary, portfolio_positions)

    def submit_orders(self) -> None:
        for contract, order, intent_id in self.orders.records():
            self.trades.submit_order(contract, order, intent_id=intent_id)
        self.trades.print_summary()

    #在订单提交后，经过一段延迟，重新获取市场价格，缩窄买卖价差（tighten spread），提高成交概率。
    async def adjust_prices(self) -> None:
        if (
            all(
                [
                    not self.config.portfolio.symbols[symbol].adjust_price_after_delay
                    for symbol in self.config.portfolio.symbols
                ]
            )
            or self.trades.is_empty()
        ):
            log.warning("Skipping order price adjustments...")
            return

        delay = random.randrange(
            self.config.runtime.orders.price_update_delay[0],
            self.config.runtime.orders.price_update_delay[1],
        )
        log.notice(f'延迟{delay}秒检查订单是否完成！')
        await self.ibkr.wait_for_orders_complete(self.trades.records(), delay)

        unfilled = [
            (idx, trade)
            for idx, trade in enumerate(self.trades.records())
            if trade
            and trade.contract.symbol in self.config.portfolio.symbols
            and self.config.portfolio.symbols[
                trade.contract.symbol
            ].adjust_price_after_delay
            and not trade.isDone()
        ]

        for idx, trade in unfilled:
            try:
                # Bound midpoint price requests so repricing never blocks run termination.
                ticker = await asyncio.wait_for(
                    self.ibkr.get_ticker_for_contract(
                        trade.contract,
                        required_fields=[TickerField.MIDPOINT],
                        optional_fields=[TickerField.MARKET_PRICE],
                    ),
                    timeout=self.config.runtime.ib_async.api_response_wait_time,
                )

                (contract, order) = (trade.contract, trade.order)
                updated_price = np.sign(float(order.lmtPrice or 0)) * max(
                    [
                        (
                            self.config.runtime.orders.minimum_credit
                            if order.action == "BUY"
                            and float(order.lmtPrice or 0) <= 0.0
                            else 0.0
                        ),
                        math.fabs(
                            round(
                                (float(order.lmtPrice or 0) + ticker.midpoint()) / 2.0,
                                2,
                            )
                        ),
                    ]
                )

                if trade.contract.symbol == "VIX":
                    # Round VIX prices according to contract specifications
                    updated_price = self.order_ops.round_vix_price(updated_price)

                # We only want to tighten spreads, not widen them. If the
                # resulting price change would increase the spread, we'll
                # skip it.
                if would_increase_spread(order, updated_price):
                    log.warning(
                        f"Skipping order for {contract.symbol}"
                        f" with old lmtPrice={dfmt(float(order.lmtPrice or 0))} updated lmtPrice={dfmt(updated_price)}, because updated price would increase spread"
                    )
                    return

                # Check if the updated price is actually any different
                # before proceeding, and make sure the signs match so we
                # don't switch a credit to a debit or vice versa.
                if float(order.lmtPrice or 0) != updated_price and np.sign(
                    float(order.lmtPrice or 0)
                ) == np.sign(updated_price):
                    log.info(
                        f"{contract.symbol}: Resubmitting {order.action} {contract.secType} order with old lmtPrice={dfmt(float(order.lmtPrice or 0))} updated lmtPrice={dfmt(updated_price)}"
                    )

                    # For some reason, we need to create a new order object
                    # and populate the fields rather than modifying the
                    # existing order in-place (janky).
                    order = LimitOrder(
                        order.action,
                        order.totalQuantity,
                        float(updated_price),
                        orderId=order.orderId,
                        algoStrategy=order.algoStrategy,
                        algoParams=order.algoParams,
                    )

                    # resubmit the order and it will be placed back to the
                    # original position in the queue
                    self.trades.submit_order(contract, order, idx)

                    log.info(f"{contract.symbol}: Order updated, order={order}")
            except (
                asyncio.TimeoutError,
                RuntimeError,
                RequiredFieldValidationError,
            ) as exc:
                log.warning(
                    f"Couldn't generate midpoint price for {trade.contract}, skipping repricing"
                )
                if self.data_store:
                    self.data_store.record_event(
                        "order_price_adjustment_skipped",
                        {
                            "symbol": getattr(trade.contract, "symbol", ""),
                            "secType": getattr(trade.contract, "secType", ""),
                            "reason": type(exc).__name__,
                        },
                    )
                continue
    # 计算卖出期权时的波动率阈值
    # 优先基于sigma(波动率)进行计算阈值，如果 write_threshold_sigma 没有配置，就使用 write_threshold
    async def get_write_threshold(
        self, ticker: Ticker, right: str
    ) -> tuple[float, float]:
        '''
            获取卖期权的阈值
            返回一个元组，元组中第一个元素是最小波动值，第二个元素是当前波动值
        '''
        assert ticker.contract is not None
        close_price = self.get_close_price(ticker)
        absolute_daily_change = math.fabs(ticker.marketPrice() - close_price)

        threshold_sigma = self.config.get_write_threshold_sigma(
            ticker.contract.symbol,
            right,
        )
        if threshold_sigma:
            # 历史收益率的标准差 (Standard Deviation of Returns)，用于衡量价格的波动率
            hist_prices = await self.ibkr.request_historical_data(
                ticker.contract,
                self.config.strategies.wheel.defaults.constants.daily_stddev_window,
            )
            # np.array 将一个Python列表转换为一维NumPy数组
            # np.log 计算数组中每个元素的自然对数（以e为底）
            #        在金融分析中，它常用于计算连续复利收益率（Log Returns），
            #        因为连续复利收益率具有良好的数学性质
            # np.diff 计算沿指定轴的第n阶离散差分
            #         在金融中，np.diff 可以用来计算价格的绝对变化量，但更常用的是计算收益率
            # np.std 计算数组元素的标准差。ddof=1表示样本差。
            #        标准差是衡量数据分散程度的重要指标。
            #        在金融领域，它是衡量资产价格或收益率波动率（Volatility）的核心指标，
            #        波动率是评估风险的关键因素。
            # np.exp 计算数组中每个元素的自然指数（e的幂次方）
            #        exp 是 log 的逆运算。在金融中，如果你有对数收益率，可以用 exp 函数将其转换回价格比率
            log_prices = np.log(np.array([p.close for p in hist_prices]))
            stddev = np.std(np.diff(log_prices), ddof=1)

            return (
                close_price * (np.exp(stddev) - 1).astype(float) * threshold_sigma,
                absolute_daily_change,
            )

        threshold_perc = self.config.get_write_threshold_perc(
            ticker.contract.symbol,
            right,
        )
        return (threshold_perc * close_price, absolute_daily_change)
