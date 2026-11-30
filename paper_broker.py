from typing import Dict, List
import config
from trade_logger import (
    get_open_trades, get_account_balance, update_account_balance,
    log_trade_entry, log_trade_exit, update_stop_loss, log_equity_snapshot
)
from risk_manager import calculate_position_size, validate_setup_institutional_gate
from data_engine import get_stock_data, get_latest_price
from ntfy_notifier import notify_buy, notify_target_hit, notify_stop_loss_hit, notify_trailing_sl

def execute_paper_buy(setup: Dict) -> bool:
    return execute_paper_trade(setup)

def execute_paper_trade(setup: Dict) -> bool:
    """
    Simulates buying a stock in Paper Trading mode.
    Deducts capital, logs the trade, and creates a risk-managed position.
    """
    symbol = setup["symbol"]
    entry_price = setup["entry_price"]
    stop_loss = setup["stop_loss"]
    target_price = setup["target_price"]
    
    # Check if already holding this symbol in local DB or MegaBull
    open_trades = get_open_trades()
    for t in open_trades:
        if t["symbol"] == symbol:
            print(f"Already holding an active position in {symbol}. Skipping duplicate entry.")
            return False
            
    if getattr(config, "MEGABULL_ENABLED", False):
        try:
            from megabull_broker import get_holdings
            mb_holdings = get_holdings()
            clean_sym = symbol.replace(".NS", "").replace(".BO", "").strip()
            for h in mb_holdings:
                if h.get("instrumentName") == clean_sym and h.get("qty", 0) > 0:
                    print(f"Already holding {clean_sym} in MegaBull ({h.get('qty')} shares). Skipping duplicate entry.")
                    return False
        except Exception as mb_chk_err:
            print(f"[MegaBull Holding Check Warning] {mb_chk_err}")
            
    # Day Trader Skill Institutional Gate: Time Machine Probability & Strict R:R
    gate_passed, gate_reason, tm_info = validate_setup_institutional_gate(setup)
    if not gate_passed:
        print(f"[INSTITUTIONAL GATE BLOCK] {symbol}: {gate_reason}")
        return False
        
    # Calculate position size
    direction = setup.get("direction", "BUY")
    trade_type = setup.get("trade_type", "SWING")
    approved, qty, reason = calculate_position_size(entry_price, stop_loss, trade_type=trade_type, direction=direction, confluence_score=setup.get("confluence_score", 75.0))
    if not approved:
        print(f"Order rejected for {symbol}: {reason}")
        return False
        
    cost = qty * entry_price
    current_balance = get_account_balance()
    update_account_balance(current_balance - cost)
    
    trade_id = log_trade_entry(
        symbol=symbol,
        entry_price=entry_price,
        quantity=qty,
        stop_loss=stop_loss,
        target_price=target_price,
        notes=setup.get("reason", setup.get("pattern", "")),
        strategy=setup.get("trade_type", setup.get("pattern", "SWING"))
    )
    
    # Synchronize order to MegaBull app if enabled
    if getattr(config, "MEGABULL_ENABLED", False):
        try:
            from megabull_broker import place_order as mb_place_order
            order_dir = setup.get("direction", "BUY")
            mb_res = mb_place_order(symbol, qty, order_dir, entry_price)
            if mb_res and "id" in mb_res:
                print(f"[MegaBull] Successfully synced BUY order ID: {mb_res['id']} to MegaBull account!")
        except Exception as mb_err:
            print(f"[MegaBull Order Sync Error] {mb_err}")

    notify_buy({
        "symbol": symbol,
        "entry_price": entry_price,
        "quantity": qty,
        "stop_loss": stop_loss,
        "target_price": target_price,
        "pattern": setup.get("pattern", "Zone Bounce"),
        "confluence_score": setup.get("confluence_score", 75)
    })
    print(f"[PAPER ORDER EXECUTED] Bought {qty} shares of {symbol} at Rs. {entry_price} (Target: Rs. {target_price}, SL: Rs. {stop_loss})")
    return True

def monitor_and_manage_positions():
    """
    Loops through all active open positions:
    - Automatically syncs latest positions from MegaBull
    - Checks whether Stop-Loss or Target was triggered during today's price action
    - Dynamically trails Stop-Loss to Breakeven (Cost) once 1R profit is achieved
    - Trails further using 20 EMA to maximize profits
    """
    # 2-Way Sync with MegaBull before monitoring
    if getattr(config, "MEGABULL_ENABLED", False):
        try:
            from megabull_broker import sync_megabull_to_db
            sync_megabull_to_db()
        except Exception as sync_err:
            print(f"[MegaBull Pre-Monitor Sync Error] {sync_err}")

    open_trades = get_open_trades()

    # Daily Profit Target Stop & Trailing Lock & Max Daily Loss Cap
    try:
        from daily_profit_locker import check_daily_profit_locking_status
        lock_status, lock_reason, lock_state = check_daily_profit_locking_status()
        if lock_status == "SHUTDOWN" and open_trades:
            print(f"[Daily Profit Locker Square-Off] {lock_reason} -> Auto closing all {len(open_trades)} positions!")
            for t_item in open_trades:
                t_id = t_item["id"]
                t_sym = t_item["symbol"]
                t_qty = t_item["quantity"]
                t_dir = t_item.get("direction", "BUY")
                cur_p = get_latest_price(t_sym) or float(t_item["entry_price"])
                side = "BUY" if t_dir == "SELL" else "SELL"
                log_trade_exit(t_id, cur_p, f"Daily Profit Locker Auto-Exit: {lock_reason}")
                if getattr(config, "MEGABULL_ENABLED", False):
                    try:
                        from megabull_broker import place_order as mb_place_order
                        mb_place_order(t_sym, t_qty, side, cur_p, current_ltp=cur_p)
                    except Exception as err:
                        print(f"[MegaBull Shutdown Order Error] {err}")
            return
    except Exception as lock_err:
        print(f"[Daily Profit Locker Check Warning] {lock_err}")
            
    if not open_trades:
        print("No open swing positions currently to monitor.")
        return
        
    print(f"Monitoring {len(open_trades)} active positions...")
    total_invested = 0.0
    unrealized_pnl = 0.0
    
    for trade in open_trades:
        symbol = trade["symbol"]
        trade_id = trade["id"]
        entry_price = float(trade["entry_price"])
        stop_loss = float(trade["stop_loss"])
        target_price = float(trade["target_price"])
        qty = int(trade["quantity"])
        invested = entry_price * qty
        total_invested += invested
        
        df = get_stock_data(symbol, period="1y", interval="1d")
        if df is None or df.empty:
            continue
            
        today = df.iloc[-1]
        today_high = float(today["High"])
        today_low = float(today["Low"])
        today_close = float(today["Close"])
        direction = trade.get("direction", "BUY")
        current_price = get_latest_price(symbol) or today_close
        pos_pnl = (current_price - entry_price) * qty if direction == "BUY" else (entry_price - current_price) * qty
        unrealized_pnl += pos_pnl
        
        # 1. Check Stop Loss Hit against live current market price
        sl_hit = (current_price >= stop_loss) if direction == "SELL" else (current_price <= stop_loss)
        if sl_hit:
            exit_price = current_price
            pnl = (entry_price - exit_price) * qty if direction == "SELL" else (exit_price - entry_price) * qty
            pnl_pct = ((entry_price - exit_price) / entry_price) * 100.0 if direction == "SELL" else ((exit_price - entry_price) / entry_price) * 100.0
            log_trade_exit(trade_id, exit_price, "Stop Loss Triggered")
            
            # Sync exit to MegaBull app (cover short with BUY, or sell long with SELL)
            exit_side = "BUY" if direction == "SELL" else "SELL"
            if getattr(config, "MEGABULL_ENABLED", False):
                try:
                    from megabull_broker import place_order as mb_place_order
                    mb_place_order(symbol, qty, exit_side, exit_price)
                except Exception as mb_err:
                    print(f"[MegaBull SL Exit Sync Error] {mb_err}")

            notify_stop_loss_hit(trade, exit_price, pnl)
            print(f"[STOP-LOSS HIT] on {symbol} at Rs. {exit_price} (P&L: Rs. {round(pnl, 2)})")
            continue
            
        # 2. Check Target Hit against live current market price
        tgt_hit = (current_price <= target_price) if direction == "SELL" else (current_price >= target_price)
        if tgt_hit:
            exit_price = current_price
            pnl = (entry_price - exit_price) * qty if direction == "SELL" else (exit_price - entry_price) * qty
            pnl_pct = ((entry_price - exit_price) / entry_price) * 100.0 if direction == "SELL" else ((exit_price - entry_price) / entry_price) * 100.0
            log_trade_exit(trade_id, exit_price, "Target Reached")
            
            exit_side = "BUY" if direction == "SELL" else "SELL"
            if getattr(config, "MEGABULL_ENABLED", False):
                try:
                    from megabull_broker import place_order as mb_place_order
                    mb_place_order(symbol, qty, exit_side, exit_price)
                except Exception as mb_err:
                    print(f"[MegaBull Target Exit Sync Error] {mb_err}")

            notify_target_hit(trade, exit_price, pnl)
            print(f"[TARGET REACHED] on {symbol} at Rs. {exit_price} (P&L: +Rs. {round(pnl, 2)})")
            continue

        # 2b. Target-Bound Holding: Do NOT prematurely kill winning trades at 3:15 PM.
        # Only square off at 3:15 PM IF trade is in a deep loss breach, otherwise give room for full graph target!
        is_intraday = trade.get("strategy") == "INTRADAY" or "INTRADAY" in str(trade.get("notes", ""))
        now_ist = config.get_ist_now()
        if is_intraday and direction == "SELL" and now_ist.hour >= 15 and now_ist.minute >= 25:
            # Short positions must close before market close (Exchange rule)
            exit_price = current_price
            exit_side = "BUY"
            pnl = (entry_price - exit_price) * qty
            log_trade_exit(trade_id, exit_price, "Intraday Short EOD Close")
            if getattr(config, "MEGABULL_ENABLED", False):
                try:
                    from megabull_broker import place_order as mb_place_order
                    mb_place_order(symbol, qty, exit_side, exit_price)
                except Exception as mb_err:
                    print(f"[MegaBull Short EOD Sync Error] {mb_err}")
            print(f"[INTRADAY SHORT EOD] {symbol} Covered at Rs. {exit_price} (P&L: Rs. {round(pnl, 2)})")
            continue
            
        # 3. Dynamic Trailing Stop Loss Management
        if config.TRAILING_STOP_ENABLED:
            initial_risk = entry_price - float(trade["original_sl"])
            one_r_level = entry_price + initial_risk
            
            # Step A: Move to Breakeven (Entry Price) once 1R profit reached
            if today_high >= one_r_level and stop_loss < entry_price:
                new_sl = round(entry_price * 1.002, 2) # Slightly above cost to cover brokerage/charges
                update_stop_loss(trade_id, new_sl, "Moved SL to Breakeven (Cost)")
                notify_trailing_sl(symbol, stop_loss, new_sl, today_close)
                print(f"[TRAILING SL] {symbol}: Profit > 1R. Moved Stop Loss to Cost (Rs. {new_sl})")
                stop_loss = new_sl
                
            # Step B: Trail with 20 EMA once in strong profit
            ema20 = float(today["EMA_20"])
            if today_close > one_r_level and ema20 > stop_loss and ema20 < today_close:
                new_sl = round(ema20 * 0.995, 2)
                if new_sl > stop_loss:
                    update_stop_loss(trade_id, new_sl, f"Trailed SL using 20 EMA (Rs. {new_sl})")
                    notify_trailing_sl(symbol, stop_loss, new_sl, today_close)
                    print(f"[TRAILING SL] {symbol}: Trailed Stop Loss to Rs. {new_sl} using 20 EMA")
                    stop_loss = new_sl



        # Step C: Smart Trailing & Jackpot Runner (User Approved Strategy)
        # 1. Zero-Risk Guarantee: Once profit reaches +₹1,000, move SL to Breakeven (+0.2% buffer)
        if pos_pnl >= getattr(config, "SMART_TRAILING_BREAKEVEN", 1000.0):
            be_sl = round(entry_price * 1.002, 2) if direction == "BUY" else round(entry_price * 0.998, 2)
            if (direction == "BUY" and be_sl > stop_loss) or (direction == "SELL" and be_sl < stop_loss):
                update_stop_loss(trade_id, be_sl, "Zero-Risk Breakeven Activated (+0.2%)")
                notify_trailing_sl(symbol, stop_loss, be_sl, current_price)
                print(f"[BREAKEVEN ZERO-RISK] {symbol}: Profit +Rs. {round(pos_pnl, 2)}. Moved SL to Rs. {be_sl}")
                stop_loss = be_sl

        # 2. Jackpot Runner Lock: At +₹2,500 and above, trail SL to lock 70% of gains, leaving 30% runner for ₹10,000 - ₹15,000+!
        if pos_pnl >= getattr(config, "SMART_TRAILING_RUNNER", 2500.0):
            locked_gain = pos_pnl * 0.70
            trail_sl = round(entry_price + (locked_gain / qty), 2) if direction == "BUY" else round(entry_price - (locked_gain / qty), 2)
            if (direction == "BUY" and trail_sl > stop_loss) or (direction == "SELL" and trail_sl < stop_loss):
                update_stop_loss(trade_id, trail_sl, f"Smart Trailing: Locked 70% Gain (+Rs. {round(locked_gain, 2)})")
                notify_trailing_sl(symbol, stop_loss, trail_sl, current_price)
                print(f"[JACKPOT RUNNER TRAIL] {symbol}: Profit +Rs. {round(pos_pnl, 2)}. Trailing SL to Rs. {trail_sl} (Locked: +Rs. {round(locked_gain, 2)})")
                stop_loss = trail_sl

        # Step D: Target Day (Wednesday, Oct 21) Full Cash Square-Off at 03:15 PM
        now_ist = config.get_ist_now()
        target_deadline = getattr(config, "TARGET_DEADLINE", "2026-11-23")
        if now_ist.strftime("%Y-%m-%d") >= target_deadline and now_ist.hour >= 15 and now_ist.minute >= 10:
            exit_price = today_close
            exit_side = "BUY" if direction == "SELL" else "SELL"
            pnl = (entry_price - exit_price) * qty if direction == "SELL" else (exit_price - entry_price) * qty
            log_trade_exit(trade_id, exit_price, "Wednesday Target Day Full Cash Conversion")
            if getattr(config, "MEGABULL_ENABLED", False):
                try:
                    from megabull_broker import place_order as mb_place_order
                    mb_place_order(symbol, qty, exit_side, exit_price)
                except Exception as mb_err:
                    print(f"[MegaBull Wednesday Full Cash Exit Error] {mb_err}")
            notify_target_hit(trade, exit_price, pnl)
            print(f"[WEDNESDAY TARGET DAY EXIT] {symbol} {exit_side} at Rs. {exit_price} (P&L: Rs. {round(pnl, 2)}) -> Converted to Free Cash!")
    
        # Step E: Mandatory Daily Intraday Square-Off at 03:15 PM
        if trade.get("strategy") == "INTRADAY" or "INTRADAY" in str(trade.get("notes", "")):
            now_ist = config.get_ist_now()
            if now_ist.hour >= 15 and now_ist.minute >= 15:
                exit_price = current_price
                exit_side = "BUY" if direction == "SELL" else "SELL"
                pnl = (entry_price - exit_price) * qty if direction == "SELL" else (exit_price - entry_price) * qty
                log_trade_exit(trade_id, exit_price, "Intraday EOD 03:15 PM Auto Square-Off")
                if getattr(config, "MEGABULL_ENABLED", False):
                    try:
                        from megabull_broker import place_order as mb_place_order
                        mb_place_order(symbol, qty, exit_side, exit_price, current_ltp=current_price)
                    except Exception as mb_err:
                        print(f"[MegaBull 03:15 PM Square-Off Exit Error] {mb_err}")
                notify_target_hit(trade, exit_price, pnl)
                print(f"[INTRADAY EOD EXIT] {symbol} {exit_side} at Rs. {exit_price} (PnL: Rs. {round(pnl, 2)})")
                continue

    # Save daily portfolio snapshot
    log_equity_snapshot(total_invested, unrealized_pnl, len(open_trades))
