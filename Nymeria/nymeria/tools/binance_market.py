"""Binance market-data tools: prices, candles, order book, symbol rules.

Public data, so none of these needs an API key. Each takes the ``account``
whose exchange to read because the paper-money exchanges (``demo``,
``testnet``) keep their own order books: an agent about to trade on one should
price against that one.

Output is compact text, not JSON: these are the calls an agent repeats most,
and a candle row as ``time,o,h,l,c,v`` costs a fraction of the same row as an
object.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from langchain_core.tools import tool

from .binance_client import (
    BinanceClient,
    BinanceError,
    OrderRefused,
    SymbolRules,
    client_for,
    fmt,
    normalize_symbol,
    tool_errors,
    utc_minute,
)
from .registry import ToolGroup, register_tool_group

logger = logging.getLogger(__name__)

_MAX_TICKER_SYMBOLS = 20
_MAX_KLINES = 500
_MAX_DEPTH = 50
_MAX_SEARCH_RESULTS = 60
# The futures depth endpoint accepts only these sizes; the spot one any size.
_FUTURES_DEPTH_SIZES = (5, 10, 20, 50)

_PATHS = {
    "spot": {
        "ticker": "/api/v3/ticker/24hr",
        "klines": "/api/v3/klines",
        "depth": "/api/v3/depth",
    },
    "futures": {
        "ticker": "/fapi/v1/ticker/24hr",
        "klines": "/fapi/v1/klines",
        "depth": "/fapi/v1/depth",
        "premium": "/fapi/v1/premiumIndex",
        "book": "/fapi/v1/ticker/bookTicker",
    },
}


def _client(account: str, tool_name: str) -> BinanceClient:
    return client_for(account, tool_name=tool_name, config=None, signed=False)


def _where(market: str, account: str) -> str:
    return f"{market}, {account}"


def _compact(raw: Any) -> str:
    """A volume as a short figure (12.3K, 4.56M, 1.2B)."""
    value = Decimal(str(raw or 0))
    for limit, suffix in ((Decimal(10) ** 9, "B"), (Decimal(10) ** 6, "M"), (Decimal(10) ** 3, "K")):
        if abs(value) >= limit:
            return f"{value / limit:.2f}{suffix}"
    return fmt(value.quantize(Decimal("0.0001"))) if value % 1 else fmt(value)


def _signed_percent(raw: Any) -> str:
    value = Decimal(str(raw or 0))
    return f"{value:+.2f}%"


def _symbols_arg(symbols: str) -> list[str]:
    names = list(
        dict.fromkeys(
            normalize_symbol(part) for part in str(symbols or "").replace(";", ",").split(",") if part.strip()
        )
    )
    if not names:
        raise OrderRefused('symbols is required, for example "BTCUSDT,ETHUSDT".')
    if len(names) > _MAX_TICKER_SYMBOLS:
        raise OrderRefused(f"At most {_MAX_TICKER_SYMBOLS} symbols per call, got {len(names)}.")
    return names


def _by_symbol(rows: Any) -> dict[str, dict[str, Any]]:
    if isinstance(rows, dict):
        rows = [rows]
    return {str(row.get("symbol")): row for row in rows or [] if isinstance(row, dict)}


def _futures_rows(client: BinanceClient, kind: str, names: list[str]) -> dict[str, dict[str, Any]]:
    """One futures per-symbol endpoint for ``names``: per symbol when few, else the whole list."""
    path = _PATHS["futures"][kind]
    if len(names) <= 3:
        return _each_symbol(client, "futures", path, names)
    return _by_symbol(client.public("futures", path))


def _each_symbol(client: BinanceClient, market: str, path: str, names: list[str]) -> dict[str, dict[str, Any]]:
    """Ask per symbol, so one unknown name is reported on its line instead of failing the call."""
    rows: dict[str, dict[str, Any]] = {}
    for name in names:
        try:
            rows.update(_by_symbol(client.public(market, path, {"symbol": name})))
        except BinanceError as exc:
            if exc.code != -1121 or len(names) == 1:
                raise
    return rows


@tool
@tool_errors
def binance_ticker(
    symbols: str,
    market: Literal["spot", "futures"] = "spot",
    account: Literal["live", "demo", "testnet"] = "live",
) -> str:
    """Current price and 24-hour statistics for Binance symbols. No API key needed.

    Returns one line per symbol: last price, 24h change, high and low, best bid
    and ask, and 24h volume. For futures it adds the mark price (what
    liquidations and unrealized profit are computed from) and the funding rate.

    Args:
        symbols: Comma-separated, e.g. "BTCUSDT,ETHUSDT" (up to 20).
        market: "spot", or "futures" for USD-margined perpetual contracts.
        account: Exchange to read: "live", or the paper-money "demo" / "testnet", whose prices and rules differ. Read the one you will trade on.
    """
    names = _symbols_arg(symbols)
    client = _client(account, "binance_ticker")
    if market == "spot":
        path = _PATHS["spot"]["ticker"]
        try:
            params: dict[str, Any] = {"symbol": names[0]} if len(names) == 1 else {"symbols": names}
            stats = _by_symbol(client.public("spot", path, params))
        except BinanceError as exc:
            # The batch form rejects the whole request for one unknown symbol.
            if exc.code != -1121 or len(names) == 1:
                raise
            stats = _each_symbol(client, "spot", path, names)
        premium: dict[str, dict[str, Any]] = {}
        book: dict[str, dict[str, Any]] = {}
    else:
        stats = _futures_rows(client, "ticker", names)
        premium = _futures_rows(client, "premium", names)
        book = _futures_rows(client, "book", names)
    lines = []
    for name in names:
        row = stats.get(name)
        if row is None:
            lines.append(f"{name}: no such {market} symbol on this exchange")
            continue
        quotes = book.get(name, row)
        line = (
            f"{name}: last {fmt(row['lastPrice'])}, 24h {_signed_percent(row.get('priceChangePercent'))} "
            f"(high {fmt(row['highPrice'])}, low {fmt(row['lowPrice'])}), "
            f"bid {fmt(quotes.get('bidPrice', 0))} / ask {fmt(quotes.get('askPrice', 0))}, "
            f"24h volume {_compact(row.get('volume'))} ({_compact(row.get('quoteVolume'))} quote)"
        )
        extra = premium.get(name)
        if extra:
            funding = Decimal(str(extra.get("lastFundingRate") or 0)) * 100
            line += (
                f", mark {fmt(extra.get('markPrice', 0))}, funding {funding:+.4f}% "
                f"(next {utc_minute(extra.get('nextFundingTime', 0))} UTC)"
            )
        lines.append(line)
    return f"Binance {_where(market, account)} prices:\n" + "\n".join(lines)


@tool
@tool_errors
def binance_klines(
    symbol: str,
    interval: Literal["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w", "1M"] = "1h",
    limit: int = 48,
    market: Literal["spot", "futures"] = "spot",
    account: Literal["live", "demo", "testnet"] = "live",
    end_time: str = "",
) -> str:
    """Candlestick (OHLCV) history for one Binance symbol. No API key needed.

    Returns CSV rows, oldest first: open_time (UTC), open, high, low, close,
    volume in the base asset. The last row is usually the candle still forming,
    so its values will change.

    Args:
        symbol: Symbol without a separator, e.g. "BTCUSDT".
        interval: Candle size ("1M" is one month).
        limit: Number of candles, 1 to 500.
        market: "spot", or "futures" for USD-margined perpetual contracts.
        account: Exchange to read: "live", or the paper-money "demo" / "testnet", whose prices and rules differ. Read the one you will trade on.
        end_time: Optional UTC time the history should end at, ISO format such as "2026-12-01T00:00". Empty means now.
    """
    name = normalize_symbol(symbol)
    count = max(1, min(_MAX_KLINES, int(limit)))
    params: dict[str, Any] = {"symbol": name, "interval": interval, "limit": count}
    if end_time.strip():
        try:
            moment = datetime.fromisoformat(end_time.strip())
        except ValueError:
            raise OrderRefused(f'end_time must be an ISO time such as "2026-12-01T00:00", got {end_time!r}.') from None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        params["endTime"] = int(moment.timestamp() * 1000)
    rows = _client(account, "binance_klines").public(market, _PATHS[market]["klines"], params)
    if not rows:
        return f"No {interval} candles for {name} ({_where(market, account)}) in that range."
    body = "\n".join(
        f"{utc_minute(row[0])},{fmt(row[1])},{fmt(row[2])},{fmt(row[3])},{fmt(row[4])},{fmt(row[5])}" for row in rows
    )
    forming = int(rows[-1][6]) > int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    note = " The last row is still forming." if forming else ""
    return (
        f"{name} {interval} candles ({_where(market, account)}), {len(rows)} rows, times UTC.{note}\n"
        f"open_time,open,high,low,close,volume\n{body}"
    )


def _book_side(levels: list[list[Any]], depth: int) -> str:
    lines = []
    running = Decimal(0)
    for price, quantity, *_ in levels[:depth]:
        running += Decimal(str(quantity))
        lines.append(f"{fmt(price)},{fmt(quantity)},{fmt(running)}")
    return "\n".join(lines)


@tool
@tool_errors
def binance_order_book(
    symbol: str,
    depth: int = 10,
    market: Literal["spot", "futures"] = "spot",
    account: Literal["live", "demo", "testnet"] = "live",
) -> str:
    """Resting buy and sell orders near the price for one Binance symbol. No API key needed.

    Returns the best bid and ask, the spread, then each side as CSV rows of
    price, quantity and cumulative quantity (asks from the lowest price up,
    bids from the highest price down). Use it to judge how far a market order
    of a given size would move the price.

    Args:
        symbol: Symbol without a separator, e.g. "BTCUSDT".
        depth: Price levels per side, 1 to 50.
        market: "spot", or "futures" for USD-margined perpetual contracts.
        account: Exchange to read: "live", or the paper-money "demo" / "testnet", whose prices and rules differ. Read the one you will trade on.
    """
    name = normalize_symbol(symbol)
    levels = max(1, min(_MAX_DEPTH, int(depth)))
    request_size = levels
    if market == "futures":
        request_size = next(size for size in _FUTURES_DEPTH_SIZES if size >= levels)
    book = _client(account, "binance_order_book").public(
        market, _PATHS[market]["depth"], {"symbol": name, "limit": request_size}
    )
    bids, asks = book.get("bids") or [], book.get("asks") or []
    if not bids or not asks:
        return f"{name} order book ({_where(market, account)}) is empty on one side: {len(bids)} bids, {len(asks)} asks."
    best_bid, best_ask = Decimal(str(bids[0][0])), Decimal(str(asks[0][0]))
    spread = best_ask - best_bid
    percent = spread / best_ask * 100 if best_ask else Decimal(0)
    # Two significant figures: a liquid book's spread is thousandths of a
    # percent, which a fixed four decimals would print as zero.
    if percent > 0:
        percent = percent.quantize(Decimal(1).scaleb(percent.adjusted() - 1))
    return (
        f"{name} order book ({_where(market, account)}): best bid {fmt(best_bid)}, best ask {fmt(best_ask)}, "
        f"spread {fmt(spread)} ({fmt(percent)}%)\n"
        f"asks (price,quantity,cumulative):\n{_book_side(asks, levels)}\n"
        f"bids (price,quantity,cumulative):\n{_book_side(bids, levels)}"
    )


def _yes(flag: bool) -> str:
    return "yes" if flag else "no"


@tool
@tool_errors
def binance_symbol_info(
    symbol: str = "",
    search: str = "",
    market: Literal["spot", "futures"] = "spot",
    account: Literal["live", "demo", "testnet"] = "live",
) -> str:
    """Trading rules for a Binance symbol, or a search for symbols by asset. No API key needed.

    Give exactly one of symbol or search. With symbol it returns what an order
    must satisfy: the price step (tick size), quantity step and limits, the
    minimum order value, and which order types the symbol accepts. With search
    it lists the tradable symbols that involve an asset.

    Args:
        symbol: Symbol to describe, e.g. "BTCUSDT".
        search: Asset code or part of a symbol to look for, e.g. "SOL" lists SOLUSDT, SOLBTC and so on.
        market: "spot", or "futures" for USD-margined perpetual contracts.
        account: Exchange to read: "live", or the paper-money "demo" / "testnet", whose prices and rules differ. Read the one you will trade on.
    """
    if bool(symbol.strip()) == bool(search.strip()):
        raise OrderRefused("Give exactly one of symbol (to see its rules) or search (to find symbols).")
    client = _client(account, "binance_symbol_info")
    if search.strip():
        return _search_symbols(client, market, account, search)
    rules = client.rules(market, symbol)
    lines = [
        f"{rules.symbol} ({_where(market, account)}): {rules.base} priced in {rules.quote}, status {rules.status}",
        f"price step (tick size) {fmt(rules.tick_size)}, allowed range {fmt(rules.min_price)} to {fmt(rules.max_price)}",
        f"quantity step {fmt(rules.step_size)}, min {fmt(rules.min_qty)}, max {fmt(rules.max_qty)} {rules.base}"
        + (f" (market orders max {fmt(rules.market_max_qty)})" if rules.market_max_qty > 0 else ""),
        f"minimum order value {fmt(rules.min_notional)} {rules.quote}"
        + ("" if rules.min_notional_applies_to_market else " (not applied to market orders)"),
        f"order types: {', '.join(sorted(rules.order_types)) or 'none listed'}",
    ]
    if rules.buy_price_band[1] > 0 and rules.sell_price_band[1] > 0:
        lines.append(
            f"price band (limit and trigger prices): a buy from {fmt(rules.buy_price_band[0])}x to "
            f"{fmt(rules.buy_price_band[1])}x, a sell from {fmt(rules.sell_price_band[0])}x to "
            f"{fmt(rules.sell_price_band[1])}x "
            f"of the {rules.average_price_minutes}-minute average price"
        )
    if market == "spot":
        lines.append(
            f"order lists: OCO {_yes(rules.oco_allowed)}, entry with attached exits {_yes(rules.oto_allowed)}; "
            f"trailing stop distance {_trailing_ranges(rules)}"
        )
    if rules.max_orders:
        caps = f"open orders allowed at once: {rules.max_orders}"
        if rules.max_algo_orders or rules.max_order_lists:
            caps += (
                f", of which {rules.max_algo_orders} trigger orders (stop loss, take profit, trailing stop) "
                f"and {rules.max_order_lists} order lists"
            )
        if rules.max_amends:
            caps += f"; an order's quantity can be reduced in place {rules.max_amends} times"
        lines.append(caps)
    return "\n".join(lines)


def _trailing_ranges(rules: SymbolRules) -> str:
    def span(bounds: tuple[int, int]) -> str:
        return f"{fmt(Decimal(bounds[0]) / 100)}% to {fmt(Decimal(bounds[1]) / 100)}%"

    below, above = rules.trailing_below, rules.trailing_above
    if not rules.trailing_allowed or not (below[1] or above[1]):
        return "not allowed"
    if below == above:
        return span(below)
    return f"{span(below)} for a sell stop or a buy take profit, {span(above)} for a buy stop or a sell take profit"


def _search_symbols(client: BinanceClient, market: str, account: str, search: str) -> str:
    needle = "".join(ch for ch in search.upper() if ch.isalnum())
    if not needle:
        raise OrderRefused('search needs an asset code or part of a symbol, e.g. "SOL".')
    listing = [row for row in client.symbol_list(market) if row["status"] == "TRADING"]
    if market == "futures":
        # The futures list also carries dated delivery contracts (BTCUSDT_260327),
        # which these tools do not trade.
        listing = [row for row in listing if "PERPETUAL" in row["contract"]]

    def rank(row: dict[str, str]) -> int:
        if row["base"] == needle:
            return 0
        if row["quote"] == needle:
            return 1
        return 2 if needle in row["symbol"] else 3

    matches = sorted((row for row in listing if rank(row) < 3), key=lambda row: (rank(row), row["symbol"]))
    if not matches:
        raise BinanceError(f'No tradable {market} symbol on the {account} exchange matches "{needle}".')
    shown = matches[:_MAX_SEARCH_RESULTS]
    more = f" (showing {len(shown)} of {len(matches)}; narrow the search)" if len(matches) > len(shown) else ""
    return (
        f'{len(matches)} tradable {_where(market, account)} symbols match "{needle}"{more}:\n'
        + ", ".join(row["symbol"] for row in shown)
    )


BINANCE_MARKET_TOOLS = [
    binance_ticker,
    binance_klines,
    binance_order_book,
    binance_symbol_info,
]

register_tool_group(ToolGroup(name="binance_market", tools=tuple(BINANCE_MARKET_TOOLS)))
