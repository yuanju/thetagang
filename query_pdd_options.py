#!/usr/bin/env python3
"""查询 PDD 期权历史数据并保存到本地"""

import asyncio
import os
from datetime import datetime, timedelta
from pathlib import Path

import click
import pandas as pd
from ib_async import IB, Contract, Option
from rich.console import Console

console = Console()


async def connect_ibkr(client_id: int = 2, port: int = 4001, account: str | None = None) -> IB:
    """连接到 IBKR TWS/IBGW"""
    ib = IB()
    await ib.connectAsync("127.0.0.1", port, clientId=client_id, account=account)
    return ib


async def get_pdd_expirations(ib: IB) -> list[str]:
    """获取 PDD 所有可用的期权到期日"""
    contract = Option("PDD", "", 0, "P", "SMART", currency="USD")
    qualified = await ib.qualifyContractsAsync(contract)
    if not qualified:
        raise ValueError("无法标准化 PDD 期权合约")
    contract = qualified[0]

    # reqSecDefOptParams 返回期权链信息
    params = await ib.reqSecDefOptParamsAsync(
        underlyingSymbol="PDD",
        exchange="SMART",
        underlyingSecType="STK",
        underlyingConId=contract.conId,
    )

    expirations = set()
    for param in params:
        expirations.update(param.expirations)

    return sorted(expirations)


async def get_option_history(
    ib: IB,
    symbol: str,
    expiry: str,
    strike: float,
    right: str,
    duration: timedelta,
) -> pd.DataFrame:
    """获取单个期权合约的历史 K 线数据"""
    contract = Option(symbol, expiry, strike, right, "SMART", currency="USD")
    qualified = await ib.qualifyContractsAsync(contract)
    if not qualified:
        console.print(f"[yellow]无法标准化合约: {symbol} {expiry} {strike} {right}[/yellow]")
        return pd.DataFrame()
    contract = qualified[0]

    console.print(f"  查询: {contract.localSymbol}")

    bars = await ib.reqHistoricalDataAsync(
        contract,
        endDateTime="",
        durationStr=str(int(duration.total_seconds())) + " S",
        barSizeSetting="1 day",
        whatToShow="TRADES",
        useRTH=True,
        formatDate=1,
    )

    if not bars:
        return pd.DataFrame()

    df = pd.DataFrame(bars)
    df["symbol"] = symbol
    df["expiry"] = expiry
    df["strike"] = strike
    df["right"] = right
    df["conId"] = contract.conId

    return df


async def fetch_all_pdd_options(ib: IB, duration: timedelta, output_path: Path):
    """获取所有 PDD 期权的历史数据"""
    console.print("[bold cyan]获取 PDD 期权到期日列表...[/bold cyan]")
    expirations = await get_pdd_expirations(ib)
    console.print(f"[green]找到 {len(expirations)} 个到期日[/green]")

    # 只保留过去一年内的到期日
    one_year_ago = datetime.now() - timedelta(days=365)
    valid_expirations = [e for e in expirations if datetime.strptime(e, "%Y%m%d") >= one_year_ago]
    console.print(f"[green]一年内有 {len(valid_expirations)} 个到期日[/green]")

    all_data = []
    for expiry in valid_expirations:
        # 查询该到期日的期权链信息
        params = await ib.reqSecDefOptParamsAsync(
            underlyingSymbol="PDD",
            exchange="SMART",
            underlyingSecType="STK",
            underlyingConId=0,
        )

        # 找到对应 expiry 的期权链
        for param in params:
            if expiry in param.expirations:
                for strike in param.strikes:
                    # 查询 Call
                    df_call = await get_option_history(ib, "PDD", expiry, strike, "C", duration)
                    if not df_call.empty:
                        all_data.append(df_call)

                    # 查询 Put
                    df_put = await get_option_history(ib, "PDD", expiry, strike, "P", duration)
                    if not df_put.empty:
                        all_data.append(df_put)

                break

        # 避免请求过快
        await asyncio.sleep(0.2)

    if all_data:
        result_df = pd.concat(all_data, ignore_index=True)
        result_df["date"] = pd.to_datetime(result_df["date"])
        result_df = result_df.sort_values(["expiry", "strike", "right", "date"])

        result_df.to_excel(output_path, index=False)
        console.print(f"[bold green]已保存 {len(result_df)} 条数据到 {output_path}[/bold green]")
        console.print(f"  期权数: {result_df['conId'].nunique()}")
        console.print(f"  日期范围: {result_df['date'].min().date()} ~ {result_df['date'].max().date()}")
    else:
        console.print("[bold yellow]未获取到任何数据[/bold yellow]")


@click.command()
@click.option(
    "--client-id",
    default=2,
    type=int,
    help="客户端ID (default: 2)",
)
@click.option(
    "--port",
    default=4001,
    type=int,
    help="TWS/IBGW 端口 (default: 4001 for IBGW paper, 7497 for TWS)",
)
@click.option(
    "--account",
    default="U15981136",
    type=str,
    help="账户 ID",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(path_type=Path),
    default=None,
    help="输出文件路径 (default: ~/Downloads/pdd_options_history.xlsx)",
)
def main(client_id: int, port: int, account: str, output: Path | None):
    """
    查询 PDD 过去一年的期权历史数据并保存到本地

    示例:
        python query_pdd_options.py --port 4001
    """
    if output is None:
        output = Path.home() / "Downloads" / "pdd_options_history.xlsx"

    output.parent.mkdir(parents=True, exist_ok=True)

    duration = timedelta(days=365)

    async def run():
        try:
            console.print(f"[bold blue]连接到 IBKR...[/bold blue]")
            ib = await connect_ibkr(client_id, port, account)
            console.print(f"[bold green]已连接![/bold green]")

            await fetch_all_pdd_options(ib, duration, output)

            ib.disconnect()

        except Exception as e:
            console.print(f"[bold red]错误: {e}[/bold red]")
            raise

    asyncio.run(run())


if __name__ == "__main__":
    main()