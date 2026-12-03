import os
import time
import json
import io
import hmac
import hashlib
import signal
import sys
import queue
import threading
import requests
import pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from datetime import datetime, timezone, timedelta, time as dt_time
from delta_rest_client import DeltaRestClient, OrderType


class DeltaEMABot:
    def __init__(self):
        # 1. API Config & Constants
        self.session = requests.Session()
        self.TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or ""
        self.TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID") or ""
        self.last_tg_dashboard_msg = ""
        self.current_ip = "Fetching..."
        self.ip_monitor_started = False

        # --- Telegram Async Queue (background thread, trading logic never waits for Telegram) ---
        self.tg_session = requests.Session()
        self.tg_queue = queue.Queue(maxsize=50)
        threading.Thread(target=self._tg_worker, daemon=True).start()

        self.DELTA_LIVE_URL = "https://api.india.delta.exchange"
        self.CANDLE_API_URL = f"{self.DELTA_LIVE_URL}/v2/history/candles"
        self.API_KEY = os.getenv("DELTA_API_KEY") or ""
        self.SECRET_KEY = os.getenv("DELTA_API_SECRET") or ""

        self.client = DeltaRestClient(
            base_url=self.DELTA_LIVE_URL,
            api_key=self.API_KEY,
            api_secret=self.SECRET_KEY
        )

        self.PRODUCT_SYMBOL = "XAUTUSD"
        self.EMA_LEN = 21
        self.RISK_REWARD = 2.1

        # Fixed Absolute Path + Auto Backup + Permanent History
        self.BASE_DIR = os.path.dirname(os.path.abspath(__file__))
        self.STATE_FILE = os.path.join(self.BASE_DIR, "bot_state.json")
        self.BACKUP_FILE = os.path.join(self.BASE_DIR, "bot_state.json.bak")
        self.daily_history = {}
        self.trade_history = []
        self.app_logs = []
        self.MAX_LOGS = 10
        self.IST = timezone(timedelta(hours=5, minutes=30))

        # 2. Dynamic State Variables
        self.trade_state = 0
        self.position_filled = False
        self.setup_bar_time = None
        self.current_position_size = 0
        self.pending_entry = 0.0
        self.pending_limit_price = 0.0
        self.active_sl = 0.0
        self.active_tp = 0.0
        self.lowest_since_setup = 0.0
        self.highest_since_setup = 0.0
        self.breakeven_target = 0.0
        self.highest_price_in_trade = 0.0
        self.lowest_price_in_trade = 0.0
        self.current_buffer = 20
        self.current_atr = 0.10
        self.last_signal = "None"
        self.sl_moved_to_entry = False
        self.target_1_6_hit = False
        self.target_95_hit = False
        self.active_sl_order_id = None
        self.last_used_bo_time = None
        self.active_15m_trend = "NONE"
        self.order_trigger_time = 0.0
        self.trigger_candle_time = 0.0
        self.order_revised = False
        self.active_tp_order_id = None
        self.target_price = 0.0

        # --- Daily Trade Limits & Risk Management Variables ---
        self.daily_date = ""
        self.daily_wins = 0
        self.daily_losses = 0
        self.daily_bes = 0
        self.trades_after_2_bes = 0
        self.trade_blocked_today = False

        # --- Prevent Double Close & Retry Tracking ---
        self.close_order_placed = False
        self.close_order_time = 0.0
        self.zero_reads = 0

        # --- Caching & Rate-Limit Optimization ---
        self.last_sync_time = 0.0
        self.last_15m_fetch_time = 0.0
        self.last_df_15 = None
        self._last_saved_state = ""

        # Fetch product ID after client is initialized
        self.CURRENT_PRODUCT_ID = self.get_correct_product_id(self.PRODUCT_SYMBOL)

    # ----------------------------------------------------------------------
    # LIVE IP MONITOR
    # ----------------------------------------------------------------------
    def fetch_public_ip(self):
        for url in ["https://api.ipify.org", "https://checkip.amazonaws.com", "https://ifconfig.me/ip"]:
            try:
                r = requests.get(url, timeout=5)
                if r.status_code == 200 and r.text.strip():
                    return r.text.strip()
            except Exception:
                continue
        return None

    def _ip_monitor_loop(self):
        while True:
            time.sleep(60)
            new_ip = self.fetch_public_ip()
            if new_ip:
                self.current_ip = new_ip

    def start_ip_monitor(self):
        if not self.ip_monitor_started:
            self.ip_monitor_started = True
            threading.Thread(target=self._ip_monitor_loop, daemon=True).start()

    # ----------------------------------------------------------------------
    # TELEGRAM & LOGGING
    # ----------------------------------------------------------------------
    def _tg_enqueue(self, item):
        try:
            self.tg_queue.put_nowait(item)
        except queue.Full:
            try:
                self.tg_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.tg_queue.put_nowait(item)
            except queue.Full:
                pass

    def _tg_worker(self):
        while True:
            item = self.tg_queue.get()
            try:
                if item[0] == "msg":
                    self._tg_post_message(item[1])
                elif item[0] == "photo":
                    self._tg_post_photo(item[1], item[2])
            except Exception as e:
                print(f"⚠️ TG Worker Error: {e}")
            finally:
                self.tg_queue.task_done()

    def _tg_post_message(self, msg):
        try:
            url = f"https://api.telegram.org/bot{self.TELEGRAM_BOT_TOKEN}/sendMessage"
            payload = {"chat_id": self.TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "Markdown"}
            res = self.tg_session.post(url, data=payload, timeout=5)
            if res.status_code != 200:
                payload.pop("parse_mode", None)
                self.tg_session.post(url, data=payload, timeout=5)
        except Exception as e:
            print(f"⚠️ TG Msg Error: {e}")

    def _tg_post_photo(self, caption, photo_bytes):
        try:
            url = f"https://api.telegram.org/bot{self.TELEGRAM_BOT_TOKEN}/sendPhoto"
            payload = {"chat_id": self.TELEGRAM_CHAT_ID, "caption": caption, "parse_mode": "Markdown"}
            files = {"photo": ("chart.png", io.BytesIO(photo_bytes), "image/png")}
            res = self.tg_session.post(url, data=payload, files=files, timeout=5)
            if res.status_code != 200:
                payload.pop("parse_mode", None)
                self.tg_session.post(url, data=payload, files={"photo": ("chart.png", io.BytesIO(photo_bytes), "image/png")}, timeout=5)
        except Exception as e:
            print(f"⚠️ TG Photo Error: {e}")

    def send_telegram_message(self, msg):
        if not self.TELEGRAM_BOT_TOKEN or not self.TELEGRAM_CHAT_ID:
            return
        is_critical = any(k in msg for k in ["Daily Block", "*Alert:*"])
        if self.trade_blocked_today and not is_critical:
            return
        self._tg_enqueue(("msg", msg))

    def send_telegram_photo(self, caption=""):
        if self.trade_blocked_today or not self.TELEGRAM_BOT_TOKEN or not self.TELEGRAM_CHAT_ID:
            return
        try:
            # matplotlib main thread-e render hoy, shudhu upload background thread-e jay
            buf = io.BytesIO()
            plt.savefig(buf, format='png', bbox_inches='tight')
            self._tg_enqueue(("photo", caption, buf.getvalue()))
        except Exception as e:
            print(f"⚠️ TG Photo Error: {e}")

    def add_log(self, msg):
        lm = f"[{datetime.now(self.IST).strftime('%d-%m-%Y %I:%M:%S %p')}] {msg}"
        if not self.app_logs or msg not in self.app_logs[-1]:
            self.app_logs.append(lm)
            trigger_keywords = ["🚀", "🎯", "🔻", "🛑", "✅", "❌", "🔎", "🚫", "🛡️", "🔄", "⚠️", "⚡"]
            if any(k in msg for k in trigger_keywords):
                self.send_telegram_message(f"🔔 *Trade Alert:*\n`{lm}`")
        if len(self.app_logs) > self.MAX_LOGS:
            self.app_logs.pop(0)

    # ----------------------------------------------------------------------
    # API METHODS
    # ----------------------------------------------------------------------
    def get_correct_product_id(self, symbol):
        try:
            for p in self.client.get_products():
                if p['symbol'] == symbol:
                    return p['id']
            return None
        except Exception as e:
            self.add_log(f"❌ প্রোডাক্ট লিস্ট এরর: {e}")
            return None

    def get_active_orders_direct(self, product_id):
        path = "/v2/orders"
        timestamp = str(int(time.time()))
        q = f"?product_id={product_id}&state=open"
        signature_payload = ("GET" + timestamp + path + q).encode('utf-8')
        sig = hmac.new(self.SECRET_KEY.encode('utf-8'), signature_payload, hashlib.sha256).hexdigest()
        headers = {"api-key": self.API_KEY, "timestamp": timestamp, "signature": sig}
        try:
            response = self.session.get(self.DELTA_LIVE_URL + path + q, headers=headers, timeout=5)
            if response.status_code == 200:
                data = response.json()
                if data.get("success", True):
                    return data.get("result", [])
            return None
        except Exception as e:
            print(f"⚠️ API Fetch Orders Error: {e}")
            return None

    def cancel_all_open_orders(self):
        open_orders = self.get_active_orders_direct(self.CURRENT_PRODUCT_ID)
        if isinstance(open_orders, list):
            for o in open_orders:
                try:
                    self.client.cancel_order(product_id=self.CURRENT_PRODUCT_ID, order_id=o.get('id'))
                except Exception as e:
                    print(f"⚠️ Cancel Order Error ({o.get('id')}): {e}")
        return open_orders

    def cancel_entry_orders_only(self):
        # Partial fill protection: shudhu entry order (non reduce-only, non stop) cancel kore, SL/TP jaage thake
        open_orders = self.get_active_orders_direct(self.CURRENT_PRODUCT_ID)
        if isinstance(open_orders, list):
            for o in open_orders:
                if o.get('reduce_only') == True or o.get('stop_order_type') == 'stop_loss_order':
                    continue
                try:
                    self.client.cancel_order(product_id=self.CURRENT_PRODUCT_ID, order_id=o.get('id'))
                    self.add_log("⚠️ Partial fill detected! Remaining Entry Order cancelled.")
                except Exception as e:
                    print(f"⚠️ Cancel Entry Order Error ({o.get('id')}): {e}")
        return open_orders

    def place_custom_stop_loss(self, product_id, size, side, stop_price):
        path = "/v2/orders"
        timestamp = str(int(time.time()))
        payload = {
            "product_id": product_id,
            "size": size,
            "side": side,
            "order_type": "market_order",
            "stop_price": str(round(stop_price, 2)),
            "stop_order_type": "stop_loss_order",
            "reduce_only": True
        }
        payload_str = json.dumps(payload, separators=(',', ':'))
        signature_payload = ("POST" + timestamp + path + payload_str).encode('utf-8')
        sig = hmac.new(self.SECRET_KEY.encode('utf-8'), signature_payload, hashlib.sha256).hexdigest()
        headers = {"api-key": self.API_KEY, "timestamp": timestamp, "signature": sig, "Content-Type": "application/json"}
        try:
            res = self.session.post(self.DELTA_LIVE_URL + path, headers=headers, data=payload_str, timeout=5).json()
            if res.get("success"):
                return res.get("result", {})
            self.add_log(f"⚠️ API SL Error: {res}")
            return res
        except Exception as e:
            print(f"⚠️ Place SL Func Error: {e}")
            return {}

    def place_custom_take_profit(self, product_id, size, side, limit_price):
        path = "/v2/orders"
        timestamp = str(int(time.time()))
        payload = {
            "product_id": product_id,
            "size": size,
            "side": side,
            "order_type": "limit_order",
            "limit_price": str(round(limit_price, 2)),
            "reduce_only": True
        }
        payload_str = json.dumps(payload, separators=(',', ':'))
        signature_payload = ("POST" + timestamp + path + payload_str).encode('utf-8')
        sig = hmac.new(self.SECRET_KEY.encode('utf-8'), signature_payload, hashlib.sha256).hexdigest()
        headers = {"api-key": self.API_KEY, "timestamp": timestamp, "signature": sig, "Content-Type": "application/json"}
        try:
            res = self.session.post(self.DELTA_LIVE_URL + path, headers=headers, data=payload_str, timeout=5).json()
            if res.get("success"):
                return res.get("result", {})
            self.add_log(f"⚠️ API TP Error: {res}")
            return res
        except Exception as e:
            print(f"⚠️ Place TP Func Error: {e}")
            return {}

    def place_emergency_limit_close(self, product_id, size, side, current_price):
        path = "/v2/orders"
        timestamp = str(int(time.time()))
        # 0.50 Point Buffer Logic
        limit_price = current_price - 0.50 if side == 'sell' else current_price + 0.50
        payload = {
            "product_id": product_id,
            "size": size,
            "side": side,
            "order_type": "limit_order",
            "limit_price": str(round(limit_price, 2)),
            "reduce_only": True
        }
        payload_str = json.dumps(payload, separators=(',', ':'))
        signature_payload = ("POST" + timestamp + path + payload_str).encode('utf-8')
        sig = hmac.new(self.SECRET_KEY.encode('utf-8'), signature_payload, hashlib.sha256).hexdigest()
        headers = {"api-key": self.API_KEY, "timestamp": timestamp, "signature": sig, "Content-Type": "application/json"}
        try:
            res = self.session.post(self.DELTA_LIVE_URL + path, headers=headers, data=payload_str, timeout=5).json()
            if res.get("success"):
                return res.get("result", {})
            self.add_log(f"⚠️ API Emergency Limit Error: {res}")
            return res
        except Exception as e:
            print(f"⚠️ Place Emergency Limit Func Error: {e}")
            return {}

    def fetch_live_data(self):
        try:
            params = {
                "symbol": f"MARK:{self.PRODUCT_SYMBOL}",
                "resolution": "3m",
                "start": int(time.time()) - 36000,
                "end": int(time.time())
            }
            r = self.session.get(self.CANDLE_API_URL, params=params, timeout=5)
            if r.status_code == 200 and r.json().get('result'):
                df = pd.DataFrame(r.json()['result'])
                df['time'] = df['time'].astype(int)
                df = df.sort_values('time').reset_index(drop=True)
                df[['open', 'high', 'low', 'close']] = df[['open', 'high', 'low', 'close']].astype(float)
                return df
        except Exception as e:
            print(f"⚠️ Fetch Live 3m Data Error: {e}")
        return None

    def fetch_live_data_15m(self):
        try:
            params = {
                "symbol": f"MARK:{self.PRODUCT_SYMBOL}",
                "resolution": "15m",
                "start": int(time.time()) - 200000,
                "end": int(time.time())
            }
            r = self.session.get(self.CANDLE_API_URL, params=params, timeout=5)
            if r.status_code == 200 and r.json().get('result'):
                df = pd.DataFrame(r.json()['result'])
                df['time'] = df['time'].astype(int)
                df = df.sort_values('time').reset_index(drop=True)
                df[['open', 'high', 'low', 'close']] = df[['open', 'high', 'low', 'close']].astype(float)
                return df
        except Exception as e:
            print(f"⚠️ Fetch Live 15m Data Error: {e}")
        return None

    # ----------------------------------------------------------------------
    # STATE MANAGEMENT
    # ----------------------------------------------------------------------
    def reset_trade_variables(self):
        self.trade_state = 0
        self.position_filled = False
        self.active_sl_order_id = None
        self.active_tp_order_id = None
        self.target_price = 0.0
        self.target_95_hit = False
        self.sl_moved_to_entry = False
        self.close_order_placed = False
        self.close_order_time = 0.0
        self.highest_price_in_trade = 0.0
        self.lowest_price_in_trade = 0.0
        self.order_revised = False
        self.zero_reads = 0

    def _fmt_ist(self, ts):
        if not ts:
            return None
        try:
            return datetime.fromtimestamp(float(ts), tz=self.IST).strftime("%d-%m-%Y %I:%M:%S %p")
        except Exception:
            return None

    def _atomic_write(self, filepath, text_data):
        tmp_file = f"{filepath}.tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            f.write(text_data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(tmp_file, filepath)
        except OSError:
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(text_data)

    def save_state(self):
        state_data = {
            "trade_state": self.trade_state,
            "position_filled": self.position_filled,
            "setup_bar_time": self.setup_bar_time,
            "setup_bar_time_ist": self._fmt_ist(self.setup_bar_time),
            "pending_entry": self.pending_entry,
            "pending_limit_price": self.pending_limit_price,
            "active_sl": self.active_sl,
            "active_tp": self.active_tp,
            "active_sl_order_id": self.active_sl_order_id,
            "lowest_since_setup": self.lowest_since_setup,
            "highest_since_setup": self.highest_since_setup,
            "current_position_size": self.current_position_size,
            "last_signal": self.last_signal,
            "breakeven_target": self.breakeven_target,
            "sl_moved_to_entry": self.sl_moved_to_entry,
            "target_1_6_hit": self.target_1_6_hit,
            "target_95_hit": self.target_95_hit,
            "highest_price_in_trade": self.highest_price_in_trade,
            "lowest_price_in_trade": self.lowest_price_in_trade,
            "last_used_bo_time": self.last_used_bo_time,
            "current_buffer": self.current_buffer,
            "active_15m_trend": self.active_15m_trend,
            "order_trigger_time": self.order_trigger_time,
            "order_trigger_time_ist": self._fmt_ist(self.order_trigger_time),
            "trigger_candle_time": self.trigger_candle_time,
            "order_revised": self.order_revised,
            "active_tp_order_id": self.active_tp_order_id,
            "target_price": self.target_price,
            # Save Daily Metrics
            "daily_date": self.daily_date,
            "daily_wins": self.daily_wins,
            "daily_losses": self.daily_losses,
            "daily_bes": self.daily_bes,
            "trades_after_2_bes": self.trades_after_2_bes,
            "trade_blocked_today": self.trade_blocked_today,
            "close_order_placed": self.close_order_placed,
            "close_order_time": self.close_order_time,
            # Permanent Logs & History (Never Deleted)
            "app_logs": self.app_logs,
            "daily_history": self.daily_history,
            "trade_history": self.trade_history
        }
        try:
            core_snapshot = json.dumps(
                state_data,
                default=lambda o: o.item() if hasattr(o, "item") else str(o)
            )
            if core_snapshot == self._last_saved_state:
                return
            output_data = {
                "last_updated_ist": datetime.now(self.IST).strftime("%d-%m-%Y %I:%M:%S %p"),
                **state_data
            }
            pretty_json = json.dumps(
                output_data,
                indent=4,
                ensure_ascii=False,
                default=lambda o: o.item() if hasattr(o, "item") else str(o)
            )
            self._atomic_write(self.STATE_FILE, pretty_json)
            self._atomic_write(self.BACKUP_FILE, pretty_json)
            self._last_saved_state = core_snapshot
        except Exception as e:
            self.add_log(f"⚠️ Save State Error: {e}")

    def load_state(self):
        loaded_data = None
        source_used = None
        for path in [self.STATE_FILE, self.BACKUP_FILE]:
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        loaded_data = json.load(f)
                    source_used = os.path.basename(path)
                    break
                except Exception as e:
                    print(f"⚠️ {os.path.basename(path)} read failed: {e}")
        if loaded_data is not None:
            s = loaded_data
            self.trade_state = s.get("trade_state", 0)
            self.setup_bar_time = s.get("setup_bar_time")
            self.pending_entry = s.get("pending_entry", 0.0)
            self.pending_limit_price = s.get("pending_limit_price", 0.0)
            self.active_sl = s.get("active_sl", 0.0)
            self.active_tp = s.get("active_tp", 0.0)
            self.active_sl_order_id = s.get("active_sl_order_id")
            self.position_filled = s.get("position_filled", bool(self.active_sl_order_id))
            self.lowest_since_setup = s.get("lowest_since_setup", 0.0)
            self.highest_since_setup = s.get("highest_since_setup", 0.0)
            self.current_position_size = s.get("current_position_size", 0)
            self.last_signal = s.get("last_signal", "None")
            self.breakeven_target = s.get("breakeven_target", 0.0)
            self.sl_moved_to_entry = s.get("sl_moved_to_entry", False)
            self.target_1_6_hit = s.get("target_1_6_hit", False)
            self.target_95_hit = s.get("target_95_hit", False)
            self.highest_price_in_trade = s.get("highest_price_in_trade", 0.0)
            self.lowest_price_in_trade = s.get("lowest_price_in_trade", 0.0)
            self.last_used_bo_time = s.get("last_used_bo_time")
            self.current_buffer = s.get("current_buffer", 20)
            self.active_15m_trend = s.get("active_15m_trend", "NONE")
            self.order_trigger_time = s.get("order_trigger_time", 0.0)
            self.trigger_candle_time = s.get("trigger_candle_time", 0.0)
            self.order_revised = s.get("order_revised", False)
            self.active_tp_order_id = s.get("active_tp_order_id")
            self.target_price = s.get("target_price", 0.0)
            # Load Daily Metrics
            self.daily_date = s.get("daily_date", "")
            self.daily_wins = s.get("daily_wins", 0)
            self.daily_losses = s.get("daily_losses", 0)
            self.daily_bes = s.get("daily_bes", 0)
            self.trades_after_2_bes = s.get("trades_after_2_bes", 0)
            self.trade_blocked_today = s.get("trade_blocked_today", False)
            self.close_order_placed = s.get("close_order_placed", False)
            self.close_order_time = s.get("close_order_time", 0.0)
            # Restore Logs & Permanent History
            self.app_logs = s.get("app_logs", [])[-self.MAX_LOGS:]
            self.daily_history = s.get("daily_history", {})
            self.trade_history = s.get("trade_history", [])
            last_upd = s.get("last_updated_ist", "Unknown")
            self.add_log(
                f"🔄 Loaded ({source_used}) | Last Save: {last_upd} | "
                f"Date: {self.daily_date} (W:{self.daily_wins} L:{self.daily_losses} BE:{self.daily_bes}) | "
                f"Saved Trades: {len(self.trade_history)}"
            )
            if self.trade_state != 0:
                self.add_log(f"🔄 Previous Status Loaded! Resuming Trade (State: {self.trade_state}, Entry: {self.pending_limit_price:.2f})")
        else:
            if os.path.exists(self.STATE_FILE):
                corrupt_copy = f"{self.STATE_FILE}.corrupt_{int(time.time())}"
                os.replace(self.STATE_FILE, corrupt_copy)
                self.add_log(f"⚠️ Corrupted state preserved as {os.path.basename(corrupt_copy)}")
            else:
                self.add_log("🆕 First time run: Creating new bot_state.json")

        if self.trade_state == 0:
            self.sync_exchange_position()
            self.last_sync_time = time.time()

    # ----------------------------------------------------------------------
    # OUTCOME RECORDER & RISK MANAGEMENT
    # ----------------------------------------------------------------------
    def record_trade_outcome(self, outcome):
        self.add_log(f"📊 Trade Result Recorded: {outcome}")
        self.trade_history.append({
            "closed_at_ist": datetime.now(self.IST).strftime("%d-%m-%Y %I:%M:%S %p"),
            "date": self.daily_date,
            "signal": self.last_signal,
            "entry": round(self.pending_limit_price, 2),
            "sl": round(self.active_sl, 2),
            "tp": round(self.target_price, 2),
            "size": self.current_position_size,
            "outcome": outcome
        })

        # If we already have 2 BEs, increment the "extra trades" counter
        if self.daily_bes >= 2:
            self.trades_after_2_bes += 1

        if outcome == "WIN":
            self.daily_wins += 1
        elif outcome == "LOSS":
            self.daily_losses += 1
        elif outcome == "BE":
            self.daily_bes += 1

        # Evaluate Block Conditions
        if self.daily_wins >= 2:
            self.trade_blocked_today = True
            self.add_log("🚫 Daily Block: 2 Wins Target Reached!")
        elif self.daily_losses >= 2:
            self.trade_blocked_today = True
            self.add_log("🚫 Daily Block: 2 Losses Target Reached!")
        elif self.daily_bes >= 2 and outcome == "WIN":
            self.trade_blocked_today = True
            self.add_log("🚫 Daily Block: 1 Win booked after 2 Break-evens!")
        elif self.daily_bes >= 2 and self.trades_after_2_bes >= 2:
            self.trade_blocked_today = True
            self.add_log("🚫 Daily Block: 2 Extra trades completed after 2 Break-evens!")

        self.save_state()

    # ----------------------------------------------------------------------
    # TRADE LOGIC & SYNC
    # ----------------------------------------------------------------------
    def calculate_position_size(self, ep, slp):
        price_diff = abs(ep - slp)
        if price_diff == 0:
            return 1
        contracts_by_risk = 1.0 / (price_diff * 0.001)
        contracts_by_fee = (50 / 84 / 0.0004) / (ep * 0.001)
        return max(1, int(min(contracts_by_risk, contracts_by_fee)))

    def sync_exchange_position(self):
        if self.trade_state == 0 and self.CURRENT_PRODUCT_ID:
            try:
                pos = self.client.get_position(self.CURRENT_PRODUCT_ID)
                size = float(pos.get('size', 0))
                open_orders = self.get_active_orders_direct(self.CURRENT_PRODUCT_ID)
                if open_orders is None:
                    return
                has_limit = False
                sl_id = None
                sl_p = 0.0
                tp_id = None
                tp_p = 0.0
                for o in open_orders:
                    if o.get('stop_order_type') == 'stop_loss_order':
                        sl_id = o.get('id')
                        sl_p = float(o.get('stop_price', 0))
                    elif o.get('order_type') == 'limit_order':
                        if o.get('reduce_only') == True:
                            tp_id = o.get('id')
                            tp_p = float(o.get('limit_price', 0))
                        else:
                            has_limit = True
                            self.pending_limit_price = round(float(o.get('limit_price', 0)), 2)
                            self.current_position_size = int(o.get('size', 0))
                            if o.get('side') == 'buy':
                                self.trade_state = 2
                                self.last_signal = "BUY"
                            else:
                                self.trade_state = -2
                                self.last_signal = "SELL"

                if abs(size) > 0:
                    self.position_filled = True
                    self.current_position_size = int(abs(size))
                    entry_p = float(pos.get('entry_price', 0))
                    if entry_p > 0:
                        self.pending_limit_price = round(entry_p, 2)
                    self.active_sl_order_id = sl_id
                    self.active_tp_order_id = tp_id
                    self.sl_moved_to_entry = False
                    self.target_95_hit = False
                    self.close_order_placed = False
                    self.close_order_time = 0.0
                    self.highest_price_in_trade = self.pending_limit_price
                    self.lowest_price_in_trade = self.pending_limit_price
                    if size > 0:
                        self.trade_state = 2
                        self.last_signal = "BUY"
                        self.active_sl = round(sl_p, 2) if sl_p > 0 else round(self.pending_limit_price * 0.99, 2)
                        self.breakeven_target = self.pending_limit_price + ((self.pending_limit_price - self.active_sl) * 0.7)
                        self.target_price = round(tp_p, 2) if tp_p > 0 else round(self.pending_limit_price + ((self.pending_limit_price - self.active_sl) * self.RISK_REWARD), 2)
                    else:
                        self.trade_state = -2
                        self.last_signal = "SELL"
                        self.active_sl = round(sl_p, 2) if sl_p > 0 else round(self.pending_limit_price * 1.01, 2)
                        self.breakeven_target = self.pending_limit_price - ((self.active_sl - self.pending_limit_price) * 0.7)
                        self.target_price = round(tp_p, 2) if tp_p > 0 else round(self.pending_limit_price - ((self.active_sl - self.pending_limit_price) * self.RISK_REWARD), 2)
                    self.add_log(f"🔄 Auto-Synced Active Exchange Position! Size: {self.current_position_size}$, Entry: {self.pending_limit_price:.2f}")
                elif has_limit:
                    self.position_filled = False
                    self.active_sl_order_id = None
                    self.active_tp_order_id = None
                    self.target_price = 0.0
                    self.close_order_placed = False
                    self.close_order_time = 0.0
                    if self.trade_state == 2:
                        if self.active_sl <= 0 or self.active_sl >= self.pending_limit_price:
                            self.active_sl = round(self.pending_limit_price * 0.99, 2)
                        if self.breakeven_target <= self.pending_limit_price:
                            self.breakeven_target = self.pending_limit_price + ((self.pending_limit_price - self.active_sl) * 0.7)
                    else:
                        if self.active_sl <= self.pending_limit_price:
                            self.active_sl = round(self.pending_limit_price * 1.01, 2)
                        if self.breakeven_target <= 0 or self.breakeven_target >= self.pending_limit_price:
                            self.breakeven_target = self.pending_limit_price - ((self.active_sl - self.pending_limit_price) * 0.7)
                    self.add_log(f"🔄 Auto-Synced Pending Limit Order! Size: {self.current_position_size}$, Limit: {self.pending_limit_price:.2f}")
            except Exception as e:
                print(f"⚠️ Sync Position Error: {e}")

    def update_exchange_stop_loss(self, new_sl, current_price):
        try:
            if self.active_sl_order_id:
                try:
                    self.client.cancel_order(product_id=self.CURRENT_PRODUCT_ID, order_id=self.active_sl_order_id)
                    self.active_sl_order_id = None
                    self.add_log("🗑️ Old SL Order Cancelled from Exchange.")
                except Exception as e:
                    print(f"⚠️ Old SL Cancel Error: {e}")
            side = 'sell' if self.trade_state == 2 else 'buy'
            r = self.place_custom_stop_loss(self.CURRENT_PRODUCT_ID, self.current_position_size, side, new_sl)
            if 'id' in r:
                self.active_sl_order_id = r['id']
                self.add_log(f"🔄 Exchange SL successfully updated to {new_sl:.2f}")
            elif r.get("error", {}).get("code") == "immediate_execution_stop_order":
                self.add_log("⚡ Market bounced during API call! Closing at Limit with buffer to lock profit...")
                self.cancel_all_open_orders()
                time.sleep(0.3)
                close_res = self.place_emergency_limit_close(self.CURRENT_PRODUCT_ID, self.current_position_size, side, current_price)
                if 'id' in close_res:
                    self.close_order_placed = True
                    self.close_order_time = time.time()
                    self.active_sl_order_id = None
                    self.active_tp_order_id = None
                    self.add_log("⏳ BE Emergency Close placed. Waiting for Exchange Fill...")
                else:
                    self.add_log("⚠️ Emergency close API rejected. Retrying in next cycle...")
            else:
                self.active_sl_order_id = None
        except Exception as e:
            self.add_log(f"❌ Failed to update Exchange SL: {e}")

    def _bo(self, c, up):
        cond1 = (c['open'] < c['EMA_21'] < c['close']) if up else (c['open'] > c['EMA_21'] > c['close'])
        return cond1

    def plot_live_dashboard(self, df, df_15, live_pos_size=0):
        os.system('cls' if os.name == 'nt' else 'clear')
        c1 = df.iloc[-2]
        c15 = df_15.iloc[-2]
        ema = c1['EMA_21']
        dist = abs(c1['close'] - c1['EMA_21'])
        ema_15 = c15['EMA_21']
        dist_15 = abs(c15['close'] - c15['EMA_21'])
        tg = (
            f"📊 *Live Trade Dashboard ({self.PRODUCT_SYMBOL})*\n━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 *Active IP:* `{self.current_ip}`\n"
            f"📈 *Daily Stats:* W:`{self.daily_wins}` | L:`{self.daily_losses}` | BE:`{self.daily_bes}`\n"
            f"🛑 *Blocked Today:* `{self.trade_blocked_today}`\n━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⏱️ *15m Trend Signal:* `{self.active_15m_trend}`\n"
            f"🔹 *Last 15m Candle:*\nO: `{c15['open']:.2f}` | C: `{c15['close']:.2f}`\n"
            f"H: `{c15['high']:.2f}` | L: `{c15['low']:.2f}`\n"
            f"🔹 *15m 21 EMA:* `{ema_15:.2f}` (Dist: `{dist_15:.2f}`)\n━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⏱️ *3m Entry Setup:*\n🔹 *Last 3m Candle:*\nO: `{c1['open']:.2f}` | C: `{c1['close']:.2f}`\n"
            f"H: `{c1['high']:.2f}` | L: `{c1['low']:.2f}`\n"
            f"🔹 *3m 21 EMA:* `{ema:.2f}` (Dist: `{dist:.2f}`)\n"
            f"🔹 *Executed Signal:* `{self.last_signal}`\n━━━━━━━━━━━━━━━━━━━━━━\n"
        )
        print(f"{'='*60}\n📊 লাইভ ট্রেড ড্যাশবোর্ড ({self.PRODUCT_SYMBOL}) - STRICT Logic (LIVE)\n{'='*60}")
        print(f"🌐 Active IP: {self.current_ip}")
        print(f"📈 ডেইলি স্ট্যাটাস: Wins: {self.daily_wins} | Losses: {self.daily_losses} | BEs: {self.daily_bes} | Blocked: {self.trade_blocked_today}\n{'-'*60}")
        print(f"⏱️ [15m TREND SIGNAL]: {self.active_15m_trend}\n🔹 15m Candle -> Open: {c15['open']:.2f} | Close: {c15['close']:.2f} | High: {c15['high']:.2f} | Low: {c15['low']:.2f}\n🔹 15m 21 EMA: {ema_15:.2f} | Distance: {dist_15:.2f} points\n{'-'*60}")
        print(f"⏱ [3m ENTRY SETUP]:\n🔹 3m Candle -> Open: {c1['open']:.2f} | Close: {c1['close']:.2f} | High: {c1['high']:.2f} | Low: {c1['low']:.2f}\n🔹 3m 21 EMA: {ema:.2f} | Distance: {dist:.2f} points\n🔹 Last Executed Signal -> {self.last_signal}\n{'-'*60}")
        if self.trade_state in [2, -2]:
            if not self.position_filled:
                s_str = "BUY ORDER PLACED (Unfilled)" if self.trade_state == 2 else "SELL ORDER PLACED (Unfilled)"
                print(f"⏳ [{s_str}]\n -> Waiting for Fill at: {self.pending_limit_price:.2f}")
                tg += f"⏳ *[{s_str}]*\n↳ Waiting for Fill at: `{self.pending_limit_price:.2f}`\n"
            else:
                s_str, emoji = ("ACTIVE BUY", "🟢") if self.trade_state == 2 else ("ACTIVE SELL", "🔴")
                print(f"{emoji} [{s_str}] | Size: {self.current_position_size} USD\n -> Entry: {self.pending_limit_price:.2f} | Current SL: {self.active_sl:.2f} | TP: {self.target_price:.2f}")
                tg += f"{emoji} *[{s_str}]* | Size: `{self.current_position_size}$`\n↳ Entry: `{self.pending_limit_price:.2f}` | SL: `{self.active_sl:.2f}` | TP: `{self.target_price:.2f}`\n"
            msg = "🛡 [SL Trailed to Entry (Breakeven)]" if self.sl_moved_to_entry else ""
            if msg:
                print(f" {msg}")
                tg += f"{msg.split('[')[0]} *[{msg.split('[')[1].replace(']','')}]*\n"
        elif self.trade_state in [1, -1]:
            t = "BUY" if self.trade_state == 1 else "SELL"
            print(f"🎯 [{t} SETUP ARMED] Target Entry: {self.pending_entry:.2f} | Limit Line: {self.pending_limit_price:.2f}")
            tg += f"🎯 *[{t} SETUP ARMED]*\n↳ Target: `{self.pending_entry:.2f}` | Limit: `{self.pending_limit_price:.2f}`\n"
        else:
            print("💤 No Active Trade. Bot is waiting for setup...")
            tg += "💤 *No Active Trade.* Waiting...\n"
        print(f"\n[Exchange Data] Position Size: {live_pos_size}")
        print("="*60 + "\n📝 লাইভ নোটিফিকেশন / লগস:")
        for log in self.app_logs:
            print(log)
        print("="*60)
        tg += "━━━━━━━━━━━━━━━━━━━━━━\n📝 *Recent Logs:*\n" + "\n".join(f"`{l}`" for l in self.app_logs[-3:])
        if tg != self.last_tg_dashboard_msg:
            if not self.trade_blocked_today:
                plt.figure(figsize=(10, 4))
                plt.plot(df['close'], label='3m Close Price', color='black', alpha=0.5)
                plt.plot(df['EMA_21'], label='3m 21 EMA', color='red', lw=1.5)
                if self.trade_state in [2, -2]:
                    plt.axhline(self.pending_limit_price, color='blue', ls='--', label='Entry')
                    plt.axhline(self.active_sl, color='red', ls='-', lw=2, label='SL')
                    if self.target_price > 0:
                        plt.axhline(self.target_price, color='green', ls='-', lw=2, label='TP')
                plt.title(f"EMA Strategy: {self.PRODUCT_SYMBOL} (Trend: {self.active_15m_trend})")
                plt.legend(loc='upper left')
                plt.grid(True, alpha=0.3)
                self.send_telegram_photo(tg)
                plt.close('all')
            self.last_tg_dashboard_msg = tg

    def check_ema_strategy(self):
        # --- Daily Resets (Old Day Archived, Never Deleted) ---
        current_date = datetime.now(self.IST).date().isoformat()
        if self.daily_date != current_date:
            if self.daily_date:
                self.daily_history[self.daily_date] = {
                    "wins": self.daily_wins,
                    "losses": self.daily_losses,
                    "bes": self.daily_bes,
                    "blocked": self.trade_blocked_today
                }
            self.daily_date = current_date
            self.daily_wins = 0
            self.daily_losses = 0
            self.daily_bes = 0
            self.trades_after_2_bes = 0
            self.trade_blocked_today = False
            self.add_log("📅 New Trading Day Started! Counters and Blocks Reset.")
            self.save_state()

        if self.trade_state == 0 and (time.time() - self.last_sync_time >= 15):
            self.sync_exchange_position()
            self.last_sync_time = time.time()

        df = self.fetch_live_data()
        if self.last_df_15 is None or (time.time() - self.last_15m_fetch_time >= 15):
            fresh_15 = self.fetch_live_data_15m()
            if fresh_15 is not None and len(fresh_15) >= 25:
                fresh_15['EMA_21'] = fresh_15['close'].ewm(span=self.EMA_LEN, adjust=False).mean()
                # 15m Trend Logic
                for i in range(1, len(fresh_15) - 1):
                    c0 = fresh_15.iloc[i-1]
                    c1_15 = fresh_15.iloc[i]
                    c2_15 = fresh_15.iloc[i+1]
                    if (c0['open'] < c0['EMA_21'] and c0['close'] > c0['EMA_21']) and (c1_15['close'] > c1_15['EMA_21'] and c2_15['close'] > c2_15['EMA_21']):
                        self.active_15m_trend = "BUY"
                    if (c0['open'] > c0['EMA_21'] and c0['close'] < c0['EMA_21']) and (c1_15['close'] < c1_15['EMA_21'] and c2_15['close'] < c2_15['EMA_21']):
                        self.active_15m_trend = "SELL"
                self.last_df_15 = fresh_15
                self.last_15m_fetch_time = time.time()
        df_15 = self.last_df_15

        if df is None or len(df) < 22 or df_15 is None or len(df_15) < 25:
            return

        df['EMA_21'] = df['close'].ewm(span=self.EMA_LEN, adjust=False).mean()
        prev_close = df['close'].shift(1)
        tr = pd.concat([
            df['high'] - df['low'],
            (df['high'] - prev_close).abs(),
            (df['low'] - prev_close).abs()
        ], axis=1).max(axis=1)
        df['ATR_14'] = tr.ewm(alpha=1/14, adjust=False).mean()
        atr_val = float(df['ATR_14'].iloc[-2])
        if pd.notna(atr_val) and atr_val > 0:
            self.current_atr = atr_val

        lv = df.iloc[-1]
        c1 = df.iloc[-2]
        c2 = df.iloc[-3]
        c3 = df.iloc[-4]
        c4 = df.iloc[-5]

        ct, lv_c, lv_h, lv_l, lv_ema = lv['time'], lv['close'], lv['high'], lv['low'], lv['EMA_21']
        st, c1_c, c1_o, c1_h, c1_l, c1_ema = c1['time'], c1['close'], c1['open'], c1['high'], c1['low'], c1['EMA_21']

        # Setup Logic
        bo2_b = self._bo(c2, 1)
        bo3_b = self._bo(c3, 1) and c2['close'] > c2['EMA_21']
        bo4_b = self._bo(c4, 1) and c2['close'] > c2['EMA_21'] and c3['close'] > c3['EMA_21']
        buy_setup = (c1_c < c1_o and c1_c > c1_ema) and (bo2_b or bo3_b or bo4_b) and (self.active_15m_trend == "BUY")
        bo_time_buy = c2['time'] if bo2_b else (c3['time'] if bo3_b else (c4['time'] if bo4_b else None))

        bo2_s = self._bo(c2, 0)
        bo3_s = self._bo(c3, 0) and c2['close'] < c2['EMA_21']
        bo4_s = self._bo(c4, 0) and c2['close'] < c2['EMA_21'] and c3['close'] < c3['EMA_21']
        sell_setup = (c1_c > c1_o and c1_c < c1_ema) and (bo2_s or bo3_s or bo4_s) and (self.active_15m_trend == "SELL")
        bo_time_sell = c2['time'] if bo2_s else (c3['time'] if bo3_s else (c4['time'] if bo4_s else None))

        live_pos_size = 0.0
        try:
            if self.trade_state in [2, -2]:
                try:
                    pos_data = self.client.get_position(self.CURRENT_PRODUCT_ID)
                    live_pos_size = abs(float(pos_data.get('size', 0)))
                    pos_entry_price = float(pos_data.get('entry_price', 0))
                except Exception as e:
                    print(f"⚠️ Exchange Pos Size Error: {e}")
                    return

                if live_pos_size > 0:
                    self.zero_reads = 0
                    side = 'sell' if self.trade_state == 2 else 'buy'

                    # 1. First-time fill initialization (runs only once per trade)
                    if not self.position_filled:
                        # Partial fill protection: baki entry order thakle cancel kore final position size abar read kora hoy
                        self.cancel_entry_orders_only()
                        try:
                            pos_data = self.client.get_position(self.CURRENT_PRODUCT_ID)
                            live_pos_size = abs(float(pos_data.get('size', 0)))
                            pos_entry_price = float(pos_data.get('entry_price', 0))
                        except Exception as e:
                            print(f"⚠️ Exchange Pos Re-read Error: {e}")
                            return
                        if live_pos_size <= 0:
                            return

                        self.position_filled = True
                        self.current_position_size = int(live_pos_size)
                        if pos_entry_price > 0:
                            if self.trade_state == 2 and pos_entry_price > self.pending_limit_price + 0.01:
                                self.pending_limit_price = pos_entry_price
                                self.breakeven_target = pos_entry_price + ((pos_entry_price - self.active_sl) * 0.7)
                                self.add_log(f"🔄 Entry adjusted to worse fill (BUY): {pos_entry_price:.2f}")
                            elif self.trade_state == -2 and pos_entry_price < self.pending_limit_price - 0.01:
                                self.pending_limit_price = pos_entry_price
                                self.breakeven_target = pos_entry_price - ((self.active_sl - pos_entry_price) * 0.7)
                                self.add_log(f"🔄 Entry adjusted to worse fill (SELL): {pos_entry_price:.2f}")

                        if self.trade_state == 2:
                            self.target_price = round(self.pending_limit_price + ((self.pending_limit_price - self.active_sl) * self.RISK_REWARD), 2)
                            self.highest_price_in_trade = max(self.pending_limit_price, lv_h)
                        else:
                            self.target_price = round(self.pending_limit_price - ((self.active_sl - self.pending_limit_price) * self.RISK_REWARD), 2)
                            self.lowest_price_in_trade = min(self.pending_limit_price, lv_l)

                    # 2. Ensure SL order is placed (retries safely without recalculating TP)
                    if self.active_sl_order_id is None and not self.close_order_placed:
                        r = self.place_custom_stop_loss(self.CURRENT_PRODUCT_ID, self.current_position_size, side, self.active_sl)
                        if 'id' in r:
                            self.active_sl_order_id = r['id']
                            self.add_log(f"✅ SL placed on Exchange at {self.active_sl:.2f}")
                        elif r.get("error", {}).get("code") == "immediate_execution_stop_order":
                            self.add_log("⚡ Price already crossed SL during placement! Firing Emergency Close...")
                            self.cancel_all_open_orders()
                            time.sleep(0.3)
                            close_res = self.place_emergency_limit_close(self.CURRENT_PRODUCT_ID, self.current_position_size, side, lv_c)
                            if 'id' in close_res:
                                self.close_order_placed = True
                                self.close_order_time = time.time()
                                self.active_tp_order_id = None

                    # 3. Ensure TP order is placed (retries safely if initial TP API call failed)
                    if self.active_tp_order_id is None and self.target_price > 0 and not self.close_order_placed:
                        tp_res = self.place_custom_take_profit(self.CURRENT_PRODUCT_ID, self.current_position_size, side, self.target_price)
                        if 'id' in tp_res:
                            self.active_tp_order_id = tp_res['id']
                            self.add_log(f"🎯 {self.RISK_REWARD}R Take Profit Limit Order placed at {self.target_price:.2f}")

                    # 4. Active Trade Monitoring (BUY)
                    if self.trade_state == 2:
                        self.highest_price_in_trade = max(self.highest_price_in_trade, lv_h)
                        if self.target_price > 0 and not self.target_95_hit:
                            win_95_level = self.pending_limit_price + ((self.target_price - self.pending_limit_price) * 0.95)
                            if lv_h >= win_95_level or self.highest_price_in_trade >= win_95_level:
                                self.target_95_hit = True
                                self.add_log(f"✅ 95% Target Reached ({win_95_level:.2f})! Trade locked as WIN.")

                        if self.close_order_placed:
                            if time.time() - self.close_order_time >= 5:
                                self.add_log("⚡ Emergency Close unfilled after 5s! Re-pricing Close Order...")
                                self.cancel_all_open_orders()
                                time.sleep(0.3)
                                close_res = self.place_emergency_limit_close(self.CURRENT_PRODUCT_ID, self.current_position_size, 'sell', lv_c)
                                if 'id' in close_res:
                                    self.close_order_time = time.time()
                                else:
                                    self.close_order_placed = False
                        elif (lv_c <= self.active_sl) or (self.active_tp_order_id is None and self.target_price > 0 and lv_c >= self.target_price):
                            self.add_log("⚡ Emergency: Price crossed SL/TP! Placing Close Order...")
                            self.cancel_all_open_orders()
                            time.sleep(0.5)
                            close_res = self.place_emergency_limit_close(self.CURRENT_PRODUCT_ID, self.current_position_size, 'sell', lv_c)
                            if 'id' in close_res:
                                self.close_order_placed = True
                                self.close_order_time = time.time()
                                self.active_sl_order_id = None
                                self.active_tp_order_id = None
                                self.add_log("⏳ Close Order placed. Waiting for Exchange to Fill...")
                            else:
                                self.add_log("⚠️ Emergency close API rejected. Retrying in next cycle...")
                        elif not self.sl_moved_to_entry and lv_h >= self.breakeven_target:
                            if lv_c <= self.pending_limit_price:
                                self.add_log("⚡ Price bounced past Entry! Closing at Limit with buffer to secure Break-even...")
                                self.active_sl = round(self.pending_limit_price, 2)
                                self.sl_moved_to_entry = True
                                self.cancel_all_open_orders()
                                time.sleep(0.3)
                                close_res = self.place_emergency_limit_close(self.CURRENT_PRODUCT_ID, self.current_position_size, 'sell', lv_c)
                                if 'id' in close_res:
                                    self.close_order_placed = True
                                    self.close_order_time = time.time()
                                    self.active_sl_order_id = None
                                    self.active_tp_order_id = None
                                    self.add_log("⏳ BE Close Order placed. Waiting for Exchange Fill...")
                                else:
                                    self.add_log("⚠️ BE close API rejected. Retrying in next cycle...")
                            else:
                                self.active_sl = round(self.pending_limit_price, 2)
                                self.sl_moved_to_entry = True
                                self.add_log("🛡️ Price reached 0.7R target. SL moved to Entry.")
                                self.update_exchange_stop_loss(self.active_sl, lv_c)

                    # 5. Active Trade Monitoring (SELL)
                    elif self.trade_state == -2:
                        self.lowest_price_in_trade = lv_l if self.lowest_price_in_trade == 0 else min(self.lowest_price_in_trade, lv_l)
                        if self.target_price > 0 and not self.target_95_hit:
                            win_95_level = self.pending_limit_price - ((self.pending_limit_price - self.target_price) * 0.95)
                            if lv_l <= win_95_level or self.lowest_price_in_trade <= win_95_level:
                                self.target_95_hit = True
                                self.add_log(f"✅ 95% Target Reached ({win_95_level:.2f})! Trade locked as WIN.")

                        if self.close_order_placed:
                            if time.time() - self.close_order_time >= 5:
                                self.add_log("⚡ Emergency Close unfilled after 5s! Re-pricing Close Order...")
                                self.cancel_all_open_orders()
                                time.sleep(0.3)
                                close_res = self.place_emergency_limit_close(self.CURRENT_PRODUCT_ID, self.current_position_size, 'buy', lv_c)
                                if 'id' in close_res:
                                    self.close_order_time = time.time()
                                else:
                                    self.close_order_placed = False
                        elif (lv_c >= self.active_sl) or (self.active_tp_order_id is None and self.target_price > 0 and lv_c <= self.target_price):
                            self.add_log("⚡ Emergency: Price crossed SL/TP! Placing Close Order...")
                            self.cancel_all_open_orders()
                            time.sleep(0.5)
                            close_res = self.place_emergency_limit_close(self.CURRENT_PRODUCT_ID, self.current_position_size, 'buy', lv_c)
                            if 'id' in close_res:
                                self.close_order_placed = True
                                self.close_order_time = time.time()
                                self.active_sl_order_id = None
                                self.active_tp_order_id = None
                                self.add_log("⏳ Close Order placed. Waiting for Exchange to Fill...")
                            else:
                                self.add_log("⚠️ Emergency close API rejected. Retrying in next cycle...")
                        elif not self.sl_moved_to_entry and lv_l <= self.breakeven_target:
                            if lv_c >= self.pending_limit_price:
                                self.add_log("⚡ Price bounced past Entry! Closing at Limit with buffer to secure Break-even...")
                                self.active_sl = round(self.pending_limit_price, 2)
                                self.sl_moved_to_entry = True
                                self.cancel_all_open_orders()
                                time.sleep(0.3)
                                close_res = self.place_emergency_limit_close(self.CURRENT_PRODUCT_ID, self.current_position_size, 'buy', lv_c)
                                if 'id' in close_res:
                                    self.close_order_placed = True
                                    self.close_order_time = time.time()
                                    self.active_sl_order_id = None
                                    self.active_tp_order_id = None
                                    self.add_log("⏳ BE Close Order placed. Waiting for Exchange Fill...")
                                else:
                                    self.add_log("⚠️ BE close API rejected. Retrying in next cycle...")
                            else:
                                self.active_sl = round(self.pending_limit_price, 2)
                                self.sl_moved_to_entry = True
                                self.add_log("🛡️ Price reached 0.7R target. SL moved to Entry.")
                                self.update_exchange_stop_loss(self.active_sl, lv_c)

                else:  # live_pos_size == 0
                    if self.position_filled:
                        # Faulty/empty API read protection: 3 ta consecutive zero read (~6s) hole tobei trade closed dhora hobe
                        self.zero_reads += 1
                        if self.zero_reads < 3:
                            return
                        self.zero_reads = 0

                        # Trade Closed on Exchange (handles cleanly even if SL order_id was None)
                        self.add_log("🛑 Trade Closed on Exchange (TP/SL Hit or Manually Closed).")
                        self.cancel_all_open_orders()

                        # Evaluate Win/Loss/BE for Exchange Close (95% Target = WIN)
                        outcome = "BE"
                        if self.trade_state == 2:
                            win_95_level = self.pending_limit_price + ((self.target_price - self.pending_limit_price) * 0.95) if self.target_price > 0 else 0
                            if self.target_95_hit or (win_95_level > 0 and (lv_h >= win_95_level or c1_h >= win_95_level or self.highest_price_in_trade >= win_95_level)):
                                outcome = "WIN"
                            elif self.sl_moved_to_entry:
                                outcome = "BE"
                            else:
                                outcome = "LOSS"
                        elif self.trade_state == -2:
                            win_95_level = self.pending_limit_price - ((self.pending_limit_price - self.target_price) * 0.95) if self.target_price > 0 else 0
                            if self.target_95_hit or (win_95_level > 0 and (lv_l <= win_95_level or c1_l <= win_95_level or (self.lowest_price_in_trade > 0 and self.lowest_price_in_trade <= win_95_level))):
                                outcome = "WIN"
                            elif self.sl_moved_to_entry:
                                outcome = "BE"
                            else:
                                outcome = "LOSS"

                        self.record_trade_outcome(outcome)
                        self.reset_trade_variables()
                    else:
                        # Pending Unfilled Entry Order Management
                        try:
                            open_orders = self.get_active_orders_direct(self.CURRENT_PRODUCT_ID)
                            if open_orders is None:
                                return
                            if len(open_orders) == 0:
                                # Re-check position once in case order filled between API calls
                                recheck_size = abs(float(self.client.get_position(self.CURRENT_PRODUCT_ID).get('size', 0)))
                                if recheck_size == 0:
                                    self.add_log("🚫 Pending Entry Order no longer open on exchange. Resetting setup.")
                                    self.reset_trade_variables()
                            elif self.trade_state == 2 and lv_h >= self.breakeven_target:
                                self.cancel_all_open_orders()
                                self.add_log("🛑 Price reached 0.7R without filling Buy Order. Cancelling Setup.")
                                self.reset_trade_variables()
                            elif self.trade_state == -2 and lv_l <= self.breakeven_target:
                                self.cancel_all_open_orders()
                                self.add_log("🛑 Price reached 0.7R without filling Sell Order. Cancelling Setup.")
                                self.reset_trade_variables()
                            else:
                                # Candle-based revision logic
                                if ct > self.trigger_candle_time and self.trigger_candle_time > 0 and not self.order_revised:
                                    revised_p = round(self.pending_limit_price + 0.20, 2) if self.trade_state == 2 else round(self.pending_limit_price - 0.20, 2)
                                    current_ord_p = float(open_orders[0].get('limit_price', self.pending_limit_price))
                                    if abs(current_ord_p - revised_p) > 0.1:
                                        self.cancel_all_open_orders()
                                        # Race protection: cancel er por position + open order abar verify kora hoy
                                        try:
                                            chk_size = abs(float(self.client.get_position(self.CURRENT_PRODUCT_ID).get('size', 0)))
                                        except Exception as chk_err:
                                            self.add_log(f"⚠️ Revision paused: position re-check failed ({chk_err}). Retrying next cycle...")
                                            return
                                        if chk_size > 0:
                                            # Cancel er majhkhane purano order fill hoye geche, notun order place korbo na
                                            self.order_revised = True
                                            self.add_log("⚠️ Entry filled during revision! Revised order skipped, handling fill...")
                                            return
                                        still_open = self.get_active_orders_direct(self.CURRENT_PRODUCT_ID)
                                        if still_open is None or len(still_open) > 0:
                                            # Cancel fail hoyeche ba verify kora jay nai, double order avoid korte skip
                                            self.add_log("⚠️ Old entry order still open after cancel. Revised order skipped, retrying next cycle...")
                                            return

                                        self.pending_limit_price = revised_p
                                        if self.trade_state == 2:
                                            self.breakeven_target = revised_p + ((revised_p - self.active_sl) * 0.7)
                                        else:
                                            self.breakeven_target = revised_p - ((self.active_sl - revised_p) * 0.7)

                                        side = 'buy' if self.trade_state == 2 else 'sell'
                                        rev_placed = False
                                        try:
                                            rev_res = self.client.place_order(
                                                product_id=self.CURRENT_PRODUCT_ID,
                                                size=self.current_position_size,
                                                side=side,
                                                order_type=OrderType.LIMIT,
                                                limit_price=str(revised_p),
                                                post_only=True
                                            )
                                            rev_placed = isinstance(rev_res, dict) and bool(rev_res.get('id'))
                                        except Exception as post_err:
                                            self.add_log(f"❌ Revised Limit Order rejected: {post_err}")

                                        if rev_placed:
                                            self.order_revised = True
                                            self.add_log(f"⚡ Slippage candle closed! Revised Limit Order placed at {revised_p:.2f} (+/- 0.20 pts). Targets updated.")
                                        else:
                                            self.add_log("🚫 Revised Order could not be placed. Resetting Setup to avoid stuck state.")
                                            self.reset_trade_variables()
                        except Exception as e:
                            print(f"⚠️ Open Orders Checking Error: {e}")

            elif self.trade_state == 1:
                self.lowest_since_setup = min(self.lowest_since_setup, c1_l, lv_l)
                if (ct - self.setup_bar_time) / 180 > 3 or c1_c < c1_ema:
                    self.trade_state = 0
                    self.add_log("🚫 Buy Setup Cancelled (Closed below EMA).")
                elif self.lowest_since_setup <= self.pending_entry and lv_h >= self.pending_limit_price:
                    self.active_sl = round(self.lowest_since_setup - self.current_buffer, 2)
                    self.breakeven_target = self.pending_limit_price + ((self.pending_limit_price - self.active_sl) * 0.7)
                    self.sl_moved_to_entry = False
                    self.target_1_6_hit = False
                    self.target_95_hit = False
                    self.close_order_placed = False
                    self.close_order_time = 0.0
                    self.highest_price_in_trade = self.pending_limit_price
                    self.current_position_size = self.calculate_position_size(self.pending_limit_price, self.active_sl)
                    self.add_log("🚀 BUY Triggered! Exact Execution at Limit Price...")
                    ord_res = None
                    ord_exc = None
                    try:
                        ord_res = self.client.place_order(
                            product_id=self.CURRENT_PRODUCT_ID,
                            size=self.current_position_size,
                            side='buy',
                            order_type=OrderType.LIMIT,
                            limit_price=str(round(self.pending_limit_price, 2))
                        )
                    except Exception as ord_err:
                        ord_exc = ord_err

                    if ord_exc is not None:
                        # Order exchange-e chole gele-o duplicate hobe na: state 0 + save, tarpor sync_exchange_position adopt korbe
                        self.add_log(f"⚠️ BUY Entry Order API Error: {ord_exc}. Syncing with Exchange...")
                        self.trigger_candle_time = ct
                        self.order_trigger_time = time.time()
                        self.order_revised = False
                        self.trade_state = 0
                        self.last_sync_time = 0.0
                        self.save_state()
                    elif isinstance(ord_res, dict) and ord_res.get('id'):
                        self.active_tp = ct
                        self.trigger_candle_time = ct
                        self.order_trigger_time = time.time()
                        self.order_revised = False
                        self.position_filled = False
                        self.active_sl_order_id = None
                        self.trade_state = 2
                        self.last_signal = "BUY"
                        self.active_tp_order_id = None
                        self.target_price = 0.0
                    else:
                        self.add_log(f"❌ BUY Entry Order Rejected by Exchange: {ord_res}")
                        self.trade_state = 0

            elif self.trade_state == -1:
                self.highest_since_setup = max(self.highest_since_setup, c1_h, lv_h)
                if (ct - self.setup_bar_time) / 180 > 3 or c1_c > c1_ema:
                    self.trade_state = 0
                    self.add_log("🚫 Sell Setup Cancelled (Closed above EMA).")
                elif self.highest_since_setup >= self.pending_entry and lv_l <= self.pending_limit_price:
                    self.active_sl = round(self.highest_since_setup + self.current_buffer, 2)
                    self.breakeven_target = self.pending_limit_price - ((self.active_sl - self.pending_limit_price) * 0.7)
                    self.sl_moved_to_entry = False
                    self.target_1_6_hit = False
                    self.target_95_hit = False
                    self.close_order_placed = False
                    self.close_order_time = 0.0
                    self.lowest_price_in_trade = self.pending_limit_price
                    self.current_position_size = self.calculate_position_size(self.pending_limit_price, self.active_sl)
                    self.add_log("🔻 SELL Triggered! Exact Execution at Limit Price...")
                    ord_res = None
                    ord_exc = None
                    try:
                        ord_res = self.client.place_order(
                            product_id=self.CURRENT_PRODUCT_ID,
                            size=self.current_position_size,
                            side='sell',
                            order_type=OrderType.LIMIT,
                            limit_price=str(round(self.pending_limit_price, 2))
                        )
                    except Exception as ord_err:
                        ord_exc = ord_err

                    if ord_exc is not None:
                        # Order exchange-e chole gele-o duplicate hobe na: state 0 + save, tarpor sync_exchange_position adopt korbe
                        self.add_log(f"⚠️ SELL Entry Order API Error: {ord_exc}. Syncing with Exchange...")
                        self.trigger_candle_time = ct
                        self.order_trigger_time = time.time()
                        self.order_revised = False
                        self.trade_state = 0
                        self.last_sync_time = 0.0
                        self.save_state()
                    elif isinstance(ord_res, dict) and ord_res.get('id'):
                        self.active_tp = ct
                        self.trigger_candle_time = ct
                        self.order_trigger_time = time.time()
                        self.order_revised = False
                        self.position_filled = False
                        self.active_sl_order_id = None
                        self.trade_state = -2
                        self.last_signal = "SELL"
                        self.active_tp_order_id = None
                        self.target_price = 0.0
                    else:
                        self.add_log(f"❌ SELL Entry Order Rejected by Exchange: {ord_res}")
                        self.trade_state = 0

            # --- Check if Blocked before looking for setups ---
            if self.trade_state == 0 and not self.trade_blocked_today:
                now_time = datetime.now(self.IST).time()
                if dt_time(12, 0) <= now_time <= dt_time(21, 30):
                    if buy_setup and st != self.setup_bar_time and bo_time_buy != self.last_used_bo_time:
                        self.current_buffer = int(abs(c1_h - c1_l) // 5 + 1) * 0.8272
                        self.trade_state = 1
                        self.setup_bar_time = st
                        self.pending_entry = c1_c
                        self.pending_limit_price = round(c1_h + self.current_buffer, 2)
                        self.lowest_since_setup = min(c1_l, lv_l)
                        self.last_used_bo_time = bo_time_buy
                        self.add_log(f"🔎 BUY SETUP FOUND: Limit={self.pending_limit_price:.2f} (Buffer: {self.current_buffer:.2f})")
                    elif sell_setup and st != self.setup_bar_time and bo_time_sell != self.last_used_bo_time:
                        self.current_buffer = int(abs(c1_h - c1_l) // 5 + 1) * 0.8272
                        self.trade_state = -1
                        self.setup_bar_time = st
                        self.pending_entry = c1_c
                        self.pending_limit_price = round(c1_l - self.current_buffer, 2)
                        self.highest_since_setup = max(c1_h, lv_h)
                        self.last_used_bo_time = bo_time_sell
                        self.add_log(f"🔎 SELL SETUP FOUND: Limit={self.pending_limit_price:.2f} (Buffer: {self.current_buffer:.2f})")

        except Exception as e:
            self.add_log(f"❌ ট্রেড লজিক এরর: {e}")

        self.save_state()
        self.plot_live_dashboard(df, df_15, live_pos_size)

    def run(self):
        while True:
            try:
                # --- Startup Check: Ensure Product ID is loaded ---
                if getattr(self, 'CURRENT_PRODUCT_ID', None) is None:
                    self.add_log("🔄 Fetching Product ID from Exchange...")
                    self.CURRENT_PRODUCT_ID = self.get_correct_product_id(self.PRODUCT_SYMBOL)
                    if not self.CURRENT_PRODUCT_ID:
                        print("⚠️ Cannot get Product ID (Network Issue?). Retrying in 10s...")
                        time.sleep(10)
                        continue

                self.load_state()
                ip_addr = self.fetch_public_ip()
                self.current_ip = ip_addr if ip_addr else "Unknown"
                self.start_ip_monitor()
                self.add_log(f"✅ Bot Started cleanly with Bulletproof OOP. | 🌐 IP: {self.current_ip}")
                while True:
                    self.check_ema_strategy()
                    time.sleep(2)
            except KeyboardInterrupt:
                self.send_telegram_message("🛑 *Alert:* বট ম্যানুয়ালি বন্ধ করা হয়েছে (KeyboardInterrupt)!")
                print("\n🛑 বট ম্যানুয়ালি বন্ধ করা হয়েছে।")
                time.sleep(2)
                sys.exit(0)
            except Exception as e:
                try:
                    self.send_telegram_message(f"❌ *Alert:* বট ক্র্যাশ করেছে (Bot Crashed)!\nError: `{e}`\n🔄 5 Second por Auto-Restart hobe...")
                except:
                    pass
                print(f"\n❌ Error: `{e}`. Auto-restarting in 5 seconds...")
                time.sleep(5)


if __name__ == "__main__":
    def safe_exit(signum, frame):
        try:
            bot_token = os.getenv('TELEGRAM_BOT_TOKEN')
            chat_id = os.getenv('TELEGRAM_CHAT_ID')
            if bot_token and chat_id:
                requests.post(
                    f"https://api.telegram.org/bot{bot_token}/sendMessage",
                    data={"chat_id": chat_id, "text": "🛑 *Alert:* সার্ভার থেকে বট ম্যানুয়ালি Kill বা বন্ধ করা হয়েছে!", "parse_mode": "Markdown"},
                    timeout=3
                )
        except:
            pass
        print("\n🛑 সার্ভার থেকে বট ম্যানুয়ালি Kill বা বন্ধ করা হয়েছে!")
        time.sleep(1)
        sys.exit(0)

    try:
        signal.signal(signal.SIGTERM, safe_exit)
    except Exception as e:
        print(f"⚠️ Signal Assign Error: {e}")

    # --- SUPREME OUTER LOOP (NEVER DIE) ---
    while True:
        try:
            bot = DeltaEMABot()
            bot.run()
        except KeyboardInterrupt:
            safe_exit(None, None)
        except SystemExit:
            break
        except Exception as e:
            print(f"CRITICAL ERROR in Main: {e}. Restarting bot core in 10 seconds...")
            time.sleep(10)
