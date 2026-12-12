"""Binance order events: fires when an order on the owner's account fills or ends.

Signed reads with the trigger owner's own saved credential, resolved exactly
as the ``binance_orders`` tool resolves it (this source reads what that tool
reads), so the one-record, caller-owned, no-env rules of the Binance tools
apply here unchanged.

Why it reads per symbol: an order can be placed and completely filled between
two polls, and the open-order list alone would never show it. The order
history read (``allOrders`` from the last seen order id) does, but Binance
serves that per symbol only. So a trigger names its symbols and is complete
for them. Three reads cover everything, per symbol:

- the open orders (still working, with how far each has filled);
- every order newer than the newest one seen so far (any status);
- one lookup per order that was open at the last check and is in neither of
  the above (it filled, was cancelled or expired), capped per check, the
  remainder carried to the next check.

The saved state is, per symbol, the next order id to read from and the
orders known to be open with their filled quantity. It moves only after
every request for that symbol succeeded, so a failed check loses nothing: the
next one derives the same events again.

Where "from now on" starts: at creation (``initial_state``), so an order that
fills in the seconds before the first poll is reported. A symbol added later,
or an account change, starts at the first poll that sees it.

The credential is read from the vault at most once per ``_CREDENTIAL_TTL``
per (user, account), not once per poll: every vault read writes audit rows,
and a poll every 30 seconds would write thousands a day per trigger. The
cached copy lives in this process only and is dropped by any failed check, so
a replaced key is picked up on the next poll after Binance refuses the old one.
Creation never uses or fills the cache: it must judge the key as saved now.
"""

import logging
import time
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from . import SourceSetupRefused, register_source
from ._binance import DELAY_NOTE, REPORTS_ONLY_NOTE, choice, symbol_problem, unknown_setting
from .base import BaseTriggerSource

logger = logging.getLogger(__name__)

_MAX_SYMBOLS = 5
#: Lookups of orders that stopped being open, per check. A cancel-all can end
#: dozens at once; the rest wait one poll rather than spend the rate limit.
_MAX_LOOKUPS = 20
_PAGE_SIZE = 1000
_EVENT_SETS = ("fills", "fills_and_cancels", "all")
_WORKING = ("NEW", "PARTIALLY_FILLED", "PENDING_NEW", "PENDING_CANCEL")
_ENDED = {"CANCELED": "canceled", "EXPIRED": "expired", "EXPIRED_IN_MATCH": "expired", "REJECTED": "rejected"}
_ENDED_WORD = {"canceled": "cancelled", "expired": "expired", "rejected": "rejected"}
_ENDED_REST = {"canceled": "was cancelled", "expired": "expired", "rejected": "was rejected"}
#: The tool whose credential grant this source reads under.
_READS_AS_TOOL = "binance_orders"
#: Seconds a resolved credential is reused before the vault is asked again.
_CREDENTIAL_TTL = 300.0
#: ``(user_id, account)`` -> ``(good until, credential)``, this process only.
_CREDENTIALS: Dict[Tuple[str, str], Tuple[float, Any]] = {}
#: Binance's "invalid symbol": the one error that is about one symbol only.
_INVALID_SYMBOL = -1121
#: Answers that mean the KEY is the problem (wrong key, IP or permission;
#: bad signature; unauthorised). Only these refuse a new trigger: everything
#: else Binance can answer (rate limit, timeout, clock) passes with time.
_KEY_REFUSALS = (-2015, -2014, -1022, -1002)


def _client(account: str, user_id: str) -> Any:
    """A signed client for ``user_id``'s own ``account`` credential."""
    from ...tools import binance_client

    now = time.monotonic()
    for stale in [key for key, (until, _credential) in list(_CREDENTIALS.items()) if until <= now]:
        _CREDENTIALS.pop(stale, None)  # a secret is not kept past its five minutes
    key = (user_id, account)
    cached = _CREDENTIALS.get(key)
    if cached is None:
        credential = binance_client.resolve_credential(
            account, tool_name=_READS_AS_TOOL, config={"configurable": {"user_id": user_id}}
        )
        cached = (time.monotonic() + _CREDENTIAL_TTL, credential)
        _CREDENTIALS[key] = cached
    return binance_client.BinanceClient(account, cached[1])


def _baseline(client: Any, symbol: str) -> dict:
    """Where ``symbol`` stands now: nothing before this is ever reported.

    The history read comes first, so an order placed between the two reads is
    known as open, never missed.
    """
    latest = client.signed("GET", "spot", "/api/v3/allOrders", {"symbol": symbol, "limit": 1})
    working = client.signed("GET", "spot", "/api/v3/openOrders", {"symbol": symbol})
    return {
        "next_id": int(latest[-1]["orderId"]) + 1 if latest else 0,
        "open": {str(row["orderId"]): str(row.get("executedQty") or "0") for row in working},
    }


def _parse(config: dict) -> Tuple[str, List[str], str]:
    """``(account, symbols, events)`` from ``config``, or a ValueError naming what is wrong."""
    from ...tools.binance_client import ACCOUNTS, normalize_symbol

    problem = unknown_setting(config, BinanceOrdersSource.config_schema)
    if problem:
        raise ValueError(problem)
    account = choice(config, "account", ACCOUNTS)
    raw = config.get("symbols")
    if isinstance(raw, str):
        parts = raw.replace(";", ",").split(",")
    elif isinstance(raw, (list, tuple)):
        parts = [str(item) for item in raw]
    else:
        parts = []
    symbols: List[str] = []
    for part in parts:
        if part.strip():
            symbol = normalize_symbol(part)
            if symbol not in symbols:
                symbols.append(symbol)
    if not symbols:
        raise ValueError(
            f'symbols is required: one to {_MAX_SYMBOLS} symbols, comma separated, for example "BTCUSDT,ETHUSDT".'
        )
    if len(symbols) > _MAX_SYMBOLS:
        raise ValueError(
            f"at most {_MAX_SYMBOLS} symbols per trigger (got {len(symbols)}); create a second trigger for the rest."
        )
    return account, symbols, choice(config, "events", _EVENT_SETS, "fills")


def _dec(raw: Any) -> Decimal:
    try:
        return Decimal(str(raw))
    except (ArithmeticError, TypeError, ValueError):
        return Decimal(0)


class BinanceOrdersSource(BaseTriggerSource):
    """Poll-based order events for named spot symbols on one Binance account."""

    name = "binance_orders"
    description = (
        "Binance order events on your own account: fires when an order on the named symbols fills "
        "or partly fills (a take profit, a stop loss, a limit entry), and optionally when one is "
        "cancelled, expires or is placed. Every order on those symbols is seen, including one "
        "placed and filled between two checks. Uses the trigger owner's saved Binance credential "
        f"for that account. {DELAY_NOTE} {REPORTS_ONLY_NOTE}"
    )
    category = "finance"
    icon = "sort"
    requires_auth = "Binance API key"
    setup_guide = (
        "Get told when your orders fill.\n\n"
        "Name the **account** (live, demo or testnet) and up to five **symbols**. Every order on "
        "those symbols is reported when it fills or partly fills, whoever placed it (the agent, "
        "you in the Binance app). **events** widens that to cancelled and expired orders, or to "
        "newly placed ones as well.\n\n"
        "Needs a Binance credential for that account saved in Settings > Connections (the same "
        "one the Binance tools use).\n\n"
        f"{DELAY_NOTE} {REPORTS_ONLY_NOTE}"
    )
    template_variables = [
        "summary", "account", "symbol", "event", "status", "side", "order_type", "role", "order_id",
        "order_list_id", "quantity", "filled_quantity", "new_fill_quantity", "average_price",
        "quote_amount", "limit_price", "trigger_price", "updated_at",
    ]
    example_config = {"account": "demo", "symbols": "BTCUSDT,ETHUSDT"}
    creation_note = f"{DELAY_NOTE} {REPORTS_ONLY_NOTE}"
    default_prompt_template = (
        "[Binance order event] {summary}\n"
        "(Last change on Binance: {updated_at} UTC. Order events are checked about every 30 "
        "seconds, so this reached you up to about 30 seconds after it happened, longer if the "
        "trigger was cooling down or this thread was busy.)"
    )

    config_schema: Dict[str, Any] = {
        "account": {
            "type": "string",
            "description": (
                "Which account's orders: live (real money), demo or testnet (paper money). "
                "Needs that account's credential saved (the one the Binance tools use)"
            ),
            "required": True,
            "enum": ["live", "demo", "testnet"],
            "strict": True,
            "order": 1,
        },
        "symbols": {
            "type": "string",
            "description": (
                f"One to {_MAX_SYMBOLS} spot symbols to watch, comma separated, for example "
                '"BTCUSDT,ETHUSDT". Orders on other symbols are not reported'
            ),
            "required": True,
            "placeholder": "BTCUSDT,ETHUSDT",
            "order": 2,
        },
        "events": {
            "type": "string",
            "description": (
                "fills: complete and partial fills. fills_and_cancels: also orders that ended "
                "without filling (cancelled, expired, rejected; this includes the other half of a "
                "take profit / stop loss pair when one half fills). all: also newly placed orders"
            ),
            "required": False,
            "default": "fills",
            "enum": list(_EVENT_SETS),
            "strict": True,
            "order": 3,
        },
    }

    # -- saving -------------------------------------------------------------

    def validate_config(self, config: dict) -> Tuple[bool, str]:
        try:
            account, symbols, _events = _parse(config)
        except ValueError as exc:
            return False, str(exc)
        for symbol in symbols:
            problem = symbol_problem(account, "spot", symbol)
            if problem:
                return False, problem
        return True, "ok"

    # -- polling ------------------------------------------------------------

    def initial_state(self, config: dict, user_id: str = "", thread_id: Optional[str] = None) -> dict:
        from ...tools.binance_client import BinanceError, BinanceSetupError, client_for

        account, symbols, _events = _parse(config)
        try:
            # Read from the vault, not the cache: this judges the key as it
            # is saved right now (an owner who just fixed it is not told the
            # old one is still wrong).
            client = client_for(account, tool_name=_READS_AS_TOOL, config={"configurable": {"user_id": user_id}})
            return {"account": account, "symbols": {symbol: _baseline(client, symbol) for symbol in symbols}}
        except BinanceSetupError as exc:
            raise SourceSetupRefused(str(exc)) from None
        except BinanceError as exc:
            if exc.code not in _KEY_REFUSALS:
                # Binance did not answer, or answered with something that
                # passes (rate limit, timeout, clock): not a reason to refuse
                # the trigger. The first poll takes the starting point.
                logger.warning("binance_orders source: no starting point at creation (%s); the first poll takes it", exc)
                return {}
            raise SourceSetupRefused(
                f"Binance refused a read of your {account} account's orders, so this trigger would "
                f"never fire: {exc}"
            ) from None

    def check(
        self,
        config: dict,
        state: dict,
        user_id: str = "",
        thread_id: str | None = None,
    ) -> List[dict]:
        try:
            return self._check(config, state, user_id)
        except Exception:
            # Whatever went wrong, the next check asks the vault afresh: a key
            # that was replaced or revoked must not live on in the cache.
            _CREDENTIALS.pop((user_id, str(config.get("account") or "").strip().lower()), None)
            raise

    def _check(self, config: dict, state: dict, user_id: str) -> List[dict]:
        from ...tools.binance_client import BinanceError

        account, symbols, wanted = _parse(config)
        client = _client(account, user_id)
        saved = state.get("symbols") if state.get("account") == account else None
        saved = saved if isinstance(saved, dict) else {}
        budget = [_MAX_LOOKUPS]
        events: List[dict] = []
        tracked: Dict[str, dict] = {}
        unlisted: List[str] = []

        for symbol in symbols:
            before = saved.get(symbol)
            before = before if isinstance(before, dict) else {}
            try:
                if "next_id" in before:
                    tracked[symbol], found = self._changes(client, account, symbol, before, wanted, budget)
                    events.extend(found)
                else:
                    tracked[symbol] = _baseline(client, symbol)  # first sight: report nothing
            except BinanceError as exc:
                if exc.code != _INVALID_SYMBOL:
                    raise
                # Binance stopped listing this one symbol. The others are
                # still watched; this one keeps its place for if it returns,
                # and its owner is told once, by an event, not by a failing
                # trigger (which would slow the other symbols' checks to one
                # in ten and re-alert after every fill).
                unlisted.append(symbol)
                if not before.get("unlisted"):
                    events.append(self._unlisted_event(account, symbol))
                tracked[symbol] = {**before, "unlisted": True}

        if len(unlisted) == len(symbols):
            # Nothing left to watch: that is a failing trigger, and it says which symbols.
            raise BinanceError(
                f"Binance no longer lists {', '.join(unlisted)} on the {account} exchange (invalid symbol), "
                "so this trigger has nothing to watch. Change its symbols or delete it.",
                code=_INVALID_SYMBOL,
            )
        # Every request for the symbols above succeeded: only now does the
        # saved state move. Only this source's own keys are written; the
        # trigger manager keeps its own (``trigger_id``) in the same dict.
        state.update({"account": account, "symbols": tracked})
        if events:
            logger.info("binance_orders source: %d event(s) on the %s account", len(events), account)
        return events

    @staticmethod
    def _unlisted_event(account: str, symbol: str) -> dict:
        from ...tools.binance_client import account_stamp, utc_minute

        event = dict.fromkeys(BinanceOrdersSource.template_variables, "")
        event.update(
            summary=(
                f"{account_stamp(account)} Binance no longer lists {symbol} (it answers \"invalid symbol\"), so "
                f"this trigger cannot watch its orders any more. Its other symbols are still watched. Remove "
                f"{symbol} from the trigger's symbols."
            ),
            account=account,
            symbol=symbol,
            event="symbol_unavailable",
            updated_at=utc_minute(int(time.time() * 1000)),
        )
        return event

    def _changes(
        self, client: Any, account: str, symbol: str, before: dict, wanted: str, budget: List[int]
    ) -> Tuple[dict, List[dict]]:
        """``(new saved state, events)`` for one symbol the last check knew.

        ``budget[0]`` is the number of single-order lookups this check may
        still make, shared by all its symbols.
        """
        from ...tools.binance_client import BinanceError

        known: Dict[str, str] = dict(before.get("open") or {})
        next_id = int(before.get("next_id") or 0)
        working = client.signed("GET", "spot", "/api/v3/openOrders", {"symbol": symbol})
        if any(int(row["orderId"]) < next_id and str(row["orderId"]) not in known for row in working):
            # An open order older than everything seen, yet never seen: the
            # exchange's order ids started over (the testnet is wiped about
            # monthly). Nothing saved for this symbol means anything now.
            logger.warning("binance_orders source: order ids on %s (%s) started over; starting again", symbol, account)
            return _baseline(client, symbol), []
        newer = client.signed(
            "GET", "spot", "/api/v3/allOrders", {"symbol": symbol, "orderId": next_id, "limit": _PAGE_SIZE}
        )
        if account == "testnet" and not newer and next_id > 0:
            # The same wipe with nothing resting: orders placed after it fill
            # at once under ids below the marker and would never be read. On
            # a quiet check, the newest order no longer being the one last
            # seen is the sign. (Testnet only: it costs a request per check.)
            latest = client.signed("GET", "spot", "/api/v3/allOrders", {"symbol": symbol, "limit": 1})
            if not latest or int(latest[-1]["orderId"]) < next_id - 1:
                logger.warning("binance_orders source: order history on %s (testnet) started over; starting again", symbol)
                return _baseline(client, symbol), []
        # Read later wins: the history read is the fresher of the two.
        current: Dict[int, dict] = {int(row["orderId"]): row for row in working}
        current.update({int(row["orderId"]): row for row in newer})
        still_open: Dict[str, str] = {}
        for order_id in sorted(int(key) for key in known):
            if order_id in current:
                continue
            if budget[0] <= 0:
                still_open[str(order_id)] = known[str(order_id)]  # looked up by the next check
                continue
            budget[0] -= 1
            try:
                current[order_id] = client.signed(
                    "GET", "spot", "/api/v3/order", {"symbol": symbol, "orderId": order_id}
                )
            except BinanceError as exc:
                if exc.code != -2013:
                    raise
                # Binance no longer knows the order: nothing to report or track.
                logger.info("binance_orders source: order %s on %s is gone from Binance", order_id, symbol)

        events: List[dict] = []
        for order_id in sorted(current):
            row = current[order_id]
            event = self._event(account, row, known.get(str(order_id)), wanted, current)
            if event:
                events.append(event)
            if row.get("status") in _WORKING:
                still_open[str(order_id)] = str(row.get("executedQty") or "0")
        tracked = {
            "next_id": max([next_id] + [int(row["orderId"]) + 1 for row in newer]),
            "open": still_open,
        }
        return tracked, events

    @staticmethod
    def _event(
        account: str, row: dict, seen_filled: Optional[str], wanted: str, current: Dict[int, dict]
    ) -> Optional[dict]:
        """The one event this order's change calls for, or None.

        ``seen_filled`` is the filled quantity the last check saw, None for an
        order that check did not know.
        """
        from ...tools.binance_client import account_stamp, describe_order, fmt, order_role, utc_minute

        status = str(row.get("status") or "")
        filled = _dec(row.get("executedQty"))
        newly = filled - _dec(seen_filled or 0)
        role = order_role(row)
        subject = role.capitalize() if role else "Order"
        if status == "FILLED":
            kind, headline = "filled", f"{subject} filled"
        elif newly > 0:
            # A fill is the news under every event set, whatever became of
            # the rest of the order: an event called "canceled" would hide it.
            kind, headline = "partially_filled", f"{subject} partly filled ({fmt(newly)} more)"
            if status in _ENDED:
                headline += f" and the rest {_ENDED_REST[_ENDED[status]]}"
        elif status in _ENDED:
            if wanted == "fills":
                return None
            kind = _ENDED[status]
            headline = f"{subject} {_ENDED_WORD[kind]}"
        elif seen_filled is None and wanted == "all":
            kind, headline = "placed", f"New {role} order" if role else "New order"
        else:
            return None

        list_id = row.get("orderListId")
        in_list = isinstance(list_id, int) and list_id >= 0
        summary = f"{account_stamp(account)} {headline}: {describe_order(row)}."
        if in_list:
            # A take profit and stop loss placed as a pair: when one fills,
            # Binance ends the other (status EXPIRED, measured on demo). Each
            # event says so, since under "fills" the ended partner raises no
            # event of its own, and under the wider sets "expired" alone
            # would read as if the order had simply run out.
            partners = [other for other in current.values() if other.get("orderListId") == list_id]
            if kind == "filled":
                for other in partners:
                    if other.get("status") in _ENDED:
                        summary += (
                            f" Its paired {order_role(other) or 'order'} (order {other.get('orderId')}) "
                            f"was ended by the exchange ({other.get('status')})."
                        )
            elif status in _ENDED:
                for other in partners:
                    if other.get("status") == "FILLED":
                        summary += (
                            f" The exchange ended it because its paired {order_role(other) or 'order'} "
                            f"(order {other.get('orderId')}) filled."
                        )
        quote = _dec(row.get("cummulativeQuoteQty"))
        price, trigger = _dec(row.get("price")), _dec(row.get("stopPrice"))
        return {
            "summary": summary,
            "account": account,
            "symbol": str(row.get("symbol") or ""),
            "event": kind,
            "status": status,
            "side": str(row.get("side") or ""),
            "order_type": str(row.get("type") or ""),
            "role": role,
            "order_id": str(row.get("orderId")),
            "order_list_id": str(list_id) if in_list else "",
            "quantity": fmt(_dec(row.get("origQty"))),
            "filled_quantity": fmt(filled),
            "new_fill_quantity": fmt(newly),
            "average_price": fmt((quote / filled).quantize(Decimal("0.00000001"))) if filled > 0 and quote > 0 else "",
            "quote_amount": fmt(quote),
            "limit_price": fmt(price) if price > 0 else "",
            "trigger_price": fmt(trigger) if trigger > 0 else "",
            "updated_at": utc_minute(row.get("updateTime") or row.get("time")),
        }

    # -- reading ------------------------------------------------------------

    def describe_state(self, config: dict, state: dict) -> str:
        try:
            account, symbols, _events = _parse(config)
        except ValueError:
            return ""
        saved = state.get("symbols") if state.get("account") == account else None
        if not isinstance(saved, dict) or not any(symbol in saved for symbol in symbols):
            return "not checked yet"
        count = sum(len((saved.get(symbol) or {}).get("open") or {}) for symbol in symbols)
        line = (
            f"watching {', '.join(symbols)} on the {account} account: "
            f"{count} open order{'' if count == 1 else 's'} tracked"
        )
        gone = [symbol for symbol in symbols if (saved.get(symbol) or {}).get("unlisted")]
        if gone:
            line += f"; Binance no longer lists {', '.join(gone)}, so it is not watched (remove it from symbols)"
        return line

    def get_sample_event(self, config: dict) -> dict:
        account = str(config.get("account") or "demo").lower()
        return {
            "summary": (
                f"[{account.upper()}] Stop loss filled: order 90732190520, BTCUSDT SELL STOP_LOSS, "
                "quantity 0.001, trigger 44000, filled 0.001 at average 43990.5, status FILLED, "
                "order list 4989313 (stop loss leg), placed 2026-12-12 10:53 UTC. Its paired take "
                "profit (order 90732190521) was ended by the exchange (EXPIRED)."
            ),
            "account": account,
            "symbol": "BTCUSDT",
            "event": "filled",
            "status": "FILLED",
            "side": "SELL",
            "order_type": "STOP_LOSS",
            "role": "stop loss",
            "order_id": "90732190520",
            "order_list_id": "4989313",
            "quantity": "0.001",
            "filled_quantity": "0.001",
            "new_fill_quantity": "0.001",
            "average_price": "43990.5",
            "quote_amount": "43.9905",
            "limit_price": "",
            "trigger_price": "44000",
            "updated_at": "2026-12-12 11:20",
        }


register_source("binance_orders", BinanceOrdersSource)
