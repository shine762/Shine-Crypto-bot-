import asyncio
import json
import uuid
import os
import hmac
import hashlib
import random
import time
from datetime import datetime, timezone, timedelta
import aiohttp
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, Response
from fastapi.middleware.cors import CORSMiddleware

import math
import threading

NETWORK_MODE = os.environ.get("NETWORK_MODE", "TESTNET").upper().strip()
IS_MAINNET = (NETWORK_MODE == "MAINNET")
MULTICALL3_ADDRESS = "0xcA11bde05977b3631167028862bE2a173976CA11"
DEFAULT_RPC_URL = "https://bsc-dataseed.binance.org/" if IS_MAINNET else "https://bsc-testnet-rpc.publicnode.com"
DEFAULT_USDT_ADDR = "0x55d398326f99059fF775485246999027B3197955" if IS_MAINNET else "0xA4022172e561028ee946837B05CdAE7f0b065e31"
DEFAULT_ROUTER_ADDR = "0x1b81D678ffb9C0263b24A97847620C99d213eB14"
DEFAULT_ROUTER_V2_ADDR = "0x10ED43C718714eb63d5aA57B78B54704E256024E" if IS_MAINNET else "0xD99D1c33F9fC3444f8101754aBC46c52416550D1"
DEFAULT_QUOTER_V2_ADDR = "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997"
DEFAULT_WBNB_ADDR = "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c" if IS_MAINNET else "0xae13d989daC2f0dEbFf460aC112a837C89BAa7cd"
DEFAULT_TARGET_TOKEN = "0x570A5D26f7765Ecb712C0924E4De545B89fD43dF" if IS_MAINNET else DEFAULT_WBNB_ADDR
BSCSCAN_BASE = "https://bscscan.com" if IS_MAINNET else "https://testnet.bscscan.com"
tx_nonce_lock = threading.Lock()
tx_nonce_cursor = {}
MAX_USERS_PER_BATCH = 1000
MAX_BATCH_TRADE_USDT = 20000.0
MIN_USER_TRADE_USDT = 8.0

try:
    from web3 import Web3
    BSC_RPC_URL = os.environ.get("BSC_RPC_URL", DEFAULT_RPC_URL)
    w3_deploy = Web3(Web3.HTTPProvider(BSC_RPC_URL, request_kwargs={"timeout": 15}))
    try:
        from web3.middleware import ExtraDataToPOAMiddleware
        w3_deploy.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
    except Exception:
        from web3.middleware import geth_poa_middleware
        w3_deploy.middleware_onion.inject(geth_poa_middleware, layer=0)
    w3_deploy.eth.account.enable_unaudited_hdwallet_features()
except Exception:
    w3_deploy = None

app = FastAPI()

REQUIRE_WALLET_AUTH = os.environ.get("REQUIRE_WALLET_AUTH", "true").lower().strip() not in ("0", "false", "no")
_raw_session_secret = os.environ.get("SESSION_SECRET", "").strip()
if _raw_session_secret:
    SESSION_SECRET_KEY = _raw_session_secret.encode("utf-8")
elif os.environ.get("BOT_EXECUTOR_KEY", "").strip():
    SESSION_SECRET_KEY = hmac.new(b"shine_session_derivation", os.environ.get("BOT_EXECUTOR_KEY", "").strip().encode("utf-8"), hashlib.sha256).digest()
else:
    SESSION_SECRET_KEY = os.urandom(32)
auth_nonces = {}

def create_wallet_session_token(wallet_lower: str, ttl_seconds: int = 86400):
    exp_ts = int(time.time()) + ttl_seconds
    payload = f"{wallet_lower}.{exp_ts}"
    sig = hmac.new(SESSION_SECRET_KEY, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}", exp_ts

def verify_wallet_session_token(token: str, expected_wallet: str = "") -> bool:
    try:
        parts = str(token or "").strip().split(".")
        if len(parts) != 3:
            return False
        w_tok, exp_str, sig_hex = parts
        if expected_wallet and w_tok.lower() != expected_wallet.lower():
            return False
        if int(exp_str) < int(time.time()):
            return False
        expected_sig = hmac.new(SESSION_SECRET_KEY, f"{w_tok}.{exp_str}".encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig_hex, expected_sig)
    except Exception:
        return False

def extract_session_token(request: Request) -> str:
    hdr = request.headers.get("x-shine-session") or ""
    if hdr:
        return hdr.strip()
    auth_h = request.headers.get("authorization") or ""
    if auth_h.lower().startswith("bearer "):
        return auth_h[7:].strip()
    return ""

ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "*").split(",") if o.strip()] or ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=("*" not in ALLOWED_ORIGINS),
    allow_methods=["*"],
    allow_headers=["*"],
)

SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://awlaziaxapoixbhiqcpq.supabase.co")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY") or "sb_publishable_PgY6nJ0OeM4OIoJS3GVG8A_MZb--nVp"
SUPABASE_HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json",
    "Prefer": "resolution=merge-duplicates"
}

class UltraQuantSpotBot:
    def __init__(self):
        self.is_paused = False
        self.live_price = 0.0
        self.usdt_balance = 0.0
        self.sol_balance = 0.0
        self.invested_amount = 0.0
        self.avg_entry_price = 0.0
        self.ts_high = 0.0
        self.ts_low = 0.0
        self.ts_stage = "IDLE"
        self.tb_active = False
        self.tb_lowest_price = 0.0
        self.tb_stage = "IDLE"
        self.active_phase = 1
        self.active_round = 1
        self.sub_trade_count = 0
        self.max_sub_trades = 24
        self.round_trades_done = {r: 0 for r in range(1, 11)}
        self.realized_pnl = 0.0
        self.win_trade_counter = 0
        self.upline_9of10_pool = 0.0
        self.global_div_1of10_pool = 0.0
        self.cooldown_remaining = 0
        self.active_positions = []
        self.trades_history = []
        self.spot_trades_history = []
        self.micro_trades_history = []
        self.killer2_trades_history = []
        self.killer3_trades_history = []
        self.hyper_trades_history = []
        self.singularity_trades_history = []
        self.scalp_trades_history = []
        self.manual_trades_history = []
        self.price_history = []
        self.latest_signal = {"action": "HOLD", "price": 0.0, "text": "Scanning market for high-probability signals..."}
        self.macro_vault_sol = 0.0
        self.macro_vault_invested = 0.0
        self.wallet_usdt_map = {}
        self.wallet_manual_pnl = {}
        self.wallet_manual_balance = {}
        self.wallet_manual_vault_balances = {}
        self.wallet_manual_direct_balances = {}
        self.full_profit_ledger = []
        self.token_prices = {"SOL": 0.0, "BNB": 0.0, "ETH": 0.0, "BTC": 0.0, "SHINE": 0.01, "USDT": 1.0}
        self.manual_vault_fee_bps = 25
        self.whale_orderflow_ratio = 50.0
        self.whale_sentiment = "NEUTRAL"
        self.whale_boost_multiplier = 1.0
        self.whale_dump_alert = False
        self.cvd_net_volume = 0.0
        self.whale_fast_ratio = 50.0
        self.whale_fast_cvd = 0.0
        self.multi_whale_windows = {"SOL": [], "BNB": [], "ETH": [], "BTC": []}
        self.multi_whale_stats = {
            s: {"whaleBuyPct": 50.0, "whaleNetUsd": 0.0, "bidWallRatio": 50.0, "rsi15m": 50.0, "support": 0.0, "resistance": 0.0, "whaleTrades": 0}
            for s in ("SOL", "BNB", "ETH", "BTC")
        }
        self.quant_prices = []
        self.quant_last_sample_ts = 0.0
        self.quant_rsi = 50.0
        self.quant_trend = "NEUTRAL"
        self.quant_dip_mult = 1.0
        self.quant_size_mult = 1.0
        self.quant_trail_mult = 1.0
        self.orderbook_bid_ratio = 50.0
        self.http_session = None
        self.last_db_sync_ts = 0.0
        self.taker_fee_pct = 0.001
        self.manual_fee_pct = 0.0025
        self.dex_actual_fee_pct = 0.0006
        self.owner_fee_pool = 0.0
        self.owner_shine_fee_pool = 0.0
        self.owner_profit_5pct_pool = 0.0
        self.airdrop_5pct_pool = 0.0
        self.charity_5pct_pool = 0.0
        self.commodity_last_tick_ts = 0.0
        self.commodity_products = [
            {"id": "PROD_1", "name": "Shine HD Glow Cream", "basePrice": 10.0, "currentPrice": 10.0, "change24h": 0.0, "high24h": 10.0, "low24h": 10.0, "volume": 1420},
            {"id": "PROD_2", "name": "Shine HD Glow Lotion", "basePrice": 10.0, "currentPrice": 10.0, "change24h": 0.0, "high24h": 10.0, "low24h": 10.0, "volume": 980},
            {"id": "PROD_3", "name": "Shine Face Wash", "basePrice": 10.0, "currentPrice": 10.0, "change24h": 0.0, "high24h": 10.0, "low24h": 10.0, "volume": 2150},
            {"id": "PROD_4", "name": "Shine Serum", "basePrice": 10.0, "currentPrice": 10.0, "change24h": 0.0, "high24h": 10.0, "low24h": 10.0, "volume": 1840},
            {"id": "PROD_5", "name": "Shine Glycerin", "basePrice": 5.0, "currentPrice": 5.0, "change24h": 0.0, "high24h": 5.0, "low24h": 5.0, "volume": 3200},
            {"id": "PROD_6", "name": "Shine Vaseline", "basePrice": 5.0, "currentPrice": 5.0, "change24h": 0.0, "high24h": 5.0, "low24h": 5.0, "volume": 4100},
            {"id": "PROD_7", "name": "Shine Hair Oil", "basePrice": 20.0, "currentPrice": 20.0, "change24h": 0.0, "high24h": 20.0, "low24h": 20.0, "volume": 870},
            {"id": "PROD_8", "name": "Shine Silky Shampoo", "basePrice": 25.0, "currentPrice": 25.0, "change24h": 0.0, "high24h": 25.0, "low24h": 25.0, "volume": 1250},
            {"id": "PROD_9", "name": "Shine Skin Polish", "basePrice": 50.0, "currentPrice": 50.0, "change24h": 0.0, "high24h": 50.0, "low24h": 50.0, "volume": 640},
            {"id": "PROD_10", "name": "Shine Facial Kit", "basePrice": 100.0, "currentPrice": 100.0, "change24h": 0.0, "high24h": 100.0, "low24h": 100.0, "volume": 520}
        ]
        self.min_net_profit_usdt = 0.001
        self.network_mode = NETWORK_MODE
        self.solana_dex_mode = os.environ.get("DEX_MODE", f"PANCAKESWAP_BSC_{NETWORK_MODE}")
        self.dex_execution_mode = os.environ.get("DEX_EXECUTION_MODE", "VAULT_ONCHAIN").upper().strip()
        self.dex_slippage_bps = int(os.environ.get("DEX_SLIPPAGE_BPS", "150"))
        self.contract_deploy_iso = os.environ.get("CONTRACT_DEPLOY_ISO", "2026-12-05T21:18:29Z")
        self.bsc_usdt_address = os.environ.get("BSC_USDT_ADDRESS", DEFAULT_USDT_ADDR)
        self.bsc_wbnb_address = os.environ.get("BSC_WBNB_ADDRESS", DEFAULT_WBNB_ADDR)
        self.bsc_target_token = os.environ.get("BSC_TARGET_TOKEN", DEFAULT_TARGET_TOKEN)
        _env_vault = os.environ.get("SHINE_VAULT_ADDRESS", "").strip()
        _env_core = os.environ.get("SHINE_CORE_ADDRESS", "").strip()
        self.shine_vault_address = "0xa72F3B7e9a66bC667Eb1Cc799F08eF8c83b7AB13" if (not _env_vault or _env_vault.lower() == "0x17b7f022e4e881ea3d0847e980aeaafa6b2cc04e") else _env_vault
        self.shine_core_address = "0xE82aEfF60113C3a6D7fD8AF10d02886d549eEd61" if (not _env_core or _env_core.lower() == "0xbc40d31ba4f7a7e5536cd1e1705ac015228ef02c") else _env_core
        self.shine_token_address = os.environ.get("SHINE_TOKEN_ADDRESS", "0x080205bE391Ad86a31F7cc1A947c3c438188ae71")
        self.root_owner_address = os.environ.get("ROOT_OWNER_ADDRESS", "0x1bcb5a7d8a987eadbe7fe63b4746e51bb5b01138").lower()
        self.bsc_pancake_router = os.environ.get("BSC_PANCAKE_ROUTER", DEFAULT_ROUTER_ADDR)
        self.bsc_pancake_v2_router = os.environ.get("BSC_PANCAKE_V2_ROUTER", DEFAULT_ROUTER_V2_ADDR)
        self.bsc_pancake_quoter = os.environ.get("BSC_PANCAKE_QUOTER", DEFAULT_QUOTER_V2_ADDR)
        self.cached_onchain_members = {"total_users": 0, "wallets": set(), "upline_map": {}, "last_id": 0, "join_iso_map": {}}
        self.cached_onchain_slots = {"rows": [], "ts": 0.0, "total_users": 0}
        self.last_dex_tx_hash = ""
        self.last_dex_error = ""
        self.pending_dex_prompts = []
        self.maintenance_mode = {"enabled": False, "title": "System Under Maintenance", "message": "We are performing a scheduled upgrade to improve performance and security. Please check back shortly.", "eta": "", "updatedAt": ""}
        self.promo_card = {"enabled": False, "id": "", "title": "", "message": "", "imageUrl": "", "buttonText": "Open Link", "linkUrl": "", "updatedAt": ""}
        self.inactive_accounts = {}
        self.security_logs = []
        self.frozen_wallets = {}
        self.blocked_ips = {}
        self.failed_admin_attempts = {}
        self.ip_req_buckets = {}
        self.sentinel_status = {"active": True, "lastCheck": "", "anomalies": 0, "lastMessage": "All systems normal"}
        self.wallet_payout_overrides = {}
        self.is_render_primary = True
        self.is_standby_backup = False
        self.render_miss_count = 0
        self.home_last_ref_price = 0.0
        self.grid_top = 250.0
        self.airdrop_wallet_address = os.environ.get("AIRDROP_WALLET_ADDRESS", "0xb371Dc77B0E8f7f4eFA06925673B3F063B531832").strip()
        self.charity_wallet_address = os.environ.get("CHARITY_WALLET_ADDRESS", "0x546c521EF3d3E5a9fDCB9F1F50981FCb7B6AD0E9").strip()
        self.airdrop_wallet_usdt = 0.0
        self.charity_wallet_usdt = 0.0
        self.airdrop_wallet_authorized = False
        self.charity_wallet_authorized = False
        self.airdrop_trade_inflight = False
        self.charity_trade_inflight = False
        self.last_special_wallet_sync_ts = 0.0
        self.airdrop_positions = []
        self.charity_positions = []
        self.airdrop_tb_active = False
        self.airdrop_tb_lowest = 0.0
        self.airdrop_last_ref_price = 0.0
        self.charity_tb_active = False
        self.charity_tb_lowest = 0.0
        self.charity_last_ref_price = 0.0
        self.round_allocations = {
            1: 0.08, 2: 0.08, 3: 0.08, 4: 0.08, 5: 0.08,
            6: 0.15, 7: 0.20, 8: 0.25, 9: 0.0, 10: 0.0
        }
        self.bot_slot_specs = [
            {"id": "home", "prefix": "H_", "name": "HOME DCA", "min_fund": 8.0, "dip": 0.20, "whale_dip": 0.35},
            {"id": "micro", "prefix": "M_", "name": "APEX VELOCITY", "min_fund": 24.0, "dip": 0.30, "whale_dip": 0.50},
            {"id": "killer2", "prefix": "K2_", "name": "QUANTUM PULSE", "min_fund": 48.0, "dip": 0.50, "whale_dip": 0.80},
            {"id": "killer3", "prefix": "K3_", "name": "TITAN ABYSS", "min_fund": 80.0, "dip": 0.80, "whale_dip": 1.15},
            {"id": "hyper", "prefix": "HYPER_", "name": "HYPER TITAN", "min_fund": 120.0, "dip": 0.80, "whale_dip": 1.20},
            {"id": "singularity", "prefix": "SNG_", "name": "TITAN SINGULARITY", "min_fund": 168.0, "dip": 1.00, "whale_dip": 1.50},
            {"id": "k7", "prefix": "K7_", "name": "SOVEREIGN ALPHA", "min_fund": 224.0, "dip": 1.40, "whale_dip": 2.00},
            {"id": "k8", "prefix": "K8_", "name": "OBSIDIAN ORACLE", "min_fund": 288.0, "dip": 1.80, "whale_dip": 2.50},
            {"id": "k9", "prefix": "K9_", "name": "IMPERIAL NEXUS", "min_fund": 360.0, "dip": 2.20, "whale_dip": 3.00},
            {"id": "k10", "prefix": "K10_", "name": "APEX PHOENIX", "min_fund": 440.0, "dip": 2.60, "whale_dip": 3.60},
            {"id": "k11", "prefix": "K11_", "name": "COSMIC VANGUARD", "min_fund": 528.0, "dip": 3.00, "whale_dip": 4.20},
            {"id": "k12", "prefix": "K12_", "name": "OMEGA CROWN", "min_fund": 624.0, "dip": 3.50, "whale_dip": 4.80}
        ]
        self.vip_bot_positions = {f"k{i}": [] for i in range(7, 13)}
        self.vip_bot_tb_active = {f"k{i}": False for i in range(7, 13)}
        self.vip_bot_tb_lowest = {f"k{i}": 0.0 for i in range(7, 13)}
        self.vip_bot_last_ref_price = {f"k{i}": 0.0 for i in range(7, 13)}
        self.vip_bot_realized_pnl = {f"k{i}": 0.0 for i in range(7, 13)}
        self.vip_bot_total_trades = {f"k{i}": 0 for i in range(7, 13)}
        self.vip_bot_trades_history = {f"k{i}": [] for i in range(7, 13)}
        self.vip_bot_round_spent = {f"k{i}": {r: 0.0 for r in range(1, 11)} for i in range(7, 13)}
        self.vip_bot_round_borrowed = {f"k{i}": {r: 0.0 for r in range(1, 11)} for i in range(7, 13)}
        self.vip_bot_round_trades_done = {f"k{i}": {r: 0 for r in range(1, 11)} for i in range(7, 13)}
        self.vip_bot_tb_stage = {f"k{i}": "IDLE" for i in range(7, 13)}
        self.micro_tb_stage = "IDLE"
        self.killer2_tb_stage = "IDLE"
        self.killer3_tb_stage = "IDLE"
        self.hyper_tb_stage = "IDLE"
        self.singularity_tb_stage = "IDLE"

        self.home_pool_users = 1
        self.home_round_spent = {r: 0.0 for r in range(1, 11)}
        self.home_round_borrowed = {r: 0.0 for r in range(1, 11)}
        self.macro_profit_vault = 0.0
        self.hyper_pool_active = True
        self.hyper_pool_users = 1
        self.hyper_pool_balance = 0.0
        self.hyper_user_investment = 0.0
        
        self.hyper_positions = []
        self.hyper_round_trades_done = {r: 0 for r in range(1, 11)}
        self.hyper_round_spent = {r: 0.0 for r in range(1, 11)}
        self.hyper_round_borrowed = {r: 0.0 for r in range(1, 11)}
        self.hyper_macro_profit_vault = 0.0
        self.singularity_macro_profit_vault = 0.0
        self.hyper_tb_active = False
        self.hyper_tb_lowest = 0.0
        self.hyper_last_ref_price = 0.0
        self.hyper_realized_pnl = 0.0
        self.hyper_total_trades = 0
        self.micro_pool_users = 1
        self.micro_positions = []
        self.micro_round_trades_done = {r: 0 for r in range(1, 11)}
        self.micro_round_spent = {r: 0.0 for r in range(1, 11)}
        self.micro_round_borrowed = {r: 0.0 for r in range(1, 11)}
        self.micro_macro_profit_vault = 0.0
        self.micro_tb_active = False
        self.micro_tb_lowest = 0.0
        self.micro_last_ref_price = 0.0
        self.micro_realized_pnl = 0.0
        self.micro_total_trades = 0
        self.killer2_pool_users = 1
        self.killer2_positions = []
        self.killer2_round_trades_done = {r: 0 for r in range(1, 11)}
        self.killer2_round_spent = {r: 0.0 for r in range(1, 11)}
        self.killer2_round_borrowed = {r: 0.0 for r in range(1, 11)}
        self.killer2_macro_profit_vault = 0.0
        self.killer2_tb_active = False
        self.killer2_tb_lowest = 0.0
        self.killer2_last_ref_price = 0.0
        self.killer2_realized_pnl = 0.0
        self.killer2_total_trades = 0
        self.killer3_pool_users = 1
        self.killer3_positions = []
        self.killer3_round_trades_done = {r: 0 for r in range(1, 11)}
        self.killer3_round_spent = {r: 0.0 for r in range(1, 11)}
        self.killer3_round_borrowed = {r: 0.0 for r in range(1, 11)}
        self.killer3_macro_profit_vault = 0.0
        self.killer3_tb_active = False
        self.killer3_tb_lowest = 0.0
        self.killer3_last_ref_price = 0.0
        self.killer3_realized_pnl = 0.0
        self.killer3_total_trades = 0
        
        self.connected_wallet_address = ""
        self.wallet_onchain_usdt = 0.0
        self.manual_test_balance = 0.0
        self.manual_realized_pnl = 0.0
        self.wallet_active_positions = []
        self.wallet_open_orders = []
        self.auto_loops = []
        self.spot_realized_pnl = 0.0
        self.db_loaded = False
        self.total_user_capital = 0.0
        self.singularity_active = True
        self.singularity_users = 1
        self.singularity_pool_balance = 0.0
        self.singularity_user_investment = 0.0
        self.singularity_positions = []
        self.singularity_round_trades_done = {r: 0 for r in range(1, 11)}
        self.singularity_realized_pnl = 0.0
        self.singularity_total_trades = 0
        self.singularity_macro_sol = 0.0
        self.singularity_macro_invested = 0.0
        self.singularity_round_spent = {r: 0.0 for r in range(1, 11)}
        self.singularity_round_borrowed = {r: 0.0 for r in range(1, 11)}
        self.singularity_tb_active = False
        self.singularity_tb_lowest = 0.0
        self.singularity_last_ref_price = 0.0
        self.user_claim_epochs = {}
        self.used_principal_txs = set()
        self.used_wallet_change_sigs = set()
        self.owner_real_capital = 0.0
        self.owner_bot_max_capital = 100000.0

    def compute_capped_owner_capital(self, raw_usdt):
        try:
            val = float(raw_usdt or 0.0)
        except Exception:
            val = 0.0
        if val <= 0.0:
            return 0.0
        return round(min(float(getattr(self, 'owner_bot_max_capital', 100000.0)), val), 2)

    def verify_user_slot_onchain(self, wallet_addr, prog_code="V1", level_num=1):
        if not w3_deploy or not wallet_addr or not Web3.is_address(wallet_addr):
            return False
        prog_map = {"V1": 1, "Q2": 2, "T3": 3, "S4": 4, "G5": 5, "N6": 6, "A7": 7, "C8": 8, "S9": 9, "K10": 10}
        p_idx = prog_map.get(str(prog_code).upper(), 1)
        l_idx = max(0, int(level_num) - 1)
        abi = [{"inputs": [{"internalType": "address", "name": "_user", "type": "address"}, {"internalType": "uint8", "name": "_program", "type": "uint8"}, {"internalType": "uint8", "name": "_level", "type": "uint8"}], "name": "isUserLevelActive", "outputs": [{"internalType": "bool", "name": "", "type": "bool"}], "stateMutability": "view", "type": "function"}]
        contract = w3_deploy.eth.contract(address=Web3.to_checksum_address(self.shine_core_address), abi=abi)
        u_cs = Web3.to_checksum_address(wallet_addr)
        for attempt in range(3):
            try:
                if bool(contract.functions.isUserLevelActive(u_cs, p_idx, l_idx).call()):
                    return True
            except Exception:
                pass
            if attempt < 2:
                time.sleep(1.5)
        return False

    def fetch_wallet_usdt_balance(self, wallet_addr):
        if not wallet_addr or not Web3.is_address(wallet_addr):
            return 0.0
        erc20_abi = [
            {"inputs": [{"internalType": "address", "name": "account", "type": "address"}], "name": "balanceOf", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
            {"inputs": [], "name": "decimals", "outputs": [{"internalType": "uint8", "name": "", "type": "uint8"}], "stateMutability": "view", "type": "function"}
        ]
        rpc_list = []
        if w3_deploy:
            rpc_list.append(w3_deploy)
        fallback_urls = [
            "https://bsc-dataseed.binance.org/",
            "https://bsc-rpc.publicnode.com"
        ] if IS_MAINNET else [
            "https://bsc-testnet-rpc.publicnode.com",
            "https://data-seed-prebsc-1-s1.bnbchain.org:8545",
            "https://data-seed-prebsc-2-s1.bnbchain.org:8545",
            "https://data-seed-prebsc-1-s2.bnbchain.org:8545"
        ]
        for u in fallback_urls:
            try:
                rpc_list.append(Web3(Web3.HTTPProvider(u, request_kwargs={"timeout": 8})))
            except Exception:
                pass
        cs_addr = Web3.to_checksum_address(wallet_addr)
        cs_usdt = Web3.to_checksum_address(self.bsc_usdt_address)
        for client in rpc_list:
            try:
                usdt_c = client.eth.contract(address=cs_usdt, abi=erc20_abi)
                raw_bal = usdt_c.functions.balanceOf(cs_addr).call()
                try:
                    dec = int(usdt_c.functions.decimals().call())
                except Exception:
                    dec = 18
                val = round(float(raw_bal) / (10 ** dec), 2)
                if val > 0.0:
                    return val
                continue
            except Exception:
                continue
        candidate_tokens = [self.bsc_usdt_address]
        if DEFAULT_USDT_ADDR.lower() != str(self.bsc_usdt_address or "").lower():
            candidate_tokens.append(DEFAULT_USDT_ADDR)
        call_data = "0x70a08231" + str(wallet_addr).lower().replace("0x", "").zfill(64)
        for tok in candidate_tokens:
            for rpc_url in fallback_urls:
                try:
                    import urllib.request as _ureq
                    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": tok, "data": call_data}, "latest"]}).encode("utf-8")
                    req = _ureq.Request(rpc_url, data=body, headers={"Content-Type": "application/json", "User-Agent": "ShineBot/1.0"})
                    with _ureq.urlopen(req, timeout=8) as r_rpc:
                        j_rpc = json.loads(r_rpc.read().decode("utf-8"))
                    hex_res = j_rpc.get("result", "")
                    if hex_res and hex_res != "0x":
                        raw_int = int(hex_res, 16)
                        val_rpc = round(float(raw_int) / 1e18, 2)
                        if val_rpc > 0.0:
                            return val_rpc
                        continue
                except Exception:
                    continue
        return 0.0

    def fetch_wallet_usdt_balance_exact(self, wallet_addr):
        if not w3_deploy or not wallet_addr or not Web3.is_address(wallet_addr):
            return None
        try:
            erc20_abi = [
                {"inputs": [{"internalType": "address", "name": "account", "type": "address"}], "name": "balanceOf", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
                {"inputs": [], "name": "decimals", "outputs": [{"internalType": "uint8", "name": "", "type": "uint8"}], "stateMutability": "view", "type": "function"}
            ]
            usdt_c = w3_deploy.eth.contract(address=Web3.to_checksum_address(self.bsc_usdt_address), abi=erc20_abi)
            raw_bal = usdt_c.functions.balanceOf(Web3.to_checksum_address(wallet_addr)).call()
            try:
                dec = int(usdt_c.functions.decimals().call())
            except Exception:
                dec = 18
            return round(float(raw_bal) / (10 ** dec), 2)
        except Exception:
            return None

    def get_manual_token_map(self):
        if IS_MAINNET:
            return {
                "USDT": self.bsc_usdt_address,
                "BNB": "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c",
                "SOL": "0x570A5D26f7765Ecb712C0924E4De545B89fD43dF",
                "ETH": "0x2170Ed0880ac9A755fd29B2688956BD959F933F8",
                "BTC": "0x7130d2A12B9BCbFAe4f2634d864A1Ee1Ce3Ead9c",
                "SHINE": self.shine_token_address
            }
        return {
            "USDT": self.bsc_usdt_address,
            "BNB": self.bsc_wbnb_address,
            "SOL": self.bsc_wbnb_address,
            "ETH": "0xd66c6B4F0be8CE5b39D52E0Fd1344c389929B378",
            "BTC": "0x6ce8dA28E2f864420840cF74474eFf5fD80E65B8",
            "SHINE": self.shine_token_address
        }

    def get_symbol_price(self, symbol="SOL"):
        sym = str(symbol or "SOL").upper().strip()
        if sym == "USDT":
            return 1.0
        if sym == "SOL":
            return float(self.live_price or self.token_prices.get("SOL", 0.0) or 0.0)
        return float(self.token_prices.get(sym, 0.0) or 0.0)

    def fetch_vault_manual_balances_sync(self, wallet_addr):
        if not w3_deploy or not Web3.is_address(wallet_addr) or not Web3.is_address(self.shine_vault_address):
            return {}
        try:
            vault_cs = Web3.to_checksum_address(self.shine_vault_address)
            user_cs = Web3.to_checksum_address(wallet_addr)
            v_abi = [{"inputs": [{"internalType": "address", "name": "", "type": "address"}, {"internalType": "address", "name": "", "type": "address"}], "name": "userManualBalances", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"}]
            e_abi = [
                {"inputs": [], "name": "decimals", "outputs": [{"internalType": "uint8", "name": "", "type": "uint8"}], "stateMutability": "view", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "a", "type": "address"}], "name": "balanceOf", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"}
            ]
            vc = w3_deploy.eth.contract(address=vault_cs, abi=v_abi)
            tmap = self.get_manual_token_map()
            out = {}
            direct_out = {}
            for sym, taddr in tmap.items():
                if not Web3.is_address(taddr):
                    out[sym] = 0.0
                    direct_out[sym] = 0.0
                    continue
                try:
                    tcs = Web3.to_checksum_address(taddr)
                    tc = w3_deploy.eth.contract(address=tcs, abi=e_abi)
                    raw_u = int(vc.functions.userManualBalances(user_cs, tcs).call())
                    raw_w = int(tc.functions.balanceOf(user_cs).call())
                    dec = 18
                    try:
                        dec = int(tc.functions.decimals().call())
                    except Exception:
                        pass
                    out[sym] = round(float(raw_u) / (10 ** dec), 8)
                    direct_out[sym] = round(float(raw_w) / (10 ** dec), 8)
                except Exception:
                    out[sym] = 0.0
                    direct_out[sym] = 0.0
            self.wallet_manual_vault_balances[wallet_addr.lower()] = out
            self.wallet_manual_direct_balances[wallet_addr.lower()] = direct_out
            if direct_out.get("USDT", 0.0) > 0 or wallet_addr.lower() not in self.wallet_usdt_map:
                self.wallet_usdt_map[wallet_addr.lower()] = round(direct_out.get("USDT", 0.0), 2)
            return out
        except Exception:
            return {}

    def recalc_manual_balance(self, wallet_addr=""):
        target_w = str(wallet_addr or self.connected_wallet_address or "").lower().strip()
        if not target_w:
            self.manual_test_balance = 0.0
            return
        v_map = self.wallet_manual_vault_balances.get(target_w) or {}
        vault_usdt = float(v_map.get("USDT", 0.0))
        w_ord_inv = sum(float(o.get("invested", o.get("amount", 0.0))) for o in self.wallet_open_orders if o.get("side") == "BUY" and str(o.get("wallet") or "").lower() == target_w)
        copy_locked_inv = sum(float(s.get("totalCapital", s.get("invested", 0.0))) for s in getattr(self, "copy_subscribers", []) if str(s.get("wallet") or "").lower() == target_w)
        atl_locked_inv = sum(float(a.get("usdtAmount", 0.0)) for a in self.auto_loops if str(a.get("wallet") or "").lower() == target_w)
        if vault_usdt > 0.0001:
            calc_bal = max(0.0, round(vault_usdt - w_ord_inv - copy_locked_inv - atl_locked_inv, 2))
        else:
            base_usdt = float(self.wallet_usdt_map.get(target_w, 0.0))
            w_pos_inv = sum(float(p.get("invested", 0.0)) for p in self.wallet_active_positions if str(p.get("wallet") or "").lower() == target_w and not p.get("onChainVerified"))
            calc_bal = max(0.0, round(base_usdt - w_pos_inv - w_ord_inv - copy_locked_inv - atl_locked_inv, 2))
        self.wallet_manual_balance[target_w] = calc_bal
        if target_w == str(self.connected_wallet_address or "").lower().strip():
            self.manual_test_balance = calc_bal

    async def get_http_session(self):
        if self.http_session is None or self.http_session.closed:
            connector = aiohttp.TCPConnector(limit=30, keepalive_timeout=60)
            timeout = aiohttp.ClientTimeout(total=10)
            self.http_session = aiohttp.ClientSession(headers=SUPABASE_HEADERS, connector=connector, timeout=timeout)
        return self.http_session

    def credit_owner_fee(self, fee_usdt, profit_share_usdt=0.0):
        add_amt = max(0.0, float(fee_usdt or 0.0)) + max(0.0, float(profit_share_usdt or 0.0))
        if add_amt > 0.0:
            self.owner_fee_pool = round(self.owner_fee_pool + add_amt, 6)
            try:
                asyncio.create_task(self.db_save_global_div_state())
            except RuntimeError:
                pass

    def recalc_bot_usdt_balance(self):
        vip_active_cost = sum(float(p.get("invested", 0.0)) for k in self.vip_bot_positions for p in self.vip_bot_positions[k])
        scalp_active_cost = (
            sum(float(p.get("invested", 0.0)) for p in self.micro_positions)
            + sum(float(p.get("invested", 0.0)) for p in self.killer2_positions)
            + sum(float(p.get("invested", 0.0)) for p in self.killer3_positions)
            + sum(float(p.get("invested", 0.0)) for p in self.hyper_positions)
            + sum(float(p.get("invested", 0.0)) for p in self.singularity_positions)
            + vip_active_cost
        )
        reg_active_cost = sum(float(p.get("invested", 0.0)) for p in self.active_positions if not p.get("isMacro", False))
        total_active_cost = reg_active_cost + scalp_active_cost + self.macro_vault_invested
        self.usdt_balance = max(0.0, round(self.total_user_capital + self.realized_pnl - total_active_cost, 2))
        self.hyper_pool_balance = self.usdt_balance
        self.singularity_pool_balance = self.usdt_balance

    def _execute_vault_swap_sync(self, is_buy, amount_in_human, owner_fee_human=0.0):
        if self.dex_execution_mode != "VAULT_ONCHAIN":
            return {"status": "SIMULATED", "txHash": ""}
        if not w3_deploy or not BOT_EXECUTOR_KEY:
            return {"status": "SKIPPED_NO_KEY", "txHash": ""}
        try:
            acct = w3_deploy.eth.account.from_key(BOT_EXECUTOR_KEY)
            vault_cs = Web3.to_checksum_address(self.shine_vault_address)
            router_cs = Web3.to_checksum_address(self.bsc_pancake_router)
            usdt_cs = Web3.to_checksum_address(self.bsc_usdt_address)
            target_cs = Web3.to_checksum_address(self.bsc_target_token)
            token_in = usdt_cs if is_buy else target_cs
            token_out = target_cs if is_buy else usdt_cs
            if token_in.lower() == token_out.lower():
                return {"status": "SKIPPED_SAME_TOKEN", "txHash": ""}
            erc20_abi = [
                {"inputs": [], "name": "decimals", "outputs": [{"internalType": "uint8", "name": "", "type": "uint8"}], "stateMutability": "view", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "account", "type": "address"}], "name": "balanceOf", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"}
            ]
            quoter_cs = Web3.to_checksum_address(self.bsc_pancake_quoter)
            wbnb_cs = Web3.to_checksum_address(self.bsc_wbnb_address)
            quoter_abi = [
                {"inputs": [{"components": [{"internalType": "address", "name": "tokenIn", "type": "address"}, {"internalType": "address", "name": "tokenOut", "type": "address"}, {"internalType": "uint256", "name": "amountIn", "type": "uint256"}, {"internalType": "uint24", "name": "fee", "type": "uint24"}, {"internalType": "uint160", "name": "sqrtPriceLimitX96", "type": "uint160"}], "internalType": "struct IQuoterV2.QuoteExactInputSingleParams", "name": "params", "type": "tuple"}], "name": "quoteExactInputSingle", "outputs": [{"internalType": "uint256", "name": "amountOut", "type": "uint256"}, {"internalType": "uint160", "name": "sqrtPriceX96After", "type": "uint160"}, {"internalType": "uint32", "name": "initializedTicksCrossed", "type": "uint32"}, {"internalType": "uint256", "name": "gasEstimate", "type": "uint256"}], "stateMutability": "nonpayable", "type": "function"},
                {"inputs": [{"internalType": "bytes", "name": "path", "type": "bytes"}, {"internalType": "uint256", "name": "amountIn", "type": "uint256"}], "name": "quoteExactInput", "outputs": [{"internalType": "uint256", "name": "amountOut", "type": "uint256"}, {"internalType": "uint160[]", "name": "sqrtPriceX96AfterList", "type": "uint160[]"}, {"internalType": "uint32[]", "name": "initializedTicksCrossedList", "type": "uint32[]"}, {"internalType": "uint256", "name": "gasEstimate", "type": "uint256"}], "stateMutability": "nonpayable", "type": "function"}
            ]
            vault_abi = [
                {"inputs": [{"internalType": "address", "name": "", "type": "address"}], "name": "reservedManualTotals", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "_router", "type": "address"}, {"internalType": "address", "name": "_tokenIn", "type": "address"}, {"internalType": "address", "name": "_tokenOut", "type": "address"}, {"internalType": "uint24", "name": "_fee", "type": "uint24"}, {"internalType": "uint256", "name": "_amountIn", "type": "uint256"}, {"internalType": "uint256", "name": "_amountOutMin", "type": "uint256"}, {"internalType": "uint256", "name": "_ownerFeeAmount", "type": "uint256"}, {"internalType": "uint256", "name": "_deadline", "type": "uint256"}], "name": "executeVaultSwap", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "_router", "type": "address"}, {"internalType": "address", "name": "_tokenIn", "type": "address"}, {"internalType": "address", "name": "_tokenOut", "type": "address"}, {"internalType": "bytes", "name": "_path", "type": "bytes"}, {"internalType": "uint256", "name": "_amountIn", "type": "uint256"}, {"internalType": "uint256", "name": "_amountOutMin", "type": "uint256"}, {"internalType": "uint256", "name": "_ownerFeeAmount", "type": "uint256"}, {"internalType": "uint256", "name": "_deadline", "type": "uint256"}], "name": "executeVaultSwapMulti", "outputs": [], "stateMutability": "nonpayable", "type": "function"}
            ]
            in_contract = w3_deploy.eth.contract(address=token_in, abi=erc20_abi)
            out_contract = w3_deploy.eth.contract(address=token_out, abi=erc20_abi)
            try:
                in_dec = int(in_contract.functions.decimals().call())
            except Exception:
                in_dec = 18
            try:
                out_dec = int(out_contract.functions.decimals().call())
            except Exception:
                out_dec = 18
            amount_in_wei = int(float(amount_in_human) * (10 ** in_dec))
            owner_fee_wei = int(float(owner_fee_human) * (10 ** in_dec)) if (is_buy and owner_fee_human > 0) else 0
            if is_buy and owner_fee_wei > 0 and amount_in_wei > owner_fee_wei:
                amount_in_wei = amount_in_wei - owner_fee_wei
            if amount_in_wei <= 0:
                return {"status": "SKIPPED_ZERO", "txHash": ""}
            vault_total_wei = int(in_contract.functions.balanceOf(vault_cs).call())
            try:
                reserved_manual_wei = int(w3_deploy.eth.contract(address=vault_cs, abi=vault_abi).functions.reservedManualTotals(token_in).call())
            except Exception:
                reserved_manual_wei = 0
            vault_bal_wei = max(0, vault_total_wei - reserved_manual_wei)
            if vault_bal_wei < (amount_in_wei + owner_fee_wei):
                if vault_bal_wei <= owner_fee_wei:
                    return {"status": "INSUFFICIENT_VAULT_BAL", "txHash": ""}
                amount_in_wei = vault_bal_wei - owner_fee_wei
            quoter_c = w3_deploy.eth.contract(address=quoter_cs, abi=quoter_abi)
            best_out = 0
            best_mode = None
            best_fee = 500
            best_path = b""
            for fee_tier in (100, 500):
                try:
                    q_res = quoter_c.functions.quoteExactInputSingle((token_in, token_out, amount_in_wei, fee_tier, 0)).call()
                    q_out = int(q_res[0])
                    if q_out > best_out:
                        best_out = q_out
                        best_mode = "SINGLE"
                        best_fee = fee_tier
                except Exception:
                    pass
            if token_in.lower() != wbnb_cs.lower() and token_out.lower() != wbnb_cs.lower():
                in_bytes = bytes.fromhex(token_in[2:])
                mid_bytes = bytes.fromhex(wbnb_cs[2:])
                out_bytes = bytes.fromhex(token_out[2:])
                for f1, f2 in ((100, 500), (500, 100), (500, 500)):
                    try:
                        packed = in_bytes + int(f1).to_bytes(3, "big") + mid_bytes + int(f2).to_bytes(3, "big") + out_bytes
                        q_res = quoter_c.functions.quoteExactInput(packed, amount_in_wei).call()
                        q_out = int(q_res[0])
                        if q_out > best_out:
                            best_out = q_out
                            best_mode = "MULTI"
                            best_path = packed
                    except Exception:
                        pass
            if best_out <= 0:
                try:
                    q_res = quoter_c.functions.quoteExactInputSingle((token_in, token_out, amount_in_wei, 2500, 0)).call()
                    q_out = int(q_res[0])
                    if q_out > best_out:
                        best_out = q_out
                        best_mode = "SINGLE"
                        best_fee = 2500
                except Exception:
                    pass
                if best_out <= 0 and token_in.lower() != wbnb_cs.lower() and token_out.lower() != wbnb_cs.lower():
                    in_bytes = bytes.fromhex(token_in[2:])
                    mid_bytes = bytes.fromhex(wbnb_cs[2:])
                    out_bytes = bytes.fromhex(token_out[2:])
                    fallback_pairs = ((100, 2500), (500, 2500)) if is_buy else ((2500, 100), (2500, 500))
                    for f1, f2 in fallback_pairs:
                        try:
                            packed = in_bytes + int(f1).to_bytes(3, "big") + mid_bytes + int(f2).to_bytes(3, "big") + out_bytes
                            q_res = quoter_c.functions.quoteExactInput(packed, amount_in_wei).call()
                            q_out = int(q_res[0])
                            if q_out > best_out:
                                best_out = q_out
                                best_mode = "MULTI"
                                best_path = packed
                        except Exception:
                            pass
            if best_out <= 0 or not best_mode:
                v2_res = self._try_vault_swap_v2_fallback(acct, vault_cs, token_in, token_out, wbnb_cs, out_dec, amount_in_wei, owner_fee_wei, is_buy, owner_fee_human)
                if v2_res is not None:
                    return v2_res
                self.last_dex_error = "No V3 liquidity quote (and V2 Vault swap not active)"
                return {"status": "NO_V3_QUOTE", "txHash": ""}
            if (not is_buy) and owner_fee_human > 0:
                quote_usdt = float(best_out) / (10 ** out_dec)
                if quote_usdt > 0.01:
                    calc_fee_wei = int(amount_in_wei * min(0.04, float(owner_fee_human) / quote_usdt))
                    if calc_fee_wei > 0 and calc_fee_wei < amount_in_wei:
                        owner_fee_wei = min(calc_fee_wei, (amount_in_wei * 4) // 100)
                        swap_in_wei = amount_in_wei - owner_fee_wei
                        best_out = max(1, (best_out * swap_in_wei) // amount_in_wei)
                        amount_in_wei = swap_in_wei
            bal_view_abi = [{"inputs": [{"internalType": "address", "name": "a", "type": "address"}], "name": "balanceOf", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"}]
            try:
                out_before_wei = int(w3_deploy.eth.contract(address=token_out, abi=bal_view_abi).functions.balanceOf(vault_cs).call())
            except Exception:
                out_before_wei = 0
            eff_slip = self.dex_slippage_bps if IS_MAINNET else max(self.dex_slippage_bps, 1500)
            min_out_wei = max(1, int(best_out * (10000 - eff_slip) // 10000))
            vault_c = w3_deploy.eth.contract(address=vault_cs, abi=vault_abi)
            deadline = int(time.time()) + 180
            min_gwei = "0.1" if IS_MAINNET else "1"
            with tx_nonce_lock:
                rpc_nonce = w3_deploy.eth.get_transaction_count(acct.address, "pending")
                prev_nonce = tx_nonce_cursor.get(acct.address.lower(), rpc_nonce)
                nonce = max(rpc_nonce, prev_nonce)
                gas_price = max(w3_deploy.eth.gas_price, w3_deploy.to_wei(min_gwei, "gwei"))
                if best_mode == "MULTI":
                    fn_call = vault_c.functions.executeVaultSwapMulti(
                        router_cs, token_in, token_out, best_path, amount_in_wei, min_out_wei, owner_fee_wei, deadline
                    )
                    gas_limit = 460000
                else:
                    fn_call = vault_c.functions.executeVaultSwap(
                        router_cs, token_in, token_out, best_fee, amount_in_wei, min_out_wei, owner_fee_wei, deadline
                    )
                    gas_limit = 340000
                tx = fn_call.build_transaction({
                    "from": acct.address,
                    "nonce": nonce,
                    "gas": gas_limit,
                    "gasPrice": gas_price,
                    "chainId": w3_deploy.eth.chain_id
                })
                signed_tx = w3_deploy.eth.account.sign_transaction(tx, private_key=BOT_EXECUTOR_KEY)
                raw_tx = getattr(signed_tx, "raw_transaction", getattr(signed_tx, "rawTransaction", None))
                sent_hash = w3_deploy.eth.send_raw_transaction(raw_tx)
                tx_nonce_cursor[acct.address.lower()] = nonce + 1
            receipt = w3_deploy.eth.wait_for_transaction_receipt(sent_hash, timeout=120)
            tx_hash = sent_hash.hex()
            if int(getattr(receipt, "status", 0)) == 1:
                self.last_dex_tx_hash = tx_hash
                self.last_dex_error = ""
                return {"status": "CONFIRMED", "txHash": tx_hash}
            self.last_dex_error = f"Reverted: {tx_hash}"
            return {"status": "REVERTED", "txHash": tx_hash}
        except Exception as exc:
            self.last_dex_error = str(exc)[:180]
            return {"status": "ERROR", "error": self.last_dex_error}

    def _try_vault_swap_v2_fallback(self, acct, vault_cs, token_in, token_out, wbnb_cs, out_dec, amount_in_wei, owner_fee_wei, is_buy, owner_fee_human):
        try:
            v2_router_cs = Web3.to_checksum_address(self.bsc_pancake_v2_router)
            v2_router_abi = [
                {"inputs": [{"internalType": "uint256", "name": "amountIn", "type": "uint256"}, {"internalType": "address[]", "name": "path", "type": "address[]"}], "name": "getAmountsOut", "outputs": [{"internalType": "uint256[]", "name": "amounts", "type": "uint256[]"}], "stateMutability": "view", "type": "function"}
            ]
            v2_c = w3_deploy.eth.contract(address=v2_router_cs, abi=v2_router_abi)
            paths = [[token_in, token_out]]
            if token_in.lower() != wbnb_cs.lower() and token_out.lower() != wbnb_cs.lower():
                paths.append([token_in, wbnb_cs, token_out])
            best_v2_out = 0
            best_v2_path = None
            for p in paths:
                try:
                    amts = v2_c.functions.getAmountsOut(amount_in_wei, p).call()
                    q_out = int(amts[-1])
                    if q_out > best_v2_out:
                        best_v2_out = q_out
                        best_v2_path = p
                except Exception:
                    pass
            if best_v2_out <= 0 or not best_v2_path:
                return None
            vault_v2_abi = [
                {"inputs": [{"internalType": "address", "name": "", "type": "address"}], "name": "approvedRouters", "outputs": [{"internalType": "bool", "name": "", "type": "bool"}], "stateMutability": "view", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "_router", "type": "address"}, {"internalType": "address", "name": "_tokenIn", "type": "address"}, {"internalType": "address", "name": "_tokenOut", "type": "address"}, {"internalType": "address[]", "name": "_path", "type": "address[]"}, {"internalType": "uint256", "name": "_amountIn", "type": "uint256"}, {"internalType": "uint256", "name": "_amountOutMin", "type": "uint256"}, {"internalType": "uint256", "name": "_ownerFeeAmount", "type": "uint256"}, {"internalType": "uint256", "name": "_deadline", "type": "uint256"}], "name": "executeVaultSwapV2", "outputs": [], "stateMutability": "nonpayable", "type": "function"}
            ]
            vault_v2_c = w3_deploy.eth.contract(address=vault_cs, abi=vault_v2_abi)
            is_approved = False
            try:
                is_approved = bool(vault_v2_c.functions.approvedRouters(v2_router_cs).call())
            except Exception:
                is_approved = False
            if not is_approved:
                return None
            if (not is_buy) and owner_fee_human > 0:
                quote_usdt = float(best_v2_out) / (10 ** out_dec)
                if quote_usdt > 0.01:
                    calc_fee_wei = int(amount_in_wei * min(0.04, float(owner_fee_human) / quote_usdt))
                    if calc_fee_wei > 0 and calc_fee_wei < amount_in_wei:
                        owner_fee_wei = min(calc_fee_wei, (amount_in_wei * 4) // 100)
                        swap_in_wei = amount_in_wei - owner_fee_wei
                        best_v2_out = max(1, (best_v2_out * swap_in_wei) // amount_in_wei)
                        amount_in_wei = swap_in_wei
            min_out_wei = max(1, int(best_v2_out * (10000 - self.dex_slippage_bps) // 10000))
            deadline = int(time.time()) + 180
            min_gwei = "0.1" if IS_MAINNET else "1"
            with tx_nonce_lock:
                rpc_nonce = w3_deploy.eth.get_transaction_count(acct.address, "pending")
                prev_nonce = tx_nonce_cursor.get(acct.address.lower(), rpc_nonce)
                nonce = max(rpc_nonce, prev_nonce)
                gas_price = max(w3_deploy.eth.gas_price, w3_deploy.to_wei(min_gwei, "gwei"))
                tx = vault_v2_c.functions.executeVaultSwapV2(
                    v2_router_cs, token_in, token_out, best_v2_path, amount_in_wei, min_out_wei, owner_fee_wei, deadline
                ).build_transaction({
                    "from": acct.address,
                    "nonce": nonce,
                    "gas": 420000,
                    "gasPrice": gas_price,
                    "chainId": w3_deploy.eth.chain_id
                })
                signed_tx = w3_deploy.eth.account.sign_transaction(tx, private_key=BOT_EXECUTOR_KEY)
                raw_tx = getattr(signed_tx, "raw_transaction", getattr(signed_tx, "rawTransaction", None))
                sent_hash = w3_deploy.eth.send_raw_transaction(raw_tx)
                tx_nonce_cursor[acct.address.lower()] = nonce + 1
            receipt = w3_deploy.eth.wait_for_transaction_receipt(sent_hash, timeout=120)
            tx_hash = sent_hash.hex()
            if int(getattr(receipt, "status", 0)) == 1:
                self.last_dex_tx_hash = tx_hash
                self.last_dex_error = ""
                return {"status": "CONFIRMED", "txHash": tx_hash}
            self.last_dex_error = f"V2 Reverted: {tx_hash}"
            return {"status": "REVERTED", "txHash": tx_hash}
        except Exception as exc:
            self.last_dex_error = f"V2 error: {str(exc)[:140]}"
            return None

    def verify_manual_dex_tx(self, tx_hash: str, wallet_addr: str):
        txh = str(tx_hash or "").strip()
        if not txh.startswith("0x") or len(txh) != 66:
            return {"verified": False, "error": "Invalid transaction hash format"}
        if not w3_deploy:
            return {"verified": False, "error": "BSC RPC client unavailable"}
        try:
            receipt = w3_deploy.eth.get_transaction_receipt(txh)
            st_val = receipt.get("status", 0) if isinstance(receipt, dict) else getattr(receipt, "status", 0)
            if not receipt or int(st_val or 0) != 1:
                return {"verified": False, "error": "PancakeSwap transaction reverted or not confirmed"}
            tx_obj = w3_deploy.eth.get_transaction(txh)
            tx_from = str(tx_obj.get("from", "")).lower().strip()
            if wallet_addr and tx_from != wallet_addr.lower().strip():
                return {"verified": False, "error": "Transaction sender does not match connected wallet"}
            tx_to = str(tx_obj.get("to", "")).lower().strip()
            allowed_routers = {
                str(self.bsc_pancake_v2_router).lower(),
                str(self.bsc_pancake_router).lower(),
                "0x10ed43c718714eb63d5aa57b78b54704e256024e",
                "0xd99d1c33f9fc3444f8101754abc46c52416550d1",
                "0x1b81d678ffb9c0263b24a97847620c99d213eb14",
                "0x13f4ea83d0bd40e75c8222255bc855a974568dd4",
                "0x9a489505a00ce272eaa5e07dba6491314cae3796",
                "0xd9c500dff816a1da21a48a732d3498bf09dc9aeb"
            }
            if tx_to not in allowed_routers:
                return {"verified": False, "error": "Transaction target is not an authorized PancakeSwap router"}
            return {"verified": True, "txHash": txh, "blockNumber": int(receipt.get("blockNumber", 0))}
        except Exception as exc:
            return {"verified": False, "error": f"On-chain verification failed: {str(exc)[:140]}"}

    async def execute_vault_order_swap(self, wallet_addr: str, symbol: str, is_buy: bool, amount_in_human: float, trigger_price: float, order_type: str, record_id: str = "", amount_usdt: float = 0.0, sol_amount: float = 0.0, quote_symbol: str = ""):
        w_low = str(wallet_addr or "").lower().strip()
        if not w_low or float(amount_in_human or 0.0) <= 0:
            return
        sym = str(symbol or "SOL").upper().strip()
        q_map = getattr(self, "_order_quote_map", {})
        q_sym = str(quote_symbol or q_map.get(str(record_id or ""), "USDT")).upper().strip()
        amt_tok = (float(amount_in_human) / 0.01) if (is_buy and q_sym == "SHINE") else float(amount_in_human)
        res = await self.dispatch_user_manual_vault_swap(w_low, sym, is_buy, amt_tok, str(record_id or ""), q_sym)
        if res and res.get("status") == "CONFIRMED":
            filled_out = float(res.get("filledOut") or 0.0)
            if is_buy and filled_out > 0.0 and record_id:
                for p in self.wallet_active_positions:
                    if str(p.get("wallet") or "").lower() == w_low and str(p.get("id")) == str(record_id):
                        p["solAmount"] = round(filled_out, 8)
                for lp in self.auto_loops:
                    if str(lp.get("wallet") or "").lower() == w_low and (str(lp.get("id")) == str(record_id) or str(record_id).startswith(str(lp.get("id")) + "_")):
                        lp["solBought"] = round(filled_out, 8)
                for sub in getattr(self, "copy_subscribers", []):
                    if str(sub.get("wallet") or "").lower() == w_low:
                        for cp in sub.get("activePositions", []):
                            if str(cp.get("posId")) == str(record_id):
                                cp["solAmount"] = round(filled_out, 8)
            return res
        self.queue_manual_dex_prompt(w_low, "BUY" if is_buy else "SELL", amount_usdt if is_buy else 0.0, sol_amount if not is_buy else 0.0, trigger_price, order_type, record_id, sym)
        return None

    def queue_manual_dex_prompt(self, wallet_addr: str, side: str, amount_usdt: float, sol_amount: float, trigger_price: float, order_type: str, record_id: str, symbol: str = "SOL"):
        w_low = str(wallet_addr or "").lower().strip()
        if not w_low:
            return
        is_buy = str(side or "BUY").upper() == "BUY"
        sym = str(symbol or "SOL").upper().strip()
        amt_in = float(amount_usdt or 0.0) if is_buy else float(sol_amount or 0.0)
        v_map = self.wallet_manual_vault_balances.get(w_low) or {}
        in_key = "USDT" if is_buy else sym
        if amt_in > 0 and float(v_map.get(in_key, 0.0)) >= (amt_in * 0.98):
            try:
                asyncio.create_task(self.dispatch_user_manual_vault_swap(w_low, sym, is_buy, amt_in, str(record_id or "")))
                return
            except RuntimeError:
                pass
        self.pending_dex_prompts.insert(0, {
            "promptId": "DEX_" + str(uuid.uuid4())[:6],
            "recordId": str(record_id or ""),
            "wallet": w_low,
            "symbol": sym,
            "side": str(side or "BUY").upper(),
            "amountUsdt": round(float(amount_usdt or 0.0), 4),
            "solAmount": round(float(sol_amount or 0.0), 6),
            "triggerPrice": round(float(trigger_price or 0.0), 4),
            "orderType": str(order_type or "LIMIT"),
            "createdAt": datetime.now(timezone.utc).isoformat()
        })
        self.pending_dex_prompts = self.pending_dex_prompts[:50]

    def compute_pool_batches(self, total_amount_in, is_buy=True, active_users=None, owner_fee_total=0.0):
        amt = float(total_amount_in or 0.0)
        fee_tot = float(owner_fee_total or 0.0)
        if amt <= 0:
            return []
        users_cnt = max(1, int(active_users if active_users is not None else getattr(self, "home_pool_users", 1)))
        by_users = max(1, math.ceil(users_cnt / float(MAX_USERS_PER_BATCH)))
        if is_buy:
            usdt_equiv = amt
        else:
            px = float(getattr(self, "live_price", 0.0) or 0.0)
            usdt_equiv = (amt * px) if px > 0 else amt
        by_usdt = max(1, math.ceil(usdt_equiv / float(MAX_BATCH_TRADE_USDT)))
        batch_count = max(1, by_users, by_usdt)
        per_amt = amt / batch_count
        per_fee = fee_tot / batch_count
        return [(per_amt, per_fee) for _ in range(batch_count)]

    def _execute_user_manual_vault_swap_sync(self, wallet_addr: str, symbol: str, is_buy: bool, amount_in_human: float, fee_bps: int = 25, quote_symbol: str = "USDT"):
        if not w3_deploy or not BOT_EXECUTOR_KEY or not Web3.is_address(wallet_addr) or not Web3.is_address(self.shine_vault_address):
            return {"status": "SKIPPED_NO_WEB3", "txHash": "", "error": "Backend Web3 executor is not configured."}
        try:
            acct = w3_deploy.eth.account.from_key(BOT_EXECUTOR_KEY)
            vault_cs = Web3.to_checksum_address(self.shine_vault_address)
            user_cs = Web3.to_checksum_address(wallet_addr)
            router_cs = Web3.to_checksum_address(self.bsc_pancake_router)
            v2_router_cs = Web3.to_checksum_address(self.bsc_pancake_v2_router)
            quoter_cs = Web3.to_checksum_address(self.bsc_pancake_quoter)
            wbnb_cs = Web3.to_checksum_address(self.bsc_wbnb_address)
            tmap = self.get_manual_token_map()
            sym = str(symbol or "SOL").upper().strip()
            q_sym = str(quote_symbol or "USDT").upper().strip()
            quote_addr = self.shine_token_address if q_sym == "SHINE" else self.bsc_usdt_address
            tok_addr = tmap.get(sym) or self.bsc_target_token
            if not Web3.is_address(tok_addr) or not Web3.is_address(quote_addr):
                return {"status": "INVALID_TOKEN", "txHash": "", "error": f"Unsupported token pair: {sym}/{q_sym}"}
            token_in = Web3.to_checksum_address(quote_addr if is_buy else tok_addr)
            token_out = Web3.to_checksum_address(tok_addr if is_buy else quote_addr)
            erc_abi = [
                {"inputs": [], "name": "decimals", "outputs": [{"internalType": "uint8", "name": "", "type": "uint8"}], "stateMutability": "view", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "a", "type": "address"}], "name": "balanceOf", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "o", "type": "address"}, {"internalType": "address", "name": "s", "type": "address"}], "name": "allowance", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"}
            ]
            code_in = w3_deploy.eth.get_code(token_in)
            code_out = w3_deploy.eth.get_code(token_out)
            if not code_in or len(code_in) == 0 or not code_out or len(code_out) == 0:
                return {"status": "UNDEPLOYED_TOKEN_ON_NETWORK", "txHash": "", "error": f"{sym} token contract is not deployed on active BSC network."}
            c_in = w3_deploy.eth.contract(address=token_in, abi=erc_abi)
            c_out = w3_deploy.eth.contract(address=token_out, abi=erc_abi)
            try: in_dec = int(c_in.functions.decimals().call())
            except Exception: in_dec = 18
            try: out_dec = int(c_out.functions.decimals().call())
            except Exception: out_dec = 18
            amount_in_wei = int(float(amount_in_human) * (10 ** in_dec))
            if amount_in_wei <= 0:
                return {"status": "ZERO_AMOUNT", "txHash": "", "error": "Trade amount must be greater than zero."}
            vault_user_abi = [
                {"inputs": [{"internalType": "address", "name": "", "type": "address"}, {"internalType": "address", "name": "", "type": "address"}], "name": "userManualBalances", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "_user", "type": "address"}, {"internalType": "address", "name": "_router", "type": "address"}, {"internalType": "address", "name": "_tokenIn", "type": "address"}, {"internalType": "address", "name": "_tokenOut", "type": "address"}, {"internalType": "uint24", "name": "_fee", "type": "uint24"}, {"internalType": "uint256", "name": "_amountIn", "type": "uint256"}, {"internalType": "uint256", "name": "_amountOutMin", "type": "uint256"}, {"internalType": "uint256", "name": "_feeBps", "type": "uint256"}, {"internalType": "uint256", "name": "_deadline", "type": "uint256"}], "name": "executeUserManualSwapV3Single", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "_user", "type": "address"}, {"internalType": "address", "name": "_router", "type": "address"}, {"internalType": "address", "name": "_tokenIn", "type": "address"}, {"internalType": "address", "name": "_tokenOut", "type": "address"}, {"internalType": "bytes", "name": "_path", "type": "bytes"}, {"internalType": "uint256", "name": "_amountIn", "type": "uint256"}, {"internalType": "uint256", "name": "_amountOutMin", "type": "uint256"}, {"internalType": "uint256", "name": "_feeBps", "type": "uint256"}, {"internalType": "uint256", "name": "_deadline", "type": "uint256"}], "name": "executeUserManualSwapV3Multi", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "_user", "type": "address"}, {"internalType": "address", "name": "_router", "type": "address"}, {"internalType": "address", "name": "_tokenIn", "type": "address"}, {"internalType": "address", "name": "_tokenOut", "type": "address"}, {"internalType": "address[]", "name": "_path", "type": "address[]"}, {"internalType": "uint256", "name": "_amountIn", "type": "uint256"}, {"internalType": "uint256", "name": "_amountOutMin", "type": "uint256"}, {"internalType": "uint256", "name": "_feeBps", "type": "uint256"}, {"internalType": "uint256", "name": "_deadline", "type": "uint256"}], "name": "executeUserManualSwapV2", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "_user", "type": "address"}, {"internalType": "address", "name": "_router", "type": "address"}, {"internalType": "address", "name": "_tokenIn", "type": "address"}, {"internalType": "address", "name": "_tokenOut", "type": "address"}, {"internalType": "uint24", "name": "_fee", "type": "uint24"}, {"internalType": "uint256", "name": "_amountIn", "type": "uint256"}, {"internalType": "uint256", "name": "_amountOutMin", "type": "uint256"}, {"internalType": "uint256", "name": "_feeBps", "type": "uint256"}, {"internalType": "uint256", "name": "_deadline", "type": "uint256"}], "name": "executeUserWalletSwapV3Single", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "_user", "type": "address"}, {"internalType": "address", "name": "_router", "type": "address"}, {"internalType": "address", "name": "_tokenIn", "type": "address"}, {"internalType": "address", "name": "_tokenOut", "type": "address"}, {"internalType": "bytes", "name": "_path", "type": "bytes"}, {"internalType": "uint256", "name": "_amountIn", "type": "uint256"}, {"internalType": "uint256", "name": "_amountOutMin", "type": "uint256"}, {"internalType": "uint256", "name": "_feeBps", "type": "uint256"}, {"internalType": "uint256", "name": "_deadline", "type": "uint256"}], "name": "executeUserWalletSwapV3Multi", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "_user", "type": "address"}, {"internalType": "address", "name": "_router", "type": "address"}, {"internalType": "address", "name": "_tokenIn", "type": "address"}, {"internalType": "address", "name": "_tokenOut", "type": "address"}, {"internalType": "address[]", "name": "_path", "type": "address[]"}, {"internalType": "uint256", "name": "_amountIn", "type": "uint256"}, {"internalType": "uint256", "name": "_amountOutMin", "type": "uint256"}, {"internalType": "uint256", "name": "_feeBps", "type": "uint256"}, {"internalType": "uint256", "name": "_deadline", "type": "uint256"}], "name": "executeUserWalletSwapV2", "outputs": [], "stateMutability": "nonpayable", "type": "function"}
            ]
            vc = w3_deploy.eth.contract(address=vault_cs, abi=vault_user_abi)
            wallet_bal_wei = int(c_in.functions.balanceOf(user_cs).call())
            wallet_allow_wei = int(c_in.functions.allowance(user_cs, vault_cs).call())
            vault_bal_wei = int(vc.functions.userManualBalances(user_cs, token_in).call())
            if wallet_bal_wei >= int(amount_in_wei * 0.97) and wallet_allow_wei < int(amount_in_wei * 0.97):
                for _ in range(6):
                    time.sleep(1.5)
                    wallet_allow_wei = int(c_in.functions.allowance(user_cs, vault_cs).call())
                    if wallet_allow_wei >= int(amount_in_wei * 0.97):
                        break
            use_wallet_direct = False
            min_ratio = 0.90 if not is_buy else 0.97
            if wallet_bal_wei >= int(amount_in_wei * min_ratio) and wallet_allow_wei >= int(amount_in_wei * min_ratio):
                if wallet_bal_wei < amount_in_wei: amount_in_wei = wallet_bal_wei
                use_wallet_direct = True
            elif vault_bal_wei >= int(amount_in_wei * min_ratio):
                if vault_bal_wei < amount_in_wei: amount_in_wei = vault_bal_wei
            else:
                if wallet_bal_wei >= int(amount_in_wei * min_ratio):
                    return {"status": "NEEDS_APPROVAL", "txHash": "", "error": f"Token approval pending for {sym if not is_buy else 'USDT'}. Please approve and retry."}
                return {"status": "INSUFFICIENT_WALLET_BALANCE", "txHash": "", "error": f"Insufficient on-chain {sym if not is_buy else 'USDT'} balance."}
            out_before_wei = int(c_out.functions.balanceOf(user_cs).call()) if use_wallet_direct else int(vc.functions.userManualBalances(user_cs, token_out).call())
            swap_in_wei = amount_in_wei - ((amount_in_wei * fee_bps) // 10000) if is_buy else amount_in_wei
            quoter_abi = [
                {"inputs": [{"components": [{"internalType": "address", "name": "tokenIn", "type": "address"}, {"internalType": "address", "name": "tokenOut", "type": "address"}, {"internalType": "uint256", "name": "amountIn", "type": "uint256"}, {"internalType": "uint24", "name": "fee", "type": "uint24"}, {"internalType": "uint160", "name": "sqrtPriceLimitX96", "type": "uint160"}], "internalType": "struct IQuoterV2.QuoteExactInputSingleParams", "name": "params", "type": "tuple"}], "name": "quoteExactInputSingle", "outputs": [{"internalType": "uint256", "name": "amountOut", "type": "uint256"}, {"internalType": "uint160", "name": "sqrtPriceX96After", "type": "uint160"}, {"internalType": "uint32", "name": "initializedTicksCrossed", "type": "uint32"}, {"internalType": "uint256", "name": "gasEstimate", "type": "uint256"}], "stateMutability": "nonpayable", "type": "function"},
                {"inputs": [{"internalType": "bytes", "name": "path", "type": "bytes"}, {"internalType": "uint256", "name": "amountIn", "type": "uint256"}], "name": "quoteExactInput", "outputs": [{"internalType": "uint256", "name": "amountOut", "type": "uint256"}, {"internalType": "uint160[]", "name": "sqrtPriceX96AfterList", "type": "uint160[]"}, {"internalType": "uint32[]", "name": "initializedTicksCrossedList", "type": "uint32[]"}, {"internalType": "uint256", "name": "gasEstimate", "type": "uint256"}], "stateMutability": "nonpayable", "type": "function"}
            ]
            quoter_c = w3_deploy.eth.contract(address=quoter_cs, abi=quoter_abi)
            best_out, best_mode, best_fee, best_path = 0, None, 500, b""
            for ft in (100, 500, 2500, 10000):
                try:
                    qr = quoter_c.functions.quoteExactInputSingle((token_in, token_out, swap_in_wei, ft, 0)).call()
                    if int(qr[0]) > best_out: best_out, best_mode, best_fee = int(qr[0]), "V3_SINGLE", ft
                except Exception: pass
            if best_out <= 0 and token_in.lower() != wbnb_cs.lower() and token_out.lower() != wbnb_cs.lower():
                ib, mb, ob = bytes.fromhex(token_in[2:]), bytes.fromhex(wbnb_cs[2:]), bytes.fromhex(token_out[2:])
                for f1, f2 in ((100, 500), (500, 100), (500, 500), (500, 2500), (2500, 500)):
                    try:
                        pk = ib + int(f1).to_bytes(3, "big") + mb + int(f2).to_bytes(3, "big") + ob
                        qr = quoter_c.functions.quoteExactInput(pk, swap_in_wei).call()
                        if int(qr[0]) > best_out: best_out, best_mode, best_path = int(qr[0]), "V3_MULTI", pk
                    except Exception: pass
            v2_best_path, v2_best_out = None, 0
            v2_abi = [{"inputs": [{"internalType": "uint256", "name": "amountIn", "type": "uint256"}, {"internalType": "address[]", "name": "path", "type": "address[]"}], "name": "getAmountsOut", "outputs": [{"internalType": "uint256[]", "name": "amounts", "type": "uint256[]"}], "stateMutability": "view", "type": "function"}]
            v2_c = w3_deploy.eth.contract(address=v2_router_cs, abi=v2_abi)
            v2_paths = [[token_in, token_out]] + ([[token_in, wbnb_cs, token_out]] if token_in.lower() != wbnb_cs.lower() and token_out.lower() != wbnb_cs.lower() else [])
            for vp in v2_paths:
                try:
                    amts = v2_c.functions.getAmountsOut(swap_in_wei, vp).call()
                    if int(amts[-1]) > v2_best_out: v2_best_out, v2_best_path = int(amts[-1]), vp
                except Exception: pass
            if best_out <= 0 and v2_best_out > 0:
                best_out, best_mode = v2_best_out, "V2"
            if best_out <= 0 or not best_mode: return {"status": "NO_QUOTE", "txHash": "", "error": f"No DEX liquidity pool for {sym} on this network."}
            eff_slip = self.dex_slippage_bps if IS_MAINNET else max(self.dex_slippage_bps, 1500)
            deadline = int(time.time()) + 180
            candidates = []
            if best_mode == "V3_SINGLE":
                m_out = max(1, int(best_out * (10000 - eff_slip) // 10000))
                candidates.append(((vc.functions.executeUserWalletSwapV3Single if use_wallet_direct else vc.functions.executeUserManualSwapV3Single)(user_cs, router_cs, token_in, token_out, best_fee, amount_in_wei, m_out, fee_bps, deadline), 450000))
            elif best_mode == "V3_MULTI":
                m_out = max(1, int(best_out * (10000 - eff_slip) // 10000))
                candidates.append(((vc.functions.executeUserWalletSwapV3Multi if use_wallet_direct else vc.functions.executeUserManualSwapV3Multi)(user_cs, router_cs, token_in, token_out, best_path, amount_in_wei, m_out, fee_bps, deadline), 550000))
            if v2_best_out > 0 and v2_best_path:
                m_out_v2 = max(1, int(v2_best_out * (10000 - eff_slip) // 10000))
                candidates.append(((vc.functions.executeUserWalletSwapV2 if use_wallet_direct else vc.functions.executeUserManualSwapV2)(user_cs, v2_router_cs, token_in, token_out, v2_best_path, amount_in_wei, m_out_v2, fee_bps, deadline), 500000))
            chosen_fn, chosen_gas, sim_err = None, 480000, ""
            for cand_fn, cand_def_gas in candidates:
                try:
                    cand_fn.call({"from": acct.address})
                    try:
                        est = int(cand_fn.estimate_gas({"from": acct.address}))
                        chosen_gas = min(850000, max(240000, int(est * 1.25)))
                    except Exception:
                        chosen_gas = cand_def_gas
                    chosen_fn = cand_fn
                    break
                except Exception as sim_exc:
                    sim_err = str(sim_exc)[:160]
            if chosen_fn is None:
                return {"status": "REVERT_SIMULATED", "txHash": "", "error": f"Vault simulation failed: {sim_err or 'Swap route reverted'}"}
            min_gwei = "0.1" if IS_MAINNET else "1"
            with tx_nonce_lock:
                rpc_nonce = w3_deploy.eth.get_transaction_count(acct.address, "pending")
                nonce = max(rpc_nonce, tx_nonce_cursor.get(acct.address.lower(), rpc_nonce))
                gas_price = max(w3_deploy.eth.gas_price, w3_deploy.to_wei(min_gwei, "gwei"))
                tx = chosen_fn.build_transaction({"from": acct.address, "nonce": nonce, "gas": chosen_gas, "gasPrice": gas_price, "chainId": w3_deploy.eth.chain_id})
                signed_tx = w3_deploy.eth.account.sign_transaction(tx, private_key=BOT_EXECUTOR_KEY)
                raw_tx = getattr(signed_tx, "raw_transaction", getattr(signed_tx, "rawTransaction", None))
                sent_hash = w3_deploy.eth.send_raw_transaction(raw_tx)
                tx_nonce_cursor[acct.address.lower()] = nonce + 1
            receipt = w3_deploy.eth.wait_for_transaction_receipt(sent_hash, timeout=120)
            tx_hash = sent_hash.hex()
            if int(getattr(receipt, "status", 0)) == 1:
                try: out_after_wei = int(c_out.functions.balanceOf(user_cs).call()) if use_wallet_direct else int(vc.functions.userManualBalances(user_cs, token_out).call())
                except Exception: out_after_wei = out_before_wei
                filled_out_human = max(0.0, float(out_after_wei - out_before_wei) / (10 ** out_dec))
                self.fetch_vault_manual_balances_sync(wallet_addr)
                return {"status": "CONFIRMED", "txHash": tx_hash, "filledOut": round(filled_out_human, 10)}
            return {"status": "REVERTED", "txHash": tx_hash, "error": f"On-chain vault swap reverted ({tx_hash[:10]}...)"}
        except Exception as exc:
            self.last_dex_error = str(exc)[:180]
            return {"status": "ERROR", "txHash": "", "error": self.last_dex_error}

    async def dispatch_user_manual_vault_swap(self, wallet_addr: str, symbol: str, is_buy: bool, amount_in_human: float, record_id: str = "", quote_symbol: str = "USDT"):
        res = await asyncio.to_thread(self._execute_user_manual_vault_swap_sync, wallet_addr, symbol, is_buy, amount_in_human, self.manual_vault_fee_bps, quote_symbol)
        txh = str((res or {}).get("txHash") or "")
        w_low = str(wallet_addr or "").lower().strip()
        if res and res.get("status") == "CONFIRMED" and txh:
            if record_id:
                for p in self.wallet_active_positions:
                    if str(p.get("wallet") or "").lower() == w_low and str(p.get("id")) == record_id:
                        p["txHash"] = txh
                        p["onChainVerified"] = True
                for tr in self.manual_trades_history:
                    if str(tr.get("wallet") or "").lower() == w_low and str(tr.get("orderId")) == record_id:
                        tr["txHash"] = txh
                        tr["onChainVerified"] = True
            try:
                await asyncio.to_thread(self.fetch_vault_manual_balances_sync, wallet_addr)
                if w_low:
                    self.wallet_usdt_map[w_low] = await asyncio.to_thread(self.fetch_wallet_usdt_balance, wallet_addr)
            except Exception:
                pass
            self.recalc_manual_balance(w_low)
            await manager.broadcast("")
        return res

    async def dispatch_dex_swap(self, is_buy, amount_in_human, owner_fee_human=0.0, active_users=None):
        batches = self.compute_pool_batches(amount_in_human, is_buy=is_buy, active_users=active_users, owner_fee_total=owner_fee_human)
        if len(batches) <= 1:
            res = await asyncio.to_thread(self._execute_vault_swap_sync, is_buy, amount_in_human, owner_fee_human)
        else:
            tasks = [
                asyncio.to_thread(self._execute_vault_swap_sync, is_buy, b_amt, b_fee)
                for b_amt, b_fee in batches
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            res = next((r for r in results if isinstance(r, dict) and r.get("status") == "CONFIRMED"), results[0] if results else {"status": "SKIPPED", "txHash": ""})
        if isinstance(res, dict) and res.get("status") not in ("CONFIRMED", "SKIPPED_NO_WEB3"):
            self.last_dex_error = f"{res.get('status')}: {res.get('error', '')}".strip(": ")
        if float(owner_fee_human or 0.0) > 0:
            try:
                asyncio.create_task(self.db_save_global_div_state())
            except RuntimeError:
                pass
        return res

    async def db_save_global_div_state(self):
        try:
            session = await self.get_http_session()
            state_row = {
                "id": "GLOBAL_DIV_STATE",
                "round": 0,
                "sub_trade": int(self.win_trade_counter),
                "label": json.dumps({
                    "owner": round(self.owner_profit_5pct_pool, 6),
                    "airdrop": round(self.airdrop_5pct_pool, 6),
                    "charity": round(self.charity_5pct_pool, 6),
                    "shineFee": round(self.owner_shine_fee_pool, 6),
                    "ownerFeePool": round(self.owner_fee_pool, 6)
                }),
                "entry_price": round(self.upline_9of10_pool, 6),
                "sol_amount": 0.0,
                "invested": round(self.global_div_1of10_pool, 6),
                "is_macro": False,
                "target_price": 0.0
            }
            for _ in range(3):
                try:
                    async with session.post(f"{SUPABASE_URL}/rest/v1/active_positions?on_conflict=id", json=state_row) as resp:
                        if resp.status in (200, 201, 204):
                            break
                except Exception:
                    pass
                await asyncio.sleep(0.5)
        except Exception:
            pass

    async def db_save_ref_prices(self):
        try:
            session = await self.get_http_session()
            ref_row = {
                "id": "REF_PRICE_STATE",
                "round": 0,
                "sub_trade": 0,
                "label": json.dumps({
                    "home": round(self.home_last_ref_price, 2),
                    "micro": round(self.micro_last_ref_price, 2),
                    "k2": round(self.killer2_last_ref_price, 2),
                    "k3": round(self.killer3_last_ref_price, 2),
                    "hyper": round(self.hyper_last_ref_price, 2),
                    "sng": round(self.singularity_last_ref_price, 2),
                    "k7": round(self.vip_bot_last_ref_price.get("k7", 0.0), 2),
                    "k8": round(self.vip_bot_last_ref_price.get("k8", 0.0), 2),
                    "k9": round(self.vip_bot_last_ref_price.get("k9", 0.0), 2),
                    "k10": round(self.vip_bot_last_ref_price.get("k10", 0.0), 2),
                    "k11": round(self.vip_bot_last_ref_price.get("k11", 0.0), 2),
                    "k12": round(self.vip_bot_last_ref_price.get("k12", 0.0), 2)
                }),
                "entry_price": 0.0,
                "sol_amount": 0.0,
                "invested": 0.0,
                "is_macro": False,
                "target_price": 0.0
            }
            await session.post(f"{SUPABASE_URL}/rest/v1/active_positions?on_conflict=id", json=ref_row)
        except Exception:
            pass

    def apply_profit_split(self, gross_profit):
        if gross_profit <= 0:
            return round(gross_profit, 4)
        user_profit = round(gross_profit * 0.80, 4)
        five_pct = round(gross_profit * 0.05, 6)
        self.owner_profit_5pct_pool = round(self.owner_profit_5pct_pool + five_pct, 6)
        self.airdrop_5pct_pool = round(self.airdrop_5pct_pool + five_pct, 6)
        self.charity_5pct_pool = round(self.charity_5pct_pool + five_pct, 6)
        self.win_trade_counter += 1
        if self.win_trade_counter % 10 == 0:
            self.global_div_1of10_pool = round(self.global_div_1of10_pool + five_pct, 6)
        else:
            self.upline_9of10_pool = round(self.upline_9of10_pool + five_pct, 6)
        asyncio.create_task(self.db_save_global_div_state())
        return user_profit

    def sync_portfolio_totals(self):
        reg_pos = [p for p in self.active_positions if not p.get("isMacro", False)]
        vip_pos = [p for k in self.vip_bot_positions for p in self.vip_bot_positions[k]]
        all_pos = reg_pos + self.micro_positions + self.killer2_positions + self.killer3_positions + self.hyper_positions + self.singularity_positions + vip_pos
        self.sol_balance = round(sum(float(p.get("solAmount", 0.0)) for p in all_pos), 4)
        self.invested_amount = round(sum(float(p.get("invested", 0.0)) for p in all_pos), 2)
        self.avg_entry_price = round(self.invested_amount / self.sol_balance, 2) if self.sol_balance > 0 else 0.0

    def get_min_order_size(self, capital=None):
        return 8.0

    def get_bot_slot_allocation(self, capital=None):
        cap = max(0.0, float(capital if capital is not None else self.total_user_capital))
        bot_ids = [b["id"] for b in self.bot_slot_specs]
        counts = {bid: 0 for bid in bot_ids}
        pools = {bid: 0.0 for bid in bot_ids}
        trade_sizes = {bid: 0.0 for bid in bot_ids}
        if cap < 8.0:
            return {
                "total_slots": 0,
                "trade_size": 0.0,
                "counts": counts,
                "trade_sizes": trade_sizes,
                "bot_funds": pools,
                "active_bots": []
            }

        slot_gross_120 = (
            [10 * i for i in range(1, 61)]
            + [620, 640, 660, 680, 700, 720, 740, 770, 800, 830, 860, 900]
            + [950 + 30 * i for i in range(12)]
            + [1300 + 20 * i for i in range(12)]
            + [1540 + 20 * i for i in range(12)]
            + [1780 + 20 * i for i in range(12)]
        )
        slot_adds_80 = [round(p * 0.80, 2) for p in slot_gross_120]

        rem_cap = cap
        if cap >= 8.0:
            counts["home"] = 1
            pools["home"] = 8.0
            rem_cap = round(cap - 8.0, 2)

        if cap >= 24.0:
            counts["home"], counts["micro"] = 2, 1
            pools["home"], pools["micro"] = 16.0, 8.0
            rem_cap = round(cap - 24.0, 2)
        elif rem_cap >= 8.0:
            extra_s = int(rem_cap // 8.0)
            counts["home"] += extra_s
            pools["home"] += extra_s * 8.0
            rem_cap = round(rem_cap - (extra_s * 8.0), 2)

        if cap >= 48.0:
            counts["home"], counts["micro"], counts["killer2"] = 2, 2, 2
            for bid in bot_ids[:3]:
                pools[bid] = counts[bid] * 8.0
            rem_cap = round(cap - 48.0, 2)
        elif cap >= 24.0 and rem_cap >= 8.0:
            extra_s = int(rem_cap // 8.0)
            add_order = ["micro", "home"]
            for i in range(extra_s):
                tb = add_order[i % len(add_order)]
                counts[tb] += 1
                pools[tb] += 8.0
            rem_cap = round(rem_cap - (extra_s * 8.0), 2)

        if cap >= 80.0:
            counts["home"], counts["micro"], counts["killer2"], counts["killer3"] = 3, 3, 2, 2
            for bid in bot_ids[:4]:
                pools[bid] = counts[bid] * 8.0
            rem_cap = round(cap - 80.0, 2)
        elif cap >= 48.0 and rem_cap >= 8.0:
            extra_s = int(rem_cap // 8.0)
            add_order = ["home", "micro", "killer2"]
            for i in range(extra_s):
                tb = add_order[i % len(add_order)]
                counts[tb] += 1
                pools[tb] += 8.0
            rem_cap = round(rem_cap - (extra_s * 8.0), 2)

        if cap >= 120.0:
            counts["hyper"] = 5
            pools["hyper"] = 40.0
            rem_cap = round(cap - 120.0, 2)
        elif cap >= 80.0 and rem_cap >= 8.0:
            extra_s = int(rem_cap // 8.0)
            for i in range(extra_s):
                tb = bot_ids[i % 4]
                counts[tb] += 1
                pools[tb] += 8.0
            rem_cap = round(rem_cap - (extra_s * 8.0), 2)

        if cap >= 168.0:
            counts["home"] = 4
            counts["singularity"] = 5
            pools["home"] = 32.0
            pools["singularity"] = 40.0
            rem_cap = round(cap - 168.0, 2)
        elif cap >= 120.0 and rem_cap >= 8.0:
            extra_s = int(rem_cap // 8.0)
            for i in range(extra_s):
                tb = bot_ids[i % 5]
                counts[tb] += 1
                pools[tb] += 8.0
            rem_cap = round(rem_cap - (extra_s * 8.0), 2)

        if cap >= 224.0:
            counts["home"] = 5
            counts["micro"] = 5
            counts["killer2"] = 3
            counts["k7"] = 3
            pools["home"] = 40.0
            pools["micro"] = 40.0
            pools["killer2"] = 24.0
            pools["k7"] = 24.0
            rem_cap = round(cap - 224.0, 2)
        elif cap >= 168.0 and rem_cap >= 8.0:
            extra_s = int(rem_cap // 8.0)
            add_order = ["home", "micro", "micro", "killer2"]
            for i in range(extra_s):
                tb = add_order[i % len(add_order)]
                counts[tb] += 1
                pools[tb] += 8.0
            rem_cap = round(rem_cap - (extra_s * 8.0), 2)

        if cap >= 288.0:
            counts["killer2"] = 5
            counts["killer3"] = 5
            counts["k8"] = 3
            pools["killer2"] = 40.0
            pools["killer3"] = 40.0
            pools["k8"] = 24.0
            rem_cap = round(cap - 288.0, 2)
        elif cap >= 224.0 and rem_cap >= 8.0:
            extra_s = int(rem_cap // 8.0)
            add_order = ["killer2", "killer2", "killer3", "killer3", "killer3"]
            for i in range(extra_s):
                tb = add_order[i % len(add_order)]
                counts[tb] += 1
                pools[tb] += 8.0
            rem_cap = round(rem_cap - (extra_s * 8.0), 2)

        cum_threshold = 288.0
        for s_idx in range(9, 121):
            add = slot_adds_80[s_idx - 1]
            prev_t = cum_threshold
            cum_threshold = round(cum_threshold + add, 2)
            if cap < prev_t:
                break
            if s_idx <= 12:
                unlock_bid = bot_ids[s_idx - 1]
                surplus_bid = bot_ids[s_idx - 9]
                if cap >= cum_threshold:
                    counts[unlock_bid] = 3
                    pools[unlock_bid] = 24.0
                    pools[surplus_bid] = round(pools[surplus_bid] + (add - 24.0), 2)
                    rem_cap = round(cap - cum_threshold, 2)
                else:
                    if rem_cap > 0.0:
                        pools[surplus_bid] = round(pools[surplus_bid] + rem_cap, 2)
                        rem_cap = 0.0
                    break
            else:
                target_bid = bot_ids[(s_idx - 9) % 12]
                take = add if cap >= cum_threshold else max(0.0, rem_cap)
                if take > 0.0:
                    pools[target_bid] = round(pools[target_bid] + take, 2)
                    rem_cap = round(max(0.0, cap - cum_threshold), 2) if cap >= cum_threshold else 0.0
                if cap < cum_threshold:
                    break

        if rem_cap > 0.0:
            if cap > 80000.0:
                s_idx = 121
                while rem_cap > 0.0001:
                    chunk = min(rem_cap, 1600.0)
                    tb = bot_ids[(s_idx - 9) % 12]
                    pools[tb] = round(pools[tb] + chunk, 2)
                    rem_cap = round(rem_cap - chunk, 2)
                    s_idx += 1
            else:
                pools["home"] = round(pools["home"] + rem_cap, 2)

        active_bots = [b["id"] for b in self.bot_slot_specs if counts[b["id"]] > 0]
        for bid in active_bots:
            pools[bid] = round(pools[bid], 2)
            trade_sizes[bid] = max(8.0, round(pools[bid] / counts[bid], 2))

        total_slots = sum(counts.values())
        return {
            "total_slots": total_slots,
            "trade_size": trade_sizes.get("home", 8.0),
            "counts": counts,
            "trade_sizes": trade_sizes,
            "bot_funds": pools,
            "active_bots": active_bots
        }

    def get_tier_config(self, capital=None, bot_id="home"):
        cap = float(capital if capital is not None else self.total_user_capital)
        plan = self.get_bot_slot_allocation(cap)
        bot_slots = plan["counts"].get(bot_id, 0)
        trade_size = max(8.0, plan["trade_sizes"].get(bot_id, 0.0)) if bot_slots > 0 else 8.0
        bot_total_fund = round(plan["bot_funds"].get(bot_id, bot_slots * trade_size), 2)
        return {
            "slots": max(1, bot_slots),
            "size": trade_size,
            "net_fund": cap,
            "bot_fund": bot_total_fund,
            "total_slots": plan["total_slots"]
        }

    def check_and_trigger_fund_tiers(self):
        if self.is_paused or self.live_price <= 0 or self.whale_dump_alert:
            return
        fund = self.total_user_capital
        min_ord = self.get_min_order_size(fund)
        if self.usdt_balance < min_ord:
            return
        if fund >= 8.0 and self.usdt_balance >= min_ord and len([p for p in self.active_positions if not p.get("isMacro", False)]) == 0:
            self.execute_buy(is_sub_trade=False)
        if fund >= 24.0 and self.usdt_balance >= min_ord and len(self.micro_positions) == 0:
            self.execute_micro_buy()
        if fund >= 48.0 and self.usdt_balance >= min_ord and len(self.killer2_positions) == 0:
            self.execute_killer2_buy()
        if fund >= 80.0 and self.usdt_balance >= min_ord and len(self.killer3_positions) == 0:
            self.execute_killer3_buy()
        if fund >= 120.0 and self.usdt_balance >= min_ord and len(self.hyper_positions) == 0:
            self.execute_hyper_buy()
        if fund >= 168.0 and self.usdt_balance >= min_ord and len(self.singularity_positions) == 0:
            self.execute_singularity_buy()
        for b in self.bot_slot_specs[6:]:
            k_id = b["id"]
            if fund >= b["min_fund"] and self.usdt_balance >= min_ord and len(self.vip_bot_positions.get(k_id, [])) == 0:
                self.execute_vip_bot_buy(k_id)

    def fetch_onchain_registered_members(self):
        cache = self.cached_onchain_members
        id_to_wallet = cache.setdefault("id_to_wallet", {})
        if not Web3.is_address(self.shine_core_address):
            return cache
        core_abi = [
            {"inputs": [], "name": "lastUserId", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
            {"inputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "name": "idToAddress", "outputs": [{"internalType": "address", "name": "", "type": "address"}], "stateMutability": "view", "type": "function"},
            {"inputs": [{"internalType": "address", "name": "", "type": "address"}], "name": "users", "outputs": [{"internalType": "uint256", "name": "id", "type": "uint256"}, {"internalType": "address", "name": "upline", "type": "address"}, {"internalType": "uint256", "name": "partnersCount", "type": "uint256"}, {"internalType": "uint256", "name": "joinDate", "type": "uint256"}, {"internalType": "bool", "name": "isRegistered", "type": "bool"}], "stateMutability": "view", "type": "function"}
        ]
        mc_abi = [
            {"inputs": [{"components": [{"internalType": "address", "name": "target", "type": "address"}, {"internalType": "bool", "name": "allowFailure", "type": "bool"}, {"internalType": "bytes", "name": "callData", "type": "bytes"}], "internalType": "struct Multicall3.Call3[]", "name": "calls", "type": "tuple[]"}], "name": "aggregate3", "outputs": [{"components": [{"internalType": "bool", "name": "success", "type": "bool"}, {"internalType": "bytes", "name": "returnData", "type": "bytes"}], "internalType": "struct Multicall3.Result[]", "name": "returnData", "type": "tuple[]"}], "stateMutability": "payable", "type": "function"}
        ]
        rpc_clients = []
        if w3_deploy:
            rpc_clients.append(w3_deploy)
        fb_urls = [
            "https://bsc-dataseed.binance.org/",
            "https://bsc-rpc.publicnode.com"
        ] if IS_MAINNET else [
            "https://bsc-testnet-rpc.publicnode.com",
            "https://data-seed-prebsc-1-s1.bnbchain.org:8545",
            "https://data-seed-prebsc-2-s1.bnbchain.org:8545"
        ]
        for u in fb_urls:
            try:
                rpc_clients.append(Web3(Web3.HTTPProvider(u, request_kwargs={"timeout": 8})))
            except Exception:
                pass
        core_cs = Web3.to_checksum_address(self.shine_core_address)
        mc_cs = Web3.to_checksum_address(MULTICALL3_ADDRESS)
        for client in rpc_clients:
            try:
                core = client.eth.contract(address=core_cs, abi=core_abi)
                mc = client.eth.contract(address=mc_cs, abi=mc_abi)
                last_id = int(core.functions.lastUserId().call())
                if last_id <= 0:
                    continue
                cache["total_users"] = max(int(cache.get("total_users", 0)), last_id)
                missing_uids = [uid for uid in range(1, last_id + 1) if uid not in id_to_wallet]
                new_addrs = []
                for chunk_start in range(0, len(missing_uids), 100):
                    uid_chunk = missing_uids[chunk_start:chunk_start + 100]
                    calls = [(core_cs, True, core.encode_abi("idToAddress", [uid])) for uid in uid_chunk]
                    try:
                        res_list = mc.functions.aggregate3(calls).call()
                        for uid, (ok, raw_bytes) in zip(uid_chunk, res_list):
                            if ok and len(raw_bytes) >= 32:
                                addr = ("0x" + raw_bytes[-20:].hex()).lower()
                                if addr != "0x0000000000000000000000000000000000000000":
                                    id_to_wallet[uid] = addr
                                    cache["wallets"].add(addr)
                                    new_addrs.append(addr)
                    except Exception:
                        pass
                still_missing = [uid for uid in range(1, last_id + 1) if uid not in id_to_wallet]
                for uid in still_missing:
                    try:
                        addr = str(core.functions.idToAddress(uid).call()).lower()
                        if addr != "0x0000000000000000000000000000000000000000":
                            id_to_wallet[uid] = addr
                            cache["wallets"].add(addr)
                            new_addrs.append(addr)
                    except Exception:
                        pass
                need_upline = [a for a in list(cache["wallets"]) if a not in cache["upline_map"]]
                for a in new_addrs:
                    if a not in need_upline and a not in cache["upline_map"]:
                        need_upline.append(a)
                for chunk_start in range(0, len(need_upline), 100):
                    sub_addrs = need_upline[chunk_start:chunk_start + 100]
                    u_calls = [(core_cs, True, core.encode_abi("users", [Web3.to_checksum_address(a)])) for a in sub_addrs]
                    try:
                        u_res = mc.functions.aggregate3(u_calls).call()
                        for addr, (ok, raw_bytes) in zip(sub_addrs, u_res):
                            if ok and len(raw_bytes) >= 64:
                                up_addr = ("0x" + raw_bytes[44:64].hex()).lower()
                                if up_addr != "0x0000000000000000000000000000000000000000":
                                    cache["upline_map"][addr] = up_addr
                                if len(raw_bytes) >= 128:
                                    jd_sec = int.from_bytes(raw_bytes[96:128], "big")
                                    if jd_sec > 0:
                                        cache.setdefault("join_iso_map", {})[addr] = datetime.fromtimestamp(jd_sec, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
                    except Exception:
                        pass
                contiguous_id = 0
                for uid in range(1, last_id + 1):
                    if uid in id_to_wallet:
                        contiguous_id = uid
                    else:
                        break
                cache["last_id"] = contiguous_id
                if len(id_to_wallet) >= last_id:
                    break
            except Exception:
                continue
        return cache

    def get_prog_slot_cost(self, prog_code, lvl_num):
        p_map = {"V1": 1, "Q2": 2, "T3": 3, "S4": 4, "G5": 5, "N6": 6, "A7": 7, "C8": 8, "S9": 9, "K10": 10}
        p_num = p_map.get(str(prog_code).upper(), 1)
        lvl = max(1, min(12, int(lvl_num)))
        if p_num <= 5:
            return float((p_num - 1) * 120 + lvl * 10)
        if p_num == 6:
            return float([620, 640, 660, 680, 700, 720, 740, 770, 800, 830, 860, 900][lvl - 1])
        if p_num == 7:
            return float(950 + (lvl - 1) * 30)
        if p_num == 8:
            return float(1300 + (lvl - 1) * 20)
        if p_num == 9:
            return float(1540 + (lvl - 1) * 20)
        return float(1780 + (lvl - 1) * 20)

    def fetch_onchain_all_slots(self, force_refresh=False):
        now_ts = time.time()
        sc = getattr(self, "cached_onchain_slots", None)
        if not isinstance(sc, dict):
            sc = {"rows": [], "ts": 0.0, "total_users": 0}
            self.cached_onchain_slots = sc
        onchain_info = self.fetch_onchain_registered_members()
        tot_u = int(onchain_info.get("total_users", 0))
        if (not force_refresh) and sc.get("rows") and (now_ts - float(sc.get("ts") or 0.0) < 25.0) and int(sc.get("total_users", 0)) == tot_u:
            return list(sc["rows"])
        if not Web3.is_address(self.shine_core_address):
            return list(sc.get("rows") or [])
        id_to_wallet = onchain_info.get("id_to_wallet") or {}
        join_iso_map = onchain_info.get("join_iso_map") or {}
        non_root = sorted({str(addr).lower() for uid, addr in id_to_wallet.items() if int(uid) > 1 and str(addr).lower() != self.root_owner_address})
        if not non_root:
            for a in (onchain_info.get("wallets") or set()):
                al = str(a).lower()
                if al and al != self.root_owner_address:
                    non_root.append(al)
        if not non_root:
            return list(sc.get("rows") or [])
        core_abi = [
            {"inputs": [{"internalType": "address", "name": "_user", "type": "address"}, {"internalType": "uint8", "name": "_program", "type": "uint8"}, {"internalType": "uint8", "name": "_level", "type": "uint8"}], "name": "isUserLevelActive", "outputs": [{"internalType": "bool", "name": "", "type": "bool"}], "stateMutability": "view", "type": "function"}
        ]
        mc_abi = [
            {"inputs": [{"components": [{"internalType": "address", "name": "target", "type": "address"}, {"internalType": "bool", "name": "allowFailure", "type": "bool"}, {"internalType": "bytes", "name": "callData", "type": "bytes"}], "internalType": "struct Multicall3.Call3[]", "name": "calls", "type": "tuple[]"}], "name": "aggregate3", "outputs": [{"components": [{"internalType": "bool", "name": "success", "type": "bool"}, {"internalType": "bytes", "name": "returnData", "type": "bytes"}], "internalType": "struct Multicall3.Result[]", "name": "returnData", "type": "tuple[]"}], "stateMutability": "payable", "type": "function"}
        ]
        rpc_clients = []
        if w3_deploy:
            rpc_clients.append(w3_deploy)
        fb_urls = [
            "https://bsc-dataseed.binance.org/",
            "https://bsc-rpc.publicnode.com"
        ] if IS_MAINNET else [
            "https://bsc-testnet-rpc.publicnode.com",
            "https://data-seed-prebsc-1-s1.bnbchain.org:8545",
            "https://data-seed-prebsc-2-s1.bnbchain.org:8545"
        ]
        for u in fb_urls:
            try:
                rpc_clients.append(Web3(Web3.HTTPProvider(u, request_kwargs={"timeout": 8})))
            except Exception:
                pass
        core_cs = Web3.to_checksum_address(self.shine_core_address)
        mc_cs = Web3.to_checksum_address(MULTICALL3_ADDRESS)
        prog_list = ["V1", "Q2", "T3", "S4", "G5", "N6", "A7", "C8", "S9", "K10"]
        default_iso = str(self.contract_deploy_iso or "2026-12-01T04:00:00")[:19]
        detected = {}
        for w_low in non_root:
            detected[f"{w_low}_V1_1"] = {
                "wallet_address": w_low,
                "program": "V1",
                "level": 1,
                "cost": 10.0,
                "activated_at": join_iso_map.get(w_low) or default_iso
            }
        call_specs = []
        for w_low in non_root:
            w_cs = Web3.to_checksum_address(w_low)
            for p_idx, p_name in enumerate(prog_list, start=1):
                for l_idx in range(12):
                    if p_name == "V1" and l_idx == 0:
                        continue
                    call_specs.append((w_low, w_cs, p_name, p_idx, l_idx, l_idx + 1))
        for client in rpc_clients:
            try:
                core = client.eth.contract(address=core_cs, abi=core_abi)
                mc = client.eth.contract(address=mc_cs, abi=mc_abi)
                all_chunks_ok = True
                for i in range(0, len(call_specs), 100):
                    chunk = call_specs[i:i + 100]
                    m_calls = [(core_cs, True, core.encode_abi("isUserLevelActive", [c[1], c[3], c[4]])) for c in chunk]
                    try:
                        res_list = mc.functions.aggregate3(m_calls).call()
                        for spec, (ok, raw_b) in zip(chunk, res_list):
                            if ok and len(raw_b) >= 32 and int.from_bytes(raw_b[-32:], "big") != 0:
                                w_low, _, p_name, _, _, lvl_num = spec
                                sk = f"{w_low}_{p_name}_{lvl_num}"
                                detected[sk] = {
                                    "wallet_address": w_low,
                                    "program": p_name,
                                    "level": lvl_num,
                                    "cost": self.get_prog_slot_cost(p_name, lvl_num),
                                    "activated_at": join_iso_map.get(w_low) or default_iso
                                }
                    except Exception:
                        all_chunks_ok = False
                if all_chunks_ok:
                    rows = list(detected.values())
                    sc["rows"] = rows
                    sc["ts"] = time.time()
                    sc["total_users"] = tot_u
                    return rows
            except Exception:
                continue
        rows = list(detected.values())
        if len(rows) >= len(sc.get("rows") or []):
            sc["rows"] = rows
            sc["ts"] = time.time()
            sc["total_users"] = tot_u
            return rows
        return list(sc.get("rows") or rows)

    async def fetch_all_supabase_rows(self, session, base_url):
        all_rows = []
        offset = 0
        page_size = 1000
        sep = "&" if "?" in base_url else "?"
        while True:
            page_url = f"{base_url}{sep}limit={page_size}&offset={offset}"
            async with session.get(page_url) as resp:
                if resp.status != 200:
                    return None if offset == 0 else all_rows
                batch = await resp.json()
                if not isinstance(batch, list):
                    break
                all_rows.extend(batch)
                if len(batch) < page_size:
                    break
                offset += page_size
        return all_rows

    async def fetch_real_vault_capital_from_slots(self, session):
        root_owner_lower = self.root_owner_address
        cutoff_prefix = str(self.contract_deploy_iso or "2026-12-01T04:00:00")[:19]
        try:
            onchain_info = await asyncio.to_thread(self.fetch_onchain_registered_members)
            if int(onchain_info.get("total_users", 0)) > 0:
                cnt = int(onchain_info["total_users"])
                self.home_pool_users = cnt
                self.micro_pool_users = cnt
                self.killer2_pool_users = cnt
                self.killer3_pool_users = cnt
                self.hyper_pool_users = cnt
                self.singularity_users = cnt
            onchain_wallets = onchain_info.get("wallets") or set()
            slot_rows = await asyncio.to_thread(self.fetch_onchain_all_slots)
            if isinstance(slot_rows, list):
                unique_slots = {}
                onchain_complete = int(onchain_info.get("total_users", 0)) > 0 and len(onchain_wallets) >= int(onchain_info.get("total_users", 0))
                for s in slot_rows:
                    w_addr = str(s.get("wallet_address") or "").lower().strip()
                    if not w_addr or w_addr == root_owner_lower:
                        continue
                    if onchain_complete and w_addr not in onchain_wallets:
                        continue
                    prog_l = f"{s.get('program')}_{s.get('level')}"
                    ep_c = (getattr(self, "user_claim_epochs", {}) or {}).get(w_addr) or {}
                    if ep_c.get("principalReset") and prog_l in (ep_c.get("claimedSlotKeys") or []):
                        continue
                    s_key = f"{w_addr}_{prog_l}"
                    unique_slots[s_key] = float(s.get("cost") or 0.0)
                total_slot_cost = sum(unique_slots.values())
                return round(total_slot_cost * 0.80, 2)
        except Exception:
            pass
        return None

    async def load_from_database(self):
        regular_pos = []
        try:
            async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
                real_slots_cap = await self.fetch_real_vault_capital_from_slots(session)
                async with session.get(f"{SUPABASE_URL}/rest/v1/bot_state?id=eq.1") as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data and len(data) > 0:
                            row = data[0]
                            self.realized_pnl = float(row.get("realized_pnl", 0.0))
                            if "spot_realized_pnl" in row and row.get("spot_realized_pnl") is not None:
                                self.spot_realized_pnl = float(row.get("spot_realized_pnl"))
                            try:
                                owner_raw_usdt = await asyncio.to_thread(self.fetch_wallet_usdt_balance, self.root_owner_address)
                                self.owner_real_capital = self.compute_capped_owner_capital(owner_raw_usdt)
                            except Exception:
                                self.owner_real_capital = 0.0
                            saved_cap = float(row.get("total_user_capital") or 0.0) if "total_user_capital" in row and row.get("total_user_capital") is not None else 0.0
                            if self.owner_real_capital <= 0.0 and real_slots_cap is not None and saved_cap > real_slots_cap:
                                self.owner_real_capital = round(max(0.0, saved_cap - real_slots_cap), 2)
                            if real_slots_cap is not None:
                                self.total_user_capital = round(real_slots_cap + self.owner_real_capital, 2)
                            elif saved_cap > 0.0:
                                self.total_user_capital = saved_cap
                            if "wallet_balance" in row and row.get("wallet_balance") is not None:
                                self.manual_test_balance = float(row.get("wallet_balance"))
                            if "manual_realized_pnl" in row and row.get("manual_realized_pnl") is not None:
                                self.manual_realized_pnl = float(row.get("manual_realized_pnl"))
                            if "micro_realized_pnl" in row and row.get("micro_realized_pnl") is not None:
                                self.micro_realized_pnl = float(row.get("micro_realized_pnl"))
                            if "killer2_realized_pnl" in row and row.get("killer2_realized_pnl") is not None:
                                self.killer2_realized_pnl = float(row.get("killer2_realized_pnl"))
                            if "killer3_realized_pnl" in row and row.get("killer3_realized_pnl") is not None:
                                self.killer3_realized_pnl = float(row.get("killer3_realized_pnl"))
                            if "hyper_realized_pnl" in row and row.get("hyper_realized_pnl") is not None:
                                self.hyper_realized_pnl = float(row.get("hyper_realized_pnl"))
                            if "singularity_realized_pnl" in row and row.get("singularity_realized_pnl") is not None:
                                self.singularity_realized_pnl = float(row.get("singularity_realized_pnl"))

                async with session.get(f"{SUPABASE_URL}/rest/v1/active_positions?order=created_at.asc") as resp:
                    if resp.status == 200:
                        pos_data = await resp.json()
                        if isinstance(pos_data, list):
                            loaded_positions = []
                            self.hyper_positions = []
                            self.micro_positions = []
                            self.killer2_positions = []
                            self.killer3_positions = []
                            self.singularity_positions = []
                            self.airdrop_positions = []
                            self.charity_positions = []
                            self.hyper_round_spent = {r: 0.0 for r in range(1, 11)}
                            self.hyper_round_borrowed = {r: 0.0 for r in range(1, 11)}
                            self.micro_round_spent = {r: 0.0 for r in range(1, 11)}
                            self.micro_round_borrowed = {r: 0.0 for r in range(1, 11)}
                            self.killer2_round_spent = {r: 0.0 for r in range(1, 11)}
                            self.killer2_round_borrowed = {r: 0.0 for r in range(1, 11)}
                            self.killer3_round_spent = {r: 0.0 for r in range(1, 11)}
                            self.killer3_round_borrowed = {r: 0.0 for r in range(1, 11)}
                            self.singularity_round_spent = {r: 0.0 for r in range(1, 11)}
                            self.singularity_round_borrowed = {r: 0.0 for r in range(1, 11)}
                            self.vip_bot_positions = {f"k{i}": [] for i in range(7, 13)}
                            self.vip_bot_round_trades_done = {f"k{i}": {r: 0 for r in range(1, 11)} for i in range(7, 13)}
                            self.vip_bot_round_spent = {f"k{i}": {r: 0.0 for r in range(1, 11)} for i in range(7, 13)}
                            self.vip_bot_round_borrowed = {f"k{i}": {r: 0.0 for r in range(1, 11)} for i in range(7, 13)}
                            self.wallet_active_positions = []
                            self.wallet_open_orders = []
                            self.auto_loops = []

                            pos_data.sort(key=lambda x: 0 if str(x.get("id", "")).startswith("BOT_") else 1)
                            for p in pos_data:
                                p_id = str(p.get("id", ""))
                                lbl_raw = str(p.get("label") or "")
                                parsed_donor = 0
                                if "LOAN R" in lbl_raw:
                                    try:
                                        parsed_donor = int(lbl_raw.split("LOAN R")[1].split()[0].strip())
                                    except Exception:
                                        parsed_donor = 0
                                pos_obj = {
                                    "id": p_id,
                                    "round": int(p.get("round") or 1),
                                    "subTrade": int(p.get("sub_trade") or 1),
                                    "label": lbl_raw,
                                    "entryPrice": float(p.get("entry_price") or 0.0),
                                    "solAmount": float(p.get("sol_amount") or 0.0),
                                    "invested": float(p.get("invested") or 0.0),
                                    "isMacro": bool(p.get("is_macro") or False),
                                    "borrowedFrom": parsed_donor,
                                    "targetPrice": float(p.get("target_price") or 0.0),
                                    "ts_high": float(p.get("entry_price") or 0.0),
                                    "timestamp": p.get("created_at") or datetime.now(timezone.utc).isoformat()
                                }

                                if p_id == "ID1_STATE":
                                    continue
                                elif p_id == "SYSTEM_MAINTENANCE_MODE":
                                    if lbl_raw.startswith("{"):
                                        try:
                                            self.maintenance_mode.update(json.loads(lbl_raw))
                                        except Exception:
                                            pass
                                    continue
                                elif p_id == "SYSTEM_PROMO_CARD":
                                    if lbl_raw.startswith("{"):
                                        try:
                                            self.promo_card.update(json.loads(lbl_raw))
                                        except Exception:
                                            pass
                                    continue
                                elif p_id == "SYSTEM_INACTIVE_ACCOUNTS":
                                    if lbl_raw.startswith("{"):
                                        try:
                                            self.inactive_accounts = json.loads(lbl_raw)
                                        except Exception:
                                            pass
                                    continue
                                elif p_id == "SYSTEM_SECURITY_LOGS":
                                    if lbl_raw.startswith("["):
                                        try:
                                            self.security_logs = json.loads(lbl_raw)[-150:]
                                        except Exception:
                                            pass
                                    continue
                                elif p_id == "SYSTEM_FROZEN_WALLETS":
                                    if lbl_raw.startswith("{"):
                                        try:
                                            self.frozen_wallets = json.loads(lbl_raw)
                                        except Exception:
                                            pass
                                    continue
                                elif p_id == "GLOBAL_DIV_STATE":
                                    self.win_trade_counter = int(p.get("sub_trade") or 0)
                                    self.upline_9of10_pool = float(p.get("entry_price") or 0.0)
                                    self.global_div_1of10_pool = float(p.get("invested") or 0.0)
                                    if lbl_raw.startswith("{"):
                                        try:
                                            g_meta = json.loads(lbl_raw)
                                            self.owner_profit_5pct_pool = float(g_meta.get("owner") or 0.0)
                                            self.airdrop_5pct_pool = float(g_meta.get("airdrop") or 0.0)
                                            self.charity_5pct_pool = float(g_meta.get("charity") or 0.0)
                                            self.owner_shine_fee_pool = float(g_meta.get("shineFee") or 0.0)
                                            self.owner_fee_pool = float(g_meta.get("ownerFeePool") or 0.0)
                                        except Exception:
                                            pass
                                elif p_id == "REF_PRICE_STATE":
                                    if lbl_raw.startswith("{"):
                                        try:
                                            r_map = json.loads(lbl_raw)
                                            self.home_last_ref_price = float(r_map.get("home") or 0.0)
                                            self.micro_last_ref_price = float(r_map.get("micro") or 0.0)
                                            self.killer2_last_ref_price = float(r_map.get("k2") or 0.0)
                                            self.killer3_last_ref_price = float(r_map.get("k3") or 0.0)
                                            self.hyper_last_ref_price = float(r_map.get("hyper") or 0.0)
                                            self.singularity_last_ref_price = float(r_map.get("sng") or 0.0)
                                            for i in range(7, 13):
                                                k_id = f"k{i}"
                                                self.vip_bot_last_ref_price[k_id] = float(r_map.get(k_id) or 0.0)
                                        except Exception:
                                            pass
                                elif p_id == "COMMODITY_STATE":
                                    if lbl_raw.startswith("{"):
                                        try:
                                            c_map = json.loads(lbl_raw)
                                            for prod in self.commodity_products:
                                                if prod["id"] in c_map:
                                                    p_info = c_map[prod["id"]]
                                                    prod["currentPrice"] = float(p_info.get("p", prod["basePrice"]))
                                                    prod["high24h"] = float(p_info.get("h", prod["currentPrice"]))
                                                    prod["low24h"] = float(p_info.get("l", prod["currentPrice"]))
                                                    prod["volume"] = int(p_info.get("v", prod["volume"]))
                                                    prod["change24h"] = round(((prod["currentPrice"] - prod["basePrice"]) / prod["basePrice"]) * 100.0, 2)
                                        except Exception:
                                            pass
                                elif p_id.startswith("AIR9_"):
                                    if float(pos_obj.get("targetPrice") or 0.0) > 0.0:
                                        pos_obj["onchainTokenAmount"] = float(pos_obj["targetPrice"])
                                    self.airdrop_positions.append(pos_obj)
                                elif p_id.startswith("CHR10_"):
                                    if float(pos_obj.get("targetPrice") or 0.0) > 0.0:
                                        pos_obj["onchainTokenAmount"] = float(pos_obj["targetPrice"])
                                    self.charity_positions.append(pos_obj)
                                elif p_id.startswith("AIR_"):
                                    w_air = p_id[4:].lower()
                                    extra = {}
                                    try:
                                        extra = json.loads(lbl_raw) if lbl_raw.startswith("{") else {}
                                    except Exception:
                                        extra = {}
                                    airdrop_user_store[w_air] = {
                                        "success": True,
                                        "shineBalance": float(p.get("invested") or 0.0),
                                        "holdings": extra.get("holdings", []),
                                        "ordersHistory": extra.get("ordersHistory", []),
                                        "realizedProfit": float(p.get("sol_amount") or 0.0),
                                        "profit24h": float(p.get("entry_price") or 0.0)
                                    }
                                elif p_id.startswith("CLAIM_EPOCH_"):
                                    w_ep = p_id[12:].lower()
                                    try:
                                        ep_data = json.loads(lbl_raw) if lbl_raw.startswith("{") else {}
                                        if w_ep and ep_data.get("epochIso"):
                                            self.user_claim_epochs[w_ep] = {
                                                "epochIso": str(ep_data.get("epochIso"))[:19],
                                                "baseUserEarned": float(ep_data.get("baseUserEarned") or 0.0),
                                                "principalReset": bool(ep_data.get("principalReset", False)),
                                                "claimedSlotKeys": list(ep_data.get("claimedSlotKeys") or []),
                                            }
                                    except Exception:
                                        pass
                                    continue
                                elif p_id.startswith("PAYOUT_WALLET_"):
                                    old_w = p_id[14:].lower()
                                    try:
                                        pw_data = json.loads(lbl_raw) if lbl_raw.startswith("{") else {}
                                        new_w = str(pw_data.get("newWallet") or "").lower().strip()
                                        if Web3.is_address(old_w) and Web3.is_address(new_w):
                                            self.wallet_payout_overrides[old_w] = new_w
                                    except Exception:
                                        pass
                                    continue
                                elif p_id.startswith("ID1_"):
                                    continue
                                elif p_id.startswith("SNG_"):
                                    self.singularity_positions.append(pos_obj)
                                    r_idx = pos_obj["round"]
                                    self.singularity_round_trades_done[r_idx] = self.singularity_round_trades_done.get(r_idx, 0) + 1
                                    if parsed_donor > 0:
                                        self.singularity_round_spent[parsed_donor] = round(self.singularity_round_spent.get(parsed_donor, 0.0) + pos_obj["invested"], 2)
                                        self.singularity_round_borrowed[r_idx] = round(self.singularity_round_borrowed.get(r_idx, 0.0) + pos_obj["invested"], 2)
                                    else:
                                        self.singularity_round_spent[r_idx] = round(self.singularity_round_spent.get(r_idx, 0.0) + pos_obj["invested"], 2)
                                    if pos_obj.get("isMacro", False):
                                        self.singularity_macro_sol += pos_obj["solAmount"]
                                        self.singularity_macro_invested += pos_obj["invested"]
                                elif p_id.startswith("HYPER_"):
                                    self.hyper_positions.append(pos_obj)
                                    r_idx = pos_obj["round"]
                                    self.hyper_round_trades_done[r_idx] = self.hyper_round_trades_done.get(r_idx, 0) + 1
                                    if parsed_donor > 0:
                                        self.hyper_round_spent[parsed_donor] = round(self.hyper_round_spent.get(parsed_donor, 0.0) + pos_obj["invested"], 2)
                                        self.hyper_round_borrowed[r_idx] = round(self.hyper_round_borrowed.get(r_idx, 0.0) + pos_obj["invested"], 2)
                                    else:
                                        self.hyper_round_spent[r_idx] = round(self.hyper_round_spent.get(r_idx, 0.0) + pos_obj["invested"], 2)
                                elif p_id.startswith("M_"):
                                    self.micro_positions.append(pos_obj)
                                    r_idx = pos_obj["round"]
                                    self.micro_round_trades_done[r_idx] = self.micro_round_trades_done.get(r_idx, 0) + 1
                                    if parsed_donor > 0:
                                        self.micro_round_spent[parsed_donor] = round(self.micro_round_spent.get(parsed_donor, 0.0) + pos_obj["invested"], 2)
                                        self.micro_round_borrowed[r_idx] = round(self.micro_round_borrowed.get(r_idx, 0.0) + pos_obj["invested"], 2)
                                    else:
                                        self.micro_round_spent[r_idx] = round(self.micro_round_spent.get(r_idx, 0.0) + pos_obj["invested"], 2)
                                elif p_id.startswith("K2_"):
                                    self.killer2_positions.append(pos_obj)
                                    r_idx = pos_obj["round"]
                                    self.killer2_round_trades_done[r_idx] = self.killer2_round_trades_done.get(r_idx, 0) + 1
                                    if parsed_donor > 0:
                                        self.killer2_round_spent[parsed_donor] = round(self.killer2_round_spent.get(parsed_donor, 0.0) + pos_obj["invested"], 2)
                                        self.killer2_round_borrowed[r_idx] = round(self.killer2_round_borrowed.get(r_idx, 0.0) + pos_obj["invested"], 2)
                                    else:
                                        self.killer2_round_spent[r_idx] = round(self.killer2_round_spent.get(r_idx, 0.0) + pos_obj["invested"], 2)
                                elif p_id.startswith("K3_"):
                                    self.killer3_positions.append(pos_obj)
                                    r_idx = pos_obj["round"]
                                    self.killer3_round_trades_done[r_idx] = self.killer3_round_trades_done.get(r_idx, 0) + 1
                                    if parsed_donor > 0:
                                        self.killer3_round_spent[parsed_donor] = round(self.killer3_round_spent.get(parsed_donor, 0.0) + pos_obj["invested"], 2)
                                        self.killer3_round_borrowed[r_idx] = round(self.killer3_round_borrowed.get(r_idx, 0.0) + pos_obj["invested"], 2)
                                    else:
                                        self.killer3_round_spent[r_idx] = round(self.killer3_round_spent.get(r_idx, 0.0) + pos_obj["invested"], 2)
                                elif p_id.startswith(("K7_", "K8_", "K9_", "K10_", "K11_", "K12_")):
                                    k_id = p_id.split("_")[0].lower()
                                    if k_id in self.vip_bot_positions:
                                        self.vip_bot_positions[k_id].append(pos_obj)
                                        r_idx = pos_obj["round"]
                                        self.vip_bot_round_trades_done[k_id][r_idx] = self.vip_bot_round_trades_done[k_id].get(r_idx, 0) + 1
                                        if parsed_donor > 0:
                                            self.vip_bot_round_spent[k_id][parsed_donor] = round(self.vip_bot_round_spent[k_id].get(parsed_donor, 0.0) + pos_obj["invested"], 2)
                                            self.vip_bot_round_borrowed[k_id][r_idx] = round(self.vip_bot_round_borrowed[k_id].get(r_idx, 0.0) + pos_obj["invested"], 2)
                                        else:
                                            self.vip_bot_round_spent[k_id][r_idx] = round(self.vip_bot_round_spent[k_id].get(r_idx, 0.0) + pos_obj["invested"], 2)
                                elif p_id.startswith("MAN_"):
                                    lbl_parts = str(pos_obj.get("label", "")).split("|")
                                    w_owner = next((x.lower() for x in lbl_parts if x.lower().startswith("0x")), "")
                                    pos_sym = "SOL"
                                    for x in lbl_parts:
                                        if x.upper() in ("SOL", "BNB", "ETH", "BTC", "SHINE", "USDT"):
                                            pos_sym = x.upper()
                                    pos_obj["symbol"] = pos_sym
                                    pos_obj["label"] = lbl_parts[0]
                                    pos_obj["wallet"] = w_owner
                                    lbl_str = lbl_parts[0].upper()
                                    if "TP_SL" in lbl_str or "TP/SL" in lbl_str or "OCO" in lbl_str:
                                        pos_obj["orderType"] = "TP_SL"
                                    elif "TRAILING" in lbl_str:
                                        pos_obj["orderType"] = "TRAILING_STOP"
                                    elif "LIMIT" in lbl_str:
                                        pos_obj["orderType"] = "LIMIT"
                                    elif "TRIGGER" in lbl_str:
                                        pos_obj["orderType"] = "TRIGGER"
                                    elif "AUTO_LOOP" in lbl_str or "LOOP" in lbl_str:
                                        pos_obj["orderType"] = "AUTO_LOOP"
                                    else:
                                        pos_obj["orderType"] = "MARKET"
                                    self.wallet_active_positions.append(pos_obj)
                                elif p_id.startswith("ORD_"):
                                    lbl_meta = str(p.get("label", "")).split("|")
                                    o_type = lbl_meta[1] if len(lbl_meta) > 1 else "LIMIT"
                                    o_side = lbl_meta[2] if len(lbl_meta) > 2 else "BUY"
                                    cb_val = float(lbl_meta[3]) if len(lbl_meta) > 3 else 1.0
                                    act_p = float(lbl_meta[4]) if len(lbl_meta) > 4 else float(p.get("entry_price", 0.0))
                                    trig_p = float(lbl_meta[5]) if len(lbl_meta) > 5 else float(p.get("target_price", 0.0))
                                    o_price = float(p.get("entry_price", 0.0))
                                    lim_saved = float(lbl_meta[6]) if len(lbl_meta) > 6 else o_price
                                    is_act_saved = (lbl_meta[7] == "1") if len(lbl_meta) > 7 else False
                                    w_owner = lbl_meta[8].lower() if len(lbl_meta) > 8 and lbl_meta[8].lower().startswith("0x") else ""
                                    o_sym = lbl_meta[9].upper() if len(lbl_meta) > 9 and lbl_meta[9] else "SOL"
                                    o_invested = float(p.get("invested", 0.0))
                                    o_sol = float(p.get("sol_amount", 0.0))
                                    if o_sol <= 0 and o_price > 0 and o_invested > 0:
                                        o_sol = round(o_invested / o_price, 6)
                                    ord_obj = {
                                        "id": p_id,
                                        "orderId": p_id,
                                        "symbol": o_sym,
                                        "wallet": w_owner,
                                        "orderType": o_type,
                                        "side": o_side,
                                        "amount": o_invested if o_side == "BUY" else o_sol,
                                        "solAmount": o_sol,
                                        "invested": o_invested,
                                        "price": o_price,
                                        "entryPrice": o_price,
                                        "activationPrice": act_p,
                                        "isActivated": is_act_saved,
                                        "stopPrice": trig_p,
                                        "limitPrice": lim_saved,
                                        "triggerDirection": "BELOW" if trig_p <= act_p else "ABOVE",
                                        "callbackPct": cb_val,
                                        "peakTracked": act_p,
                                        "lowestTracked": act_p,
                                        "status": "OPEN",
                                        "statusText": f"{o_type} {o_side} @ ${round(o_price, 2)}",
                                        "timestamp": p.get("created_at", datetime.now(timezone.utc).isoformat())
                                    }
                                    self.wallet_open_orders.append(ord_obj)
                                elif p_id.startswith("BOT_"):
                                    if not hasattr(self, "copy_subscribers"):
                                        self.copy_subscribers = []
                                    lbl_parts = str(pos_obj.get("label", "")).split("|")
                                    b_type = lbl_parts[1] if len(lbl_parts) > 1 else "VELOCITY_DCA"
                                    s_allowed = int(lbl_parts[2]) if len(lbl_parts) > 2 else 1
                                    b_amt = float(pos_obj.get("invested", 10.0))
                                    pnl_saved = float(lbl_parts[3]) if len(lbl_parts) > 3 else 0.0
                                    w_owner = lbl_parts[4].lower() if len(lbl_parts) > 4 and lbl_parts[4].lower().startswith("0x") else ""
                                    self.copy_subscribers.append({
                                        "id": p_id,
                                        "wallet": w_owner,
                                        "botType": b_type,
                                        "totalCapital": b_amt,
                                        "availableReserve": b_amt,
                                        "slotSize": round(b_amt / max(1, s_allowed), 2),
                                        "slotsAllowed": s_allowed,
                                        "activeSlots": 0,
                                        "realizedPnl": pnl_saved,
                                        "activePositions": [],
                                        "entryPrice": float(pos_obj.get("entryPrice", self.live_price)),
                                        "timestamp": p.get("created_at", datetime.now(timezone.utc).isoformat())
                                    })
                                elif p_id.startswith("CPOS_"):
                                    lbl_parts = str(pos_obj.get("label", "")).split("|")
                                    parent_sub_id = lbl_parts[1] if len(lbl_parts) > 1 else ""
                                    if hasattr(self, "copy_subscribers"):
                                        for sub in self.copy_subscribers:
                                            if sub.get("id") == parent_sub_id:
                                                c_entry = float(pos_obj.get("entryPrice", 0.0)) or float(p.get("entry_price", 0.0))
                                                c_inv = float(pos_obj.get("invested", 0.0)) or float(p.get("invested", 0.0))
                                                c_sol = float(pos_obj.get("solAmount", 0.0)) or float(p.get("sol_amount", 0.0))
                                                sub["activePositions"].append({
                                                    "posId": p_id,
                                                    "wallet": sub.get("wallet", ""),
                                                    "entryPrice": c_entry,
                                                    "invested": c_inv,
                                                    "solAmount": c_sol,
                                                    "timestamp": p.get("created_at", datetime.now(timezone.utc).isoformat())
                                                })
                                                sub["activeSlots"] = len(sub["activePositions"])
                                                sub["availableReserve"] = max(0.0, float(sub.get("availableReserve", 0.0)) - c_inv)
                                elif p_id.startswith("ATL_"):
                                    lbl_parts = str(p.get("label", "")).split("|")
                                    b_cb = float(lbl_parts[1]) if len(lbl_parts) > 1 else 0.01
                                    s_cb = float(lbl_parts[2]) if len(lbl_parts) > 2 else 0.01
                                    a_rep = (lbl_parts[3] == "1") if len(lbl_parts) > 3 else True
                                    stg = lbl_parts[4] if len(lbl_parts) > 4 else ("WAITING_SELL_TRIGGER" if float(p.get("sol_amount", 0.0)) > 0 else "WAITING_BUY_TRIGGER")
                                    b_trig = float(lbl_parts[5]) if len(lbl_parts) > 5 else float(p.get("entry_price", 0.0))
                                    s_trig = float(p.get("target_price", 0.0))
                                    cur_peak = float(lbl_parts[7]) if len(lbl_parts) > 7 and float(lbl_parts[7]) > 0 else s_trig
                                    cur_low = 0.0
                                    w_owner = lbl_parts[8].lower() if len(lbl_parts) > 8 and lbl_parts[8].lower().startswith("0x") else ""
                                    l_sym = lbl_parts[9].upper() if len(lbl_parts) > 9 and lbl_parts[9] else "SOL"
                                    sol_qty = float(p.get("sol_amount", 0.0))
                                    inv_amt = float(p.get("invested", 10.0))
                                    exec_p = float(p.get("entry_price", 0.0)) if sol_qty > 0 else 0.0
                                    loop_obj = {
                                        "id": p_id,
                                        "symbol": l_sym,
                                        "wallet": w_owner,
                                        "usdtAmount": inv_amt,
                                        "buyTrigger": b_trig,
                                        "buyCallbackPct": b_cb,
                                        "sellTrigger": s_trig,
                                        "sellCallbackPct": s_cb,
                                        "autoRepeat": a_rep,
                                        "stage": stg,
                                        "solBought": sol_qty,
                                        "buyExecutedPrice": exec_p,
                                        "lowestTracked": cur_low,
                                        "peakTracked": cur_peak,
                                        "profitRealized": 0.0,
                                        "status": f"ARMED (TARGET ${s_trig})" if sol_qty > 0 else f"WAITING BUY (${b_trig})"
                                    }
                                    self.auto_loops.append(loop_obj)
                                else:
                                    loaded_positions.append(pos_obj)

                            self.active_positions = loaded_positions
                            regular_pos = [p for p in self.active_positions if not p.get("isMacro", False)]
                            macro_pos = [p for p in self.active_positions if p.get("isMacro", False)]

                            all_vip_sol = sum(p["solAmount"] for k in self.vip_bot_positions for p in self.vip_bot_positions[k])
                            all_vip_inv = sum(p["invested"] for k in self.vip_bot_positions for p in self.vip_bot_positions[k])
                            all_scalp_sol = (
                                sum(p["solAmount"] for p in self.micro_positions)
                                + sum(p["solAmount"] for p in self.killer2_positions)
                                + sum(p["solAmount"] for p in self.killer3_positions)
                                + sum(p["solAmount"] for p in self.hyper_positions)
                                + sum(p["solAmount"] for p in self.singularity_positions)
                                + all_vip_sol
                            )
                            all_scalp_inv = (
                                sum(p["invested"] for p in self.micro_positions)
                                + sum(p["invested"] for p in self.killer2_positions)
                                + sum(p["invested"] for p in self.killer3_positions)
                                + sum(p["invested"] for p in self.hyper_positions)
                                + sum(p["invested"] for p in self.singularity_positions)
                                + all_vip_inv
                            )
                            self.sol_balance = sum(p["solAmount"] for p in regular_pos) + all_scalp_sol
                            self.invested_amount = sum(p["invested"] for p in regular_pos) + all_scalp_inv
                            self.macro_vault_sol = sum(p["solAmount"] for p in macro_pos)
                            self.macro_vault_invested = sum(p["invested"] for p in macro_pos)
                            self.avg_entry_price = round(self.invested_amount / self.sol_balance if self.sol_balance > 0 else 0.0, 2)
                            self.sub_trade_count = len(regular_pos)
                            self.round_trades_done = {r: 0 for r in range(1, 11)}
                            self.home_round_spent = {r: 0.0 for r in range(1, 11)}
                            self.home_round_borrowed = {r: 0.0 for r in range(1, 11)}
                            for p in regular_pos + macro_pos:
                                r_idx = p.get("round", 1)
                                b_don = p.get("borrowedFrom", 0)
                                if not p.get("isMacro", False):
                                    self.round_trades_done[r_idx] = self.round_trades_done.get(r_idx, 0) + 1
                                if b_don > 0:
                                    self.home_round_spent[b_don] = round(self.home_round_spent.get(b_don, 0.0) + float(p.get("invested", 0.0)), 2)
                                    self.home_round_borrowed[r_idx] = round(self.home_round_borrowed.get(r_idx, 0.0) + float(p.get("invested", 0.0)), 2)
                                else:
                                    self.home_round_spent[r_idx] = round(self.home_round_spent.get(r_idx, 0.0) + float(p.get("invested", 0.0)), 2)

                t_data = await self.fetch_all_supabase_rows(session, f"{SUPABASE_URL}/rest/v1/trades_history?created_at=gte.{self.contract_deploy_iso}&order=created_at.desc")
                if True:
                    if True:
                        if isinstance(t_data, list):
                            bot_logs = []
                            wallet_logs = []
                            scalp_logs = []
                            all_logs = []
                            seen_trade_keys = set()
                            m_pnl = 0.0
                            m_count = 0
                            k2_pnl = 0.0
                            k2_count = 0
                            k3_pnl = 0.0
                            k3_count = 0
                            h_pnl = 0.0
                            sng_pnl = 0.0
                            spot_closed_profit = 0.0
                            wallet_pnl = 0.0

                            micro_logs = []
                            killer2_logs = []
                            killer3_logs = []
                            hyper_logs = []
                            sng_logs = []
                            vip_logs = {f"k{i}": [] for i in range(7, 13)}
                            vip_pnl = {f"k{i}": 0.0 for i in range(7, 13)}
                            vip_cnt = {f"k{i}": 0 for i in range(7, 13)}

                            for t in t_data:
                                e_raw = str(t.get("exec_type", ""))
                                e_parts = e_raw.split("|")
                                e_type = e_parts[0].upper()
                                t_wallet = e_parts[1].lower() if len(e_parts) > 1 and e_parts[1].lower().startswith("0x") else ""
                                ord_id = str(t.get("order_id", "")).upper()
                                side_raw = str(t.get("side") or "BUY").upper()
                                p_val = float(t.get("profit", 0.0))
                                s_qty_val = float(t.get("sol_amount") or 0.0)
                                if "CANCEL" in e_type or e_type.startswith("OPEN_") or e_type in {"LOCKED_FOR_SELL", "PARTIAL_LOCK_UPD", "PARTIAL_REMAINDER", "TRAIL", "LOOP_REARMED", "LOOP_EDITED", "LIMIT_FILLED", "TRAILING_FILLED", "TRIGGER_FILLED", "OCO_FILLED", "COPY_SUB_CLOSED", "ORDER_EDITED", "TPSL_UPDATED", "TRIGGER_TO_LIMIT"}:
                                    continue
                                dedup_key = f"{ord_id}_{side_raw}" if ord_id else f"{side_raw}_{t.get('created_at')}"
                                if dedup_key in seen_trade_keys:
                                    continue
                                seen_trade_keys.add(dedup_key)

                                formatted_t = {
                                    "orderId": ord_id,
                                    "wallet": t_wallet,
                                    "side": t.get("side") or "BUY",
                                    "price": float(t.get("price") or 0.0),
                                    "solAmount": s_qty_val,
                                    "fee": float(t.get("fee") or 0.0),
                                    "profit": p_val,
                                    "realizedPnl": p_val,
                                    "round": int(t.get("round") or 1),
                                    "symbol": (e_parts[2].upper() if len(e_parts) > 2 and e_parts[2] else "SOL"),
                                    "execType": e_type,
                                    "timestamp": t.get("created_at") or datetime.now(timezone.utc).isoformat()
                                }
                                if ord_id.startswith(("AIR9_", "CHR10_")) or "ROUND9_" in e_type or "ROUND10_" in e_type:
                                    continue
                                if ord_id.startswith("ID1_") or "ID1_SHOWCASE" in e_type:
                                    continue
                                all_logs.append(formatted_t)
                                is_sell_trade = (t.get("side") in ["SELL", "AUTO_LOOP_SELL"] or "SELL" in e_type or "EXIT" in e_type or "PROFIT" in e_type)

                                if ord_id.startswith(("MAN_", "ATL_", "ORD_", "COPY_", "CPOS_", "BOT_")) or any(k in e_type for k in ["BUY_FILLED", "SELL_FILLED", "AUTO_TRAILING_LOOP", "MANUAL", "COPY"]):
                                    wallet_logs.append(formatted_t)
                                    if is_sell_trade:
                                        wallet_pnl += p_val
                                        if t_wallet:
                                            self.wallet_manual_pnl[t_wallet] = round(self.wallet_manual_pnl.get(t_wallet, 0.0) + p_val, 4)
                                elif ord_id.startswith("SNG_") or "SINGULARITY" in e_type:
                                    sng_logs.append(formatted_t)
                                    if is_sell_trade:
                                        sng_pnl += p_val
                                elif ord_id.startswith("HYPER_") or (("HYPER" in e_type or "TITAN_POOL" in e_type) and not ord_id.startswith("SNG_")):
                                    hyper_logs.append(formatted_t)
                                    if is_sell_trade:
                                        h_pnl += p_val
                                elif ord_id.startswith("M_") or (("MICRO" in e_type or "APEX" in e_type) and not ord_id.startswith("SNG_")):
                                    micro_logs.append(formatted_t)
                                    scalp_logs.append(formatted_t)
                                    if is_sell_trade:
                                        m_count += 1
                                        m_pnl += p_val
                                elif ord_id.startswith("K2_") or (("KILLER2" in e_type or "QUANTUM" in e_type) and not ord_id.startswith("SNG_")):
                                    killer2_logs.append(formatted_t)
                                    scalp_logs.append(formatted_t)
                                    if is_sell_trade:
                                        k2_count += 1
                                        k2_pnl += p_val
                                elif ord_id.startswith("K3_") or (("KILLER3" in e_type or "ABYSS" in e_type) and not ord_id.startswith("SNG_")):
                                    killer3_logs.append(formatted_t)
                                    scalp_logs.append(formatted_t)
                                    if is_sell_trade:
                                        k3_count += 1
                                        k3_pnl += p_val
                                elif ord_id.startswith(("K7_", "K8_", "K9_", "K10_", "K11_", "K12_")):
                                    k_id = ord_id.split("_")[0].lower()
                                    if k_id in vip_logs:
                                        vip_logs[k_id].append(formatted_t)
                                        scalp_logs.append(formatted_t)
                                        if is_sell_trade:
                                            vip_cnt[k_id] += 1
                                            vip_pnl[k_id] += p_val
                                else:
                                    bot_logs.append(formatted_t)
                                    if is_sell_trade:
                                        spot_closed_profit += p_val

                            self.full_profit_ledger = [x for x in all_logs if ("SELL" in str(x.get("side","")).upper() or "EXIT" in str(x.get("execType","")).upper()) and float(x.get("solAmount") or 0.0) > 0 and not str(x.get("orderId","")).startswith(("MAN_", "ATL_", "ORD_", "COPY_", "CPOS_", "BOT_", "ID1_", "AIR9_", "CHR10_"))]
                            self.trades_history = all_logs[:2000]
                            self.spot_trades_history = bot_logs[:2000]
                            self.micro_trades_history = micro_logs[:2000]
                            self.killer2_trades_history = killer2_logs[:2000]
                            self.killer3_trades_history = killer3_logs[:2000]
                            self.hyper_trades_history = hyper_logs[:2000]
                            self.singularity_trades_history = sng_logs[:2000]
                            self.scalp_trades_history = scalp_logs[:200]
                            self.manual_trades_history = wallet_logs[:200]

                            if self.micro_realized_pnl == 0.0 and m_pnl != 0.0:
                                self.micro_realized_pnl = round(m_pnl, 4)
                            self.micro_total_trades = m_count
                            if self.killer2_realized_pnl == 0.0 and k2_pnl != 0.0:
                                self.killer2_realized_pnl = round(k2_pnl, 4)
                            self.killer2_total_trades = k2_count
                            if self.killer3_realized_pnl == 0.0 and k3_pnl != 0.0:
                                self.killer3_realized_pnl = round(k3_pnl, 4)
                            self.killer3_total_trades = k3_count
                            if self.hyper_realized_pnl == 0.0 and h_pnl != 0.0:
                                self.hyper_realized_pnl = round(h_pnl, 4)
                            self.hyper_total_trades = len([t for t in hyper_logs if str(t.get("side","")).upper() == "SELL"])
                            if self.singularity_realized_pnl == 0.0 and sng_pnl != 0.0:
                                self.singularity_realized_pnl = round(sng_pnl, 4)
                            self.singularity_total_trades = len([t for t in sng_logs if str(t.get("side","")).upper() == "SELL"])
                            if self.spot_realized_pnl == 0.0 and spot_closed_profit != 0.0:
                                self.spot_realized_pnl = round(spot_closed_profit, 4)
                            if self.manual_realized_pnl == 0.0 and wallet_pnl != 0.0:
                                self.manual_realized_pnl = round(wallet_pnl, 4)
                            for i in range(7, 13):
                                k_id = f"k{i}"
                                self.vip_bot_trades_history[k_id] = vip_logs[k_id][:200]
                                self.vip_bot_realized_pnl[k_id] = round(vip_pnl[k_id], 4)
                                self.vip_bot_total_trades[k_id] = vip_cnt[k_id]
                            summed_all = round(self.spot_realized_pnl + self.micro_realized_pnl + self.killer2_realized_pnl + self.killer3_realized_pnl + self.hyper_realized_pnl + self.singularity_realized_pnl + sum(self.vip_bot_realized_pnl.values()), 4)
                            if summed_all != 0.0 or self.realized_pnl == 0.0:
                                self.realized_pnl = summed_all
                            if self.win_trade_counter == 0 and self.realized_pnl > 0.0:
                                bot_sells = [x for x in reversed(self.full_profit_ledger) if float(x.get("profit", 0.0)) > 0.0]
                                for bs in bot_sells:
                                    self.win_trade_counter += 1
                                    fp = round(float(bs.get("profit", 0.0)) * 0.0625, 6)
                                    if self.win_trade_counter % 10 == 0:
                                        self.global_div_1of10_pool = round(self.global_div_1of10_pool + fp, 6)
                                    else:
                                        self.upline_9of10_pool = round(self.upline_9of10_pool + fp, 6)
                                if self.win_trade_counter > 0:
                                    asyncio.create_task(self.db_save_global_div_state())

                            total_active_cost = self.invested_amount + self.macro_vault_invested
                            if self.total_user_capital > 0 and total_active_cost > (self.total_user_capital + max(0.0, self.realized_pnl) + 10.0):
                                clean_plan = self.get_bot_slot_allocation(self.total_user_capital)
                                delete_ids = []
                                upsert_rows = []
                                kept_reg = []
                                for p in regular_pos:
                                    if len(kept_reg) == 0:
                                        kept_reg.append(p)
                                    else:
                                        delete_ids.append(p["id"])
                                regular_pos = kept_reg
                                self.active_positions = kept_reg + macro_pos
                                for lst_attr in ["micro_positions", "killer2_positions", "killer3_positions"]:
                                    lst_val = getattr(self, lst_attr)
                                    if len(lst_val) > 1:
                                        for extra_p in lst_val[1:]:
                                            delete_ids.append(extra_p["id"])
                                        setattr(self, lst_attr, [lst_val[0]])
                                for deep_attr in ["hyper_positions", "singularity_positions"]:
                                    for extra_p in getattr(self, deep_attr):
                                        delete_ids.append(extra_p["id"])
                                    setattr(self, deep_attr, [])
                                for k_id in list(self.vip_bot_positions.keys()):
                                    for extra_p in self.vip_bot_positions[k_id]:
                                        delete_ids.append(extra_p["id"])
                                    self.vip_bot_positions[k_id] = []
                                self.hyper_last_ref_price = 0.0
                                self.singularity_last_ref_price = 0.0
                                for k_id in self.vip_bot_last_ref_price:
                                    self.vip_bot_last_ref_price[k_id] = 0.0
                                self.round_trades_done = {r: 0 for r in range(1, 11)}
                                self.home_round_spent = {r: 0.0 for r in range(1, 11)}
                                self.home_round_borrowed = {r: 0.0 for r in range(1, 11)}
                                for attr_prefix in ["micro", "killer2", "killer3", "hyper", "singularity"]:
                                    setattr(self, f"{attr_prefix}_round_trades_done", {r: 0 for r in range(1, 11)})
                                    setattr(self, f"{attr_prefix}_round_spent", {r: 0.0 for r in range(1, 11)})
                                    setattr(self, f"{attr_prefix}_round_borrowed", {r: 0.0 for r in range(1, 11)})
                                self.vip_bot_round_trades_done = {f"k{i}": {r: 0 for r in range(1, 11)} for i in range(7, 13)}
                                self.vip_bot_round_spent = {f"k{i}": {r: 0.0 for r in range(1, 11)} for i in range(7, 13)}
                                self.vip_bot_round_borrowed = {f"k{i}": {r: 0.0 for r in range(1, 11)} for i in range(7, 13)}
                                clean_pairs = [
                                    (kept_reg, "home"),
                                    (self.micro_positions, "micro"),
                                    (self.killer2_positions, "killer2"),
                                    (self.killer3_positions, "killer3")
                                ]
                                for pos_grp, grp_name in clean_pairs:
                                    clean_size = max(self.get_min_order_size(), float(clean_plan["trade_sizes"].get(grp_name, 8.0) or 8.0))
                                    for p in pos_grp:
                                        ep = float(p.get("entryPrice") or 0.0)
                                        if ep > 0:
                                            net_inv = clean_size * (1.0 - self.taker_fee_pct)
                                            p["invested"] = round(clean_size, 2)
                                            p["solAmount"] = round(net_inv / ep, 4)
                                            p["borrowedFrom"] = 0
                                            r_idx = p.get("round", 1)
                                            if grp_name == "home":
                                                self.round_trades_done[r_idx] = self.round_trades_done.get(r_idx, 0) + 1
                                                self.home_round_spent[r_idx] = round(self.home_round_spent.get(r_idx, 0.0) + p["invested"], 2)
                                            else:
                                                td_dict = getattr(self, f"{grp_name}_round_trades_done")
                                                sp_dict = getattr(self, f"{grp_name}_round_spent")
                                                td_dict[r_idx] = td_dict.get(r_idx, 0) + 1
                                                sp_dict[r_idx] = round(sp_dict.get(r_idx, 0.0) + p["invested"], 2)
                                            upsert_rows.append({
                                                "id": p["id"],
                                                "round": r_idx,
                                                "sub_trade": p.get("subTrade", 1),
                                                "label": p.get("label", ""),
                                                "entry_price": ep,
                                                "sol_amount": p["solAmount"],
                                                "invested": p["invested"],
                                                "is_macro": bool(p.get("isMacro", False)),
                                                "target_price": float(p.get("targetPrice") or 0.0)
                                            })
                                self.sync_portfolio_totals()
                                self.sub_trade_count = len(kept_reg)
                                total_active_cost = self.invested_amount + self.macro_vault_invested
                                for d_id in delete_ids:
                                    try:
                                        await session.delete(f"{SUPABASE_URL}/rest/v1/active_positions?id=eq.{d_id}")
                                    except Exception:
                                        pass
                                for u_row in upsert_rows:
                                    try:
                                        await session.post(f"{SUPABASE_URL}/rest/v1/active_positions?on_conflict=id", json=u_row)
                                    except Exception:
                                        pass
                            if self.total_user_capital <= 0:
                                self.usdt_balance = 0.0
                            else:
                                self.usdt_balance = max(0.0, round(self.total_user_capital + self.realized_pnl - total_active_cost, 2))

                            self.hyper_pool_balance = self.usdt_balance
                            self.singularity_pool_balance = self.usdt_balance

                            if regular_pos:
                                self.ts_high = max(float(p.get("entryPrice", 0.0)) for p in regular_pos)
                            self.recalc_manual_balance()
                            self.db_loaded = True
                            asyncio.create_task(self.db_sync_state())
        except Exception as e:
            print(f"DATABASE LOAD ERROR: {e}")
            return

    async def db_sync_state(self, force=False):
        if not getattr(self, "db_loaded", False) or self.live_price <= 0:
            return
        now_ts = datetime.now(timezone.utc).timestamp()
        if not force and (now_ts - self.last_db_sync_ts) < 2.0:
            return
        self.last_db_sync_ts = now_ts
        try:
            payload = {
                "id": 1,
                "total_user_capital": round(self.total_user_capital, 2),
                "usdt_balance": round(self.usdt_balance, 2),
                "wallet_balance": round(self.manual_test_balance, 2),
                "manual_realized_pnl": round(self.manual_realized_pnl, 4),
                "sol_balance": round(self.sol_balance, 4),
                "invested_amount": round(self.invested_amount, 2),
                "avg_entry_price": round(self.avg_entry_price, 2),
                "realized_pnl": round(self.realized_pnl, 4),
                "spot_realized_pnl": round(self.spot_realized_pnl, 4),
                "micro_realized_pnl": round(self.micro_realized_pnl, 4),
                "killer2_realized_pnl": round(self.killer2_realized_pnl, 4),
                "killer3_realized_pnl": round(self.killer3_realized_pnl, 4),
                "hyper_realized_pnl": round(self.hyper_realized_pnl, 4),
                "hyper_pool_balance": round(self.hyper_pool_balance, 2),
                "singularity_realized_pnl": round(self.singularity_realized_pnl, 4),
                "singularity_pool_balance": round(self.singularity_pool_balance, 2),
                "active_phase": self.active_phase,
                "active_round": self.active_round,
                "sub_trade_count": self.sub_trade_count,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }
            session = await self.get_http_session()
            await asyncio.gather(
                session.post(f"{SUPABASE_URL}/rest/v1/bot_state?on_conflict=id", json=payload),
                self.db_save_ref_prices(),
                return_exceptions=True
            )
        except Exception:
            pass

    async def db_save_buy(self, pos, trade_data):
        try:
            session = await self.get_http_session()
            pos_row = {
                "id": pos["id"],
                "round": pos["round"],
                "sub_trade": pos["subTrade"],
                "label": pos["label"],
                "entry_price": pos["entryPrice"],
                "sol_amount": pos["solAmount"],
                "invested": pos["invested"],
                "is_macro": pos.get("isMacro", False),
                "target_price": pos.get("targetPrice", 0.0)
            }
            db_trade_row = {
                "order_id": str(trade_data.get("order_id") or trade_data.get("orderId")),
                "side": str(trade_data.get("side", "BUY")),
                "price": float(trade_data.get("price", 0.0)),
                "sol_amount": float(trade_data.get("sol_amount") or trade_data.get("solAmount", 0.0)),
                "fee": float(trade_data.get("fee", 0.0)),
                "profit": float(trade_data.get("profit", 0.0)),
                "round": int(trade_data.get("round", 0)),
                "exec_type": str(trade_data.get("exec_type") or trade_data.get("execType", "BUY")),
                "created_at": trade_data.get("created_at") or trade_data.get("timestamp") or datetime.now(timezone.utc).isoformat()
            }
            await asyncio.gather(
                session.post(f"{SUPABASE_URL}/rest/v1/active_positions?on_conflict=id", json=pos_row),
                session.post(f"{SUPABASE_URL}/rest/v1/trades_history", json=db_trade_row),
                return_exceptions=True
            )
            await self.db_sync_state(force=True)
        except Exception:
            pass

    async def db_save_sell_individual(self, pos_id, trade_data):
        try:
            oid_chk = str(trade_data.get("order_id") or trade_data.get("orderId") or "").upper()
            side_chk = str(trade_data.get("side") or "").upper()
            ex_chk = str(trade_data.get("exec_type") or trade_data.get("execType") or "").upper()
            if ("SELL" in side_chk or "EXIT" in ex_chk) and not oid_chk.startswith(("MAN_", "ATL_", "ORD_", "COPY_", "CPOS_", "BOT_", "ID1_", "AIR9_", "CHR10_")):
                if not oid_chk or not any(str(x.get("orderId") or "").upper() == oid_chk for x in self.full_profit_ledger):
                    p_num = float(trade_data.get("profit", 0.0))
                    self.full_profit_ledger.insert(0, {
                        "orderId": oid_chk,
                        "side": side_chk,
                        "price": float(trade_data.get("price", 0.0)),
                        "solAmount": float(trade_data.get("sol_amount") or trade_data.get("solAmount", 0.0)),
                        "fee": float(trade_data.get("fee", 0.0)),
                        "profit": p_num,
                        "realizedPnl": p_num,
                        "round": int(trade_data.get("round", 0)),
                        "execType": ex_chk,
                        "label": str(trade_data.get("label") or ""),
                        "timestamp": trade_data.get("timestamp") or datetime.now(timezone.utc).isoformat()
                    })
        except Exception:
            pass
        try:
            db_row = {
                "order_id": str(trade_data.get("order_id") or trade_data.get("orderId")),
                "side": str(trade_data.get("side")),
                "price": float(trade_data.get("price", 0.0)),
                "sol_amount": float(trade_data.get("sol_amount") or trade_data.get("solAmount", 0.0)),
                "fee": float(trade_data.get("fee", 0.0)),
                "profit": float(trade_data.get("profit", 0.0)),
                "round": int(trade_data.get("round", 0)),
                "exec_type": str(trade_data.get("exec_type") or trade_data.get("execType", "SELL")),
                "created_at": trade_data.get("timestamp") or datetime.now(timezone.utc).isoformat()
            }
            session = await self.get_http_session()
            await asyncio.gather(
                session.delete(f"{SUPABASE_URL}/rest/v1/active_positions?id=eq.{pos_id}"),
                session.post(f"{SUPABASE_URL}/rest/v1/trades_history", json=db_row),
                return_exceptions=True
            )
            await self.db_sync_state()
        except Exception:
            pass

    async def db_save_engine_trade(self, trade_data):
        try:
            db_row = {
                "order_id": str(trade_data.get("order_id") or trade_data.get("orderId")),
                "side": str(trade_data.get("side")),
                "price": float(trade_data.get("price", 0.0)),
                "sol_amount": float(trade_data.get("sol_amount") or trade_data.get("solAmount", 0.0)),
                "fee": float(trade_data.get("fee", 0.0)),
                "profit": float(trade_data.get("profit", 0.0)),
                "round": int(trade_data.get("round", 0)),
                "exec_type": str(trade_data.get("exec_type") or trade_data.get("execType", "ENGINE")),
                "created_at": trade_data.get("timestamp") or datetime.now(timezone.utc).isoformat()
            }
            session = await self.get_http_session()
            await session.post(f"{SUPABASE_URL}/rest/v1/trades_history", json=db_row)
            await self.db_sync_state()
        except Exception:
            pass

    def process_market_trades(self, trades):
        if not trades:
            return
        if not hasattr(self, "whale_trades_window"):
            self.whale_trades_window = []

        now_ts = datetime.now(timezone.utc).timestamp()
        for t in trades:
            price = float(t.get("p", 0.0))
            qty = float(t.get("q", 0.0))
            is_buyer_maker = t.get("m", False)
            trade_val = price * qty
            if trade_val >= 25000.0:
                is_aggressive_buy = not is_buyer_maker
                weight = 2.0 if trade_val >= 100000.0 else (1.5 if trade_val >= 50000.0 else 1.0)
                self.whale_trades_window.append({
                    "val": trade_val * weight,
                    "rawVal": trade_val,
                    "isBuy": is_aggressive_buy,
                    "time": now_ts
                })

        cutoff_120 = now_ts - 120.0
        cutoff_15 = now_ts - 15.0
        cutoff_5 = now_ts - 5.0
        kept = []
        buy_vol = 0.0
        sell_vol = 0.0
        f_buy = 0.0
        f_sell = 0.0
        b5_buy = 0.0
        b5_sell = 0.0
        for x in self.whale_trades_window:
            xt = x["time"]
            if xt >= cutoff_120:
                kept.append(x)
                xv = x["val"]
                if x["isBuy"]:
                    buy_vol += xv
                    if xt >= cutoff_15:
                        f_buy += xv
                        if xt >= cutoff_5:
                            b5_buy += xv
                else:
                    sell_vol += xv
                    if xt >= cutoff_15:
                        f_sell += xv
                        if xt >= cutoff_5:
                            b5_sell += xv
        self.whale_trades_window = kept

        if len(kept) > 0:
            total_vol = buy_vol + sell_vol
            self.cvd_net_volume = round(buy_vol - sell_vol, 2)
            f_tot = f_buy + f_sell
            self.whale_fast_cvd = round(f_buy - f_sell, 2)
            self.whale_fast_ratio = round((f_buy / f_tot) * 100.0, 1) if f_tot > 0 else 50.0
            b5_cvd = b5_buy - b5_sell
            b5_tot = b5_buy + b5_sell
            b5_ratio = (b5_buy / b5_tot) * 100.0 if b5_tot > 0 else 50.0
            if total_vol > 0:
                ratio = round((buy_vol / total_vol) * 100.0, 1)
                self.whale_orderflow_ratio = ratio
                if (ratio >= 58.0 and self.cvd_net_volume >= 100000.0) or (self.whale_fast_ratio >= 66.0 and self.whale_fast_cvd >= 50000.0) or (b5_ratio >= 72.0 and b5_cvd >= 25000.0):
                    self.whale_sentiment = "BULLISH"
                    self.whale_boost_multiplier = 1.30
                    self.whale_dump_alert = False
                elif (ratio <= 40.0 and self.cvd_net_volume <= -100000.0) or (self.whale_fast_ratio <= 34.0 and self.whale_fast_cvd <= -50000.0) or (b5_ratio <= 28.0 and b5_cvd <= -25000.0):
                    self.whale_sentiment = "BEARISH"
                    self.whale_boost_multiplier = 0.80
                    self.whale_dump_alert = True
                else:
                    self.whale_sentiment = "NEUTRAL"
                    self.whale_boost_multiplier = 1.0
                    self.whale_dump_alert = False
        else:
            self.cvd_net_volume = 0.0
            self.whale_fast_cvd = 0.0
            self.whale_fast_ratio = 50.0
            self.whale_orderflow_ratio = 50.0
            self.whale_sentiment = "NEUTRAL"
            self.whale_boost_multiplier = 1.0
            self.whale_dump_alert = False

    def process_multi_whale_trade(self, sym, price, qty, is_buyer_maker):
        sym = str(sym or "").upper()
        if sym not in self.multi_whale_windows:
            return
        trade_val = float(price) * float(qty)
        min_whale = 50000.0 if sym in ("BTC", "ETH") else 25000.0
        now_ts = datetime.now(timezone.utc).timestamp()
        if trade_val >= min_whale:
            weight = 2.0 if trade_val >= (min_whale * 4.0) else (1.5 if trade_val >= (min_whale * 2.0) else 1.0)
            self.multi_whale_windows[sym].append({
                "val": trade_val * weight,
                "rawVal": trade_val,
                "isBuy": (not bool(is_buyer_maker)),
                "time": now_ts
            })
        cutoff = now_ts - 180.0
        kept = [x for x in self.multi_whale_windows[sym] if x["time"] >= cutoff]
        self.multi_whale_windows[sym] = kept
        if kept:
            b_vol = sum(x["val"] for x in kept if x["isBuy"])
            s_vol = sum(x["val"] for x in kept if not x["isBuy"])
            tot = b_vol + s_vol
            st = self.multi_whale_stats[sym]
            st["whaleBuyPct"] = round((b_vol / tot) * 100.0, 1) if tot > 0 else 50.0
            st["whaleNetUsd"] = round(b_vol - s_vol, 2)
            st["whaleTrades"] = len(kept)

    def get_whale_predictions(self):
        preds = {}
        for sym in ("SOL", "BNB", "BTC", "ETH"):
            cur_p = float(self.token_prices.get(sym, 0.0) or 0.0)
            if sym == "SOL" and cur_p <= 0 and self.live_price > 0:
                cur_p = float(self.live_price)
            st = dict(self.multi_whale_stats.get(sym, {}))
            w_pct = float(st.get("whaleBuyPct", 50.0) or 50.0)
            w_net = float(st.get("whaleNetUsd", 0.0) or 0.0)
            if sym == "SOL" and self.whale_orderflow_ratio != 50.0 and int(st.get("whaleTrades", 0)) == 0:
                w_pct = float(self.whale_orderflow_ratio)
                w_net = float(getattr(self, "cvd_net_volume", 0.0) or 0.0)
            bid_ratio = float(st.get("bidWallRatio", 50.0) or 50.0)
            rsi = float(st.get("rsi15m", 50.0) or 50.0)
            sup = float(st.get("support", 0.0) or 0.0)
            res = float(st.get("resistance", 0.0) or 0.0)
            w_cnt = int(st.get("whaleTrades", 0) or 0)
            if cur_p > 0:
                buy_t = sup if (0 < sup < cur_p) else round(cur_p * 0.992, 2)
                sell_t = res if (res > cur_p) else round(cur_p * 1.022, 2)
                if buy_t >= cur_p:
                    buy_t = round(cur_p * 0.992, 2)
                if sell_t <= cur_p:
                    sell_t = round(cur_p * 1.018, 2)
            else:
                buy_t = 0.0
                sell_t = 0.0
            if w_pct >= 58.0 and rsi <= 62.0:
                sig = "STRONG BUY"
            elif w_pct >= 52.0 or (bid_ratio >= 55.0 and rsi <= 52.0):
                sig = "ACCUMULATE"
            elif w_pct <= 42.0 or rsi >= 72.0:
                sig = "WAIT DIP"
            else:
                sig = "SMART FLOW"
            net_abs = abs(w_net)
            net_str = f"{'+' if w_net >= 0 else '-'}${(net_abs / 1e6):.2f}M" if net_abs >= 1e6 else f"{'+' if w_net >= 0 else '-'}${int(round(net_abs / 1000.0))}K"
            wall_str = f"${int(round(buy_t)):,}" if sym == "BTC" else f"${buy_t:,.2f}"
            preds[sym] = {
                "symbol": sym,
                "price": round(cur_p, 2),
                "signal": sig,
                "buyTarget": round(buy_t, 2),
                "sellTarget": round(sell_t, 2),
                "whaleBuyPct": round(w_pct, 1),
                "whaleNetUsd": round(w_net, 2),
                "rsi": round(rsi, 1),
                "lines": [
                    f"Whale flow: {int(round(w_pct))}% BUY ({net_str})",
                    f"Bid wall: {wall_str} · RSI {int(round(rsi))}",
                    f"{w_cnt} whale orders studied" if w_cnt > 0 else f"Orderbook bid ratio: {int(round(bid_ratio))}%"
                ]
            }
        return preds

    def update_quant_indicators(self, new_price):
        if new_price <= 0:
            return
        now_ts = datetime.now(timezone.utc).timestamp()
        if (now_ts - self.quant_last_sample_ts) >= 0.5 or len(self.quant_prices) == 0:
            self.quant_last_sample_ts = now_ts
            self.quant_prices.append(float(new_price))
            if len(self.quant_prices) > 100:
                self.quant_prices.pop(0)
        if len(self.quant_prices) >= 15:
            gains = []
            losses = []
            recent = self.quant_prices[-15:]
            for idx in range(1, len(recent)):
                diff = recent[idx] - recent[idx - 1]
                if diff > 0:
                    gains.append(diff)
                    losses.append(0.0)
                else:
                    gains.append(0.0)
                    losses.append(abs(diff))
            avg_g = sum(gains) / 14.0
            avg_l = sum(losses) / 14.0
            if avg_l == 0:
                self.quant_rsi = 100.0 if avg_g > 0 else 50.0
            else:
                rs = avg_g / avg_l
                self.quant_rsi = round(100.0 - (100.0 / (1.0 + rs)), 2)
        if len(self.quant_prices) >= 21:
            def calc_ema(vals, span):
                k = 2.0 / (span + 1.0)
                e = vals[0]
                for v in vals[1:]:
                    e = (v * k) + (e * (1.0 - k))
                return e
            ema7 = calc_ema(self.quant_prices[-21:], 7)
            ema21 = calc_ema(self.quant_prices[-21:], 21)
            if ema7 > ema21 * 1.0008:
                self.quant_trend = "UP"
            elif ema7 < ema21 * 0.9992:
                self.quant_trend = "DOWN"
            else:
                self.quant_trend = "NEUTRAL"
        if self.quant_rsi <= 32.0 or self.orderbook_bid_ratio >= 68.0 or (self.whale_fast_ratio >= 65.0 and self.whale_fast_cvd >= 50000.0):
            self.quant_dip_mult = 0.75
            self.quant_size_mult = 1.25
        elif self.quant_rsi >= 72.0 or self.whale_dump_alert or self.orderbook_bid_ratio <= 32.0:
            self.quant_dip_mult = 1.45
            self.quant_size_mult = 0.85
        else:
            self.quant_dip_mult = 1.0
            self.quant_size_mult = 1.0
        if self.quant_trend == "UP" or self.whale_sentiment == "BULLISH" or self.orderbook_bid_ratio >= 65.0:
            self.quant_trail_mult = 1.25
        elif self.quant_rsi >= 74.0 or self.whale_sentiment == "BEARISH" or self.orderbook_bid_ratio <= 35.0:
            self.quant_trail_mult = 0.75
        else:
            self.quant_trail_mult = 1.0

    def process_book_ticker(self, bid_qty, ask_qty):
        tot = bid_qty + ask_qty
        if tot > 0:
            raw_ratio = (bid_qty / tot) * 100.0
            self.orderbook_bid_ratio = round((self.orderbook_bid_ratio * 0.7) + (raw_ratio * 0.3), 1)

    def sync_phase_and_round(self):
        if self.live_price <= 0:
            return
        step = 250.0
        round_step = 25.0
        phase = int(max(0.0, self.live_price - 0.0001) / step) + 1
        if phase > 10:
            phase = 10
        if phase < 1:
            phase = 1
        self.active_phase = phase
        if self.live_price > self.grid_top:
            while self.live_price > self.grid_top:
                self.grid_top += round_step
        elif self.live_price <= 250.0 and self.grid_top > 250.0:
            has_high_pos = any(float(p.get("entryPrice", 0.0)) > 250.0 for p in (self.active_positions + self.micro_positions + self.killer2_positions + self.killer3_positions + self.hyper_positions + self.singularity_positions))
            if not has_high_pos:
                self.grid_top = 250.0
        calculated_round = int(max(0.0, self.grid_top - self.live_price) / round_step) + 1
        if calculated_round < 1:
            calculated_round = 1
        if calculated_round > 10:
            calculated_round = 10
        self.active_round = calculated_round
        self.sub_trade_count = self.round_trades_done.get(self.active_round, 0)

    def get_state(self, wallet="", include_full_ledger=False):
        req_wallet = str(wallet or "").strip()
        eff_wallet = req_wallet if req_wallet else self.connected_wallet_address
        eff_lower = eff_wallet.lower()
        eff_onchain_usdt = float(self.wallet_usdt_map.get(eff_lower, self.wallet_onchain_usdt)) if eff_lower else 0.0
        vip_sol = sum(p.get("solAmount", 0.0) for k in self.vip_bot_positions for p in self.vip_bot_positions[k])
        vip_inv = sum(p.get("invested", 0.0) for k in self.vip_bot_positions for p in self.vip_bot_positions[k])
        scalp_sol = (
            sum(p.get("solAmount", 0.0) for p in self.micro_positions)
            + sum(p.get("solAmount", 0.0) for p in self.killer2_positions)
            + sum(p.get("solAmount", 0.0) for p in self.killer3_positions)
            + sum(p.get("solAmount", 0.0) for p in self.hyper_positions)
            + sum(p.get("solAmount", 0.0) for p in self.singularity_positions)
            + vip_sol
        )
        scalp_inv = (
            sum(p.get("invested", 0.0) for p in self.micro_positions)
            + sum(p.get("invested", 0.0) for p in self.killer2_positions)
            + sum(p.get("invested", 0.0) for p in self.killer3_positions)
            + sum(p.get("invested", 0.0) for p in self.hyper_positions)
            + sum(p.get("invested", 0.0) for p in self.singularity_positions)
            + vip_inv
        )
        reg_sol = sum(p.get("solAmount", 0.0) for p in self.active_positions if not p.get("isMacro", False))
        reg_inv = sum(p.get("invested", 0.0) for p in self.active_positions if not p.get("isMacro", False))
        all_sol = reg_sol + scalp_sol + self.macro_vault_sol
        all_invested = reg_inv + scalp_inv + self.macro_vault_invested
        total_cap = self.usdt_balance + all_invested
        unrealized_pnl = 0.0
        pnl_pct = 0.0

        if all_sol > 0 and all_invested > 0:
            current_val = all_sol * self.live_price
            unrealized_pnl = current_val - all_invested
            pnl_pct = (unrealized_pnl / all_invested) * 100.0

        alloc_pct = 100.0 if self.active_round in (9, 10) else round(self.round_allocations.get(self.active_round, 0.08) * 100.0, 2)
        combined_entry = (all_invested / all_sol) if all_sol > 0 else 0.0

        def calc_bot_ts_state(pos_list, rules, floor_mult):
            if not pos_list or self.live_price <= 0:
                return 0.0, 0.0, "IDLE"
            lead_pos = min(pos_list, key=lambda p: float(p.get("entryPrice", self.live_price)))
            p_entry = float(lead_pos.get("entryPrice", self.live_price))
            p_peak = max(float(lead_pos.get("ts_high", p_entry)), self.live_price)
            gain_pct = (p_peak - p_entry) / p_entry if p_entry > 0 else 0.0
            pb_pct = 0.0
            stg = "IDLE"
            for g_req, pb_val, s_title in rules:
                if gain_pct >= g_req:
                    pb_pct = pb_val
                    stg = s_title
                    break
            stop_val = max(round(p_entry * floor_mult, 2), round(p_peak * (1.0 - pb_pct), 2)) if pb_pct > 0.0 else 0.0
            return round(p_peak, 2), stop_val, stg

        h_ts_h, h_ts_l, h_stg = calc_bot_ts_state(self.hyper_positions, [(0.0200, 0.0032, "STAGE_3"), (0.0120, 0.0022, "STAGE_2"), (0.0065, 0.0014, "STAGE_1")], 1.0045)
        m_ts_h, m_ts_l, m_stg = calc_bot_ts_state(self.micro_positions, [(0.0135, 0.0022, "STAGE_3"), (0.0080, 0.0015, "STAGE_2"), (0.0045, 0.0009, "STAGE_1")], 1.0032)
        k2_ts_h, k2_ts_l, k2_stg = calc_bot_ts_state(self.killer2_positions, [(0.0150, 0.0024, "STAGE_3"), (0.0090, 0.0017, "STAGE_2"), (0.0050, 0.0010, "STAGE_1")], 1.0035)
        k3_ts_h, k3_ts_l, k3_stg = calc_bot_ts_state(self.killer3_positions, [(0.0170, 0.0028, "STAGE_3"), (0.0100, 0.0019, "STAGE_2"), (0.0055, 0.0012, "STAGE_1")], 1.0038)
        sng_ts_h, sng_ts_l, sng_stg = calc_bot_ts_state(self.singularity_positions, [(0.0250, 0.0036, "STAGE_3"), (0.0150, 0.0026, "STAGE_2"), (0.0080, 0.0018, "STAGE_1")], 1.0055)
        vip_bots_payload = {}
        for idx, b in enumerate(self.bot_slot_specs[6:], start=7):
            k_id = f"k{idx}"
            k_cfg = self.get_tier_config(bot_id=k_id)
            k_pos = self.vip_bot_positions.get(k_id, [])
            k_ts_h, k_ts_l, k_stg = calc_bot_ts_state(k_pos, [(0.0280, 0.0040, "STAGE_3"), (0.0180, 0.0028, "STAGE_2"), (0.0095, 0.0020, "STAGE_1")], 1.0065)
            vip_bots_payload[k_id] = {
                "id": k_id,
                "name": b["name"],
                "active": self.total_user_capital >= b["min_fund"],
                "minFund": b["min_fund"],
                "dip": b["dip"],
                "whaleDip": b["whale_dip"],
                "slots": k_cfg["slots"],
                "tradeSize": round(k_cfg["size"], 2),
                "positions": k_pos,
                "realizedPnl": round(self.vip_bot_realized_pnl.get(k_id, 0.0), 4),
                "totalTrades": self.vip_bot_total_trades.get(k_id, 0),
                "tradesHistory": self.vip_bot_trades_history.get(k_id, []),
                "tbActive": self.vip_bot_tb_active.get(k_id, False),
                "tbStage": getattr(self, "vip_bot_tb_stage", {}).get(k_id, "IDLE"),
                "tbLowest": round(self.vip_bot_tb_lowest.get(k_id, 0.0), 2),
                "lastRefPrice": round(self.vip_bot_last_ref_price.get(k_id, 0.0), 2),
                "tsHigh": k_ts_h,
                "tsLow": k_ts_l,
                "trailingStage": k_stg
            }

        ai_thoughts = ""
        regular_pos = [p for p in self.active_positions if not p.get("isMacro", False)]
        if self.is_paused:
            ai_thoughts = "Engine is paused. Tap RUNNING to resume automated market scan and execution."
        elif self.cooldown_remaining > 0:
            ai_thoughts = f"Previous profit secured! Engine is cooling down for {self.cooldown_remaining}s before next entry."
        elif self.live_price <= 0:
            ai_thoughts = "Syncing live market price feed and orderbook liquidity..."
        elif len(regular_pos) == 0:
            if self.whale_sentiment == "BEARISH":
                sell_ratio = round(max(0.0, 100.0 - float(self.whale_orderflow_ratio or 50.0)), 1)
                ai_thoughts = f"Institutional selling pressure detected ({sell_ratio}% sell volume) at ${round(self.live_price, 2)}. Holding dry powder safely."
            else:
                target_dip_val = round(self.live_price * 0.982, 2)
                ai_thoughts = f"Scanning orderbook: Current price is ${round(self.live_price, 2)} with {self.whale_orderflow_ratio}% Buy Volume. Waiting for dip confirmation near ${target_dip_val}."
        else:
            last_entry = round(float(regular_pos[-1].get("entryPrice", self.live_price)), 2)
            eff_avg_entry = round((reg_inv / reg_sol) if reg_sol > 0 else float(self.avg_entry_price or last_entry), 2)
            if self.live_price > eff_avg_entry:
                ai_thoughts = f"Position in profit! Avg entry ${eff_avg_entry}, live price ${round(self.live_price, 2)}. Dynamic Trailing Stop tracking peak."
            else:
                ai_thoughts = f"Market trading below entry (${last_entry}). DCA Trailing Buy radar armed for confirmed rebound."

        user_w_positions = [p for p in self.wallet_active_positions if eff_lower and str(p.get("wallet") or "").lower() == eff_lower]
        user_w_orders = [o for o in self.wallet_open_orders if eff_lower and str(o.get("wallet") or "").lower() == eff_lower]
        user_auto_loops = [a for a in self.auto_loops if eff_lower and str(a.get("wallet") or "").lower() == eff_lower]
        user_copy_subs = [s for s in getattr(self, "copy_subscribers", []) if eff_lower and str(s.get("wallet") or "").lower() == eff_lower]
        user_manual_trades = [t for t in self.manual_trades_history if eff_lower and str(t.get("wallet") or "").lower() == eff_lower]

        positions_list = []
        for p in user_w_positions:
            p_sol = float(p.get("solAmount", 0.0))
            p_inv = float(p.get("invested", 0.0))
            p_ent = float(p.get("entryPrice", self.live_price))
            positions_list.append({
                "id": p.get("id"),
                "orderId": p.get("id"),
                "symbol": str(p.get("symbol") or "SOL").upper(),
                "round": 0,
                "subTrade": 0,
                "label": p.get("label", "MANUAL POSITION"),
                "side": p.get("side", "BUY"),
                "entryPrice": round(p_ent, 6),
                "solAmount": round(p_sol, 10),
                "invested": round(p_inv, 2),
                "orderType": p.get("orderType", "MARKET"),
                "isManualWallet": True,
                "txHash": p.get("txHash", ""),
                "onChainVerified": bool(p.get("onChainVerified", False)),
                "status": "HOLDING",
                "timestamp": p.get("timestamp", datetime.now(timezone.utc).isoformat())
            })

        open_orders_list = []
        for o in user_w_orders:
            o_price = float(o.get("price", self.live_price))
            o_sol = float(o.get("solAmount", 0.0))
            o_inv = float(o.get("invested", o.get("amount", 0.0)))
            o_type = o.get("orderType", "LIMIT")
            open_orders_list.append({
                "id": o.get("id"),
                "orderId": o.get("id"),
                "symbol": str(o.get("symbol") or "SOL").upper(),
                "orderType": o_type,
                "side": o.get("side", "BUY"),
                "amount": round(o_inv, 2) if o.get("side") == "BUY" else round(o_sol, 10),
                "solAmount": round(o_sol, 10),
                "invested": round(o_inv, 2),
                "price": round(o_price, 6),
                "entryPrice": round(o_price, 6),
                "stopPrice": round(float(o.get("stopPrice", 0.0)), 6),
                "limitPrice": round(float(o.get("limitPrice", o_price)), 6),
                "callbackPct": float(o.get("callbackPct", 1.0)),
                "status": o.get("status", "OPEN"),
                "statusText": o.get("statusText", f"{o_type} {o.get('side', 'BUY')} @ ${round(o_price, 2)}"),
                "timestamp": o.get("timestamp", datetime.now(timezone.utc).isoformat())
            })
        atl_sol_total = 0.0
        atl_inv_total = 0.0
        for atl in user_auto_loops:
            s_bought = float(atl.get("solBought", 0.0))
            if s_bought > 0:
                atl_sol_total += s_bought
                atl_inv_total += float(atl.get("usdtAmount", 0.0))
                positions_list.insert(0, {
                    "id": atl.get("id"),
                    "symbol": str(atl.get("symbol") or "SOL").upper(),
                    "round": 0,
                    "subTrade": 0,
                    "label": f"LOOP HOLDING ({atl.get('id')})",
                    "side": "BUY",
                    "entryPrice": round(float(atl.get("buyExecutedPrice", self.live_price)), 6),
                    "solAmount": round(s_bought, 10),
                    "invested": round(float(atl.get("usdtAmount", 0.0)), 2),
                    "orderType": "AUTO_LOOP",
                    "isManualWallet": True,
                    "status": "HOLDING",
                    "timestamp": datetime.now(timezone.utc).isoformat()
                })
            else:
                open_orders_list.insert(0, {
                    "id": atl.get("id"),
                    "orderId": atl.get("id"),
                    "symbol": str(atl.get("symbol") or "SOL").upper(),
                    "orderType": "Auto Trailing Loop",
                    "side": "BUY",
                    "amount": atl.get("usdtAmount", 0.0),
                    "solAmount": 0.0,
                    "invested": round(atl.get("usdtAmount", 0.0), 2),
                    "price": round(atl.get("buyTrigger", 0.0), 2),
                    "entryPrice": 0.0,
                    "stopPrice": round(atl.get("buyTrigger", 0.0), 2),
                    "limitPrice": round(atl.get("sellTrigger", 0.0), 2),
                    "callbackPct": atl.get("buyCallbackPct", 0.01),
                    "status": "OPEN",
                    "statusText": atl.get("status", "OPEN"),
                    "label": "Auto Trailing Loop",
                    "timestamp": datetime.now(timezone.utc).isoformat()
                })

        open_sell_sol = sum(float(o.get("solAmount", 0.0)) for o in user_w_orders if o.get("side") == "SELL")
        open_sell_inv = sum(float(o.get("invested", 0.0)) for o in user_w_orders if o.get("side") == "SELL")
        copy_sol = sum(float(cp.get("solAmount", 0.0)) for s in user_copy_subs for cp in s.get("activePositions", []))
        copy_inv = sum(float(cp.get("invested", 0.0)) for s in user_copy_subs for cp in s.get("activePositions", []))
        copy_reserve = sum(float(s.get("availableReserve", 0.0)) for s in user_copy_subs)

        w_sol_total = sum(float(p.get("solAmount", 0.0)) for p in user_w_positions) + atl_sol_total + open_sell_sol + copy_sol
        w_invested_total = sum(float(p.get("invested", 0.0)) for p in user_w_positions) + atl_inv_total + open_sell_inv + copy_inv
        w_avg_entry = round(w_invested_total / w_sol_total, 2) if w_sol_total > 0 else 0.0

        w_unreal_pnl = round((w_sol_total * self.live_price) - w_invested_total, 2) if w_sol_total > 0 and self.live_price > 0 else 0.0
        w_unreal_pct = round((w_unreal_pnl / w_invested_total) * 100.0, 2) if w_invested_total > 0 else 0.0

        eff_manual_bal = float(self.wallet_manual_balance.get(eff_lower, eff_onchain_usdt)) if eff_lower else 0.0
        eff_manual_pnl = float(self.wallet_manual_pnl.get(eff_lower, 0.0)) if eff_lower else 0.0
        w_locked_usdt = sum(float(o.get("invested", o.get("amount", 0.0))) for o in open_orders_list if o.get("side") == "BUY") + copy_reserve
        w_total_usdt = round(eff_manual_bal + w_locked_usdt, 2)

        return {
            "isPaused": self.is_paused,
            "price": self.live_price,
            "livePrice": self.live_price,
            "connectedWallet": eff_wallet,
            "walletOnchainUsdt": round(eff_onchain_usdt, 2),
            "manualTestBalance": round(eff_manual_bal, 2),
            "manualVaultBalances": self.wallet_manual_vault_balances.get(eff_lower, {}),
            "tokenPrices": self.token_prices,
            "walletLockedUsdt": round(w_locked_usdt, 2),
            "walletTotalUsdt": w_total_usdt,
            "walletSol": round(w_sol_total, 10),
            "walletInvested": round(w_invested_total, 2),
            "walletAvgEntry": w_avg_entry,
            "walletUnrealizedPnl": w_unreal_pnl,
            "walletUnrealizedPct": w_unreal_pct,
            "walletRealizedPnl": round(eff_manual_pnl, 2),
            "walletActivePositions": positions_list,
            "walletOpenOrders": open_orders_list,
            "openOrders": open_orders_list,
            "orders": open_orders_list,
            "pnl": round(unrealized_pnl, 2),
            "pnlPct": round(pnl_pct, 2),
            "usdtBalance": round(self.usdt_balance, 2),
            "solBalance": round(all_sol, 4),
            "avgEntryPrice": round(combined_entry, 2),
            "investedAmount": round(all_invested, 2),
            "totalCapital": round(total_cap, 2),
            "tsHigh": round(self.ts_high, 2),
            "tsLow": round(self.ts_low, 2),
            "trailingStage": self.ts_stage,
            "tbActive": self.tb_active,
            "tbStage": self.tb_stage,
            "tbLowest": round(self.tb_lowest_price, 2),
            "activePhase": self.active_phase,
            "activeRound": self.active_round,
            "allocationPct": str(alloc_pct),
            "spotRealizedPnl": round(self.spot_realized_pnl, 2),
            "realizedPnl": round(self.realized_pnl, 2),
            "winTradeCounter": int(self.win_trade_counter),
            "upline9of10Pool": round(self.upline_9of10_pool, 6),
            "globalDiv1of10Pool": round(self.global_div_1of10_pool, 6),
            "gridTop": round(self.grid_top, 2),
            "ownerProfit5pctPool": round(self.owner_profit_5pct_pool, 6),
            "airdrop5pctPool": round(self.airdrop_5pct_pool, 6),
            "charity5pctPool": round(self.charity_5pct_pool, 6),
            "airdropWalletAddress": self.airdrop_wallet_address,
            "charityWalletAddress": self.charity_wallet_address,
            "airdropWalletUsdt": round(self.airdrop_wallet_usdt, 2),
            "charityWalletUsdt": round(self.charity_wallet_usdt, 2),
            "airdropBotActive": bool(self.airdrop_wallet_authorized),
            "charityBotActive": bool(self.charity_wallet_authorized),
            "airdropPositions": self.airdrop_positions,
            "charityPositions": self.charity_positions,
            "commodityMarket": self.commodity_products,
            "ownerShineFeePool": round(self.owner_shine_fee_pool, 6),
            "cooldownRemaining": self.cooldown_remaining,
            "macroVaultSol": round(self.macro_vault_sol, 4),
            "macroVaultInvested": round(self.macro_vault_invested, 2),
            "whaleOrderflow": self.whale_orderflow_ratio,
            "whaleSentiment": self.whale_sentiment,
            "whaleBoost": getattr(self, "whale_boost_multiplier", 1.0),
            "whaleDumpAlert": getattr(self, "whale_dump_alert", False),
            "cvdNetVolume": getattr(self, "cvd_net_volume", 0.0),
            "predictions": self.get_whale_predictions(),
            "solanaDexMode": getattr(self, "solana_dex_mode", "MAINNET"),
            "canManualTrade": True,
            "subTradeCount": self.sub_trade_count,
            "maxSubTrades": self.max_sub_trades,
            "activePositions": self.active_positions,
            "tradesHistory": self.trades_history,
            "fullProfitLedger": self.full_profit_ledger if (include_full_ledger or len(self.full_profit_ledger) <= 1500) else [],
            "ledgerCount": len(self.full_profit_ledger),
            "spotTradesHistory": [{
                "orderId": p["id"],
                "side": "BUY",
                "price": float(p.get("entryPrice", 0.0)),
                "solAmount": float(p.get("solAmount", 0.0)),
                "fee": 0.0,
                "profit": 0.0,
                "isOpen": True,
                "round": p.get("round", 1),
                "execType": "ACTIVE_POSITION",
                "timestamp": p.get("timestamp", datetime.now(timezone.utc).isoformat())
            } for p in self.active_positions] + self.spot_trades_history,
            "microTradesHistory": self.micro_trades_history,
            "killer2TradesHistory": self.killer2_trades_history,
            "killer3TradesHistory": self.killer3_trades_history,
            "scalpTradesHistory": self.scalp_trades_history,
            "manualTradesHistory": user_manual_trades,
            "manualDexPending": [d for d in getattr(self, "pending_dex_prompts", []) if eff_lower and str(d.get("wallet") or "").lower() == eff_lower],
            "latestSignal": self.latest_signal,
           "botThought": ai_thoughts,
            "ownerRealCapital": round(self.owner_real_capital, 2),
            "ownerBotMaxCap": round(float(getattr(self, "owner_bot_max_capital", 100000.0)), 2),
            "activeUsersCount": max(1, int(getattr(self, "home_pool_users", 1))),
            "hyperPoolActive": self.total_user_capital >= 120.0,
            "ownerFeePool": round(self.owner_fee_pool, 6),
            "hyperPoolUsers": max(1, int(getattr(self, "hyper_pool_users", 1))),
            "hyperPoolBalance": round(max(sum(p.get("invested", 0.0) for p in self.hyper_positions), self.get_tier_config(bot_id="hyper")["bot_fund"]) if self.total_user_capital >= 120.0 else 0.0, 2),
            "hyperUserInvestment": round(self.total_user_capital, 2),
            "hyperTradeSize": round(self.get_tier_config(bot_id="hyper")["size"], 2),
            "hyperTbActive": self.hyper_tb_active,
            "hyperTbStage": getattr(self, "hyper_tb_stage", "IDLE"),
            "microTbActive": self.micro_tb_active,
            "microTbStage": getattr(self, "micro_tb_stage", "IDLE"),
            "killer2TbActive": self.killer2_tb_active,
            "killer2TbStage": getattr(self, "killer2_tb_stage", "IDLE"),
            "killer3TbActive": self.killer3_tb_active,
            "killer3TbStage": getattr(self, "killer3_tb_stage", "IDLE"),
            "hyperPositions": self.hyper_positions,
            "hyperRealizedPnl": round(self.hyper_realized_pnl, 4),
            "hyperTotalTrades": self.hyper_total_trades,
            "hyperTradesHistory": getattr(self, "hyper_trades_history", []),
            "hyperUserDailyPnl": round(self.hyper_realized_pnl / max(1, int(getattr(self, "hyper_pool_users", 1))), 4),
            "hyperTsHigh": h_ts_h,
            "hyperTsLow": h_ts_l,
            "hyperTrailingStage": h_stg,
            "microTsHigh": m_ts_h,
            "microTsLow": m_ts_l,
            "microTrailingStage": m_stg,
            "killer2TsHigh": k2_ts_h,
            "killer2TsLow": k2_ts_l,
            "killer2TrailingStage": k2_stg,
            "killer3TsHigh": k3_ts_h,
            "killer3TsLow": k3_ts_l,
            "killer3TrailingStage": k3_stg,
            "singularityTsHigh": sng_ts_h,
            "singularityTsLow": sng_ts_l,
            "singularityTrailingStage": sng_stg,
            "microPoolUsers": getattr(self, "micro_pool_users", 1),
            "microPoolBalance": round(max(sum(p.get("invested", 0.0) for p in self.micro_positions), self.get_tier_config(bot_id="micro")["bot_fund"]) if self.total_user_capital >= 24.0 else 0.0, 2),
            "microUserInvestment": round(self.total_user_capital, 2),
            "microUserDailyPnl": round(self.micro_realized_pnl / max(1, getattr(self, "micro_pool_users", 1)), 4),
            "microPositions": self.micro_positions,
            "microRealizedPnl": round(self.micro_realized_pnl, 4),
            "microTotalTrades": self.micro_total_trades,
            "microIdleFundAvail": round(self.usdt_balance if self.usdt_balance >= self.get_min_order_size() else 0.0, 2),
            "microTbLowest": round(self.micro_tb_lowest, 2),
            "microLastRefPrice": round(self.micro_last_ref_price, 2),
            "killer2TbLowest": round(self.killer2_tb_lowest, 2),
            "killer2LastRefPrice": round(self.killer2_last_ref_price, 2),
            "killer3TbLowest": round(self.killer3_tb_lowest, 2),
            "killer3LastRefPrice": round(self.killer3_last_ref_price, 2),
            "hyperTbLowest": round(self.hyper_tb_lowest, 2),
            "hyperLastRefPrice": round(self.hyper_last_ref_price, 2),
            "killer2PoolUsers": getattr(self, "killer2_pool_users", 1),
            "killer2PoolBalance": round(max(sum(p.get("invested", 0.0) for p in self.killer2_positions), self.get_tier_config(bot_id="killer2")["bot_fund"]) if self.total_user_capital >= 48.0 else 0.0, 2),
            "killer2UserInvestment": round(self.total_user_capital, 2),
            "killer2UserDailyPnl": round(self.killer2_realized_pnl / max(1, getattr(self, "killer2_pool_users", 1)), 4),
            "killer2Positions": self.killer2_positions,
            "killer2RealizedPnl": round(self.killer2_realized_pnl, 4),
            "killer2TotalTrades": self.killer2_total_trades,
            "killer2IdleFundAvail": round(self.usdt_balance if self.usdt_balance >= self.get_min_order_size() else 0.0, 2),
            "killer3PoolUsers": getattr(self, "killer3_pool_users", 1),
            "killer3PoolBalance": round(max(sum(p.get("invested", 0.0) for p in self.killer3_positions), self.get_tier_config(bot_id="killer3")["bot_fund"]) if self.total_user_capital >= 80.0 else 0.0, 2),
            "killer3UserInvestment": round(self.total_user_capital, 2),
            "killer3UserDailyPnl": round(self.killer3_realized_pnl / max(1, getattr(self, "killer3_pool_users", 1)), 4),
            "killer3Positions": self.killer3_positions,
            "killer3RealizedPnl": round(self.killer3_realized_pnl, 4),
            "killer3TotalTrades": self.killer3_total_trades,
            "killer3IdleFundAvail": round(self.usdt_balance if self.usdt_balance >= self.get_min_order_size() else 0.0, 2),
            "singularityActive": self.total_user_capital >= 168.0,
            "singularityUsers": max(1, int(getattr(self, "singularity_users", 1))),
            "singularityPoolBalance": round(max(sum(p.get("invested", 0.0) for p in self.singularity_positions), self.get_tier_config(bot_id="singularity")["bot_fund"]) if self.total_user_capital >= 168.0 else 0.0, 2),
            "singularityUserInvestment": round(self.total_user_capital, 2),
            "singularityTradeSize": round(self.get_tier_config(bot_id="singularity")["size"], 2),
            "singularityPositions": self.singularity_positions,
            "singularityRealizedPnl": round(self.singularity_realized_pnl, 4),
            "singularityTotalTrades": self.singularity_total_trades,
            "singularityTradesHistory": getattr(self, "singularity_trades_history", []),
            "singularityUserDailyPnl": round(self.singularity_realized_pnl / max(1, int(getattr(self, "singularity_users", 1))), 4),
            "singularityMacroSol": round(self.singularity_macro_sol, 4),
            "singularityMacroInvested": round(self.singularity_macro_invested, 2),
            "singularityTbLowest": round(self.singularity_tb_lowest, 2),
            "singularityLastRefPrice": round(self.singularity_last_ref_price, 2),
            "singularityTbActive": self.singularity_tb_active,
            "singularityTbStage": getattr(self, "singularity_tb_stage", "IDLE"),
            "botAllocation": self.get_bot_slot_allocation(self.total_user_capital),
            "vipBots": vip_bots_payload,
            "autoLoops": user_auto_loops,
            "copySubscribers": user_copy_subs,
            "networkMode": self.network_mode,
            "dexExecutionMode": self.dex_execution_mode,
            "lastDexTxHash": self.last_dex_tx_hash,
            "maintenanceMode": self.maintenance_mode,
            "promoCard": self.promo_card
        }

    def get_round_top_price(self, round_num):
        return self.grid_top - ((round_num - 1) * 25.0)

    def get_eligible_donor_rounds(self, cur_rnd):
        if cur_rnd in (1, 2, 3):
            return [r for r in (3, 2, 1) if r != cur_rnd]
        if 4 <= cur_rnd <= 8:
            return list(range(cur_rnd - 1, 0, -1))
        return []

    def allocate_round_budget(self, spent_dict, borrowed_dict, cur_rnd, target_size, total_pool_budget):
        if cur_rnd in [9, 10] or total_pool_budget <= 0:
            return False, 0
        donors = self.get_eligible_donor_rounds(cur_rnd)
        eligible_rounds = [cur_rnd] + donors
        total_elig_cap = round(sum(self.round_allocations.get(r, 0.0) * total_pool_budget for r in eligible_rounds), 2)
        if total_elig_cap < target_size:
            total_elig_cap = round(min(float(total_pool_budget), float(target_size)), 2)
        total_elig_spent = sum(spent_dict.get(r, 0.0) for r in eligible_rounds)
        if (total_elig_cap - total_elig_spent + 0.05) < target_size:
            return False, 0
        round_max = self.round_allocations.get(cur_rnd, 0.08) * total_pool_budget
        round_spent = spent_dict.get(cur_rnd, 0.0)
        if (round_max - round_spent) >= target_size:
            spent_dict[cur_rnd] = round(round_spent + target_size, 2)
            return True, 0
        for r_donor in donors:
            d_alloc = self.round_allocations.get(r_donor, 0.08) * total_pool_budget
            d_spent = spent_dict.get(r_donor, 0.0)
            if (d_alloc - d_spent) >= target_size:
                spent_dict[r_donor] = round(d_spent + target_size, 2)
                borrowed_dict[cur_rnd] = round(borrowed_dict.get(cur_rnd, 0.0) + target_size, 2)
                return True, r_donor
        best_donor = cur_rnd
        best_free = round_max - round_spent
        for r_donor in donors:
            d_alloc = self.round_allocations.get(r_donor, 0.08) * total_pool_budget
            d_free = d_alloc - spent_dict.get(r_donor, 0.0)
            if d_free > best_free:
                best_free = d_free
                best_donor = r_donor
        if best_donor == cur_rnd:
            spent_dict[cur_rnd] = round(spent_dict.get(cur_rnd, 0.0) + target_size, 2)
            return True, 0
        spent_dict[best_donor] = round(spent_dict.get(best_donor, 0.0) + target_size, 2)
        borrowed_dict[cur_rnd] = round(borrowed_dict.get(cur_rnd, 0.0) + target_size, 2)
        return True, best_donor

    def process_round_transitions(self):
        if self.is_paused or self.live_price <= 0:
            return
        cur_p = float(self.live_price)
        cur_rnd = self.active_round

        for r_chk in [8, 7, 6, 5, 4]:
            r_top = self.get_round_top_price(r_chk)
            if cur_p >= (r_top - 1.0) or cur_rnd < r_chk:
                for p in list(self.active_positions):
                    if not p.get("isMacro", False) and p.get("round") == r_chk and p.get("borrowedFrom", 0) > 0:
                        inv_val = float(p["invested"])
                        est_p = round((float(p["solAmount"]) * cur_p * (1.0 - self.taker_fee_pct)) - inv_val, 4)
                        if est_p >= max(self.min_net_profit_usdt, round(inv_val * 0.0002, 4)):
                            self.execute_sell_individual(p)
                for p in list(self.micro_positions):
                    if p.get("round") == r_chk and p.get("borrowedFrom", 0) > 0:
                        inv_val = float(p["invested"])
                        est_p = round((float(p["solAmount"]) * cur_p * (1.0 - self.taker_fee_pct)) - inv_val, 4)
                        if est_p >= max(self.min_net_profit_usdt, round(inv_val * 0.0002, 4)):
                            self.execute_micro_sell(p)
                for p in list(self.killer2_positions):
                    if p.get("round") == r_chk and p.get("borrowedFrom", 0) > 0:
                        inv_val = float(p["invested"])
                        est_p = round((float(p["solAmount"]) * cur_p * (1.0 - self.taker_fee_pct)) - inv_val, 4)
                        if est_p >= max(self.min_net_profit_usdt, round(inv_val * 0.0002, 4)):
                            self.execute_killer2_sell(p)
                for p in list(self.killer3_positions):
                    if p.get("round") == r_chk and p.get("borrowedFrom", 0) > 0:
                        inv_val = float(p["invested"])
                        est_p = round((float(p["solAmount"]) * cur_p * (1.0 - self.taker_fee_pct)) - inv_val, 4)
                        if est_p >= max(self.min_net_profit_usdt, round(inv_val * 0.0002, 4)):
                            self.execute_killer3_sell(p)
                for p in list(self.hyper_positions):
                    if p.get("round") == r_chk and p.get("borrowedFrom", 0) > 0:
                        inv_val = float(p["invested"])
                        est_p = round((float(p["solAmount"]) * cur_p * (1.0 - self.taker_fee_pct)) - inv_val, 4)
                        if est_p >= max(self.min_net_profit_usdt, round(inv_val * 0.0002, 4)):
                            self.execute_hyper_sell(p)
                for p in list(self.singularity_positions):
                    if p.get("round") == r_chk and p.get("borrowedFrom", 0) > 0:
                        inv_val = float(p["invested"])
                        est_p = round((float(p["solAmount"]) * cur_p * (1.0 - self.taker_fee_pct)) - inv_val, 4)
                        if est_p >= max(self.min_net_profit_usdt, round(inv_val * 0.0002, 4)):
                            self.execute_singularity_sell(p)
                for k_id in [f"k{i}" for i in range(7, 13)]:
                    for p in list(self.vip_bot_positions.get(k_id, [])):
                        if p.get("round") == r_chk and p.get("borrowedFrom", 0) > 0:
                            inv_val = float(p["invested"])
                            est_p = round((float(p["solAmount"]) * cur_p * (1.0 - self.taker_fee_pct)) - inv_val, 4)
                            if est_p >= max(self.min_net_profit_usdt, round(inv_val * 0.0002, 4)):
                                self.execute_vip_bot_sell(k_id, p)

    def execute_buy(self, is_sub_trade=False, escalate_round=False):
        if self.is_paused or self.live_price <= 0:
            return
        self.sync_phase_and_round()
        cur_rnd = self.active_round
        if cur_rnd in [9, 10]:
            return
        min_ord = self.get_min_order_size()
        if self.usdt_balance < min_ord:
            return
        if self.total_user_capital < 8.0:
            return
        cfg = self.get_tier_config(bot_id="home")
        max_allowed_slots = cfg["slots"]
        reg_positions = [p for p in self.active_positions if not p.get("isMacro", False)]
        reg_open = len(reg_positions)
        if reg_open >= max_allowed_slots:
            return
        if reg_open > 0:
            if 24.0 <= self.total_user_capital < 48.0 and (reg_open + len(self.micro_positions)) >= cfg["total_slots"]:
                return
            current_done = len([p for p in reg_positions if p.get("round") == cur_rnd])
            if current_done >= max_allowed_slots:
                return
        target_size = max(min_ord, cfg["size"])
        if self.usdt_balance < target_size:
            if reg_open == 0 and self.usdt_balance >= min_ord:
                target_size = round(self.usdt_balance, 2)
            else:
                return
        allowed, borrowed_donor = self.allocate_round_budget(self.home_round_spent, self.home_round_borrowed, cur_rnd, target_size, max(target_size, cfg["bot_fund"]))
        if not allowed:
            if reg_open == 0:
                self.home_round_spent[cur_rnd] = round(self.home_round_spent.get(cur_rnd, 0.0) + target_size, 2)
                borrowed_donor = 0
            else:
                return
        invest_target = target_size
        fee = invest_target * self.taker_fee_pct
        owner_spread = max(0.0, fee - (invest_target * self.dex_actual_fee_pct))
        self.owner_fee_pool = round(self.owner_fee_pool + owner_spread, 6)
        net_invest = invest_target - fee
        sol_bought = net_invest / self.live_price
        self.usdt_balance = round(self.usdt_balance - invest_target, 2)
        self.round_trades_done[cur_rnd] = self.round_trades_done.get(cur_rnd, 0) + 1
        self.sub_trade_count = self.round_trades_done[cur_rnd]
        pos_id = str(uuid.uuid4())[:8].upper()

        asyncio.create_task(self.dispatch_dex_swap(True, invest_target, owner_spread))
        target_exit = round(self.live_price + 0.40, 2)
        if borrowed_donor > 0:
            pos_label = f"R{cur_rnd} (LOAN R{borrowed_donor} #{self.sub_trade_count})"
        else:
            pos_label = f"R{cur_rnd} (Trade {self.sub_trade_count}/{max_allowed_slots})"
        pos = {
            "id": pos_id,
            "round": cur_rnd,
            "subTrade": self.sub_trade_count,
            "label": pos_label,
            "entryPrice": round(self.live_price, 2),
            "solAmount": round(sol_bought, 4),
            "invested": round(invest_target, 2),
            "isMacro": False,
            "borrowedFrom": borrowed_donor,
            "targetPrice": target_exit,
            "ts_high": round(self.live_price, 2),
            "ts_low": 0.0,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }

        self.active_positions.append(pos)
        self.sync_portfolio_totals()
        self.trigger_copy_buy("VELOCITY_DCA", self.live_price)
        t_record = {
            "orderId": pos_id + "_B",
            "side": "BUY",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_bought, 4),
            "fee": round(fee, 4),
            "profit": 0.0,
            "round": cur_rnd,
            "execType": "WHALE_MAKER_MATCHED",
            "orderflowRatio": self.whale_orderflow_ratio,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, t_record)
        self.trades_history = self.trades_history[:2000]
        self.spot_trades_history.insert(0, t_record)
        self.spot_trades_history = self.spot_trades_history[:200]
        self.home_last_ref_price = self.live_price
        self.latest_signal = {
            "action": "BUY",
            "price": round(self.live_price, 2),
            "text": f"BUY SOL NOW @ ${round(self.live_price, 2)} (Whale Rebound Confirmed)"
        }
        asyncio.create_task(self.db_save_buy(pos, {
            "order_id": pos_id + "_B",
            "side": "BUY",
            "price": round(self.live_price, 2),
            "sol_amount": round(sol_bought, 4),
            "fee": round(fee, 4),
            "profit": 0.0,
            "round": cur_rnd,
            "exec_type": "WHALE_MAKER_MATCHED"
        }))
        self.ts_high = round(self.live_price, 2)
        self.ts_low = 0.0
        self.ts_stage = "IDLE"
        self.tb_active = False

    def execute_manual_buy(self, amount_usdt=50.0, order_type="MARKET", limit_price=0.0, wallet_addr="", tx_hash="", filled_sol=0.0, onchain_verified=False, symbol="SOL", quote_symbol="USDT"):
        w_low = str(wallet_addr or self.connected_wallet_address or "").lower().strip()
        if not w_low:
            return "Wallet address required."
        sym = str(symbol or "SOL").upper().strip()
        q_sym = str(quote_symbol or "USDT").upper().strip()
        sym_p = self.get_symbol_price(sym) or self.live_price
        target_price = sym_p if limit_price <= 0 else float(limit_price)
        if q_sym == "SHINE" and float(limit_price or 0.0) > 0:
            target_price = float(limit_price) * 0.01
        raw_amt = float(amount_usdt or 0.0)
        amount_usd = (raw_amt * 0.01) if q_sym == "SHINE" else raw_amt
        if IS_MAINNET and amount_usd < 5.0:
            return "Minimum manual trade on Mainnet is 5 USDT."
        if amount_usd <= 0 or target_price <= 0:
            return "Invalid order amount or live token price unavailable."
        if q_sym == "SHINE":
            avail_shine = float((self.wallet_manual_vault_balances.get(w_low) or {}).get("SHINE", 0.0))
            if (not onchain_verified) and avail_shine > 0 and avail_shine < raw_amt:
                raw_amt = avail_shine
                amount_usd = raw_amt * 0.01
        else:
            avail_bal = float(self.wallet_manual_balance.get(w_low, self.wallet_usdt_map.get(w_low, 0.0)))
            if (not onchain_verified) and avail_bal < amount_usd:
                amount_usd = avail_bal
        amount_usdt = amount_usd
        if amount_usdt <= 0:
            return "Insufficient USDT balance on backend for this wallet." 
        fee = amount_usdt * getattr(self, "manual_fee_pct", 0.0025)
        self.credit_owner_fee(fee)
        net_invest = amount_usdt - fee
        sol_bought = float(filled_sol) if float(filled_sol or 0.0) > 0 else (net_invest / target_price)
        pos_id = "MAN_" + str(uuid.uuid4())[:6]
        manual_pos = {
            "id": pos_id,
            "symbol": sym,
            "wallet": w_low,
            "round": 0,
            "subTrade": 0,
            "label": f"WALLET {order_type} BUY ({sym})",
            "side": "BUY",
            "entryPrice": round(target_price, 6),
            "solAmount": round(sol_bought, 10),
            "invested": round(amount_usdt, 2),
            "orderType": order_type,
            "isManualWallet": True,
            "txHash": str(tx_hash or ""),
            "onChainVerified": bool(onchain_verified),
            "status": "FILLED",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.wallet_active_positions.insert(0, manual_pos)
        t_record = {
            "orderId": pos_id,
            "symbol": sym,
            "wallet": w_low,
            "side": "BUY",
            "price": round(target_price, 6),
            "solAmount": round(sol_bought, 10),
            "invested": round(amount_usdt, 2),
            "fee": round(fee, 4),
            "profit": 0.0,
            "txHash": str(tx_hash or ""),
            "onChainVerified": bool(onchain_verified),
            "execType": f"{order_type}_BUY_FILLED",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.manual_trades_history.insert(0, t_record)
        self.manual_trades_history = self.manual_trades_history[:200]
        self.recalc_manual_balance(w_low)
        db_pos = dict(manual_pos)
        db_pos["label"] = f"{manual_pos['label']}|{sym}|{w_low}"
        db_tr = dict(t_record)
        db_tr["execType"] = f"{order_type}_BUY_FILLED|{w_low}"
        asyncio.create_task(self.db_save_buy(db_pos, db_tr))
        asyncio.create_task(manager.broadcast(""))

    def trigger_copy_buy(self, bot_type, buy_price):
        if not hasattr(self, "copy_subscribers") or not self.copy_subscribers or buy_price <= 0:
            return
        for sub in list(self.copy_subscribers):
            if sub.get("botType") == bot_type:
                slot_size = float(sub.get("slotSize", 0.0))
                reserve = float(sub.get("availableReserve", 0.0))
                positions = sub.get("activePositions", [])
                max_slots = int(sub.get("slotsAllowed", 10))
                if slot_size >= 10.0 and reserve >= slot_size and len(positions) < max_slots:
                    fee = slot_size * getattr(self, "manual_fee_pct", 0.0025)
                    self.credit_owner_fee(fee)
                    sol_qty = (slot_size - fee) / buy_price
                    pos_id = "CPOS_" + str(uuid.uuid4())[:6]
                    sub_w = str(sub.get("wallet") or "").lower()
                    pos_item = {
                        "posId": pos_id,
                        "wallet": sub_w,
                        "entryPrice": round(buy_price, 2),
                        "invested": round(slot_size, 2),
                        "solAmount": round(sol_qty, 4),
                        "timestamp": datetime.now(timezone.utc).isoformat()
                    }
                    positions.append(pos_item)
                    sub["activePositions"] = positions
                    sub["availableReserve"] = round(reserve - slot_size, 2)
                    sub["activeSlots"] = len(positions)
                    t_buy = {
                        "orderId": pos_id,
                        "wallet": sub_w,
                        "side": "BUY",
                        "price": round(buy_price, 2),
                        "solAmount": round(sol_qty, 4),
                        "invested": round(slot_size, 2),
                        "fee": round(fee, 4),
                        "profit": 0.0,
                        "execType": f"COPY_{bot_type}_DIP_BUY",
                        "timestamp": datetime.now(timezone.utc).isoformat()
                    }
                    self.manual_trades_history.insert(0, t_buy)
                    c_pos_record = {
                        "id": pos_id,
                        "round": 0,
                        "subTrade": 0,
                        "label": f"CPOS|{sub.get('id')}|{bot_type}|{sub_w}",
                        "entryPrice": round(buy_price, 2),
                        "solAmount": round(sol_qty, 4),
                        "invested": round(slot_size, 2),
                        "isMacro": False,
                        "targetPrice": 0.0
                    }
                    db_t_buy = dict(t_buy)
                    db_t_buy["execType"] = f"COPY_{bot_type}_DIP_BUY|{sub_w}"
                    asyncio.create_task(self.db_save_buy(c_pos_record, db_t_buy))
                    asyncio.create_task(self.db_sync_state())
                    if sub_w:
                        asyncio.create_task(self.execute_vault_order_swap(sub_w, "SOL", True, slot_size, buy_price, "COPY_BUY", pos_id, slot_size, sol_qty))

    def distribute_copy_profit(self, bot_type, profit_pct, exit_price):
        if not hasattr(self, "copy_subscribers") or not self.copy_subscribers or exit_price <= 0:
            return
        for sub in list(self.copy_subscribers):
            if sub.get("botType") == bot_type:
                positions = sub.get("activePositions", [])
                if not positions:
                    continue
                pos_to_close = positions.pop(0)
                sub["activePositions"] = positions
                sub["activeSlots"] = len(positions)
                invested = float(pos_to_close.get("invested", 10.0))
                sol_amt = float(pos_to_close.get("solAmount", 0.0))
                gross = sol_amt * exit_price
                fee = gross * getattr(self, "manual_fee_pct", 0.0025)
                net_ret = gross - fee
                raw_profit = net_ret - invested
                owner_profit_cut = round(raw_profit * 0.10, 4) if raw_profit > 0 else 0.0
                profit = round(raw_profit - owner_profit_cut, 4)
                self.credit_owner_fee(fee, owner_profit_cut)
                sub_w = str(sub.get("wallet") or "").lower()
                sub["availableReserve"] = round(float(sub.get("availableReserve", 0.0)) + invested, 2)
                sub["realizedPnl"] = round(float(sub.get("realizedPnl", 0.0)) + profit, 4)
                if sub_w:
                    self.wallet_manual_pnl[sub_w] = round(self.wallet_manual_pnl.get(sub_w, 0.0) + profit, 4)
                    self.recalc_manual_balance(sub_w)
                t_rec = {
                    "orderId": "COPY_EXIT_" + str(uuid.uuid4())[:6],
                    "wallet": sub_w,
                    "side": "SELL",
                    "price": round(exit_price, 2),
                    "solAmount": round(sol_amt, 4),
                    "fee": round(fee, 4),
                    "profit": profit,
                    "realizedPnl": profit,
                    "execType": f"COPY_{bot_type}_PROFIT",
                    "timestamp": datetime.now(timezone.utc).isoformat()
                }
                self.manual_trades_history.insert(0, t_rec)
                self.manual_trades_history = self.manual_trades_history[:200]
                upd_label = f"COPY|{bot_type}|{sub.get('slotsAllowed', 1)}|{sub['realizedPnl']}|{sub_w}"
                db_t_rec = dict(t_rec)
                db_t_rec["execType"] = f"COPY_{bot_type}_PROFIT|{sub_w}"
                asyncio.create_task(self.db_save_buy({
                    "id": sub.get("id"),
                    "round": 0,
                    "subTrade": 0,
                    "label": upd_label,
                    "entryPrice": float(sub.get("entryPrice", exit_price)),
                    "solAmount": 0.0,
                    "invested": float(sub.get("totalCapital", 10.0)),
                    "isMacro": False,
                    "targetPrice": 0.0
                }, db_t_rec))
                if pos_to_close.get("posId"):
                    asyncio.create_task(self.db_save_sell_individual(pos_to_close.get("posId"), db_t_rec))
                else:
                    asyncio.create_task(self.db_save_engine_trade(db_t_rec))
                if sub_w and sol_amt > 0:
                    asyncio.create_task(self.execute_vault_order_swap(sub_w, "SOL", False, sol_amt, exit_price, "COPY_SELL", t_rec["orderId"], gross, sol_amt))
                asyncio.create_task(self.db_sync_state())

    def execute_manual_sell(self, pos_id=None, sell_amount_sol=0.0, wallet_addr="", tx_hash="", exit_price=0.0, onchain_verified=False, symbol="SOL", filled_usdt=0.0, quote_symbol="USDT"):
        w_low = str(wallet_addr or self.connected_wallet_address or "").lower().strip()
        sym = str(symbol or "SOL").upper().strip()
        q_sym = str(quote_symbol or "USDT").upper().strip()
        sym_p = self.get_symbol_price(sym) or self.live_price
        raw_exit_p = float(exit_price or 0.0)
        if q_sym == "SHINE" and raw_exit_p > 0:
            raw_exit_p = raw_exit_p * 0.01
        eff_exit_price = raw_exit_p if raw_exit_p > 0 else float(sym_p)
        if not w_low or eff_exit_price <= 0:
            return

        target_positions = []
        if pos_id:
            for p in list(self.wallet_active_positions):
                if p.get("id") == pos_id and str(p.get("wallet") or "").lower() == w_low:
                    target_positions.append(p)
                    break
        else:
            target_positions = [p for p in list(self.wallet_active_positions) if p.get("solAmount", 0) > 0 and str(p.get("wallet") or "").lower() == w_low and str(p.get("symbol") or "SOL").upper() == sym]

        if len(target_positions) == 0:
            if onchain_verified and float(sell_amount_sol or 0.0) > 0:
                sold_sol = float(sell_amount_sol)
                gross_value = sold_sol * eff_exit_price
                fee = gross_value * getattr(self, "manual_fee_pct", 0.0025)
                self.credit_owner_fee(fee)
                self.wallet_manual_pnl[w_low] = round(self.wallet_manual_pnl.get(w_low, 0.0) - fee, 4)
                self.recalc_manual_balance(w_low)
                t_record = {
                    "orderId": "MAN_S_" + str(uuid.uuid4())[:6],
                    "symbol": sym,
                    "wallet": w_low,
                    "side": "SELL",
                    "price": round(eff_exit_price, 6),
                    "solAmount": round(sold_sol, 6),
                    "fee": round(fee, 4),
                    "profit": round(-fee, 4),
                    "realizedPnl": round(-fee, 4),
                    "txHash": str(tx_hash or ""),
                    "onChainVerified": True,
                    "execType": "VAULT_SELL_FILLED",
                    "timestamp": datetime.now(timezone.utc).isoformat()
                }
                self.manual_trades_history.insert(0, t_record)
                self.manual_trades_history = self.manual_trades_history[:200]
            return

        total_sol = sum(p.get("solAmount", 0.0) for p in target_positions)
        total_invested = sum(p.get("invested", 0.0) for p in target_positions)

        if sell_amount_sol > 0 and sell_amount_sol < total_sol:
            sold_sol = sell_amount_sol
            cost_basis = total_invested * (sold_sol / total_sol)
        else:
            sold_sol = total_sol
            cost_basis = total_invested

        if sold_sol <= 0:
            return

        gross_value = float(filled_usdt) if (onchain_verified and float(filled_usdt or 0.0) > 0) else (sold_sol * eff_exit_price)
        fee = gross_value * getattr(self, "manual_fee_pct", 0.0025)
        self.credit_owner_fee(fee)
        net_value = float(filled_usdt) if (onchain_verified and float(filled_usdt or 0.0) > 0) else (gross_value - fee)
        user_net_profit = round(net_value - cost_basis, 4)

        if pos_id:
            if sold_sol < total_sol and len(target_positions) == 1:
                orig = target_positions[0]
                rem_sol = round(total_sol - sold_sol, 10)
                rem_inv = round(total_invested - cost_basis, 2)
                self.wallet_active_positions = [p for p in self.wallet_active_positions if p.get("id") != pos_id]
                if rem_sol > 0:
                    rem_pos = {
                        "id": "MAN_" + str(uuid.uuid4())[:6],
                        "symbol": sym,
                        "wallet": w_low,
                        "round": 0,
                        "subTrade": 0,
                        "label": "WALLET REMAINING HOLDING",
                        "side": "BUY",
                        "entryPrice": round(rem_inv / rem_sol, 6) if rem_sol > 0 else round(float(orig.get("entryPrice", sym_p)), 6),
                        "solAmount": rem_sol,
                        "invested": rem_inv,
                        "orderType": orig.get("orderType", "MARKET"),
                        "isManualWallet": True,
                        "status": "FILLED",
                        "timestamp": datetime.now(timezone.utc).isoformat()
                    }
                    self.wallet_active_positions.append(rem_pos)
                    db_rem = dict(rem_pos)
                    db_rem["label"] = f"WALLET REMAINING HOLDING|{sym}|{w_low}"
                    asyncio.create_task(self.db_save_buy(db_rem, {
                        "order_id": rem_pos["id"] + "_REM",
                        "side": "BUY",
                        "price": rem_pos["entryPrice"],
                        "sol_amount": rem_sol,
                        "fee": 0.0,
                        "profit": 0.0,
                        "round": 0,
                        "exec_type": f"REMAINING_HOLDING|{w_low}"
                    }))
            else:
                self.wallet_active_positions = [p for p in self.wallet_active_positions if p.get("id") != pos_id]
        elif sold_sol >= total_sol:
            self.wallet_active_positions = [p for p in self.wallet_active_positions if not (str(p.get("wallet") or "").lower() == w_low and str(p.get("symbol") or "SOL").upper() == sym)]
        else:
            rem_sol = round(total_sol - sold_sol, 6)
            rem_inv = round(total_invested - cost_basis, 2)
            self.wallet_active_positions = [p for p in self.wallet_active_positions if not (str(p.get("wallet") or "").lower() == w_low and str(p.get("symbol") or "SOL").upper() == sym)]
            if rem_sol > 0:
                rem_pos = {
                    "id": "MAN_" + str(uuid.uuid4())[:6],
                    "symbol": sym,
                    "wallet": w_low,
                    "round": 0,
                    "subTrade": 0,
                    "label": "WALLET REMAINING HOLDING",
                    "side": "BUY",
                    "entryPrice": round(rem_inv / rem_sol, 6) if rem_sol > 0 else round(eff_exit_price, 6),
                    "solAmount": rem_sol,
                    "invested": rem_inv,
                    "orderType": "MARKET",
                    "isManualWallet": True,
                    "status": "FILLED",
                    "timestamp": datetime.now(timezone.utc).isoformat()
                }
                self.wallet_active_positions.append(rem_pos)
                db_rem = dict(rem_pos)
                db_rem["label"] = f"WALLET REMAINING HOLDING|{sym}|{w_low}"
                asyncio.create_task(self.db_save_buy(db_rem, {
                    "order_id": rem_pos["id"],
                    "side": "BUY",
                    "price": rem_pos["entryPrice"],
                    "sol_amount": rem_sol,
                    "fee": 0.0,
                    "profit": 0.0,
                    "round": 0,
                    "exec_type": f"PARTIAL_REMAINDER|{w_low}"
                }))

        self.wallet_manual_pnl[w_low] = round(self.wallet_manual_pnl.get(w_low, 0.0) + user_net_profit, 4)
        self.recalc_manual_balance(w_low)

        t_record = {
            "orderId": "MAN_S_" + (str(pos_id) if pos_id else str(uuid.uuid4())[:6]),
            "symbol": sym,
            "wallet": w_low,
            "side": "SELL",
            "price": round(eff_exit_price, 6),
            "solAmount": round(sold_sol, 8),
            "fee": round(fee, 4),
            "profit": round(user_net_profit, 4),
            "realizedPnl": round(user_net_profit, 4),
            "txHash": str(tx_hash or ""),
            "onChainVerified": bool(onchain_verified),
            "execType": "MARKET_SELL_FILLED",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.manual_trades_history.insert(0, t_record)
        self.manual_trades_history = self.manual_trades_history[:200]
        db_t_rec = dict(t_record)
        db_t_rec["execType"] = f"MARKET_SELL_FILLED|{w_low}"
        if pos_id:
            asyncio.create_task(self.db_save_sell_individual(pos_id, db_t_rec))
        else:
            for p in target_positions:
                asyncio.create_task(self.db_save_sell_individual(p.get("id"), db_t_rec))
        asyncio.create_task(manager.broadcast(""))

    async def create_advanced_order(self, ord_data):
        w_low = str(ord_data.get("walletAddress") or self.connected_wallet_address or "").lower().strip()
        if not w_low:
            return
        pos_id = ord_data.get("posId") or ord_data.get("id")
        action = ord_data.get("action", "")

        if action == "CANCEL_ORDER" or ord_data.get("cancel"):
            if pos_id and str(pos_id).startswith("ATL_"):
                self.cancel_auto_loop_slot(pos_id, w_low)
                await self.db_sync_state()
                await manager.broadcast("")
                return
            if pos_id == "ALL":
                self.cancel_auto_loop_slot("ALL", w_low)
                for p in list(self.wallet_open_orders):
                    if str(p.get("wallet") or "").lower() != w_low:
                        continue
                    o_id_cur = str(p.get("id"))
                    if p.get("side") != "BUY":
                        r_sol = float(p.get("solAmount", 0.0))
                        r_inv = float(p.get("invested", 0.0))
                        if r_sol > 0:
                            revert_pos = {
                                "id": "MAN_" + str(uuid.uuid4())[:6],
                                "wallet": w_low,
                                "round": 0,
                                "subTrade": 0,
                                "symbol": str(p.get("symbol") or "SOL").upper(),
                                "label": "WALLET REVERTED HOLDING",
                                "side": "BUY",
                                "entryPrice": round(r_inv / r_sol, 2) if r_sol > 0 else round(self.live_price, 2),
                                "solAmount": r_sol,
                                "invested": r_inv,
                                "orderType": "MARKET",
                                "isManualWallet": True,
                                "status": "FILLED",
                                "timestamp": datetime.now(timezone.utc).isoformat()
                            }
                            self.wallet_active_positions.append(revert_pos)
                            db_rev = dict(revert_pos)
                            rev_sym = str(revert_pos.get("symbol") or "SOL").upper()
                            db_rev["label"] = f"WALLET REVERTED HOLDING|{rev_sym}|{w_low}"
                            asyncio.create_task(self.db_save_buy(db_rev, {"order_id": revert_pos["id"], "side": "BUY", "price": revert_pos["entryPrice"], "sol_amount": r_sol, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": f"CANCEL_REVERT|{w_low}"}))
                    self.wallet_open_orders.remove(p)
                    asyncio.create_task(self.db_save_sell_individual(o_id_cur, {"order_id": o_id_cur + "_CANCEL", "side": "CANCEL", "price": 0.0, "sol_amount": 0.0, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": "CANCELLED"}))
                self.recalc_manual_balance(w_low)
                await self.db_sync_state()
                await manager.broadcast("")
                return
            for p in list(self.wallet_open_orders):
                if p.get("id") == pos_id and str(p.get("wallet") or "").lower() == w_low:
                    if p.get("side") != "BUY":
                        r_sol = float(p.get("solAmount", 0.0))
                        r_inv = float(p.get("invested", 0.0))
                        if r_sol > 0:
                            revert_pos = {
                                "id": "MAN_" + str(uuid.uuid4())[:6],
                                "wallet": w_low,
                                "round": 0,
                                "subTrade": 0,
                                "symbol": str(p.get("symbol") or "SOL").upper(),
                                "label": "WALLET REVERTED HOLDING",
                                "side": "BUY",
                                "entryPrice": round(r_inv / r_sol, 2) if r_sol > 0 else round(self.live_price, 2),
                                "solAmount": r_sol,
                                "invested": r_inv,
                                "orderType": "MARKET",
                                "isManualWallet": True,
                                "status": "FILLED",
                                "timestamp": datetime.now(timezone.utc).isoformat()
                            }
                            self.wallet_active_positions.append(revert_pos)
                            db_rev = dict(revert_pos)
                            rev_sym = str(revert_pos.get("symbol") or "SOL").upper()
                            db_rev["label"] = f"WALLET REVERTED HOLDING|{rev_sym}|{w_low}"
                            asyncio.create_task(self.db_save_buy(db_rev, {"order_id": revert_pos["id"], "side": "BUY", "price": revert_pos["entryPrice"], "sol_amount": r_sol, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": f"CANCEL_REVERT|{w_low}"}))
                    self.wallet_open_orders.remove(p)
                    self.recalc_manual_balance(w_low)
                    asyncio.create_task(self.db_save_sell_individual(pos_id, {"order_id": pos_id + "_CANCEL", "side": "CANCEL", "price": 0.0, "sol_amount": 0.0, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": "CANCELLED"}))
                    asyncio.create_task(manager.broadcast(""))
                    return
            return

        if pos_id:
            if str(pos_id).startswith("ATL_"):
                for loop in list(self.auto_loops):
                    if loop.get("id") == pos_id and str(loop.get("wallet") or "").lower() == w_low:
                        sold_sol = float(loop.get("solBought", 0.0))
                        inv_amt = float(loop.get("usdtAmount", 0.0))
                        if sold_sol > 0:
                            gross = sold_sol * self.live_price
                            fee = gross * getattr(self, "manual_fee_pct", 0.0025)
                            self.credit_owner_fee(fee)
                            net_ret = gross - fee
                            pnl = round(net_ret - inv_amt, 4)
                            self.wallet_manual_pnl[w_low] = round(self.wallet_manual_pnl.get(w_low, 0.0) + pnl, 4)
                            t_rec = {
                                "orderId": str(pos_id) + "_MC",
                                "wallet": w_low,
                                "side": "SELL",
                                "price": round(self.live_price, 2),
                                "solAmount": round(sold_sol, 4),
                                "fee": round(fee, 4),
                                "profit": pnl,
                                "realizedPnl": pnl,
                                "execType": "AUTO_LOOP_MARKET_CLOSE",
                                "timestamp": datetime.now(timezone.utc).isoformat()
                            }
                            self.manual_trades_history.insert(0, t_rec)
                            self.manual_trades_history = self.manual_trades_history[:200]
                            db_t_rec = dict(t_rec)
                            db_t_rec["execType"] = f"AUTO_LOOP_MARKET_CLOSE|{w_low}"
                            asyncio.create_task(self.db_save_sell_individual(pos_id, db_t_rec))
                        else:
                            asyncio.create_task(self.db_save_sell_individual(pos_id, {
                                "order_id": str(pos_id) + "_CANCEL",
                                "side": "CANCEL",
                                "price": round(self.live_price, 2),
                                "sol_amount": 0.0,
                                "fee": 0.0,
                                "profit": 0.0,
                                "round": 0,
                                "exec_type": "AUTO_LOOP_CANCELED"
                            }))
                        self.auto_loops.remove(loop)
                        self.recalc_manual_balance(w_low)
                        await manager.broadcast("")
                        return
            for p in list(self.wallet_active_positions):
                if p.get("id") == pos_id and str(p.get("wallet") or "").lower() == w_low:
                    self.execute_manual_sell(pos_id=pos_id, wallet_addr=w_low)
                    return
            for p in list(self.wallet_open_orders):
                if p.get("id") == pos_id and str(p.get("wallet") or "").lower() == w_low:
                    if p.get("side") != "BUY":
                        r_sol = float(p.get("solAmount", 0.0))
                        r_inv = float(p.get("invested", 0.0))
                        if r_sol > 0:
                            revert_pos = {
                                "id": "MAN_" + str(uuid.uuid4())[:6],
                                "wallet": w_low,
                                "round": 0,
                                "subTrade": 0,
                                "symbol": str(p.get("symbol") or "SOL").upper(),
                                "label": "WALLET REVERTED HOLDING",
                                "side": "BUY",
                                "entryPrice": round(r_inv / r_sol, 2) if r_sol > 0 else round(self.live_price, 2),
                                "solAmount": r_sol,
                                "invested": r_inv,
                                "orderType": "MARKET",
                                "isManualWallet": True,
                                "status": "FILLED",
                                "timestamp": datetime.now(timezone.utc).isoformat()
                            }
                            self.wallet_active_positions.append(revert_pos)
                            db_rev = dict(revert_pos)
                            rev_sym = str(revert_pos.get("symbol") or "SOL").upper()
                            db_rev["label"] = f"WALLET REVERTED HOLDING|{rev_sym}|{w_low}"
                            asyncio.create_task(self.db_save_buy(db_rev, {"order_id": revert_pos["id"], "side": "BUY", "price": revert_pos["entryPrice"], "sol_amount": r_sol, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": f"CANCEL_REVERT|{w_low}"}))
                    self.wallet_open_orders.remove(p)
                    self.recalc_manual_balance(w_low)
                    asyncio.create_task(self.db_save_sell_individual(pos_id, {"order_id": pos_id + "_CANCEL", "side": "CANCEL", "price": 0.0, "sol_amount": 0.0, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": "CANCELLED"}))
                    await manager.broadcast("")
                    return
            return

        sym = str(ord_data.get("symbol", "SOL")).upper().strip()
        q_sym_ord = str(ord_data.get("quoteSymbol") or "USDT").upper().strip()
        sym_price = self.get_symbol_price(sym) or self.live_price
        o_type = str(ord_data.get("orderType", "MARKET")).upper().replace(" ", "_")
        side = "BUY" if action == "MANUAL_BUY" else ("SELL" if action == "MANUAL_SELL" else str(ord_data.get("side", "BUY")).upper())
        amt = float(ord_data.get("amount", 0.0))
        price = float(ord_data.get("price", 0.0))
        cb_pct = float(ord_data.get("callbackPct", 1.0))
        o_id = ord_data.get("orderId") or ("ORD_" + str(uuid.uuid4())[:6])

        if o_type == "MARKET":
            tx_h = str(ord_data.get("txHash") or "")
            oc_ver = bool(ord_data.get("onChainVerified", False))
            ex_p = float(ord_data.get("execPrice") or ord_data.get("exitPrice") or sym_price)
            f_sol = float(ord_data.get("filledSol") or 0.0)
            f_usdt = float(ord_data.get("filledUsdt") or 0.0)
            p_id = ord_data.get("posId")
            if side == "BUY":
                return self.execute_manual_buy(amt, "MARKET", ex_p, w_low, tx_hash=tx_h, filled_sol=f_sol, onchain_verified=oc_ver, symbol=sym, quote_symbol=q_sym_ord)
            else:
                self.execute_manual_sell(pos_id=p_id, sell_amount_sol=amt, wallet_addr=w_low, tx_hash=tx_h, exit_price=ex_p, onchain_verified=oc_ver, symbol=sym, filled_usdt=f_usdt, quote_symbol=q_sym_ord)
            return None

        if not hasattr(self, "_order_quote_map"):
            self._order_quote_map = {}
        self._order_quote_map[str(o_id)] = q_sym_ord
        q_scale = 0.01 if q_sym_ord == "SHINE" else 1.0
        price = float(price or 0.0) * q_scale
        initial_cur_p = round(sym_price, 6)
        trig_target_p = round(float(ord_data.get("stopPrice", 0.0)) * q_scale, 6)
        raw_limit_p = round(float(ord_data.get("limitPrice", 0.0)) * q_scale, 6)
        if raw_limit_p <= 0:
            raw_limit_p = round(price, 6)
        if o_type in ["TRAILING_STOP", "TRAILING"] and price <= 0:
            price = initial_cur_p
        elif o_type == "TRIGGER" and price <= 0 and trig_target_p > 0:
            price = trig_target_p
            raw_limit_p = 0.0
        elif o_type in ["TP_SL", "TP/SL", "OCO"] and price <= 0:
            price = raw_limit_p if raw_limit_p > 0 else trig_target_p
        exact_order_price = round(price, 6)

        if side == "BUY":
            amt_usd = amt * q_scale
            if IS_MAINNET and amt_usd < 5.0:
                return "Minimum manual trade on Mainnet is 5 USDT."
            if q_sym_ord == "SHINE":
                avail_q = float((self.wallet_manual_vault_balances.get(w_low) or {}).get("SHINE", 0.0))
                if avail_q < amt or amt <= 0 or exact_order_price <= 0:
                    return f"Insufficient SHINE or invalid price (Avail: {avail_q:.2f} SHINE, Req: {amt:.2f} SHINE)."
            else:
                avail_bal = float(self.wallet_manual_balance.get(w_low, self.wallet_usdt_map.get(w_low, 0.0)))
                if avail_bal < amt_usd or amt_usd <= 0 or exact_order_price <= 0:
                    return f"Insufficient USDT or invalid price (Avail: ${avail_bal:.2f}, Req: ${amt_usd:.2f})."
            sol_qty = round(amt_usd / exact_order_price, 6)
            inv_amt = amt_usd
        else:
            if exact_order_price <= 0 and trig_target_p <= 0:
                return
            sol_qty = float(ord_data.get("solQuantity", 0.0))
            if sol_qty <= 0:
                sol_qty = amt
            sym_pos_list = [p for p in list(self.wallet_active_positions) if str(p.get("wallet") or "").lower() == w_low and str(p.get("symbol") or "SOL").upper() == sym]
            user_pos_list = sym_pos_list if sym_pos_list else [p for p in list(self.wallet_active_positions) if str(p.get("wallet") or "").lower() == w_low]
            total_avail_pos = sum(float(p.get("solAmount", 0.0)) for p in user_pos_list)
            v_sym_bal = max(float((self.wallet_manual_vault_balances.get(w_low) or {}).get(sym, 0.0)), float((self.wallet_manual_direct_balances.get(w_low) or {}).get(sym, 0.0)))
            locked_sym_sell = sum(float(o.get("solAmount", 0.0)) for o in self.wallet_open_orders if str(o.get("wallet") or "").lower() == w_low and o.get("side") == "SELL" and str(o.get("symbol") or "SOL").upper() == sym)
            avail_vault_tok = max(0.0, v_sym_bal - locked_sym_sell)
            total_avail_sol = max(total_avail_pos, avail_vault_tok)
            if sol_qty <= 0 or total_avail_sol <= 0:
                return f"Insufficient {sym} balance available to sell."
            if round(sol_qty, 6) > round(total_avail_sol, 6):
                sol_qty = round(total_avail_sol, 6)
            rem_to_lock = sol_qty
            actual_cost_basis = 0.0
            for p in user_pos_list:
                p_sol = float(p.get("solAmount", 0.0))
                p_inv = float(p.get("invested", 0.0))
                if p_sol <= rem_to_lock:
                    rem_to_lock -= p_sol
                    actual_cost_basis += p_inv
                    self.wallet_active_positions.remove(p)
                    asyncio.create_task(self.db_save_sell_individual(p.get("id"), {"order_id": o_id, "side": "LOCK", "price": exact_order_price, "sol_amount": p_sol, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": "LOCKED_FOR_SELL"}))
                else:
                    ratio = rem_to_lock / p_sol
                    part_inv = round(p_inv * ratio, 2)
                    actual_cost_basis += part_inv
                    p["solAmount"] = round(p_sol - rem_to_lock, 4)
                    p["invested"] = round(p_inv - part_inv, 2)
                    db_p = dict(p)
                    db_p["label"] = f"{p.get('label', 'WALLET BUY')}|{w_low}"
                    asyncio.create_task(self.db_save_buy(db_p, {"order_id": str(p.get("id")) + "_SPLIT", "side": "BUY", "price": p.get("entryPrice", exact_order_price), "sol_amount": p["solAmount"], "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": "PARTIAL_LOCK_UPD"}))
                    rem_to_lock = 0.0
                if rem_to_lock <= 0:
                    break
            inv_amt = round(actual_cost_basis, 2)

        user_target_p = float(ord_data.get("price", exact_order_price))
        if user_target_p <= 0:
            user_target_p = initial_cur_p
        init_act_p = user_target_p if o_type in ["TRAILING_STOP", "TRAILING"] else initial_cur_p
        is_act_init = True if (o_type in ["TRAILING_STOP", "TRAILING"] and float(ord_data.get("price", 0.0)) <= 0) else False
        exec_limit_p = raw_limit_p
        trig_dir = "BELOW" if trig_target_p <= initial_cur_p else "ABOVE"

        order_obj = {
            "id": o_id,
            "orderId": o_id,
            "symbol": sym,
            "wallet": w_low,
            "orderType": o_type,
            "side": side,
            "amount": float(inv_amt) if side == "BUY" else float(sol_qty),
            "solAmount": round(float(sol_qty), 4),
            "invested": round(float(inv_amt), 2),
            "price": exact_order_price,
            "entryPrice": exact_order_price,
            "activationPrice": init_act_p,
            "isActivated": is_act_init,
            "stopPrice": trig_target_p,
            "limitPrice": exec_limit_p,
            "triggerDirection": trig_dir,
            "callbackPct": cb_pct,
            "peakTracked": init_act_p,
            "lowestTracked": init_act_p,
            "status": "OPEN",
            "statusText": f"{o_type} {side} @ ${exact_order_price}",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }

        order_obj["quoteSymbol"] = q_sym_ord
        self.wallet_open_orders.insert(0, order_obj)
        self.recalc_manual_balance(w_low)
        lbl_meta = f"ORD|{o_type}|{side}|{cb_pct}|{init_act_p}|{trig_target_p}|{exec_limit_p}|{1 if is_act_init else 0}|{w_low}|{sym}"
        pos_ord_record = {
            "id": o_id,
            "round": 0,
            "subTrade": 0,
            "label": lbl_meta,
            "entryPrice": exact_order_price,
            "solAmount": float(sol_qty),
            "invested": float(inv_amt),
            "isMacro": False,
            "targetPrice": trig_target_p if trig_target_p > 0 else exact_order_price
        }
        asyncio.create_task(self.db_save_buy(pos_ord_record, {
            "order_id": o_id,
            "side": side,
            "price": exact_order_price,
            "sol_amount": float(sol_qty),
            "fee": 0.0,
            "profit": 0.0,
            "round": 0,
            "exec_type": f"OPEN_{o_type}"
        }))
        await self.db_sync_state()
        await manager.broadcast("")

    def create_auto_loop_order(self, usdt_amt, buy_trigger, buy_cb, sell_trigger, sell_cb, auto_repeat=True, slot_id=None, wallet_addr="", symbol="SOL", quote_symbol="USDT"):
        w_low = str(wallet_addr or self.connected_wallet_address or "").lower().strip()
        sym = str(symbol or "SOL").upper().strip()
        q_sym = str(quote_symbol or "USDT").upper().strip()
        q_scale = 0.01 if q_sym == "SHINE" else 1.0
        usdt_amt = float(usdt_amt or 0.0) * q_scale
        buy_trigger = float(buy_trigger or 0.0) * q_scale
        sell_trigger = float(sell_trigger or 0.0) * q_scale
        if IS_MAINNET and usdt_amt < 5.0:
            return "Minimum Shine Auto Trailing amount on Mainnet is 5 USDT."
        if not w_low or usdt_amt <= 0 or buy_trigger <= 0 or sell_trigger <= 0:
            return "Invalid Auto Trailing amount or trigger price."

        if slot_id:
            for loop in self.auto_loops:
                if loop["id"] == slot_id and str(loop.get("wallet") or "").lower() == w_low:
                    loop["buyTrigger"] = float(buy_trigger)
                    loop["buyCallbackPct"] = float(buy_cb)
                    loop["sellTrigger"] = float(sell_trigger)
                    loop["sellCallbackPct"] = float(sell_cb)
                    loop["autoRepeat"] = bool(auto_repeat)
                    loop["status"] = f"UPDATED (BUY ${round(float(buy_trigger), 2)} / SELL ${round(float(sell_trigger), 2)})"
                    rep_flag = "1" if loop["autoRepeat"] else "0"
                    upd_label = f"ATL|{buy_cb}|{sell_cb}|{rep_flag}|{loop.get('stage', 'WAITING_BUY_TRIGGER')}|{buy_trigger}|{sell_trigger}|{loop.get('peakTracked', 0.0)}|{w_low}|{sym}"
                    asyncio.create_task(self.db_save_buy({
                        "id": loop["id"],
                        "round": 0,
                        "subTrade": 0,
                        "label": upd_label,
                        "entryPrice": float(buy_trigger),
                        "solAmount": float(loop.get("solBought", 0.0)),
                        "invested": float(loop.get("usdtAmount", 0.0)),
                        "isMacro": False,
                        "targetPrice": float(sell_trigger)
                    }, {
                        "order_id": loop["id"] + "_EDIT",
                        "side": "EDIT",
                        "price": float(buy_trigger),
                        "sol_amount": 0.0,
                        "fee": 0.0,
                        "profit": 0.0,
                        "round": 0,
                        "exec_type": "LOOP_EDITED"
                    }))
                    asyncio.create_task(manager.broadcast(""))
                    return

        user_loops = [a for a in self.auto_loops if str(a.get("wallet") or "").lower() == w_low]
        if len(user_loops) >= 10:
            return "Maximum 10 Shine Auto Trailing slots reached."
        avail_bal = float(self.wallet_manual_balance.get(w_low, self.wallet_usdt_map.get(w_low, 0.0)))
        if round(avail_bal, 2) < round(usdt_amt, 2):
            return f"Insufficient USDT balance (Avail: ${avail_bal:.2f}, Req: ${usdt_amt:.2f})."

        usdt_amt = round(min(avail_bal, usdt_amt), 2)
        loop_id = str(slot_id) if slot_id else ("ATL_" + str(uuid.uuid4())[:6])
        rep_val = "1" if auto_repeat else "0"
        lbl_meta = f"ATL|{buy_cb}|{sell_cb}|{rep_val}|WAITING_BUY_TRIGGER|{buy_trigger}|{sell_trigger}|0.0|{w_low}|{sym}"
        new_loop = {
            "id": loop_id,
            "symbol": sym,
            "wallet": w_low,
            "usdtAmount": float(usdt_amt),
            "buyTrigger": float(buy_trigger),
            "buyCallbackPct": float(buy_cb),
            "sellTrigger": float(sell_trigger),
            "sellCallbackPct": float(sell_cb),
            "autoRepeat": bool(auto_repeat),
            "stage": "WAITING_BUY_TRIGGER",
            "solBought": 0.0,
            "buyExecutedPrice": 0.0,
            "lowestTracked": 0.0,
            "peakTracked": float(sell_trigger),
            "profitRealized": 0.0,
            "status": "ARMED (WAITING BUY)"
        }
        self.auto_loops.append(new_loop)
        self.recalc_manual_balance(w_low)
        pos_record = {
            "id": loop_id,
            "round": 0,
            "subTrade": 0,
            "label": lbl_meta,
            "entryPrice": float(buy_trigger),
            "solAmount": 0.0,
            "invested": float(usdt_amt),
            "isMacro": False,
            "targetPrice": float(sell_trigger)
        }
        asyncio.create_task(self.db_save_buy(pos_record, {
            "order_id": loop_id,
            "side": "AUTO_LOOP_OPEN",
            "price": buy_trigger,
            "sol_amount": 0.0,
            "fee": 0.0,
            "profit": 0.0,
            "round": 0,
            "exec_type": "OPEN_LOOP_PENDING"
        }))
        asyncio.create_task(manager.broadcast(""))

    def cancel_auto_loop_slot(self, slot_id, wallet_addr=""):
        w_low = str(wallet_addr or self.connected_wallet_address or "").lower().strip()
        if not w_low:
            return
        for loop in list(self.auto_loops):
            if (loop["id"] == slot_id or slot_id == "ALL") and str(loop.get("wallet") or "").lower() == w_low:
                target_id = loop["id"]
                sold_sol = float(loop.get("solBought", 0.0))
                inv_amt = float(loop.get("usdtAmount", 0.0))
                if sold_sol <= 0:
                    self.auto_loops.remove(loop)
                    self.recalc_manual_balance(w_low)
                    asyncio.create_task(self.db_save_sell_individual(target_id, {
                        "order_id": target_id + "_CANCEL",
                        "side": "CANCEL",
                        "price": round(self.live_price, 2),
                        "sol_amount": 0.0,
                        "fee": 0.0,
                        "profit": 0.0,
                        "round": 0,
                        "exec_type": "AUTO_LOOP_CANCELED"
                    }))
                else:
                    gross = sold_sol * self.live_price
                    fee = gross * getattr(self, "manual_fee_pct", 0.0025)
                    self.credit_owner_fee(fee)
                    net_ret = gross - fee
                    pnl = round(net_ret - inv_amt, 4)
                    self.wallet_manual_pnl[w_low] = round(self.wallet_manual_pnl.get(w_low, 0.0) + pnl, 4)
                    self.auto_loops.remove(loop)
                    self.recalc_manual_balance(w_low)
                    t_rec = {
                        "orderId": str(target_id) + "_MC",
                        "wallet": w_low,
                        "side": "SELL",
                        "price": round(self.live_price, 2),
                        "solAmount": round(sold_sol, 4),
                        "fee": round(fee, 4),
                        "profit": pnl,
                        "realizedPnl": pnl,
                        "execType": "AUTO_LOOP_MARKET_CLOSE",
                        "timestamp": datetime.now(timezone.utc).isoformat()
                    }
                    self.manual_trades_history.insert(0, t_rec)
                    self.manual_trades_history = self.manual_trades_history[:200]
                    db_t_rec = dict(t_rec)
                    db_t_rec["execType"] = f"AUTO_LOOP_MARKET_CLOSE|{w_low}"
                    asyncio.create_task(self.db_save_sell_individual(target_id, db_t_rec))

    def run_auto_trailing_loop_tick(self):
        if not self.auto_loops:
            return

        for ord in list(self.auto_loops):
            w_low = str(ord.get("wallet") or "").lower()
            ord_sym = str(ord.get("symbol") or "SOL").upper().strip()
            sym_p = self.get_symbol_price(ord_sym) or self.live_price
            if sym_p <= 0:
                continue
            stg = ord.get("stage", "WAITING_BUY_TRIGGER")

            if stg == "WAITING_BUY_TRIGGER":
                if sym_p <= ord["buyTrigger"]:
                    ord["stage"] = "TRAILING_BUY"
                    ord["lowestTracked"] = sym_p
                    ord["status"] = f"TRAILING DIP (LOW: ${round(sym_p, 6)})"
                    asyncio.create_task(manager.broadcast(""))

            elif stg == "TRAILING_BUY":
                if "lowestTracked" not in ord or ord["lowestTracked"] <= 0 or sym_p < ord["lowestTracked"]:
                    ord["lowestTracked"] = sym_p
                cb_pct = float(ord.get("buyCallbackPct", 0.01))
                cb_target = ord["lowestTracked"] * (1.0 + (cb_pct / 100.0))
                if sym_p >= cb_target:
                    invest_amt = float(ord["usdtAmount"])
                    fee = invest_amt * getattr(self, "manual_fee_pct", 0.0025)
                    self.credit_owner_fee(fee)
                    sol_qty = (invest_amt - fee) / sym_p
                    ord["solBought"] = sol_qty
                    ord["buyExecutedPrice"] = sym_p
                    ord["stage"] = "WAITING_SELL_TRIGGER"
                    ord["peakTracked"] = float(ord["sellTrigger"])
                    ord["status"] = f"BOUGHT @ ${round(sym_p, 6)} - TARGET ${round(ord['sellTrigger'], 6)}"
                    rep_flag = "1" if ord.get("autoRepeat", True) else "0"
                    upd_label = f"ATL|{ord['buyCallbackPct']}|{ord['sellCallbackPct']}|{rep_flag}|WAITING_SELL_TRIGGER|{ord['buyTrigger']}|{ord['sellTrigger']}|0.0|{w_low}|{ord_sym}"
                    t_rec = {
                        "orderId": ord["id"] + "_B",
                        "symbol": ord_sym,
                        "wallet": w_low,
                        "side": "AUTO_LOOP_BUY",
                        "price": round(sym_p, 6),
                        "solAmount": round(sol_qty, 6),
                        "fee": round(fee, 4),
                        "profit": 0.0,
                        "execType": "AUTO_TRAILING_LOOP",
                        "timestamp": datetime.now(timezone.utc).isoformat()
                    }
                    self.manual_trades_history.insert(0, t_rec)
                    self.manual_trades_history = self.manual_trades_history[:200]
                    db_t_rec = dict(t_rec)
                    db_t_rec["execType"] = f"AUTO_TRAILING_LOOP|{w_low}"
                    asyncio.create_task(self.db_save_buy({
                        "id": ord["id"],
                        "round": 0,
                        "subTrade": 0,
                        "label": upd_label,
                        "entryPrice": round(self.live_price, 2),
                        "solAmount": round(sol_qty, 4),
                        "invested": round(invest_amt, 2),
                        "isMacro": False,
                        "targetPrice": float(ord["sellTrigger"])
                    }, db_t_rec))
                    if w_low and invest_amt > 0:
                        asyncio.create_task(self.execute_vault_order_swap(w_low, ord_sym, True, invest_amt, sym_p, "AUTO_LOOP_BUY", t_rec["orderId"], invest_amt, sol_qty))
                    asyncio.create_task(self.db_sync_state())
                    asyncio.create_task(manager.broadcast(""))

            elif stg == "WAITING_SELL_TRIGGER":
                if sym_p >= ord["sellTrigger"]:
                    ord["stage"] = "TRAILING_SELL"
                    ord["peakTracked"] = sym_p
                    ord["status"] = f"TRAILING PROFIT (HIGH: ${round(sym_p, 6)})"
                    rep_flag = "1" if ord.get("autoRepeat", True) else "0"
                    upd_label = f"ATL|{ord['buyCallbackPct']}|{ord['sellCallbackPct']}|{rep_flag}|TRAILING_SELL|{ord['buyTrigger']}|{ord['sellTrigger']}|{sym_p}|{w_low}|{ord_sym}"
                    asyncio.create_task(self.db_save_buy({
                        "id": ord["id"],
                        "round": 0,
                        "subTrade": 0,
                        "label": upd_label,
                        "entryPrice": float(ord.get("buyExecutedPrice", ord["sellTrigger"])),
                        "solAmount": float(ord.get("solBought", 0.0)),
                        "invested": float(ord.get("usdtAmount", 0.0)),
                        "isMacro": False,
                        "targetPrice": float(ord["sellTrigger"])
                    }, {"order_id": ord["id"] + "_TRL", "side": "TRAIL", "price": round(self.live_price, 2), "sol_amount": 0.0, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": "TRAIL"}))
                    asyncio.create_task(manager.broadcast(""))

            elif stg == "TRAILING_SELL":
                if sym_p > ord.get("peakTracked", sym_p):
                    ord["peakTracked"] = sym_p

                s_cb_pct = float(ord.get("sellCallbackPct", 0.01))
                pullback_trigger = ord["peakTracked"] * (1.0 - (s_cb_pct / 100.0))

                if sym_p <= pullback_trigger:
                    sold_sol = float(ord["solBought"])
                    if sold_sol <= 0:
                        continue
                    gross = sold_sol * sym_p
                    fee = gross * getattr(self, "manual_fee_pct", 0.0025)
                    self.credit_owner_fee(fee)
                    net_ret = gross - fee
                    profit = round(net_ret - ord["usdtAmount"], 4)
                    if w_low:
                        self.wallet_manual_pnl[w_low] = round(self.wallet_manual_pnl.get(w_low, 0.0) + profit, 4)
                    ord["profitRealized"] = profit

                    t_rec = {
                        "orderId": ord["id"] + "_S",
                        "symbol": ord_sym,
                        "wallet": w_low,
                        "side": "SELL",
                        "price": round(sym_p, 6),
                        "solAmount": round(sold_sol, 6),
                        "fee": round(fee, 4),
                        "profit": profit,
                        "realizedPnl": profit,
                        "execType": "AUTO_TRAILING_LOOP_EXIT",
                        "timestamp": datetime.now(timezone.utc).isoformat()
                    }
                    self.manual_trades_history.insert(0, t_rec)
                    self.manual_trades_history = self.manual_trades_history[:200]
                    db_t_rec = dict(t_rec)
                    db_t_rec["execType"] = f"AUTO_TRAILING_LOOP_EXIT|{w_low}"
                    if not ord.get("autoRepeat", True):
                        asyncio.create_task(self.db_save_sell_individual(ord["id"], db_t_rec))
                    else:
                        asyncio.create_task(self.db_save_engine_trade(db_t_rec))
                    if w_low and sold_sol > 0:
                        asyncio.create_task(self.execute_vault_order_swap(w_low, ord_sym, False, sold_sol, sym_p, "AUTO_LOOP_SELL", t_rec["orderId"], gross, sold_sol))

                    if ord.get("autoRepeat", True):
                        self.auto_loops.remove(ord)
                        self.recalc_manual_balance(w_low)
                        avail_now = float(self.wallet_manual_balance.get(w_low, 0.0))
                        rearm_amt = min(float(ord["usdtAmount"]), avail_now)
                        if rearm_amt >= 5.0:
                            ord["usdtAmount"] = round(rearm_amt, 2)
                            ord["stage"] = "WAITING_BUY_TRIGGER"
                            ord["solBought"] = 0.0
                            ord["buyExecutedPrice"] = 0.0
                            ord["lowestTracked"] = 0.0
                            ord["peakTracked"] = float(ord["sellTrigger"])
                            ord["status"] = f"LOOP REARMED (WAITING BUY @ ${round(ord['buyTrigger'], 2)})"
                            self.auto_loops.append(ord)
                            self.recalc_manual_balance(w_low)
                            rep_flag = "1"
                            upd_label = f"ATL|{ord['buyCallbackPct']}|{ord['sellCallbackPct']}|{rep_flag}|WAITING_BUY_TRIGGER|{ord['buyTrigger']}|{ord['sellTrigger']}|0.0|{w_low}|{ord_sym}"
                            asyncio.create_task(self.db_save_buy({
                                "id": ord["id"],
                                "round": 0,
                                "subTrade": 0,
                                "label": upd_label,
                                "entryPrice": float(ord["buyTrigger"]),
                                "solAmount": 0.0,
                                "invested": float(ord["usdtAmount"]),
                                "isMacro": False,
                                "targetPrice": float(ord["sellTrigger"])
                            }, {
                                "order_id": ord["id"] + "_REARM",
                                "side": "REARM",
                                "price": float(ord["buyTrigger"]),
                                "sol_amount": 0.0,
                                "fee": 0.0,
                                "profit": 0.0,
                                "round": 0,
                                "exec_type": "LOOP_REARMED"
                            }))
                        else:
                            asyncio.create_task(self.db_save_sell_individual(ord["id"], {
                                "order_id": ord["id"] + "_CLOSE",
                                "side": "CANCEL",
                                "price": round(self.live_price, 2),
                                "sol_amount": 0.0,
                                "fee": 0.0,
                                "profit": 0.0,
                                "round": 0,
                                "exec_type": "AUTO_LOOP_CANCELED"
                            }))
                        asyncio.create_task(manager.broadcast(""))
                    else:
                        if ord in self.auto_loops:
                            self.auto_loops.remove(ord)
                        self.recalc_manual_balance(w_low)
                        asyncio.create_task(manager.broadcast(""))

                    asyncio.create_task(self.db_sync_state())
    def execute_sell_individual(self, pos, force=False):
        pos_id = pos["id"]
        sol_amt = pos["solAmount"]
        invested = pos["invested"]
        sold_value = sol_amt * self.live_price
        fee = sold_value * self.taker_fee_pct
        net_return = sold_value - fee
        gross_profit = net_return - invested
        if not force and gross_profit < max(0.001, round(invested * 0.0002, 4)):
            return
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (sold_value * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(False, sol_amt, max(0.0, fee - (sold_value * self.dex_actual_fee_pct))))
        profit = self.apply_profit_split(gross_profit)
        user_return = invested + profit

        r_num = pos.get("round", self.active_round)
        borrowed_donor = pos.get("borrowedFrom", 0)

        if borrowed_donor > 0:
            self.home_round_spent[borrowed_donor] = max(0.0, round(self.home_round_spent.get(borrowed_donor, 0.0) - invested, 2))
            self.home_round_borrowed[r_num] = max(0.0, round(self.home_round_borrowed.get(r_num, 0.0) - invested, 2))
        else:
            self.home_round_spent[r_num] = max(0.0, round(self.home_round_spent.get(r_num, 0.0) - invested, 2))

        if r_num == 8 and borrowed_donor > 0:
            self.macro_profit_vault = round(self.macro_profit_vault + profit, 4)

        self.usdt_balance = round(self.usdt_balance + user_return, 2)
        self.realized_pnl = round(self.realized_pnl + profit, 4)
        self.spot_realized_pnl = round(self.spot_realized_pnl + profit, 4)

        if self.round_trades_done.get(r_num, 0) > 0:
            self.round_trades_done[r_num] -= 1
        self.sub_trade_count = len([p for p in self.active_positions if not p.get("isMacro", False) and p["id"] != pos_id])
        self.active_positions = [p for p in self.active_positions if p["id"] != pos_id]
        rem_reg = [p for p in self.active_positions if not p.get("isMacro", False)]
        if not rem_reg:
            self.ts_high = 0.0
            self.ts_low = 0.0
            self.ts_stage = "IDLE"
        else:
            self.ts_high = max(float(p.get("ts_high", 0.0)) for p in rem_reg)
            self.ts_low = max(float(p.get("ts_low", 0.0)) for p in rem_reg)
        self.home_last_ref_price = self.live_price
        self.sync_portfolio_totals()

        trade_record = {
            "orderId": pos_id + "_S",
            "side": "SELL",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": round(profit, 4),
            "realizedPnl": round(profit, 4),
            "round": r_num,
            "execType": "SPOT_DCA_EXIT",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, trade_record)
        self.trades_history = self.trades_history[:2000]
        self.spot_trades_history.insert(0, trade_record)
        self.spot_trades_history = self.spot_trades_history[:200]
        p_pct = (profit / invested) * 100.0 if invested > 0 else 0.0
        self.distribute_copy_profit("VELOCITY_DCA", p_pct, self.live_price)
        asyncio.create_task(self.db_save_sell_individual(pos_id, {
            "order_id": pos_id + "_S",
            "side": "SELL",
            "price": round(self.live_price, 2),
            "sol_amount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": round(profit, 4),
            "round": r_num,
            "exec_type": "INDIVIDUAL_PROFIT_EXIT"
        }))

    def execute_hyper_buy(self, is_dip_opp=False, bounce_trigger=0.0):
        min_ord = self.get_min_order_size()
        if self.is_paused or self.total_user_capital < 120.0 or self.usdt_balance < min_ord or self.live_price <= 0:
            return
        if self.active_round in [9, 10]:
            return

        self.sync_phase_and_round()
        h_round = self.active_round
        cfg = self.get_tier_config(bot_id="hyper")
        max_allowed_slots = cfg["slots"]

        h_open = len(self.hyper_positions)
        h_in_rnd = len([p for p in self.hyper_positions if p.get("round") == h_round])
        if h_open >= max_allowed_slots or (h_open > 0 and h_in_rnd >= max_allowed_slots):
            return

        total_pool_budget = max(min_ord, cfg["bot_fund"])
        target_size = max(min_ord, cfg["size"])
        if self.usdt_balance < target_size:
            if h_open == 0 and self.usdt_balance >= min_ord:
                target_size = round(self.usdt_balance, 2)
            else:
                return
        borrowed_donor = 0
        is_macro_hold = False
        allowed, borrowed_donor = self.allocate_round_budget(self.hyper_round_spent, self.hyper_round_borrowed, h_round, target_size, max(target_size, total_pool_budget))
        if not allowed:
            if h_open == 0:
                self.hyper_round_spent[h_round] = round(self.hyper_round_spent.get(h_round, 0.0) + target_size, 2)
                borrowed_donor = 0
            else:
                return

        fee = target_size * self.taker_fee_pct
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (target_size * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(True, target_size, max(0.0, fee - (target_size * self.dex_actual_fee_pct))))
        net_invest = target_size - fee
        sol_amt = net_invest / self.live_price
        self.usdt_balance = round(self.usdt_balance - target_size, 2)
        self.hyper_pool_balance = self.usdt_balance
        self.hyper_round_trades_done[h_round] = self.hyper_round_trades_done.get(h_round, 0) + 1
        pos_id = "HYPER_" + str(uuid.uuid4())[:6]

        if borrowed_donor > 0:
            lbl_text = f"HYPER TITAN R{h_round} (LOAN R{borrowed_donor} #{self.hyper_round_trades_done[h_round]})"
        else:
            lbl_text = f"HYPER TITAN R{h_round} (#{self.hyper_round_trades_done[h_round]})"

        pos = {
            "id": pos_id,
            "round": h_round,
            "subTrade": self.hyper_round_trades_done[h_round],
            "label": lbl_text,
            "entryPrice": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "invested": round(target_size, 2),
            "isMacro": is_macro_hold,
            "borrowedFrom": borrowed_donor,
            "isDipOpportunity": is_dip_opp,
            "bounceTriggerPrice": round(bounce_trigger, 2) if is_dip_opp else 0.0,
            "ts_high": round(self.live_price, 2),
            "ts_low": 0.0,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.hyper_positions.append(pos)
        self.trigger_copy_buy("HYPER_TITAN", self.live_price)
        self.hyper_last_ref_price = self.live_price
        self.hyper_tb_active = False
        self.hyper_tb_lowest = 0.0
        self.sync_portfolio_totals()
        t_record = {
            "orderId": pos_id + "_B",
            "side": "BUY",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": 0.0,
            "round": h_round,
            "execType": "HYPER_TITAN_ENTRY",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, t_record)
        self.trades_history = self.trades_history[:2000]
        self.hyper_trades_history.insert(0, t_record)
        self.hyper_trades_history = self.hyper_trades_history[:200]
        self.scalp_trades_history.insert(0, t_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_buy(pos, t_record))

    def execute_hyper_sell(self, pos, force=False):
        pos_id = pos["id"]
        sol_amt = float(pos["solAmount"])
        invested = float(pos["invested"])
        gross_val = sol_amt * self.live_price
        fee = gross_val * self.taker_fee_pct
        net_return = gross_val - fee
        gross_profit = net_return - invested
        if not force and gross_profit < max(0.001, round(invested * 0.0002, 4)):
            return
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (gross_val * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(False, sol_amt, max(0.0, fee - (gross_val * self.dex_actual_fee_pct))))
        profit = self.apply_profit_split(gross_profit)
        user_return = invested + profit

        h_round = pos.get("round", 1)
        borrowed_donor = pos.get("borrowedFrom", 0)

        if borrowed_donor > 0:
            self.hyper_round_spent[borrowed_donor] = max(0.0, round(self.hyper_round_spent.get(borrowed_donor, 0.0) - invested, 2))
            self.hyper_round_borrowed[h_round] = max(0.0, round(self.hyper_round_borrowed.get(h_round, 0.0) - invested, 2))
        else:
            self.hyper_round_spent[h_round] = max(0.0, round(self.hyper_round_spent.get(h_round, 0.0) - invested, 2))

        if h_round == 8 and borrowed_donor > 0:
            self.hyper_macro_profit_vault = round(self.hyper_macro_profit_vault + profit, 4)

        self.usdt_balance = round(self.usdt_balance + user_return, 2)
        self.hyper_pool_balance = self.usdt_balance
        self.realized_pnl = round(self.realized_pnl + profit, 4)
        self.hyper_realized_pnl = round(self.hyper_realized_pnl + profit, 4)
        self.hyper_total_trades += 1

        if self.hyper_round_trades_done.get(h_round, 0) > 0:
            self.hyper_round_trades_done[h_round] -= 1
        self.hyper_positions = [p for p in self.hyper_positions if p["id"] != pos_id]
        self.hyper_last_ref_price = self.live_price
        self.sync_portfolio_totals()
        h_pct = (profit / invested) * 100.0 if invested > 0 else 0.0
        self.distribute_copy_profit("HYPER_TITAN", h_pct, self.live_price)
        trade_record = {
            "orderId": pos_id + "_S",
            "side": "SELL",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": round(profit, 4),
            "realizedPnl": round(profit, 4),
            "round": h_round,
            "execType": "HYPER_TITAN_EXIT",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, trade_record)
        self.trades_history = self.trades_history[:2000]
        self.hyper_trades_history.insert(0, trade_record)
        self.hyper_trades_history = self.hyper_trades_history[:200]
        self.scalp_trades_history.insert(0, trade_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_sell_individual(pos_id, trade_record))

    def run_hyper_titan_tick(self):
        if self.is_paused or self.total_user_capital < 120.0 or self.live_price <= 0:
            return
        min_ord = self.get_min_order_size()
        cfg = self.get_tier_config(bot_id="hyper")

        for pos in list(self.hyper_positions):
            entry_p = float(pos["entryPrice"])
            current_p = float(self.live_price)
            if current_p > entry_p:
                if "ts_high" not in pos or current_p > float(pos.get("ts_high", entry_p)):
                    pos["ts_high"] = round(current_p, 2)
                peak = float(pos["ts_high"])
                gain_pct = (peak - entry_p) / entry_p
                t_mult = getattr(self, "quant_trail_mult", 1.0)
                opp_lvl = float(pos.get("bounceTriggerPrice", 0.0))
                if pos.get("isDipOpportunity") and opp_lvl > 0 and peak >= opp_lvl:
                    stop_lvl = max(round(opp_lvl - 0.05, 2), round(peak * (1.0 - 0.0014 * t_mult), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_hyper_sell(pos)
                    continue
                pb_pct = (0.0032 if gain_pct >= 0.0200 else (0.0022 if gain_pct >= 0.0120 else (0.0014 if gain_pct >= 0.0065 else 0.0))) * t_mult
                if pb_pct > 0.0:
                    stop_lvl = max(round(entry_p * 1.0045, 2), round(peak * (1.0 - pb_pct), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_hyper_sell(pos)

        if self.usdt_balance < min_ord or len(self.hyper_positions) >= cfg["slots"]:
            self.hyper_tb_active = False
            self.hyper_tb_stage = "IDLE"
            return

        if len(self.hyper_positions) == 0:
            self.hyper_tb_active = False
            self.hyper_tb_stage = "IDLE"
            self.hyper_tb_lowest = 0.0
            if not self.whale_dump_alert:
                self.execute_hyper_buy()
            return
        ref_p = min(float(p["entryPrice"]) for p in self.hyper_positions)
        self.hyper_last_ref_price = ref_p

        base_dip = 0.80
        dip_mult = 0.85 if (getattr(self, "quant_rsi", 50.0) <= 32.0 or getattr(self, "orderbook_bid_ratio", 50.0) >= 65.0) else (1.10 if getattr(self, "quant_rsi", 50.0) >= 72.0 else 1.0)
        req_dip = round(base_dip * dip_mult, 3)
        dip_usd = round((ref_p - min(self.live_price, self.hyper_tb_lowest)) if (self.hyper_tb_active and self.hyper_tb_lowest > 0 and self.live_price < ref_p) else (ref_p - self.live_price), 4)
        if dip_usd >= req_dip or (self.hyper_tb_active and self.live_price <= (ref_p - (base_dip * 0.35))):
            self.hyper_tb_stage = "STAGE_3" if dip_usd >= (req_dip * 2.5) else ("STAGE_2" if dip_usd >= (req_dip * 1.6) else "STAGE_1")
            if not self.hyper_tb_active:
                self.hyper_tb_active = True
                self.hyper_tb_lowest = self.live_price
            else:
                if self.live_price < self.hyper_tb_lowest:
                    self.hyper_tb_lowest = self.live_price
                whale_caution = bool(self.whale_dump_alert or getattr(self, "whale_fast_ratio", 50.0) <= 34.0)
                req_bounce_pct = 0.0020 if whale_caution else 0.0008
                if self.live_price >= (self.hyper_tb_lowest * (1.0 + req_bounce_pct)):
                    is_opp = dip_usd >= (req_dip * 2.0)
                    b_trig = max(round(self.live_price * 1.0045, 2), round(ref_p - req_dip, 2)) if is_opp else 0.0
                    self.hyper_tb_active = False
                    self.hyper_tb_stage = "IDLE"
                    self.hyper_tb_lowest = 0.0
                    self.execute_hyper_buy(is_dip_opp=is_opp, bounce_trigger=b_trig)
        else:
            self.hyper_tb_active = False
            self.hyper_tb_stage = "IDLE"

    def execute_micro_buy(self, is_dip_opp=False, bounce_trigger=0.0):
        min_ord = self.get_min_order_size()
        if self.is_paused or self.usdt_balance < min_ord or self.live_price <= 0:
            return
        if self.active_round in [9, 10]:
            return
        self.sync_phase_and_round()
        m_round = self.active_round
        cfg = self.get_tier_config(bot_id="micro")
        if self.total_user_capital < 24.0:
            return
        max_allowed_slots = cfg["slots"]
        m_open = len(self.micro_positions)
        if m_open >= max_allowed_slots:
            return
        if m_open > 0:
            reg_open = len([p for p in self.active_positions if not p.get("isMacro", False)])
            if 24.0 <= self.total_user_capital < 48.0 and (reg_open + m_open) >= cfg["total_slots"]:
                return
            if len([p for p in self.micro_positions if p.get("round") == m_round]) >= max_allowed_slots:
                return
        total_pool_budget = max(min_ord, cfg["bot_fund"])
        target_size = max(min_ord, cfg["size"])
        if self.usdt_balance < target_size:
            if m_open == 0 and self.usdt_balance >= min_ord:
                target_size = round(self.usdt_balance, 2)
            else:
                return
        borrowed_donor = 0
        is_macro_hold = False
        allowed, borrowed_donor = self.allocate_round_budget(self.micro_round_spent, self.micro_round_borrowed, m_round, target_size, max(target_size, total_pool_budget))
        if not allowed:
            if m_open == 0:
                self.micro_round_spent[m_round] = round(self.micro_round_spent.get(m_round, 0.0) + target_size, 2)
                borrowed_donor = 0
            else:
                return

        invest_target = target_size

        fee = invest_target * self.taker_fee_pct
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (invest_target * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(True, invest_target, max(0.0, fee - (invest_target * self.dex_actual_fee_pct))))
        net_invest = invest_target - fee
        sol_amt = net_invest / self.live_price
        self.usdt_balance = round(self.usdt_balance - invest_target, 2)
        self.micro_round_trades_done[m_round] = self.micro_round_trades_done.get(m_round, 0) + 1
        pos_id = "M_" + str(uuid.uuid4())[:6]

        if borrowed_donor > 0:
            lbl_text = f"APEX VELOCITY R{m_round} (LOAN R{borrowed_donor} #{self.micro_round_trades_done[m_round]})"
        else:
            lbl_text = f"APEX VELOCITY R{m_round} (#{self.micro_round_trades_done[m_round]})"

        pos = {
            "id": pos_id,
            "round": m_round,
            "subTrade": self.micro_round_trades_done[m_round],
            "label": lbl_text,
            "entryPrice": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "invested": round(invest_target, 2),
            "isMacro": is_macro_hold,
            "borrowedFrom": borrowed_donor,
            "isDipOpportunity": is_dip_opp,
            "bounceTriggerPrice": round(bounce_trigger, 2) if is_dip_opp else 0.0,
            "ts_high": round(self.live_price, 2),
            "ts_low": 0.0,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.micro_positions.append(pos)
        self.trigger_copy_buy("APEX_SCALPER", self.live_price)
        self.micro_last_ref_price = self.live_price
        self.micro_tb_active = False
        self.micro_tb_lowest = 0.0
        self.sync_portfolio_totals()
        t_record = {
            "orderId": pos_id + "_B",
            "side": "BUY",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": 0.0,
            "round": m_round,
            "execType": "MICRO_SCALP_ENTRY",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, t_record)
        self.trades_history = self.trades_history[:2000]
        self.micro_trades_history.insert(0, t_record)
        self.micro_trades_history = self.micro_trades_history[:200]
        self.scalp_trades_history.insert(0, t_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_buy(pos, t_record))

    def execute_micro_sell(self, pos, force=False):
        pos_id = pos["id"]
        sol_amt = pos["solAmount"]
        invested = pos["invested"]
        gross_val = sol_amt * self.live_price
        fee = gross_val * self.taker_fee_pct
        net_return = gross_val - fee
        gross_profit = net_return - invested
        if not force and gross_profit < max(0.001, round(invested * 0.0002, 4)):
            return
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (gross_val * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(False, sol_amt, max(0.0, fee - (gross_val * self.dex_actual_fee_pct))))
        profit = self.apply_profit_split(gross_profit)
        user_return = invested + profit

        m_round = pos.get("round", 1)
        borrowed_donor = pos.get("borrowedFrom", 0)

        if borrowed_donor > 0:
            self.micro_round_spent[borrowed_donor] = max(0.0, round(self.micro_round_spent.get(borrowed_donor, 0.0) - invested, 2))
            self.micro_round_borrowed[m_round] = max(0.0, round(self.micro_round_borrowed.get(m_round, 0.0) - invested, 2))
        else:
            self.micro_round_spent[m_round] = max(0.0, round(self.micro_round_spent.get(m_round, 0.0) - invested, 2))

        if m_round == 8 and borrowed_donor > 0:
            self.micro_macro_profit_vault = round(self.micro_macro_profit_vault + profit, 4)

        self.usdt_balance = round(self.usdt_balance + user_return, 2)
        self.realized_pnl = round(self.realized_pnl + profit, 4)
        self.micro_realized_pnl = round(self.micro_realized_pnl + profit, 4)
        self.micro_total_trades += 1

        if self.micro_round_trades_done.get(m_round, 0) > 0:
            self.micro_round_trades_done[m_round] -= 1
        self.micro_positions = [p for p in self.micro_positions if p["id"] != pos_id]
        self.micro_last_ref_price = self.live_price
        self.sync_portfolio_totals()
        m_pct = (profit / invested) * 100.0 if invested > 0 else 0.0
        self.distribute_copy_profit("APEX_SCALPER", m_pct, self.live_price)
        trade_record = {
            "orderId": pos_id + "_S",
            "side": "SELL",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": round(profit, 4),
            "realizedPnl": round(profit, 4),
            "round": m_round,
            "execType": "MICRO_SCALP_EXIT",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, trade_record)
        self.trades_history = self.trades_history[:2000]
        self.micro_trades_history.insert(0, trade_record)
        self.micro_trades_history = self.micro_trades_history[:200]
        self.scalp_trades_history.insert(0, trade_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_sell_individual(pos_id, {
            "order_id": pos_id + "_S",
            "side": "SELL",
            "price": round(self.live_price, 2),
            "sol_amount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": round(profit, 4),
            "round": m_round,
            "exec_type": "MICRO_SCALP_EXIT"
        }))

    def run_micro_scalper_tick(self):
        if self.is_paused or self.total_user_capital < 24.0 or self.live_price <= 0:
            return
        min_ord = self.get_min_order_size()
        cfg = self.get_tier_config(bot_id="micro")
        for pos in list(self.micro_positions):
            entry_p = float(pos["entryPrice"])
            current_p = float(self.live_price)
            if current_p > entry_p:
                if "ts_high" not in pos or current_p > float(pos.get("ts_high", entry_p)):
                    pos["ts_high"] = round(current_p, 2)
                peak = float(pos["ts_high"])
                gain_pct = (peak - entry_p) / entry_p
                t_mult = getattr(self, "quant_trail_mult", 1.0)
                opp_lvl = float(pos.get("bounceTriggerPrice", 0.0))
                if pos.get("isDipOpportunity") and opp_lvl > 0 and peak >= opp_lvl:
                    stop_lvl = max(round(opp_lvl - 0.05, 2), round(peak * (1.0 - 0.0012 * t_mult), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_micro_sell(pos)
                    continue
                pb_pct = (0.0022 if gain_pct >= 0.0135 else (0.0015 if gain_pct >= 0.0080 else (0.0009 if gain_pct >= 0.0045 else 0.0))) * t_mult
                if pb_pct > 0.0:
                    stop_lvl = max(round(entry_p * 1.0032, 2), round(peak * (1.0 - pb_pct), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_micro_sell(pos)
        if self.usdt_balance < min_ord or len(self.micro_positions) >= cfg["slots"]:
            self.micro_tb_active = False
            self.micro_tb_stage = "IDLE"
            return
        if len(self.micro_positions) == 0:
            self.micro_tb_active = False
            self.micro_tb_stage = "IDLE"
            self.micro_tb_lowest = 0.0
            if not self.whale_dump_alert:
                self.execute_micro_buy()
            return
        ref_p = min(float(p["entryPrice"]) for p in self.micro_positions)
        self.micro_last_ref_price = ref_p
        base_dip = 0.30
        dip_mult = 0.85 if (getattr(self, "quant_rsi", 50.0) <= 32.0 or getattr(self, "orderbook_bid_ratio", 50.0) >= 65.0) else (1.10 if getattr(self, "quant_rsi", 50.0) >= 72.0 else 1.0)
        req_dip = round(base_dip * dip_mult, 3)
        dip_usd = round((ref_p - min(self.live_price, self.micro_tb_lowest)) if (self.micro_tb_active and self.micro_tb_lowest > 0 and self.live_price < ref_p) else (ref_p - self.live_price), 4)
        if dip_usd >= req_dip or (self.micro_tb_active and self.live_price <= (ref_p - (base_dip * 0.35))):
            self.micro_tb_stage = "STAGE_3" if dip_usd >= (req_dip * 2.5) else ("STAGE_2" if dip_usd >= (req_dip * 1.6) else "STAGE_1")
            if not self.micro_tb_active:
                self.micro_tb_active = True
                self.micro_tb_lowest = self.live_price
            else:
                if self.live_price < self.micro_tb_lowest:
                    self.micro_tb_lowest = self.live_price
                whale_caution = bool(self.whale_dump_alert or getattr(self, "whale_fast_ratio", 50.0) <= 34.0)
                req_bounce_pct = 0.0018 if whale_caution else 0.0005
                if self.live_price >= (self.micro_tb_lowest * (1.0 + req_bounce_pct)):
                    is_opp = dip_usd >= (req_dip * 2.0)
                    b_trig = max(round(self.live_price * 1.0035, 2), round(ref_p - req_dip, 2)) if is_opp else 0.0
                    self.micro_tb_active = False
                    self.micro_tb_stage = "IDLE"
                    self.micro_tb_lowest = 0.0
                    self.execute_micro_buy(is_dip_opp=is_opp, bounce_trigger=b_trig)
        else:
            self.micro_tb_active = False
            self.micro_tb_stage = "IDLE"

    def execute_killer2_buy(self, is_dip_opp=False, bounce_trigger=0.0):
        min_ord = self.get_min_order_size()
        if self.is_paused or self.usdt_balance < min_ord or self.live_price <= 0:
            return
        if self.active_round in [9, 10]:
            return
        self.sync_phase_and_round()
        k_round = self.active_round
        cfg = self.get_tier_config(bot_id="killer2")
        if self.total_user_capital < 48.0:
            return
        max_allowed_slots = cfg["slots"]
        k2_open = len(self.killer2_positions)
        if k2_open >= max_allowed_slots:
            return
        if k2_open > 0 and len([p for p in self.killer2_positions if p.get("round") == k_round]) >= max_allowed_slots:
            return
        total_pool_budget = max(min_ord, cfg["bot_fund"])
        target_size = max(min_ord, cfg["size"])
        if self.usdt_balance < target_size:
            if k2_open == 0 and self.usdt_balance >= min_ord:
                target_size = round(self.usdt_balance, 2)
            else:
                return
        borrowed_donor = 0
        is_macro_hold = False
        allowed, borrowed_donor = self.allocate_round_budget(self.killer2_round_spent, self.killer2_round_borrowed, k_round, target_size, max(target_size, total_pool_budget))
        if not allowed:
            if k2_open == 0:
                self.killer2_round_spent[k_round] = round(self.killer2_round_spent.get(k_round, 0.0) + target_size, 2)
                borrowed_donor = 0
            else:
                return

        invest_target = target_size

        fee = invest_target * self.taker_fee_pct
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (invest_target * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(True, invest_target, max(0.0, fee - (invest_target * self.dex_actual_fee_pct))))
        net_invest = invest_target - fee
        sol_amt = net_invest / self.live_price
        self.usdt_balance = round(self.usdt_balance - invest_target, 2)
        self.killer2_round_trades_done[k_round] = self.killer2_round_trades_done.get(k_round, 0) + 1
        pos_id = "K2_" + str(uuid.uuid4())[:6]

        if borrowed_donor > 0:
            lbl_text = f"QUANTUM PULSE R{k_round} (LOAN R{borrowed_donor} #{self.killer2_round_trades_done[k_round]})"
        else:
            lbl_text = f"QUANTUM PULSE R{k_round} (#{self.killer2_round_trades_done[k_round]})"

        pos = {
            "id": pos_id,
            "round": k_round,
            "subTrade": self.killer2_round_trades_done[k_round],
            "label": lbl_text,
            "entryPrice": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "invested": round(invest_target, 2),
            "isMacro": is_macro_hold,
            "borrowedFrom": borrowed_donor,
            "isDipOpportunity": is_dip_opp,
            "bounceTriggerPrice": round(bounce_trigger, 2) if is_dip_opp else 0.0,
            "ts_high": round(self.live_price, 2),
            "ts_low": 0.0,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.killer2_positions.append(pos)
        self.trigger_copy_buy("QUANTUM_PULSE", self.live_price)
        self.killer2_last_ref_price = self.live_price
        self.killer2_tb_active = False
        self.killer2_tb_lowest = 0.0
        self.sync_portfolio_totals()
        t_record = {
            "orderId": pos_id + "_B",
            "side": "BUY",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": 0.0,
            "round": k_round,
            "execType": "KILLER2_SCALP_ENTRY",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, t_record)
        self.trades_history = self.trades_history[:2000]
        self.killer2_trades_history.insert(0, t_record)
        self.killer2_trades_history = self.killer2_trades_history[:200]
        self.scalp_trades_history.insert(0, t_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_buy(pos, t_record))

    def execute_killer2_sell(self, pos, force=False):
        pos_id = pos["id"]
        sol_amt = pos["solAmount"]
        invested = pos["invested"]
        gross_val = sol_amt * self.live_price
        fee = gross_val * self.taker_fee_pct
        net_return = gross_val - fee
        gross_profit = net_return - invested
        if not force and gross_profit < max(0.001, round(invested * 0.0002, 4)):
            return
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (gross_val * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(False, sol_amt, max(0.0, fee - (gross_val * self.dex_actual_fee_pct))))
        profit = self.apply_profit_split(gross_profit)
        user_return = invested + profit

        k_round = pos.get("round", 1)
        borrowed_donor = pos.get("borrowedFrom", 0)

        if borrowed_donor > 0:
            self.killer2_round_spent[borrowed_donor] = max(0.0, round(self.killer2_round_spent.get(borrowed_donor, 0.0) - invested, 2))
            self.killer2_round_borrowed[k_round] = max(0.0, round(self.killer2_round_borrowed.get(k_round, 0.0) - invested, 2))
        else:
            self.killer2_round_spent[k_round] = max(0.0, round(self.killer2_round_spent.get(k_round, 0.0) - invested, 2))

        if k_round == 8 and borrowed_donor > 0:
            self.killer2_macro_profit_vault = round(self.killer2_macro_profit_vault + profit, 4)

        self.usdt_balance = round(self.usdt_balance + user_return, 2)
        self.realized_pnl = round(self.realized_pnl + profit, 4)
        self.killer2_realized_pnl = round(self.killer2_realized_pnl + profit, 4)
        self.killer2_total_trades += 1

        if self.killer2_round_trades_done.get(k_round, 0) > 0:
            self.killer2_round_trades_done[k_round] -= 1
        self.killer2_positions = [p for p in self.killer2_positions if p["id"] != pos_id]
        self.killer2_last_ref_price = self.live_price
        self.sync_portfolio_totals()
        k2_pct = (profit / invested) * 100.0 if invested > 0 else 0.0
        self.distribute_copy_profit("QUANTUM_PULSE", k2_pct, self.live_price)
        trade_record = {
            "orderId": pos_id + "_S",
            "side": "SELL",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": round(profit, 4),
            "realizedPnl": round(profit, 4),
            "round": k_round,
            "execType": "KILLER2_SCALP_EXIT",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, trade_record)
        self.trades_history = self.trades_history[:2000]
        self.killer2_trades_history.insert(0, trade_record)
        self.killer2_trades_history = self.killer2_trades_history[:200]
        self.scalp_trades_history.insert(0, trade_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_sell_individual(pos_id, {
            "order_id": pos_id + "_S",
            "side": "SELL",
            "price": round(self.live_price, 2),
            "sol_amount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": round(profit, 4),
            "round": k_round,
            "exec_type": "KILLER2_SCALP_EXIT"
        }))

    def run_killer2_scalper_tick(self):
        if self.is_paused or self.total_user_capital < 48.0 or self.live_price <= 0:
            return
        min_ord = self.get_min_order_size()
        cfg = self.get_tier_config(bot_id="killer2")

        for pos in list(self.killer2_positions):
            entry_p = float(pos["entryPrice"])
            current_p = float(self.live_price)
            if current_p > entry_p:
                if "ts_high" not in pos or current_p > float(pos.get("ts_high", entry_p)):
                    pos["ts_high"] = round(current_p, 2)
                peak = float(pos["ts_high"])
                gain_pct = (peak - entry_p) / entry_p
                t_mult = getattr(self, "quant_trail_mult", 1.0)
                opp_lvl = float(pos.get("bounceTriggerPrice", 0.0))
                if pos.get("isDipOpportunity") and opp_lvl > 0 and peak >= opp_lvl:
                    stop_lvl = max(round(opp_lvl - 0.05, 2), round(peak * (1.0 - 0.0012 * t_mult), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_killer2_sell(pos)
                    continue
                pb_pct = (0.0024 if gain_pct >= 0.0150 else (0.0017 if gain_pct >= 0.0090 else (0.0010 if gain_pct >= 0.0050 else 0.0))) * t_mult
                if pb_pct > 0.0:
                    stop_lvl = max(round(entry_p * 1.0035, 2), round(peak * (1.0 - pb_pct), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_killer2_sell(pos)

        if self.usdt_balance < min_ord or len(self.killer2_positions) >= cfg["slots"]:
            self.killer2_tb_active = False
            self.killer2_tb_stage = "IDLE"
            return

        if len(self.killer2_positions) == 0:
            self.killer2_tb_active = False
            self.killer2_tb_stage = "IDLE"
            self.killer2_tb_lowest = 0.0
            if not self.whale_dump_alert:
                self.execute_killer2_buy()
            return
        ref_p = min(float(p["entryPrice"]) for p in self.killer2_positions)
        self.killer2_last_ref_price = ref_p
        base_dip = 0.50
        dip_mult = 0.85 if (getattr(self, "quant_rsi", 50.0) <= 32.0 or getattr(self, "orderbook_bid_ratio", 50.0) >= 65.0) else (1.10 if getattr(self, "quant_rsi", 50.0) >= 72.0 else 1.0)
        req_dip = round(base_dip * dip_mult, 3)
        dip_usd = round((ref_p - min(self.live_price, self.killer2_tb_lowest)) if (self.killer2_tb_active and self.killer2_tb_lowest > 0 and self.live_price < ref_p) else (ref_p - self.live_price), 4)
        if dip_usd >= req_dip or (self.killer2_tb_active and self.live_price <= (ref_p - (base_dip * 0.35))):
            self.killer2_tb_stage = "STAGE_3" if dip_usd >= (req_dip * 2.5) else ("STAGE_2" if dip_usd >= (req_dip * 1.6) else "STAGE_1")
            if not self.killer2_tb_active:
                self.killer2_tb_active = True
                self.killer2_tb_lowest = self.live_price
            else:
                if self.live_price < self.killer2_tb_lowest:
                    self.killer2_tb_lowest = self.live_price
                whale_caution = bool(self.whale_dump_alert or getattr(self, "whale_fast_ratio", 50.0) <= 34.0)
                req_bounce_pct = 0.0019 if whale_caution else 0.0006
                if self.live_price >= (self.killer2_tb_lowest * (1.0 + req_bounce_pct)):
                    is_opp = dip_usd >= (req_dip * 2.0)
                    b_trig = max(round(self.live_price * 1.0038, 2), round(ref_p - req_dip, 2)) if is_opp else 0.0
                    self.killer2_tb_active = False
                    self.killer2_tb_stage = "IDLE"
                    self.killer2_tb_lowest = 0.0
                    self.execute_killer2_buy(is_dip_opp=is_opp, bounce_trigger=b_trig)
        else:
            self.killer2_tb_active = False
            self.killer2_tb_stage = "IDLE"

    def execute_killer3_buy(self, is_dip_opp=False, bounce_trigger=0.0):
        min_ord = self.get_min_order_size()
        if self.is_paused or self.usdt_balance < min_ord or self.live_price <= 0:
            return
        if self.active_round in [9, 10]:
            return
        self.sync_phase_and_round()
        k_round = self.active_round
        cfg = self.get_tier_config(bot_id="killer3")
        if self.total_user_capital < 80.0:
            return
        max_allowed_slots = cfg["slots"]
        k3_open = len(self.killer3_positions)
        if k3_open >= max_allowed_slots:
            return
        if k3_open > 0 and len([p for p in self.killer3_positions if p.get("round") == k_round]) >= max_allowed_slots:
            return
        total_pool_budget = max(min_ord, cfg["bot_fund"])
        target_size = max(min_ord, cfg["size"])
        if self.usdt_balance < target_size:
            if k3_open == 0 and self.usdt_balance >= min_ord:
                target_size = round(self.usdt_balance, 2)
            else:
                return
        borrowed_donor = 0
        is_macro_hold = False
        allowed, borrowed_donor = self.allocate_round_budget(self.killer3_round_spent, self.killer3_round_borrowed, k_round, target_size, max(target_size, total_pool_budget))
        if not allowed:
            if k3_open == 0:
                self.killer3_round_spent[k_round] = round(self.killer3_round_spent.get(k_round, 0.0) + target_size, 2)
                borrowed_donor = 0
            else:
                return

        invest_target = target_size

        fee = invest_target * self.taker_fee_pct
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (invest_target * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(True, invest_target, max(0.0, fee - (invest_target * self.dex_actual_fee_pct))))
        net_invest = invest_target - fee
        sol_amt = net_invest / self.live_price
        self.usdt_balance = round(self.usdt_balance - invest_target, 2)
        self.killer3_round_trades_done[k_round] = self.killer3_round_trades_done.get(k_round, 0) + 1
        pos_id = "K3_" + str(uuid.uuid4())[:6]

        if borrowed_donor > 0:
            lbl_text = f"TITAN ABYSS R{k_round} (LOAN R{borrowed_donor} #{self.killer3_round_trades_done[k_round]})"
        else:
            lbl_text = f"TITAN ABYSS R{k_round} (#{self.killer3_round_trades_done[k_round]})"

        pos = {
            "id": pos_id,
            "round": k_round,
            "subTrade": self.killer3_round_trades_done[k_round],
            "label": lbl_text,
            "entryPrice": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "invested": round(invest_target, 2),
            "isMacro": is_macro_hold,
            "borrowedFrom": borrowed_donor,
            "isDipOpportunity": is_dip_opp,
            "bounceTriggerPrice": round(bounce_trigger, 2) if is_dip_opp else 0.0,
            "ts_high": round(self.live_price, 2),
            "ts_low": 0.0,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.killer3_positions.append(pos)
        self.trigger_copy_buy("TITAN_ABYSS", self.live_price)
        self.killer3_last_ref_price = self.live_price
        self.killer3_tb_active = False
        self.killer3_tb_lowest = 0.0
        self.sync_portfolio_totals()
        t_record = {
            "orderId": pos_id + "_B",
            "side": "BUY",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": 0.0,
            "round": k_round,
            "execType": "KILLER3_SCALP_ENTRY",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, t_record)
        self.trades_history = self.trades_history[:2000]
        self.killer3_trades_history.insert(0, t_record)
        self.killer3_trades_history = self.killer3_trades_history[:200]
        self.scalp_trades_history.insert(0, t_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_buy(pos, t_record))

    def execute_killer3_sell(self, pos, force=False):
        pos_id = pos["id"]
        sol_amt = pos["solAmount"]
        invested = pos["invested"]
        gross_val = sol_amt * self.live_price
        fee = gross_val * self.taker_fee_pct
        net_return = gross_val - fee
        gross_profit = net_return - invested
        if not force and gross_profit < max(0.001, round(invested * 0.0002, 4)):
            return
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (gross_val * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(False, sol_amt, max(0.0, fee - (gross_val * self.dex_actual_fee_pct))))
        profit = self.apply_profit_split(gross_profit)
        user_return = invested + profit

        k_round = pos.get("round", 1)
        borrowed_donor = pos.get("borrowedFrom", 0)

        if borrowed_donor > 0:
            self.killer3_round_spent[borrowed_donor] = max(0.0, round(self.killer3_round_spent.get(borrowed_donor, 0.0) - invested, 2))
            self.killer3_round_borrowed[k_round] = max(0.0, round(self.killer3_round_borrowed.get(k_round, 0.0) - invested, 2))
        else:
            self.killer3_round_spent[k_round] = max(0.0, round(self.killer3_round_spent.get(k_round, 0.0) - invested, 2))

        if k_round == 8 and borrowed_donor > 0:
            self.killer3_macro_profit_vault = round(self.killer3_macro_profit_vault + profit, 4)

        self.usdt_balance = round(self.usdt_balance + user_return, 2)
        self.realized_pnl = round(self.realized_pnl + profit, 4)
        self.killer3_realized_pnl = round(self.killer3_realized_pnl + profit, 4)
        self.killer3_total_trades += 1

        if self.killer3_round_trades_done.get(k_round, 0) > 0:
            self.killer3_round_trades_done[k_round] -= 1
        self.killer3_positions = [p for p in self.killer3_positions if p["id"] != pos_id]
        self.killer3_last_ref_price = self.live_price
        self.sync_portfolio_totals()
        k3_pct = (profit / invested) * 100.0 if invested > 0 else 0.0
        self.distribute_copy_profit("TITAN_ABYSS", k3_pct, self.live_price)
        trade_record = {
            "orderId": pos_id + "_S",
            "side": "SELL",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": round(profit, 4),
            "realizedPnl": round(profit, 4),
            "round": k_round,
            "execType": "KILLER3_SCALP_EXIT",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, trade_record)
        self.trades_history = self.trades_history[:2000]
        self.killer3_trades_history.insert(0, trade_record)
        self.killer3_trades_history = self.killer3_trades_history[:200]
        self.scalp_trades_history.insert(0, trade_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_sell_individual(pos_id, {
            "order_id": pos_id + "_S",
            "side": "SELL",
            "price": round(self.live_price, 2),
            "sol_amount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": round(profit, 4),
            "round": k_round,
            "exec_type": "KILLER3_SCALP_EXIT"
        }))

    def run_killer3_scalper_tick(self):
        if self.is_paused or self.total_user_capital < 80.0 or self.live_price <= 0:
            return
        min_ord = self.get_min_order_size()
        cfg = self.get_tier_config(bot_id="killer3")

        for pos in list(self.killer3_positions):
            entry_p = float(pos["entryPrice"])
            current_p = float(self.live_price)
            if current_p > entry_p:
                if "ts_high" not in pos or current_p > float(pos.get("ts_high", entry_p)):
                    pos["ts_high"] = round(current_p, 2)
                peak = float(pos["ts_high"])
                gain_pct = (peak - entry_p) / entry_p
                t_mult = getattr(self, "quant_trail_mult", 1.0)
                opp_lvl = float(pos.get("bounceTriggerPrice", 0.0))
                if pos.get("isDipOpportunity") and opp_lvl > 0 and peak >= opp_lvl:
                    stop_lvl = max(round(opp_lvl - 0.05, 2), round(peak * (1.0 - 0.0013 * t_mult), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_killer3_sell(pos)
                    continue
                pb_pct = (0.0028 if gain_pct >= 0.0170 else (0.0019 if gain_pct >= 0.0100 else (0.0012 if gain_pct >= 0.0055 else 0.0))) * t_mult
                if pb_pct > 0.0:
                    stop_lvl = max(round(entry_p * 1.0038, 2), round(peak * (1.0 - pb_pct), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_killer3_sell(pos)

        if self.usdt_balance < min_ord or len(self.killer3_positions) >= cfg["slots"]:
            self.killer3_tb_active = False
            self.killer3_tb_stage = "IDLE"
            return

        if len(self.killer3_positions) == 0:
            self.killer3_tb_active = False
            self.killer3_tb_stage = "IDLE"
            self.killer3_tb_lowest = 0.0
            if not self.whale_dump_alert:
                self.execute_killer3_buy()
            return
        ref_p = min(float(p["entryPrice"]) for p in self.killer3_positions)
        self.killer3_last_ref_price = ref_p
        base_dip = 0.80
        dip_mult = 0.85 if (getattr(self, "quant_rsi", 50.0) <= 32.0 or getattr(self, "orderbook_bid_ratio", 50.0) >= 65.0) else (1.10 if getattr(self, "quant_rsi", 50.0) >= 72.0 else 1.0)
        req_dip = round(base_dip * dip_mult, 3)
        dip_usd = round((ref_p - min(self.live_price, self.killer3_tb_lowest)) if (self.killer3_tb_active and self.killer3_tb_lowest > 0 and self.live_price < ref_p) else (ref_p - self.live_price), 4)
        if dip_usd >= req_dip or (self.killer3_tb_active and self.live_price <= (ref_p - (base_dip * 0.35))):
            self.killer3_tb_stage = "STAGE_3" if dip_usd >= (req_dip * 2.5) else ("STAGE_2" if dip_usd >= (req_dip * 1.6) else "STAGE_1")
            if not self.killer3_tb_active:
                self.killer3_tb_active = True
                self.killer3_tb_lowest = self.live_price
            else:
                if self.live_price < self.killer3_tb_lowest:
                    self.killer3_tb_lowest = self.live_price
                whale_caution = bool(self.whale_dump_alert or getattr(self, "whale_fast_ratio", 50.0) <= 34.0)
                req_bounce_pct = 0.0020 if whale_caution else 0.0007
                if self.live_price >= (self.killer3_tb_lowest * (1.0 + req_bounce_pct)):
                    is_opp = dip_usd >= (req_dip * 2.0)
                    b_trig = max(round(self.live_price * 1.0042, 2), round(ref_p - req_dip, 2)) if is_opp else 0.0
                    self.killer3_tb_active = False
                    self.killer3_tb_stage = "IDLE"
                    self.killer3_tb_lowest = 0.0
                    self.execute_killer3_buy(is_dip_opp=is_opp, bounce_trigger=b_trig)
        else:
            self.killer3_tb_active = False
            self.killer3_tb_stage = "IDLE"

    def execute_singularity_buy(self, engine_idx=1, is_dip_opp=False, bounce_trigger=0.0):
        min_ord = self.get_min_order_size()
        if self.is_paused or self.total_user_capital < 168.0 or self.usdt_balance < min_ord or self.live_price <= 0:
            return
        if self.active_round in [9, 10]:
            return

        self.sync_phase_and_round()
        cur_rnd = self.active_round
        cfg = self.get_tier_config(bot_id="singularity")
        allowed_slots = cfg["slots"]

        sng_open = len(self.singularity_positions)
        sng_in_rnd = len([p for p in self.singularity_positions if p.get("round") == cur_rnd])
        if sng_open >= allowed_slots or (sng_open > 0 and sng_in_rnd >= allowed_slots):
            return

        total_pool_budget = max(min_ord, cfg["bot_fund"])
        target_size = max(min_ord, cfg["size"])
        if self.usdt_balance < target_size:
            if sng_open == 0 and self.usdt_balance >= min_ord:
                target_size = round(self.usdt_balance, 2)
            else:
                return
        borrowed_donor_round = 0
        is_macro_vault_hold = False
        allowed, borrowed_donor_round = self.allocate_round_budget(self.singularity_round_spent, self.singularity_round_borrowed, cur_rnd, target_size, max(target_size, total_pool_budget))
        if not allowed:
            if sng_open == 0:
                self.singularity_round_spent[cur_rnd] = round(self.singularity_round_spent.get(cur_rnd, 0.0) + target_size, 2)
                borrowed_donor_round = 0
            else:
                return

        fee = target_size * self.taker_fee_pct
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (target_size * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(True, target_size, max(0.0, fee - (target_size * self.dex_actual_fee_pct))))
        net_invest = target_size - fee
        sol_amt = net_invest / self.live_price

        self.usdt_balance = round(self.usdt_balance - target_size, 2)
        self.singularity_pool_balance = self.usdt_balance
        self.singularity_round_trades_done[cur_rnd] = self.singularity_round_trades_done.get(cur_rnd, 0) + 1
        trade_num = self.singularity_round_trades_done[cur_rnd]
        pos_id = "SNG_" + str(uuid.uuid4())[:6]

        if borrowed_donor_round > 0:
            pos_label = f"TITAN SINGULARITY R{cur_rnd} (LOAN R{borrowed_donor_round} #{trade_num})"
        else:
            pos_label = f"TITAN SINGULARITY R{cur_rnd} (#{trade_num})"

        pos = {
            "id": pos_id,
            "round": cur_rnd,
            "subTrade": trade_num,
            "label": pos_label,
            "entryPrice": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "invested": round(target_size, 2),
            "isMacro": is_macro_vault_hold,
            "targetPrice": 0.0,
            "borrowedFrom": borrowed_donor_round,
            "isDipOpportunity": is_dip_opp,
            "bounceTriggerPrice": round(bounce_trigger, 2) if is_dip_opp else 0.0,
            "ts_high": round(self.live_price, 2),
            "ts_low": 0.0,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }

        self.singularity_positions.append(pos)
        self.trigger_copy_buy("SINGULARITY", self.live_price)
        self.singularity_last_ref_price = self.live_price
        self.singularity_tb_active = False
        self.singularity_tb_lowest = 0.0
        self.sync_portfolio_totals()

        t_record = {
            "orderId": pos_id + "_B",
            "side": "BUY",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": 0.0,
            "round": cur_rnd,
            "execType": "SINGULARITY_SCALP_ENTRY",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, t_record)
        self.trades_history = self.trades_history[:2000]
        self.singularity_trades_history.insert(0, t_record)
        self.singularity_trades_history = self.singularity_trades_history[:200]
        self.scalp_trades_history.insert(0, t_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_buy(pos, t_record))

    def execute_singularity_sell(self, pos, force=False):
        pos_id = pos["id"]
        sol_amt = float(pos["solAmount"])
        invested = float(pos["invested"])
        r_num = pos.get("round", 1)
        borrowed_donor = pos.get("borrowedFrom", 0)

        gross_val = sol_amt * self.live_price
        fee = gross_val * self.taker_fee_pct
        net_return = gross_val - fee
        gross_profit = round(net_return - invested, 4)
        if not force and gross_profit < max(0.001, round(invested * 0.0002, 4)):
            return
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (gross_val * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(False, sol_amt, max(0.0, fee - (gross_val * self.dex_actual_fee_pct))))
        profit = self.apply_profit_split(gross_profit)
        user_return = invested + profit

        self.usdt_balance = round(self.usdt_balance + user_return, 2)
        self.singularity_pool_balance = self.usdt_balance
        self.realized_pnl = round(self.realized_pnl + profit, 4)
        self.singularity_realized_pnl = round(self.singularity_realized_pnl + profit, 4)
        self.singularity_total_trades += 1

        if self.singularity_round_trades_done.get(r_num, 0) > 0:
            self.singularity_round_trades_done[r_num] -= 1

        if borrowed_donor > 0:
            self.singularity_round_spent[borrowed_donor] = max(0.0, round(self.singularity_round_spent.get(borrowed_donor, 0.0) - invested, 2))
            self.singularity_round_borrowed[r_num] = max(0.0, round(self.singularity_round_borrowed.get(r_num, 0.0) - invested, 2))
        else:
            self.singularity_round_spent[r_num] = max(0.0, round(self.singularity_round_spent.get(r_num, 0.0) - invested, 2))

        if r_num == 8 and borrowed_donor > 0:
            self.singularity_macro_profit_vault = round(self.singularity_macro_profit_vault + profit, 4)

        self.singularity_positions = [p for p in self.singularity_positions if p["id"] != pos_id]
        self.singularity_last_ref_price = self.live_price
        self.sync_portfolio_totals()
        sng_pct = (profit / invested) * 100.0 if invested > 0 else 0.0
        self.distribute_copy_profit("SINGULARITY", sng_pct, self.live_price)

        trade_record = {
            "orderId": pos_id + "_S",
            "side": "SELL",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": round(profit, 4),
            "realizedPnl": round(profit, 4),
            "round": r_num,
            "execType": "SINGULARITY_SCALP_EXIT",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, trade_record)
        self.trades_history = self.trades_history[:2000]
        self.singularity_trades_history.insert(0, trade_record)
        self.singularity_trades_history = self.singularity_trades_history[:200]
        self.scalp_trades_history.insert(0, trade_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_sell_individual(pos_id, trade_record))

    def run_singularity_tick(self):
        if self.is_paused or self.total_user_capital < 168.0 or self.live_price <= 0:
            return
        min_ord = self.get_min_order_size()
        cfg = self.get_tier_config(bot_id="singularity")

        for pos in list(self.singularity_positions):
            entry_p = float(pos["entryPrice"])
            current_p = float(self.live_price)
            if current_p > entry_p:
                if "ts_high" not in pos or current_p > float(pos.get("ts_high", entry_p)):
                    pos["ts_high"] = round(current_p, 2)
                peak = float(pos["ts_high"])
                gain_pct = (peak - entry_p) / entry_p
                t_mult = getattr(self, "quant_trail_mult", 1.0)
                opp_lvl = float(pos.get("bounceTriggerPrice", 0.0))
                if pos.get("isDipOpportunity") and opp_lvl > 0 and peak >= opp_lvl:
                    stop_lvl = max(round(opp_lvl - 0.06, 2), round(peak * (1.0 - 0.0015 * t_mult), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_singularity_sell(pos)
                    continue
                pb_pct = (0.0036 if gain_pct >= 0.0250 else (0.0026 if gain_pct >= 0.0150 else (0.0018 if gain_pct >= 0.0080 else 0.0))) * t_mult
                if pb_pct > 0.0:
                    stop_lvl = max(round(entry_p * 1.0055, 2), round(peak * (1.0 - pb_pct), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_singularity_sell(pos)

        if self.usdt_balance < min_ord or len(self.singularity_positions) >= cfg["slots"]:
            self.singularity_tb_active = False
            self.singularity_tb_stage = "IDLE"
            return

        if len(self.singularity_positions) == 0:
            self.singularity_tb_active = False
            self.singularity_tb_stage = "IDLE"
            self.singularity_tb_lowest = 0.0
            if not self.whale_dump_alert:
                self.execute_singularity_buy()
            return
        ref_p = min(float(p["entryPrice"]) for p in self.singularity_positions)
        self.singularity_last_ref_price = ref_p

        base_dip = 1.00
        dip_mult = 0.85 if (getattr(self, "quant_rsi", 50.0) <= 32.0 or getattr(self, "orderbook_bid_ratio", 50.0) >= 65.0) else (1.10 if getattr(self, "quant_rsi", 50.0) >= 72.0 else 1.0)
        req_dip = round(base_dip * dip_mult, 3)
        dip_usd = round((ref_p - min(self.live_price, self.singularity_tb_lowest)) if (self.singularity_tb_active and self.singularity_tb_lowest > 0 and self.live_price < ref_p) else (ref_p - self.live_price), 4)
        if dip_usd >= req_dip or (self.singularity_tb_active and self.live_price <= (ref_p - (base_dip * 0.35))):
            self.singularity_tb_stage = "STAGE_3" if dip_usd >= (req_dip * 2.5) else ("STAGE_2" if dip_usd >= (req_dip * 1.6) else "STAGE_1")
            if not self.singularity_tb_active:
                self.singularity_tb_active = True
                self.singularity_tb_lowest = self.live_price
            else:
                if self.live_price < self.singularity_tb_lowest:
                    self.singularity_tb_lowest = self.live_price
                whale_caution = bool(self.whale_dump_alert or getattr(self, "whale_fast_ratio", 50.0) <= 34.0)
                req_bounce_pct = 0.0022 if whale_caution else 0.0010
                if self.live_price >= (self.singularity_tb_lowest * (1.0 + req_bounce_pct)):
                    is_opp = dip_usd >= (req_dip * 2.0)
                    b_trig = max(round(self.live_price * 1.0055, 2), round(ref_p - req_dip, 2)) if is_opp else 0.0
                    self.singularity_tb_active = False
                    self.singularity_tb_stage = "IDLE"
                    self.singularity_tb_lowest = 0.0
                    self.execute_singularity_buy(is_dip_opp=is_opp, bounce_trigger=b_trig)
        else:
            self.singularity_tb_active = False
            self.singularity_tb_stage = "IDLE"

    def _get_vip_spec(self, k_id):
        for b in self.bot_slot_specs[6:]:
            if b["id"] == k_id:
                return b
        return None

    def execute_vip_bot_buy(self, k_id, is_dip_opp=False, bounce_trigger=0.0):
        spec = self._get_vip_spec(k_id)
        if not spec:
            return
        min_ord = self.get_min_order_size()
        if self.is_paused or self.total_user_capital < spec["min_fund"] or self.usdt_balance < min_ord or self.live_price <= 0:
            return
        if self.active_round in [9, 10]:
            return
        self.sync_phase_and_round()
        cur_rnd = self.active_round
        cfg = self.get_tier_config(bot_id=k_id)
        allowed_slots = cfg["slots"]
        pos_list = self.vip_bot_positions[k_id]
        v_open = len(pos_list)
        v_in_rnd = len([p for p in pos_list if p.get("round") == cur_rnd])
        if v_open >= allowed_slots or (v_open > 0 and v_in_rnd >= allowed_slots):
            return
        total_pool_budget = max(cfg["bot_fund"], round(cfg["size"] * allowed_slots, 2))
        target_size = max(min_ord, cfg["size"])
        if self.usdt_balance < target_size:
            if v_open == 0 and self.usdt_balance >= min_ord:
                target_size = round(self.usdt_balance, 2)
            else:
                return
        allowed, borrowed_donor = self.allocate_round_budget(self.vip_bot_round_spent[k_id], self.vip_bot_round_borrowed[k_id], cur_rnd, target_size, max(target_size, total_pool_budget))
        if not allowed:
            if v_open == 0:
                self.vip_bot_round_spent[k_id][cur_rnd] = round(self.vip_bot_round_spent[k_id].get(cur_rnd, 0.0) + target_size, 2)
                borrowed_donor = 0
            else:
                return
        fee = target_size * self.taker_fee_pct
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (target_size * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(True, target_size, max(0.0, fee - (target_size * self.dex_actual_fee_pct))))
        net_invest = target_size - fee
        sol_amt = net_invest / self.live_price
        self.usdt_balance = round(self.usdt_balance - target_size, 2)
        self.vip_bot_round_trades_done[k_id][cur_rnd] = self.vip_bot_round_trades_done[k_id].get(cur_rnd, 0) + 1
        trade_num = self.vip_bot_round_trades_done[k_id][cur_rnd]
        pos_id = spec["prefix"] + str(uuid.uuid4())[:6]
        if borrowed_donor > 0:
            lbl_text = f"{spec['name']} R{cur_rnd} (LOAN R{borrowed_donor} #{trade_num})"
        else:
            lbl_text = f"{spec['name']} R{cur_rnd} (#{trade_num})"
        pos = {
            "id": pos_id,
            "round": cur_rnd,
            "subTrade": trade_num,
            "label": lbl_text,
            "entryPrice": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "invested": round(target_size, 2),
            "isMacro": False,
            "borrowedFrom": borrowed_donor,
            "isDipOpportunity": is_dip_opp,
            "bounceTriggerPrice": round(bounce_trigger, 2) if is_dip_opp else 0.0,
            "ts_high": round(self.live_price, 2),
            "ts_low": 0.0,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.vip_bot_positions[k_id].append(pos)
        vip_copy_map = {"k7": "SOVEREIGN_ALPHA", "k8": "OBSIDIAN_ORACLE", "k9": "IMPERIAL_NEXUS", "k10": "APEX_PHOENIX", "k11": "COSMIC_VANGUARD", "k12": "OMEGA_CROWN"}
        if k_id in vip_copy_map:
            self.trigger_copy_buy(vip_copy_map[k_id], self.live_price)
        self.vip_bot_last_ref_price[k_id] = self.live_price
        self.vip_bot_tb_active[k_id] = False
        self.vip_bot_tb_lowest[k_id] = 0.0
        self.vip_bot_tb_stage[k_id] = "IDLE"
        self.sync_portfolio_totals()

        t_record = {
            "orderId": pos_id + "_B",
            "side": "BUY",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": 0.0,
            "round": cur_rnd,
            "execType": f"{spec['prefix']}VIP_ENTRY",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, t_record)
        self.trades_history = self.trades_history[:2000]
        self.vip_bot_trades_history[k_id].insert(0, t_record)
        self.vip_bot_trades_history[k_id] = self.vip_bot_trades_history[k_id][:200]
        self.scalp_trades_history.insert(0, t_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_buy(pos, t_record))

    def execute_vip_bot_sell(self, k_id, pos, force=False):
        spec = self._get_vip_spec(k_id)
        if not spec:
            return
        pos_id = pos["id"]
        sol_amt = float(pos["solAmount"])
        invested = float(pos["invested"])
        r_num = pos.get("round", 1)
        borrowed_donor = pos.get("borrowedFrom", 0)

        gross_val = sol_amt * self.live_price
        fee = gross_val * self.taker_fee_pct
        net_return = gross_val - fee
        gross_profit = round(net_return - invested, 4)
        if not force and gross_profit < max(0.001, round(invested * 0.0002, 4)):
            return
        self.owner_fee_pool = round(self.owner_fee_pool + max(0.0, fee - (gross_val * self.dex_actual_fee_pct)), 6)
        asyncio.create_task(self.dispatch_dex_swap(False, sol_amt, max(0.0, fee - (gross_val * self.dex_actual_fee_pct))))
        profit = self.apply_profit_split(gross_profit)
        user_return = invested + profit

        self.usdt_balance = round(self.usdt_balance + user_return, 2)
        self.realized_pnl = round(self.realized_pnl + profit, 4)
        self.vip_bot_realized_pnl[k_id] = round(self.vip_bot_realized_pnl.get(k_id, 0.0) + profit, 4)
        self.vip_bot_total_trades[k_id] = self.vip_bot_total_trades.get(k_id, 0) + 1

        if self.vip_bot_round_trades_done[k_id].get(r_num, 0) > 0:
            self.vip_bot_round_trades_done[k_id][r_num] -= 1

        if borrowed_donor > 0:
            self.vip_bot_round_spent[k_id][borrowed_donor] = max(0.0, round(self.vip_bot_round_spent[k_id].get(borrowed_donor, 0.0) - invested, 2))
            self.vip_bot_round_borrowed[k_id][r_num] = max(0.0, round(self.vip_bot_round_borrowed[k_id].get(r_num, 0.0) - invested, 2))
        else:
            self.vip_bot_round_spent[k_id][r_num] = max(0.0, round(self.vip_bot_round_spent[k_id].get(r_num, 0.0) - invested, 2))

        self.vip_bot_positions[k_id] = [p for p in self.vip_bot_positions[k_id] if p["id"] != pos_id]
        vip_copy_map = {"k7": "SOVEREIGN_ALPHA", "k8": "OBSIDIAN_ORACLE", "k9": "IMPERIAL_NEXUS", "k10": "APEX_PHOENIX", "k11": "COSMIC_VANGUARD", "k12": "OMEGA_CROWN"}
        k_pct = (profit / invested * 100.0) if invested > 0 else 0.0
        if k_id in vip_copy_map:
            self.distribute_copy_profit(vip_copy_map[k_id], k_pct, self.live_price)
        self.vip_bot_last_ref_price[k_id] = self.live_price
        self.sync_portfolio_totals()

        trade_record = {
            "orderId": pos_id + "_S",
            "side": "SELL",
            "price": round(self.live_price, 2),
            "solAmount": round(sol_amt, 4),
            "fee": round(fee, 4),
            "profit": round(profit, 4),
            "realizedPnl": round(profit, 4),
            "round": r_num,
            "execType": f"{spec['prefix']}VIP_EXIT",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        self.trades_history.insert(0, trade_record)
        self.trades_history = self.trades_history[:2000]
        self.vip_bot_trades_history[k_id].insert(0, trade_record)
        self.vip_bot_trades_history[k_id] = self.vip_bot_trades_history[k_id][:200]
        self.scalp_trades_history.insert(0, trade_record)
        self.scalp_trades_history = self.scalp_trades_history[:200]
        asyncio.create_task(self.db_save_sell_individual(pos_id, trade_record))

    def run_vip_bot_tick(self, k_id):
        spec = self._get_vip_spec(k_id)
        if not spec or self.is_paused or self.total_user_capital < spec["min_fund"] or self.live_price <= 0:
            return
        min_ord = self.get_min_order_size()
        cfg = self.get_tier_config(bot_id=k_id)
        pos_list = self.vip_bot_positions.get(k_id, [])

        for pos in list(pos_list):
            entry_p = float(pos["entryPrice"])
            current_p = float(self.live_price)
            if current_p > entry_p:
                if "ts_high" not in pos or current_p > float(pos.get("ts_high", entry_p)):
                    pos["ts_high"] = round(current_p, 2)
                peak = float(pos["ts_high"])
                gain_pct = (peak - entry_p) / entry_p
                t_mult = getattr(self, "quant_trail_mult", 1.0)
                opp_lvl = float(pos.get("bounceTriggerPrice", 0.0))
                if pos.get("isDipOpportunity") and opp_lvl > 0 and peak >= opp_lvl:
                    stop_lvl = max(round(opp_lvl - 0.06, 2), round(peak * (1.0 - 0.0018 * t_mult), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_vip_bot_sell(k_id, pos)
                    continue
                pb_pct = (0.0040 if gain_pct >= 0.0280 else (0.0028 if gain_pct >= 0.0180 else (0.0020 if gain_pct >= 0.0095 else 0.0))) * t_mult
                if pb_pct > 0.0:
                    stop_lvl = max(round(entry_p * 1.0065, 2), round(peak * (1.0 - pb_pct), 2))
                    pos["ts_low"] = max(float(pos.get("ts_low", 0.0)), stop_lvl)
                    if current_p <= pos["ts_low"]:
                        self.execute_vip_bot_sell(k_id, pos)

        pos_list = self.vip_bot_positions.get(k_id, [])
        if self.usdt_balance < min_ord or len(pos_list) >= cfg["slots"]:
            self.vip_bot_tb_active[k_id] = False
            self.vip_bot_tb_stage[k_id] = "IDLE"
            return

        if len(pos_list) == 0:
            self.vip_bot_tb_active[k_id] = False
            self.vip_bot_tb_stage[k_id] = "IDLE"
            self.vip_bot_tb_lowest[k_id] = 0.0
            if not self.whale_dump_alert:
                self.execute_vip_bot_buy(k_id)
            return
        ref_p = min(float(p["entryPrice"]) for p in pos_list)
        self.vip_bot_last_ref_price[k_id] = ref_p

        base_dip = float(spec["dip"])
        dip_mult = 0.85 if (getattr(self, "quant_rsi", 50.0) <= 32.0 or getattr(self, "orderbook_bid_ratio", 50.0) >= 65.0) else (1.10 if getattr(self, "quant_rsi", 50.0) >= 72.0 else 1.0)
        req_dip = round(base_dip * dip_mult, 3)
        dip_usd = round((ref_p - min(self.live_price, self.vip_bot_tb_lowest.get(k_id, self.live_price))) if (self.vip_bot_tb_active.get(k_id, False) and self.vip_bot_tb_lowest.get(k_id, 0.0) > 0 and self.live_price < ref_p) else (ref_p - self.live_price), 4)
        if dip_usd >= req_dip or (self.vip_bot_tb_active.get(k_id, False) and self.live_price <= (ref_p - (base_dip * 0.35))):
            self.vip_bot_tb_stage[k_id] = "STAGE_3" if dip_usd >= (req_dip * 2.5) else ("STAGE_2" if dip_usd >= (req_dip * 1.6) else "STAGE_1")
            if not self.vip_bot_tb_active.get(k_id, False):
                self.vip_bot_tb_active[k_id] = True
                self.vip_bot_tb_lowest[k_id] = self.live_price
            else:
                if self.live_price < self.vip_bot_tb_lowest.get(k_id, self.live_price):
                    self.vip_bot_tb_lowest[k_id] = self.live_price
                whale_caution = bool(self.whale_dump_alert or getattr(self, "whale_fast_ratio", 50.0) <= 34.0)
                req_bounce_pct = 0.0022 if whale_caution else 0.0010
                if self.live_price >= (self.vip_bot_tb_lowest[k_id] * (1.0 + req_bounce_pct)):
                    is_opp = dip_usd >= (req_dip * 2.0)
                    b_trig = max(round(self.live_price * 1.0065, 2), round(ref_p - req_dip, 2)) if is_opp else 0.0
                    self.vip_bot_tb_active[k_id] = False
                    self.vip_bot_tb_stage[k_id] = "IDLE"
                    self.vip_bot_tb_lowest[k_id] = 0.0
                    self.execute_vip_bot_buy(k_id, is_dip_opp=is_opp, bounce_trigger=b_trig)
        else:
            self.vip_bot_tb_active[k_id] = False
            self.vip_bot_tb_stage[k_id] = "IDLE"

    def _ensure_special_wallet_allowance_sync(self, wallet_addr: str, priv_key: str, token_addr: str):
        if not w3_deploy or not Web3.is_address(wallet_addr) or not Web3.is_address(self.shine_vault_address) or not Web3.is_address(token_addr):
            return False
        try:
            w_cs = Web3.to_checksum_address(wallet_addr)
            v_cs = Web3.to_checksum_address(self.shine_vault_address)
            t_cs = Web3.to_checksum_address(token_addr)
            abi = [
                {"inputs": [{"internalType": "address", "name": "o", "type": "address"}, {"internalType": "address", "name": "s", "type": "address"}], "name": "allowance", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
                {"inputs": [{"internalType": "address", "name": "s", "type": "address"}, {"internalType": "uint256", "name": "a", "type": "uint256"}], "name": "approve", "outputs": [{"internalType": "bool", "name": "", "type": "bool"}], "stateMutability": "nonpayable", "type": "function"}
            ]
            tc = w3_deploy.eth.contract(address=t_cs, abi=abi)
            cur_allow = int(tc.functions.allowance(w_cs, v_cs).call())
            if cur_allow >= 10**21:
                return True
            if not priv_key:
                return False
            acct = w3_deploy.eth.account.from_key(priv_key)
            if acct.address.lower() != w_cs.lower():
                return False
            min_gwei = "0.1" if IS_MAINNET else "1"
            with tx_nonce_lock:
                rpc_nonce = w3_deploy.eth.get_transaction_count(acct.address, "pending")
                nonce = max(rpc_nonce, tx_nonce_cursor.get(acct.address.lower(), rpc_nonce))
                gas_price = max(w3_deploy.eth.gas_price, w3_deploy.to_wei(min_gwei, "gwei"))
                tx = tc.functions.approve(v_cs, (2**256) - 1).build_transaction({
                    "from": acct.address,
                    "nonce": nonce,
                    "gas": 90000,
                    "gasPrice": gas_price,
                    "chainId": w3_deploy.eth.chain_id
                })
                signed = w3_deploy.eth.account.sign_transaction(tx, private_key=priv_key)
                raw_tx = getattr(signed, "raw_transaction", getattr(signed, "rawTransaction", None))
                sent_hash = w3_deploy.eth.send_raw_transaction(raw_tx)
                tx_nonce_cursor[acct.address.lower()] = nonce + 1
            receipt = w3_deploy.eth.wait_for_transaction_receipt(sent_hash, timeout=90)
            return int(getattr(receipt, "status", 0)) == 1
        except Exception:
            return False

    def sync_special_wallet_balances_sync(self):
        self.last_special_wallet_sync_ts = time.time()
        try:
            if Web3.is_address(self.airdrop_wallet_address):
                air_bal = float(self.fetch_wallet_usdt_balance(self.airdrop_wallet_address) or 0.0)
                self.airdrop_wallet_usdt = round(max(0.0, air_bal), 2)
        except Exception:
            pass
        try:
            if Web3.is_address(self.charity_wallet_address):
                chr_bal = float(self.fetch_wallet_usdt_balance(self.charity_wallet_address) or 0.0)
                self.charity_wallet_usdt = round(max(0.0, chr_bal), 2)
        except Exception:
            pass
        if w3_deploy and BOT_EXECUTOR_KEY and Web3.is_address(self.shine_vault_address):
            air_key = os.environ.get("AIRDROP_WALLET_KEY", "").strip()
            chr_key = os.environ.get("CHARITY_WALLET_KEY", "").strip()
            tmap = self.get_manual_token_map()
            sol_tok = tmap.get("SOL") or self.bsc_target_token
            self.airdrop_wallet_authorized = self._ensure_special_wallet_allowance_sync(self.airdrop_wallet_address, air_key, self.bsc_usdt_address)
            if self.airdrop_wallet_authorized and air_key:
                self._ensure_special_wallet_allowance_sync(self.airdrop_wallet_address, air_key, sol_tok)
            self.charity_wallet_authorized = self._ensure_special_wallet_allowance_sync(self.charity_wallet_address, chr_key, self.bsc_usdt_address)
            if self.charity_wallet_authorized and chr_key:
                self._ensure_special_wallet_allowance_sync(self.charity_wallet_address, chr_key, sol_tok)
        else:
            self.airdrop_wallet_authorized = (self.dex_execution_mode != "VAULT_ONCHAIN")
            self.charity_wallet_authorized = (self.dex_execution_mode != "VAULT_ONCHAIN")

    def _get_special_round_slot_plan(self, free_usdt: float, positions: list):
        open_inv = sum(float(p.get("invested", 0.0)) for p in positions)
        total_cap = round(max(0.0, float(free_usdt or 0.0)) + open_inv, 2)
        min_ord = self.get_min_order_size()
        if total_cap < min_ord:
            return 0, 0.0, total_cap
        max_slots = min(8, max(1, int(total_cap // min_ord)))
        slot_size = max(min_ord, round(total_cap / max_slots, 2))
        return max_slots, slot_size, total_cap

    async def _dispatch_special_wallet_buy(self, kind: str, wallet_addr: str, trade_amt: float, max_slots: int, cur_p: float):
        is_air = (kind == "AIRDROP")
        try:
            positions = self.airdrop_positions if is_air else self.charity_positions
            round_num = 9 if is_air else 10
            id_prefix = "AIR9_" if is_air else "CHR10_"
            exec_type = "ROUND9_AIRDROP_ENTRY" if is_air else "ROUND10_CHARITY_ENTRY"
            label_prefix = "R9 AIRDROP" if is_air else "R10 CHARITY"

            tx_hash = ""
            onchain_verified = False
            onchain_tok_qty = 0.0
            if self.dex_execution_mode == "VAULT_ONCHAIN":
                res = await asyncio.to_thread(self._execute_user_manual_vault_swap_sync, wallet_addr, "SOL", True, trade_amt, 0, "USDT")
                if not res or res.get("status") != "CONFIRMED":
                    return
                tx_hash = str(res.get("txHash") or "")
                onchain_verified = True
                onchain_tok_qty = float(res.get("filledOut") or 0.0)
                await asyncio.to_thread(self.sync_special_wallet_balances_sync)
            else:
                if is_air:
                    self.airdrop_wallet_usdt = max(0.0, round(self.airdrop_wallet_usdt - trade_amt, 2))
                else:
                    self.charity_wallet_usdt = max(0.0, round(self.charity_wallet_usdt - trade_amt, 2))

            sol_amt = round(trade_amt / cur_p, 4)
            pos_id = id_prefix + str(uuid.uuid4())[:6]
            slot_idx = len(positions) + 1
            pos = {
                "id": pos_id,
                "round": round_num,
                "subTrade": slot_idx,
                "label": f"{label_prefix} ({slot_idx}/{max_slots})",
                "entryPrice": round(cur_p, 2),
                "solAmount": sol_amt,
                "invested": round(trade_amt, 2),
                "isMacro": False,
                "targetPrice": round(onchain_tok_qty, 8) if onchain_tok_qty > 0 else 0.0,
                "onchainTokenAmount": onchain_tok_qty if onchain_tok_qty > 0 else 0.0,
                "walletAddress": wallet_addr,
                "txHash": tx_hash,
                "onChainVerified": onchain_verified,
                "ts_high": round(cur_p, 2),
                "timestamp": datetime.now(timezone.utc).isoformat()
            }
            positions.append(pos)
            if is_air:
                self.airdrop_last_ref_price = cur_p
            else:
                self.charity_last_ref_price = cur_p
            t_rec = {
                "orderId": pos_id + "_B",
                "side": "BUY",
                "price": round(cur_p, 2),
                "solAmount": sol_amt,
                "fee": 0.0,
                "profit": 0.0,
                "round": round_num,
                "execType": exec_type,
                "txHash": tx_hash,
                "onChainVerified": onchain_verified,
                "timestamp": datetime.now(timezone.utc).isoformat()
            }
            self.trades_history.insert(0, t_rec)
            self.trades_history = self.trades_history[:2000]
            await self.db_save_buy(pos, t_rec)
            await manager.broadcast("")
        except Exception:
            pass
        finally:
            if is_air:
                self.airdrop_trade_inflight = False
            else:
                self.charity_trade_inflight = False

    async def _dispatch_special_wallet_sell(self, kind: str, wallet_addr: str, pos: dict, cur_p: float):
        is_air = (kind == "AIRDROP")
        try:
            positions = self.airdrop_positions if is_air else self.charity_positions
            round_num = 9 if is_air else 10
            exec_type = "ROUND9_AIRDROP_EXIT" if is_air else "ROUND10_CHARITY_EXIT"
            sol_amt = float(pos["solAmount"])
            inv = float(pos["invested"])
            sell_token_amt = float(pos.get("onchainTokenAmount") or pos.get("targetPrice") or 0.0)
            if sell_token_amt <= 0.0:
                sell_token_amt = sol_amt

            tx_hash = ""
            onchain_verified = False
            real_out_usdt = 0.0
            if self.dex_execution_mode == "VAULT_ONCHAIN":
                if float(pos.get("onchainTokenAmount") or pos.get("targetPrice") or 0.0) <= 0.0 and not pos.get("onChainVerified"):
                    return
                res = await asyncio.to_thread(self._execute_user_manual_vault_swap_sync, wallet_addr, "SOL", False, sell_token_amt, 0, "USDT")
                if not res or res.get("status") != "CONFIRMED":
                    return
                tx_hash = str(res.get("txHash") or "")
                onchain_verified = True
                real_out_usdt = float(res.get("filledOut") or 0.0)
                await asyncio.to_thread(self.sync_special_wallet_balances_sync)
            else:
                real_out_usdt = (sol_amt * cur_p) * (1.0 - self.taker_fee_pct)
                if is_air:
                    self.airdrop_wallet_usdt = round(self.airdrop_wallet_usdt + real_out_usdt, 2)
                else:
                    self.charity_wallet_usdt = round(self.charity_wallet_usdt + real_out_usdt, 2)

            profit = round((real_out_usdt if real_out_usdt > 0 else (sol_amt * cur_p)) - inv, 4)
            if pos in positions:
                positions.remove(pos)
            if is_air:
                self.airdrop_last_ref_price = cur_p
            else:
                self.charity_last_ref_price = cur_p
            t_rec = {
                "orderId": pos["id"] + "_S",
                "side": "SELL",
                "price": round(cur_p, 2),
                "solAmount": round(sol_amt, 4),
                "fee": 0.0,
                "profit": profit,
                "realizedPnl": profit,
                "round": round_num,
                "execType": exec_type,
                "txHash": tx_hash,
                "onChainVerified": onchain_verified,
                "timestamp": datetime.now(timezone.utc).isoformat()
            }
            self.trades_history.insert(0, t_rec)
            self.trades_history = self.trades_history[:2000]
            await self.db_save_sell_individual(pos["id"], t_rec)
            await manager.broadcast("")
        except Exception:
            pass
        finally:
            if is_air:
                self.airdrop_trade_inflight = False
            else:
                self.charity_trade_inflight = False

    def run_round9_10_pool_tick(self):
        if self.is_paused or self.live_price <= 0:
            return
        cur_p = float(self.live_price)
        cur_rnd = self.active_round

        # Trailing Profit Exit for open Round 9 (Airdrop Wallet) positions
        if not self.airdrop_trade_inflight:
            for pos in list(self.airdrop_positions):
                ent = float(pos["entryPrice"])
                if cur_p > ent:
                    if "ts_high" not in pos or cur_p > float(pos.get("ts_high", ent)):
                        pos["ts_high"] = round(cur_p, 2)
                    peak = float(pos["ts_high"])
                    gain_pct = (peak - ent) / ent
                    pb_pct = 0.0022 if gain_pct >= 0.0140 else (0.0015 if gain_pct >= 0.0090 else (0.0010 if gain_pct >= 0.0050 else 0.0))
                    if pb_pct > 0.0:
                        stop_lvl = max(round(ent * 1.0030, 2), round(peak * (1.0 - pb_pct), 2))
                        if cur_p <= stop_lvl:
                            sol_amt = float(pos["solAmount"])
                            inv = float(pos["invested"])
                            est_profit = round((sol_amt * cur_p * (1.0 - self.taker_fee_pct)) - inv, 4)
                            if est_profit >= 0.001:
                                self.airdrop_trade_inflight = True
                                asyncio.create_task(self._dispatch_special_wallet_sell("AIRDROP", self.airdrop_wallet_address, pos, cur_p))
                                break

        # Trailing Profit Exit for open Round 10 (Charity Wallet) positions
        if not self.charity_trade_inflight:
            for pos in list(self.charity_positions):
                ent = float(pos["entryPrice"])
                if cur_p > ent:
                    if "ts_high" not in pos or cur_p > float(pos.get("ts_high", ent)):
                        pos["ts_high"] = round(cur_p, 2)
                    peak = float(pos["ts_high"])
                    gain_pct = (peak - ent) / ent
                    pb_pct = 0.0022 if gain_pct >= 0.0140 else (0.0015 if gain_pct >= 0.0090 else (0.0010 if gain_pct >= 0.0050 else 0.0))
                    if pb_pct > 0.0:
                        stop_lvl = max(round(ent * 1.0030, 2), round(peak * (1.0 - pb_pct), 2))
                        if cur_p <= stop_lvl:
                            sol_amt = float(pos["solAmount"])
                            inv = float(pos["invested"])
                            est_profit = round((sol_amt * cur_p * (1.0 - self.taker_fee_pct)) - inv, 4)
                            if est_profit >= 0.001:
                                self.charity_trade_inflight = True
                                asyncio.create_task(self._dispatch_special_wallet_sell("CHARITY", self.charity_wallet_address, pos, cur_p))
                                break

        min_ord = self.get_min_order_size()

        # Round 9 Bot-Only Entry from Real Airdrop Wallet
        if cur_rnd == 9 and not self.airdrop_trade_inflight and (self.dex_execution_mode != "VAULT_ONCHAIN" or self.airdrop_wallet_authorized):
            max_slots, slot_size, _ = self._get_special_round_slot_plan(self.airdrop_wallet_usdt, self.airdrop_positions)
            if self.airdrop_wallet_usdt >= min_ord and max_slots > 0 and len(self.airdrop_positions) < max_slots:
                rem_after = round(self.airdrop_wallet_usdt - slot_size, 2)
                trade_amt = round(self.airdrop_wallet_usdt, 2) if (len(self.airdrop_positions) == max_slots - 1 or rem_after < min_ord) else round(min(self.airdrop_wallet_usdt, slot_size), 2)
                if len(self.airdrop_positions) == 0 and not self.whale_dump_alert:
                    self.airdrop_trade_inflight = True
                    asyncio.create_task(self._dispatch_special_wallet_buy("AIRDROP", self.airdrop_wallet_address, trade_amt, max_slots, cur_p))
                elif len(self.airdrop_positions) > 0:
                    ref_p = min(float(p["entryPrice"]) for p in self.airdrop_positions)
                    if (ref_p - cur_p) >= 0.25:
                        if not self.airdrop_tb_active:
                            self.airdrop_tb_active = True
                            self.airdrop_tb_lowest = cur_p
                        else:
                            if cur_p < self.airdrop_tb_lowest:
                                self.airdrop_tb_lowest = cur_p
                            if cur_p >= (self.airdrop_tb_lowest * 1.0010):
                                self.airdrop_tb_active = False
                                self.airdrop_tb_lowest = 0.0
                                self.airdrop_trade_inflight = True
                                asyncio.create_task(self._dispatch_special_wallet_buy("AIRDROP", self.airdrop_wallet_address, trade_amt, max_slots, cur_p))
                    else:
                        self.airdrop_tb_active = False

        # Round 10 Bot-Only Entry from Real Charity Wallet
        if cur_rnd == 10 and not self.charity_trade_inflight and (self.dex_execution_mode != "VAULT_ONCHAIN" or self.charity_wallet_authorized):
            max_slots, slot_size, _ = self._get_special_round_slot_plan(self.charity_wallet_usdt, self.charity_positions)
            if self.charity_wallet_usdt >= min_ord and max_slots > 0 and len(self.charity_positions) < max_slots:
                rem_after = round(self.charity_wallet_usdt - slot_size, 2)
                trade_amt = round(self.charity_wallet_usdt, 2) if (len(self.charity_positions) == max_slots - 1 or rem_after < min_ord) else round(min(self.charity_wallet_usdt, slot_size), 2)
                if len(self.charity_positions) == 0 and not self.whale_dump_alert:
                    self.charity_trade_inflight = True
                    asyncio.create_task(self._dispatch_special_wallet_buy("CHARITY", self.charity_wallet_address, trade_amt, max_slots, cur_p))
                elif len(self.charity_positions) > 0:
                    ref_p = min(float(p["entryPrice"]) for p in self.charity_positions)
                    if (ref_p - cur_p) >= 0.25:
                        if not self.charity_tb_active:
                            self.charity_tb_active = True
                            self.charity_tb_lowest = cur_p
                        else:
                            if cur_p < self.charity_tb_lowest:
                                self.charity_tb_lowest = cur_p
                            if cur_p >= (self.charity_tb_lowest * 1.0010):
                                self.charity_tb_active = False
                                self.charity_tb_lowest = 0.0
                                self.charity_trade_inflight = True
                                asyncio.create_task(self._dispatch_special_wallet_buy("CHARITY", self.charity_wallet_address, trade_amt, max_slots, cur_p))
                    else:
                        self.charity_tb_active = False

    async def db_save_commodity_state(self):
        try:
            c_map = {
                p["id"]: {
                    "p": round(p["currentPrice"], 4),
                    "h": round(p["high24h"], 4),
                    "l": round(p["low24h"], 4),
                    "v": int(p["volume"])
                }
                for p in self.commodity_products
            }
            async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
                await session.post(f"{SUPABASE_URL}/rest/v1/active_positions?on_conflict=id", json={
                    "id": "COMMODITY_STATE",
                    "round": 0,
                    "sub_trade": 0,
                    "label": json.dumps(c_map),
                    "entry_price": 0.0,
                    "sol_amount": 0.0,
                    "invested": round(self.owner_shine_fee_pool, 6),
                    "is_macro": False,
                    "target_price": 0.0
                })
        except Exception:
            pass

    def update_commodity_market_tick(self):
        now_ts = datetime.now(timezone.utc).timestamp()
        if (now_ts - self.commodity_last_tick_ts) < 4.0:
            return
        self.commodity_last_tick_ts = now_ts
        for prod in self.commodity_products:
            base = float(prod["basePrice"])
            cur = float(prod["currentPrice"])
            revert_pull = ((base - cur) / base) * 0.04
            step_pct = random.uniform(-0.004, 0.004) + revert_pull
            new_p = max(base * 0.75, min(base * 1.35, cur * (1.0 + step_pct)))
            prod["currentPrice"] = round(new_p, 4)
            prod["change24h"] = round(((prod["currentPrice"] - base) / base) * 100.0, 2)
            if prod["currentPrice"] > prod["high24h"]:
                prod["high24h"] = prod["currentPrice"]
            if prod["currentPrice"] < prod["low24h"]:
                prod["low24h"] = prod["currentPrice"]

    def update_price_tick(self, new_price):
        if new_price <= 0:
            return

        self.live_price = new_price
        self.update_quant_indicators(new_price)
        self.update_commodity_market_tick()
        self.price_history.append(new_price)
        if len(self.price_history) > 50:
            self.price_history.pop(0)

        self.sync_phase_and_round()

        
        if self.cooldown_remaining > 0:
            self.latest_signal = {
                "action": "COOLDOWN",
                "price": round(self.live_price, 2),
                "text": f"COOLING DOWN ({self.cooldown_remaining}s) - Securing Realized Profits"
            }
        elif self.sol_balance <= 0:
            if self.whale_sentiment == "BULLISH":
                self.latest_signal = {
                    "action": "BUY",
                    "price": round(self.live_price, 2),
                    "text": f"BUY SOL NOW @ ${round(self.live_price, 2)} (Whale Inflow: {self.whale_orderflow_ratio}%)"
                }
            elif self.whale_sentiment == "BEARISH":
                self.latest_signal = {
                    "action": "WAIT",
                    "price": round(self.live_price, 2),
                    "text": f"WAIT / DO NOT BUY @ ${round(self.live_price, 2)} (Heavy Whale Selling Pressure)"
                }
            else:
                self.latest_signal = {
                    "action": "HOLD",
                    "price": round(self.live_price, 2),
                    "text": f"SCANNING MARKET @ ${round(self.live_price, 2)} (Orderflow Neutral)"
                }
        else:
            current_net = (self.sol_balance * self.live_price * (1 - self.taker_fee_pct)) - self.invested_amount
            if current_net >= self.min_net_profit_usdt:
                if self.ts_low > 0 and self.live_price <= (self.ts_low + 0.15):
                    self.latest_signal = {
                        "action": "SELL",
                        "price": round(self.live_price, 2),
                        "text": f"SELL / TAKE PROFIT NOW @ ${round(self.live_price, 2)} (+${round(current_net, 2)} USDT Secured)"
                    }
                elif self.whale_sentiment == "BULLISH":
                    self.latest_signal = {
                        "action": "HOLD",
                        "price": round(self.live_price, 2),
                        "text": f"HOLD / RIDE TREND @ ${round(self.live_price, 2)} (+${round(current_net, 2)} USDT, Whales Buying)"
                    }
                else:
                    self.latest_signal = {
                        "action": "SELL",
                        "price": round(self.live_price, 2),
                        "text": f"TAKE PROFIT READY @ ${round(self.live_price, 2)} (Trailing Floor Active: ${round(self.ts_low, 2)})"
                    }
            else:
                if self.whale_sentiment == "BEARISH":
                    self.latest_signal = {
                        "action": "HOLD",
                        "price": round(self.live_price, 2),
                        "text": f"HOLDING DIP @ ${round(self.live_price, 2)} (Whale Volume Low, Trailing Buy Armed)"
                    }
                else:
                    self.latest_signal = {
                        "action": "HOLD",
                        "price": round(self.live_price, 2),
                        "text": f"HOLDING SOL @ ${round(self.live_price, 2)} (Avg Entry: ${round(self.avg_entry_price, 2)}, Whales Re-accumulating)"
                    }
        if self.is_paused or getattr(self, "is_standby_backup", False):
            return

        self.check_and_trigger_fund_tiers()
        self.process_round_transitions()
        self.run_hyper_titan_tick()
        self.run_micro_scalper_tick()
        self.run_killer2_scalper_tick()
        self.run_killer3_scalper_tick()
        self.run_singularity_tick()
        for k_idx in range(7, 13):
            self.run_vip_bot_tick(f"k{k_idx}")
        self.run_round9_10_pool_tick()
        self.run_auto_trailing_loop_tick()

        for ord in list(self.wallet_open_orders):
            w_low = str(ord.get("wallet") or "").lower()
            o_type = ord.get("orderType", "")
            side = ord.get("side", "BUY")
            amt = ord.get("amount", 0.0)
            target_p = ord.get("price", self.live_price)

            norm_type = str(o_type).upper().replace(" ", "_")
            fixed_price = float(ord.get("price", target_p))
            side_str = str(side).upper()

            ord_sym = str(ord.get("symbol") or "SOL").upper().strip()
            cur_p = round(self.get_symbol_price(ord_sym) or self.live_price, 6)
            lim_p = round(fixed_price, 6)
            if norm_type == "LIMIT":
                if side_str == "BUY" and cur_p > 0 and lim_p > 0 and cur_p <= lim_p:
                    if ord in self.wallet_open_orders:
                        self.wallet_open_orders.remove(ord)
                    exact_invest = round(float(ord.get("invested", amt)), 2)
                    fee = round(exact_invest * getattr(self, "manual_fee_pct", 0.0025), 4)
                    self.credit_owner_fee(fee)
                    net_invest = exact_invest - fee
                    sol_bought = round(net_invest / lim_p, 10)
                    pos_id = "MAN_" + str(uuid.uuid4())[:6]
                    manual_pos = {
                        "id": pos_id,
                        "symbol": ord_sym,
                        "wallet": w_low,
                        "round": 0,
                        "subTrade": 0,
                        "label": f"WALLET LIMIT BUY ({pos_id})",
                        "side": "BUY",
                        "entryPrice": lim_p,
                        "solAmount": sol_bought,
                        "invested": exact_invest,
                        "orderType": "LIMIT",
                        "isManualWallet": True,
                        "status": "HOLDING",
                        "timestamp": datetime.now(timezone.utc).isoformat()
                    }
                    self.wallet_active_positions.insert(0, manual_pos)
                    self.recalc_manual_balance(w_low)
                    t_record = {
                        "orderId": str(ord.get("id")),
                        "symbol": ord_sym,
                        "wallet": w_low,
                        "side": "BUY",
                        "price": lim_p,
                        "solAmount": sol_bought,
                        "invested": exact_invest,
                        "fee": fee,
                        "profit": 0.0,
                        "realizedPnl": 0.0,
                        "round": 0,
                        "execType": "LIMIT_BUY_FILLED",
                        "timestamp": datetime.now(timezone.utc).isoformat()
                    }
                    self.manual_trades_history.insert(0, t_record)
                    self.manual_trades_history = self.manual_trades_history[:200]
                    db_pos = dict(manual_pos)
                    db_pos["label"] = f"{manual_pos['label']}|{ord_sym}|{w_low}"
                    db_tr = dict(t_record)
                    db_tr["execType"] = f"LIMIT_BUY_FILLED|{w_low}"
                    asyncio.create_task(self.db_save_sell_individual(str(ord.get("id")), {"order_id": str(ord.get("id")) + "_CLOSED", "side": "FILL", "price": lim_p, "sol_amount": 0.0, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": "LIMIT_FILLED"}))
                    asyncio.create_task(self.db_save_buy(db_pos, db_tr))
                    if w_low and exact_invest > 0:
                        asyncio.create_task(self.execute_vault_order_swap(w_low, ord_sym, True, exact_invest, lim_p, "LIMIT_BUY", pos_id, exact_invest, sol_bought))
                    asyncio.create_task(self.db_sync_state())
                    asyncio.create_task(manager.broadcast(""))
                elif side_str == "SELL" and cur_p > 0 and lim_p > 0 and cur_p >= lim_p:
                    if ord in self.wallet_open_orders:
                        self.wallet_open_orders.remove(ord)
                    sold_sol = round(float(ord.get("solAmount", 0.0)), 10)
                    cost_basis = round(float(ord.get("invested", 0.0)), 2)
                    gross_val = round(sold_sol * lim_p, 2)
                    fee = round(gross_val * getattr(self, "manual_fee_pct", 0.0025), 4)
                    self.credit_owner_fee(fee)
                    net_val = round(gross_val - fee, 2)
                    net_profit = round(net_val - cost_basis, 4)
                    if w_low:
                        self.wallet_manual_pnl[w_low] = round(self.wallet_manual_pnl.get(w_low, 0.0) + net_profit, 4)
                        self.recalc_manual_balance(w_low)
                    t_record = {
                        "orderId": str(ord.get("id")),
                        "symbol": ord_sym,
                        "wallet": w_low,
                        "side": "SELL",
                        "price": lim_p,
                        "solAmount": sold_sol,
                        "invested": cost_basis,
                        "fee": fee,
                        "profit": net_profit,
                        "realizedPnl": net_profit,
                        "round": 0,
                        "execType": "LIMIT_SELL_FILLED",
                        "timestamp": datetime.now(timezone.utc).isoformat()
                    }
                    self.manual_trades_history.insert(0, t_record)
                    self.manual_trades_history = self.manual_trades_history[:200]
                    db_tr = dict(t_record)
                    db_tr["execType"] = f"LIMIT_SELL_FILLED|{w_low}"
                    asyncio.create_task(self.db_save_sell_individual(str(ord.get("id")), db_tr))
                    if w_low and sold_sol > 0:
                        asyncio.create_task(self.execute_vault_order_swap(w_low, ord_sym, False, sold_sol, lim_p, "LIMIT_SELL", str(ord.get("id")), gross_val, sold_sol))
                    asyncio.create_task(manager.broadcast(""))
            elif norm_type in ["TRAILING_STOP", "TRAILING"]:
                cb = float(ord.get("callbackPct", 1.0))
                act_p = float(ord.get("activationPrice", 0.0))
                if side_str == "SELL":
                    if not ord.get("isActivated", False):
                        if cur_p >= act_p and act_p > 0:
                            ord["isActivated"] = True
                            ord["peakTracked"] = cur_p
                    else:
                        current_peak = float(ord.get("peakTracked", cur_p))
                        if cur_p > current_peak:
                            ord["peakTracked"] = cur_p
                            current_peak = cur_p
                        floor_trigger = round(current_peak * (1.0 - (cb / 100.0)), 6)
                        if cur_p <= floor_trigger:
                            if ord in self.wallet_open_orders:
                                self.wallet_open_orders.remove(ord)
                            sold_sol = round(float(ord.get("solAmount", 0.0)), 10)
                            cost_basis = round(float(ord.get("invested", 0.0)), 2)
                            gross_val = round(sold_sol * cur_p, 2)
                            fee = round(gross_val * getattr(self, "manual_fee_pct", 0.0025), 4)
                            self.credit_owner_fee(fee)
                            net_val = round(gross_val - fee, 2)
                            net_profit = round(net_val - cost_basis, 4)
                            if w_low:
                                self.wallet_manual_pnl[w_low] = round(self.wallet_manual_pnl.get(w_low, 0.0) + net_profit, 4)
                                self.recalc_manual_balance(w_low)
                            t_record = {
                                "orderId": str(ord.get("id")),
                                "symbol": ord_sym,
                                "wallet": w_low,
                                "side": "SELL",
                                "price": cur_p,
                                "solAmount": sold_sol,
                                "invested": cost_basis,
                                "fee": fee,
                                "profit": net_profit,
                                "realizedPnl": net_profit,
                                "round": 0,
                                "execType": "TRAILING_SELL_FILLED",
                                "timestamp": datetime.now(timezone.utc).isoformat()
                            }
                            self.manual_trades_history.insert(0, t_record)
                            self.manual_trades_history = self.manual_trades_history[:200]
                            db_tr = dict(t_record)
                            db_tr["execType"] = f"TRAILING_SELL_FILLED|{w_low}"
                            asyncio.create_task(self.db_save_sell_individual(str(ord.get("id")), db_tr))
                            if w_low and sold_sol > 0:
                                asyncio.create_task(self.execute_vault_order_swap(w_low, ord_sym, False, sold_sol, cur_p, "TRAILING_SELL", str(ord.get("id")), gross_val, sold_sol))
                            asyncio.create_task(manager.broadcast(""))
                elif side_str == "BUY":
                    if cur_p <= 0.0:
                        continue
                    if not ord.get("isActivated", False):
                        if act_p <= 0 or cur_p <= act_p:
                            ord["isActivated"] = True
                            ord["lowestTracked"] = cur_p
                    else:
                        current_low = float(ord.get("lowestTracked", cur_p))
                        if cur_p < current_low:
                            ord["lowestTracked"] = cur_p
                            current_low = cur_p
                        ceil_trigger = round(current_low * (1.0 + (cb / 100.0)), 6)
                        if cur_p >= ceil_trigger:
                            if ord in self.wallet_open_orders:
                                self.wallet_open_orders.remove(ord)
                            exact_invest = round(float(ord.get("invested", amt)), 2)
                            fee = round(exact_invest * getattr(self, "manual_fee_pct", 0.0025), 4)
                            self.credit_owner_fee(fee)
                            net_invest = exact_invest - fee
                            sol_bought = round(net_invest / cur_p, 6)
                            pos_id = "MAN_" + str(uuid.uuid4())[:6]
                            manual_pos = {
                                "id": pos_id,
                                "symbol": ord_sym,
                                "wallet": w_low,
                                "round": 0,
                                "subTrade": 0,
                                "label": "WALLET TRAILING BUY",
                                "side": "BUY",
                                "entryPrice": cur_p,
                                "solAmount": sol_bought,
                                "invested": exact_invest,
                                "orderType": "TRAILING_STOP",
                                "isManualWallet": True,
                                "status": "FILLED",
                                "timestamp": datetime.now(timezone.utc).isoformat()
                            }
                            self.wallet_active_positions.insert(0, manual_pos)
                            self.recalc_manual_balance(w_low)
                            t_record = {
                                "orderId": str(ord.get("id")),
                                "symbol": ord_sym,
                                "wallet": w_low,
                                "side": "BUY",
                                "price": cur_p,
                                "solAmount": sol_bought,
                                "invested": exact_invest,
                                "fee": fee,
                                "profit": 0.0,
                                "realizedPnl": 0.0,
                                "round": 0,
                                "execType": "TRAILING_BUY_FILLED",
                                "timestamp": datetime.now(timezone.utc).isoformat()
                            }
                            self.manual_trades_history.insert(0, t_record)
                            self.manual_trades_history = self.manual_trades_history[:200]
                            db_pos = dict(manual_pos)
                            db_pos["label"] = f"{manual_pos['label']}|{ord_sym}|{w_low}"
                            db_tr = dict(t_record)
                            db_tr["execType"] = f"TRAILING_BUY_FILLED|{w_low}"
                            asyncio.create_task(self.db_save_sell_individual(str(ord.get("id")), {"order_id": str(ord.get("id")) + "_CLOSED", "side": "FILL", "price": cur_p, "sol_amount": 0.0, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": "TRAILING_FILLED"}))
                            asyncio.create_task(self.db_save_buy(db_pos, db_tr))
                            if w_low and exact_invest > 0:
                                asyncio.create_task(self.execute_vault_order_swap(w_low, ord_sym, True, exact_invest, cur_p, "TRAILING_BUY", pos_id, exact_invest, sol_bought))
                            asyncio.create_task(manager.broadcast(""))
            elif norm_type == "TRIGGER":
                trig_p = round(float(ord.get("stopPrice", 0.0) or ord.get("price", 0.0)), 6)
                t_dir = ord.get("triggerDirection", "BELOW" if trig_p <= float(ord.get("activationPrice", cur_p)) else "ABOVE")
                should_exec = False
                if cur_p > 0.0 and trig_p > 0.0:
                    if t_dir == "BELOW" and cur_p <= trig_p:
                        should_exec = True
                    elif t_dir == "ABOVE" and cur_p >= trig_p:
                        should_exec = True

                if should_exec:
                    req_lim = round(float(ord.get("limitPrice", 0.0)), 6)
                    need_limit_wait = (req_lim > 0 and ((side_str == "BUY" and cur_p > req_lim) or (side_str == "SELL" and cur_p < req_lim)))
                    if need_limit_wait:
                        ord["orderType"] = "LIMIT"
                        ord["price"] = req_lim
                        ord["entryPrice"] = req_lim
                        ord["statusText"] = f"LIMIT {side_str} @ ${req_lim}"
                        lbl_lim = f"ORD|LIMIT|{side_str}|{ord.get('callbackPct', 1.0)}|{ord.get('activationPrice', cur_p)}|{ord.get('stopPrice', 0.0)}|{req_lim}|{1 if ord.get('isActivated') else 0}|{w_low}|{ord_sym}"
                        asyncio.create_task(self.db_save_buy({
                            "id": str(ord.get("id")),
                            "round": 0,
                            "subTrade": 0,
                            "label": lbl_lim,
                            "entryPrice": req_lim,
                            "solAmount": float(ord.get("solAmount", 0.0)),
                            "invested": float(ord.get("invested", 0.0)),
                            "isMacro": False,
                            "targetPrice": float(ord.get("stopPrice", req_lim))
                        }, {
                            "order_id": str(ord.get("id")) + "_TRIG2LIM",
                            "side": "EDIT",
                            "price": req_lim,
                            "sol_amount": 0.0,
                            "fee": 0.0,
                            "profit": 0.0,
                            "round": 0,
                            "exec_type": f"TRIGGER_TO_LIMIT|{w_low}"
                        }))
                        asyncio.create_task(manager.broadcast(""))
                        continue
                    if ord in self.wallet_open_orders:
                        self.wallet_open_orders.remove(ord)
                    exec_fill_p = cur_p
                    if side_str == "SELL":
                        sold_sol = round(float(ord.get("solAmount", 0.0)), 10)
                        cost_basis = round(float(ord.get("invested", 0.0)), 2)
                        gross_val = round(sold_sol * exec_fill_p, 2)
                        fee = round(gross_val * getattr(self, "manual_fee_pct", 0.0025), 4)
                        self.credit_owner_fee(fee)
                        net_val = round(gross_val - fee, 2)
                        net_profit = round(net_val - cost_basis, 4)
                        if w_low:
                            self.wallet_manual_pnl[w_low] = round(self.wallet_manual_pnl.get(w_low, 0.0) + net_profit, 4)
                            self.recalc_manual_balance(w_low)
                        t_record = {
                            "orderId": str(ord.get("id")),
                            "symbol": ord_sym,
                            "wallet": w_low,
                            "side": "SELL",
                            "price": exec_fill_p,
                            "solAmount": sold_sol,
                            "invested": cost_basis,
                            "fee": fee,
                            "profit": net_profit,
                            "realizedPnl": net_profit,
                            "round": 0,
                            "execType": "TRIGGER_SELL_FILLED",
                            "timestamp": datetime.now(timezone.utc).isoformat()
                        }
                        self.manual_trades_history.insert(0, t_record)
                        self.manual_trades_history = self.manual_trades_history[:200]
                        db_tr = dict(t_record)
                        db_tr["execType"] = f"TRIGGER_SELL_FILLED|{w_low}"
                        asyncio.create_task(self.db_save_sell_individual(str(ord.get("id")), db_tr))
                        if w_low and sold_sol > 0:
                            asyncio.create_task(self.execute_vault_order_swap(w_low, ord_sym, False, sold_sol, exec_fill_p, "TRIGGER_SELL", str(ord.get("id")), gross_val, sold_sol))
                    else:
                        exact_invest = round(float(ord.get("invested", amt)), 2)
                        fee = round(exact_invest * getattr(self, "manual_fee_pct", 0.0025), 4)
                        self.credit_owner_fee(fee)
                        net_invest = exact_invest - fee
                        sol_bought = round(net_invest / exec_fill_p, 10)
                        pos_id = "MAN_" + str(uuid.uuid4())[:6]
                        manual_pos = {
                            "id": pos_id,
                            "symbol": ord_sym,
                            "wallet": w_low,
                            "round": 0,
                            "subTrade": 0,
                            "label": "WALLET TRIGGER BUY",
                            "side": "BUY",
                            "entryPrice": exec_fill_p,
                            "solAmount": sol_bought,
                            "invested": exact_invest,
                            "orderType": "TRIGGER",
                            "isManualWallet": True,
                            "status": "FILLED",
                            "timestamp": datetime.now(timezone.utc).isoformat()
                        }
                        self.wallet_active_positions.insert(0, manual_pos)
                        self.recalc_manual_balance(w_low)
                        t_record = {
                            "orderId": str(ord.get("id")),
                            "symbol": ord_sym,
                            "wallet": w_low,
                            "side": "BUY",
                            "price": exec_fill_p,
                            "solAmount": sol_bought,
                            "invested": exact_invest,
                            "fee": fee,
                            "profit": 0.0,
                            "realizedPnl": 0.0,
                            "round": 0,
                            "execType": "TRIGGER_BUY_FILLED",
                            "timestamp": datetime.now(timezone.utc).isoformat()
                        }
                        self.manual_trades_history.insert(0, t_record)
                        self.manual_trades_history = self.manual_trades_history[:200]
                        db_pos = dict(manual_pos)
                        db_pos["label"] = f"{manual_pos['label']}|{ord_sym}|{w_low}"
                        db_tr = dict(t_record)
                        db_tr["execType"] = f"TRIGGER_BUY_FILLED|{w_low}"
                        asyncio.create_task(self.db_save_sell_individual(str(ord.get("id")), {"order_id": str(ord.get("id")) + "_CLOSED", "side": "FILL", "price": exec_fill_p, "sol_amount": 0.0, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": "TRIGGER_FILLED"}))
                        asyncio.create_task(self.db_save_buy(db_pos, db_tr))
                        if w_low and exact_invest > 0:
                            asyncio.create_task(self.execute_vault_order_swap(w_low, ord_sym, True, exact_invest, exec_fill_p, "TRIGGER_BUY", pos_id, exact_invest, sol_bought))
                    asyncio.create_task(manager.broadcast(""))
            elif norm_type in ["TP_SL", "TP/SL", "OCO"]:
                p1 = round(float(ord.get("limitPrice", 0.0)), 6)
                p2 = round(float(ord.get("stopPrice", 0.0)), 6)
                init_p = round(float(ord.get("activationPrice", cur_p)), 6)
                should_exec = False
                exec_label = "OCO_FILLED"
                fill_target_p = cur_p

                if side_str == "SELL":
                    targets = [x for x in [p1, p2] if x > 0]
                    upper_tp = max([x for x in targets if x >= init_p], default=0.0)
                    lower_sl = min([x for x in targets if x < init_p], default=0.0)
                    if upper_tp > 0 and cur_p >= upper_tp:
                        should_exec = True
                        exec_label = "TP_FILLED"
                        fill_target_p = upper_tp
                    elif lower_sl > 0 and cur_p <= lower_sl:
                        should_exec = True
                        exec_label = "SL_FILLED"
                        fill_target_p = lower_sl

                    if should_exec:
                        if ord in self.wallet_open_orders:
                            self.wallet_open_orders.remove(ord)
                        sold_sol = round(float(ord.get("solAmount", 0.0)), 10)
                        cost_basis = round(float(ord.get("invested", 0.0)), 2)
                        gross_val = round(sold_sol * cur_p, 2)
                        fee = round(gross_val * getattr(self, "manual_fee_pct", 0.0025), 4)
                        self.credit_owner_fee(fee)
                        net_val = round(gross_val - fee, 2)
                        net_profit = round(net_val - cost_basis, 4)
                        if w_low:
                            self.wallet_manual_pnl[w_low] = round(self.wallet_manual_pnl.get(w_low, 0.0) + net_profit, 4)
                            self.recalc_manual_balance(w_low)
                        t_record = {
                            "orderId": str(ord.get("id")),
                            "symbol": ord_sym,
                            "wallet": w_low,
                            "side": "SELL",
                            "price": cur_p,
                            "solAmount": sold_sol,
                            "invested": cost_basis,
                            "fee": fee,
                            "profit": net_profit,
                            "realizedPnl": net_profit,
                            "round": 0,
                            "execType": f"OCO_{exec_label}",
                            "timestamp": datetime.now(timezone.utc).isoformat()
                        }
                        self.manual_trades_history.insert(0, t_record)
                        self.manual_trades_history = self.manual_trades_history[:200]
                        db_tr = dict(t_record)
                        db_tr["execType"] = f"OCO_{exec_label}|{w_low}"
                        asyncio.create_task(self.db_save_sell_individual(str(ord.get("id")), db_tr))
                        if w_low and sold_sol > 0:
                            asyncio.create_task(self.execute_vault_order_swap(w_low, ord_sym, False, sold_sol, cur_p, "OCO_SELL", str(ord.get("id")), gross_val, sold_sol))
                        asyncio.create_task(manager.broadcast(""))
                elif side_str == "BUY":
                    targets = [x for x in [p1, p2] if x > 0]
                    lower_target = min(targets) if targets else 0.0
                    upper_target = max(targets) if targets else 0.0

                    if lower_target > 0 and lower_target < init_p and cur_p <= lower_target:
                        should_exec = True
                        exec_label = "DIP_BUY_FILLED"
                        fill_target_p = lower_target
                    elif upper_target > 0 and upper_target > init_p and cur_p >= upper_target:
                        should_exec = True
                        exec_label = "BREAKOUT_BUY_FILLED"
                        fill_target_p = upper_target

                    if should_exec:
                        if ord in self.wallet_open_orders:
                            self.wallet_open_orders.remove(ord)
                        exact_invest = round(float(ord.get("invested", amt)), 2)
                        fee = round(exact_invest * getattr(self, "manual_fee_pct", 0.0025), 4)
                        self.credit_owner_fee(fee)
                        net_invest = exact_invest - fee
                        sol_bought = round(net_invest / fill_target_p, 10)
                        pos_id = "MAN_" + str(uuid.uuid4())[:6]
                        manual_pos = {
                            "id": pos_id,
                            "symbol": ord_sym,
                            "wallet": w_low,
                            "round": 0,
                            "subTrade": 0,
                            "label": "WALLET OCO BUY",
                            "side": "BUY",
                            "entryPrice": fill_target_p,
                            "solAmount": sol_bought,
                            "invested": exact_invest,
                            "orderType": "OCO",
                            "isManualWallet": True,
                            "status": "FILLED",
                            "timestamp": datetime.now(timezone.utc).isoformat()
                        }
                        self.wallet_active_positions.insert(0, manual_pos)
                        self.recalc_manual_balance(w_low)
                        t_record = {
                            "orderId": str(ord.get("id")),
                            "symbol": ord_sym,
                            "wallet": w_low,
                            "side": "BUY",
                            "price": cur_p,
                            "solAmount": sol_bought,
                            "invested": exact_invest,
                            "fee": fee,
                            "profit": 0.0,
                            "realizedPnl": 0.0,
                            "round": 0,
                            "execType": f"OCO_{exec_label}",
                            "timestamp": datetime.now(timezone.utc).isoformat()
                        }
                        self.manual_trades_history.insert(0, t_record)
                        self.manual_trades_history = self.manual_trades_history[:200]
                        db_pos = dict(manual_pos)
                        db_pos["label"] = f"{manual_pos['label']}|{ord_sym}|{w_low}"
                        db_tr = dict(t_record)
                        db_tr["execType"] = f"OCO_{exec_label}|{w_low}"
                        asyncio.create_task(self.db_save_sell_individual(str(ord.get("id")), {"order_id": str(ord.get("id")) + "_CLOSED", "side": "FILL", "price": fill_target_p, "sol_amount": 0.0, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": "OCO_FILLED"}))
                        asyncio.create_task(self.db_save_buy(db_pos, db_tr))
                        if w_low and exact_invest > 0:
                            asyncio.create_task(self.execute_vault_order_swap(w_low, ord_sym, True, exact_invest, fill_target_p, "OCO_BUY", pos_id, exact_invest, sol_bought))
                        asyncio.create_task(self.db_sync_state())
                        asyncio.create_task(manager.broadcast(""))

        if self.cooldown_remaining > 0:
            self.cooldown_remaining -= 1
            return

        min_ord = self.get_min_order_size()
        regular_positions = [p for p in self.active_positions if not p.get("isMacro", False)]
        macro_positions = [p for p in self.active_positions if p.get("isMacro", False)]

        cfg = self.get_tier_config(bot_id="home")
        if len(regular_positions) == 0:
            self.tb_active = False
            self.tb_stage = "IDLE"
            if self.total_user_capital >= 8.0 and self.usdt_balance >= min_ord and not self.whale_dump_alert:
                self.execute_buy(is_sub_trade=False, escalate_round=False)
            return
        last_entry = min(float(p["entryPrice"]) for p in regular_positions)
        base_dip = 0.20
        dip_mult = 0.85 if (getattr(self, "quant_rsi", 50.0) <= 32.0 or getattr(self, "orderbook_bid_ratio", 50.0) >= 65.0) else (1.10 if getattr(self, "quant_rsi", 50.0) >= 72.0 else 1.0)
        req_dip = round(base_dip * dip_mult, 3)
        dip_usd = round((last_entry - min(self.live_price, self.tb_lowest_price)) if (self.tb_active and self.tb_lowest_price > 0 and self.live_price < last_entry) else (last_entry - self.live_price), 4)
        if len(regular_positions) >= cfg["slots"] or (not self.tb_active and dip_usd < req_dip) or (self.tb_active and self.live_price > (last_entry - (base_dip * 0.35))):
            self.tb_active = False
            self.tb_stage = "IDLE"
        else:
            if not self.tb_active:
                self.tb_active = True
                self.tb_lowest_price = self.live_price
            if self.tb_active:
                if self.live_price < self.tb_lowest_price:
                    self.tb_lowest_price = self.live_price
                self.tb_stage = "STAGE_3" if dip_usd >= req_dip * 2.5 else ("STAGE_2" if dip_usd >= req_dip * 1.6 else "STAGE_1")
                whale_caution = bool(self.whale_dump_alert or getattr(self, "whale_fast_ratio", 50.0) <= 34.0)
                required_bounce_pct = 0.0018 if whale_caution else 0.0005
                bounce_target = self.tb_lowest_price * (1.0 + required_bounce_pct)
                if self.live_price >= bounce_target:
                    prev_ref = float(last_entry)
                    self.tb_active = False
                    self.tb_stage = "IDLE"
                    active_count = len(regular_positions)
                    if active_count < cfg["slots"] and self.total_user_capital >= 8.0 and self.usdt_balance >= min_ord:
                        self.execute_buy(is_sub_trade=(active_count > 0))
                        if len(self.active_positions) > active_count and (prev_ref - self.live_price) >= (req_dip * 2.0):
                            newest = self.active_positions[-1]
                            newest["isDipOpportunity"] = True
                            newest["bounceTriggerPrice"] = max(round(float(newest["entryPrice"]) * 1.0035, 2), round(prev_ref - req_dip, 2))
                        return
        regular_positions = [p for p in self.active_positions if not p.get("isMacro", False)]
        any_ts_active = False
        best_ts_stage = "IDLE"
        stage_rank = {"IDLE": 0, "STAGE_1": 1, "STAGE_2": 2, "STAGE_3": 3}
        for pos in list(regular_positions):
            entry_p = float(pos["entryPrice"])
            current_p = float(self.live_price)
            if current_p > entry_p:
                if "ts_high" not in pos or current_p > float(pos.get("ts_high", entry_p)):
                    pos["ts_high"] = round(current_p, 2)
                peak = float(pos["ts_high"])
                gain_pct = (peak - entry_p) / entry_p
                t_mult = getattr(self, "quant_trail_mult", 1.0)
                if pos.get("isDipOpportunity") and pos.get("bounceTriggerPrice", 0.0) > 0:
                    opp_lvl = float(pos["bounceTriggerPrice"])
                    if peak >= opp_lvl:
                        calc_stop = max(round(opp_lvl - 0.04, 2), round(peak * (1.0 - 0.0012 * t_mult), 2))
                        pos["ts_low"] = calc_stop
                        any_ts_active = True
                        if stage_rank["STAGE_2"] > stage_rank[best_ts_stage]:
                            best_ts_stage = "STAGE_2"
                        self.ts_low = calc_stop
                        self.ts_high = peak
                        if current_p <= pos["ts_low"]:
                            self.execute_sell_individual(pos)
                            break
                        continue
                if gain_pct >= 0.0125:
                    pb_pct = 0.0020 * t_mult
                    pos_stg = "STAGE_3"
                elif gain_pct >= 0.0075:
                    pb_pct = 0.0014 * t_mult
                    pos_stg = "STAGE_2"
                elif gain_pct >= 0.0042:
                    pb_pct = 0.0008 * t_mult
                    pos_stg = "STAGE_1"
                else:
                    pb_pct = 0.0
                    pos_stg = "IDLE"
                if pb_pct > 0.0:
                    any_ts_active = True
                    if stage_rank[pos_stg] > stage_rank[best_ts_stage]:
                        best_ts_stage = pos_stg
                    calc_stop = round(peak * (1.0 - pb_pct), 2)
                    min_allowed_stop = round(entry_p * 1.0030, 2)
                    if calc_stop < min_allowed_stop:
                        calc_stop = min_allowed_stop
                    if "ts_low" not in pos or calc_stop > float(pos.get("ts_low", 0.0)):
                        pos["ts_low"] = calc_stop
                        self.ts_low = calc_stop
                    self.ts_high = peak

                    if current_p <= pos["ts_low"]:
                        self.execute_sell_individual(pos)
                        break
        if len(regular_positions) > 0 and not any_ts_active:
            self.ts_stage = "IDLE"
            self.ts_low = 0.0
            self.ts_high = max(float(p.get("ts_high", p.get("entryPrice", self.live_price))) for p in regular_positions)
        elif any_ts_active:
            self.ts_stage = best_ts_stage

bot = UltraQuantSpotBot()

class ConnectionManager:
    def __init__(self):
        self.active_connections = []
        self.connection_wallets = {}
        self.connection_verified_wallets = {}

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def set_verified_wallet(self, websocket: WebSocket, wallet_addr: str):
        w_low = str(wallet_addr or "").lower().strip()
        if w_low:
            self.connection_verified_wallets[websocket] = w_low

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
        self.connection_wallets.pop(websocket, None)
        self.connection_verified_wallets.pop(websocket, None)

    def set_wallet(self, websocket: WebSocket, wallet: str):
        w_clean = str(wallet or "").strip()
        if w_clean:
            self.connection_wallets[websocket] = w_clean
        else:
            self.connection_wallets.pop(websocket, None)

    async def broadcast(self, message: str):
        for connection in list(self.active_connections):
            try:
                w_sock = self.connection_wallets.get(connection, "")
                await connection.send_text(json.dumps(bot.get_state(w_sock)))
            except Exception:
                self.disconnect(connection)

manager = ConnectionManager()



airdrop_user_store = {}

@app.get("/")
def home():
    return {"status": "SHINE DEX BSC Quant Engine", "network": "BNB Smart Chain", "active": True}

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/status")
def get_bot_status(wallet: str = ""):
    return bot.get_state(wallet, include_full_ledger=True)

@app.get("/api/predictions")
def get_predictions_api():
    return {"predictions": bot.get_whale_predictions(), "prices": bot.token_prices}

def _check_admin_key_str(provided_key: str) -> bool:
    expected = os.environ.get("ADMIN_DEPLOY_KEY", "")
    return bool(expected and provided_key and hmac.compare_digest(provided_key.strip(), expected))

async def _save_system_row(row_id: str, obj: dict):
    row = {
        "id": row_id,
        "round": 0,
        "sub_trade": 0,
        "label": json.dumps(obj),
        "entry_price": 0.0,
        "sol_amount": 0.0,
        "invested": 0.0,
        "is_macro": False,
        "target_price": 0.0
    }
    async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
        async with session.post(f"{SUPABASE_URL}/rest/v1/active_positions?on_conflict=id", json=row) as resp:
            if resp.status >= 400:
                txt = await resp.text()
                print(f"[SYSTEM SAVE ERROR {row_id}] {resp.status}: {txt[:200]}")

@app.get("/api/system/config")
def get_system_config():
    return {
        "maintenanceMode": bot.maintenance_mode,
        "promoCard": bot.promo_card,
        "price": bot.live_price,
        "livePrice": bot.live_price,
        "isPaused": bot.is_paused
    }

@app.post("/api/admin/maintenance")
async def set_maintenance_mode(request: Request):
    body = await request.json()
    key = str(body.get("adminKey") or request.headers.get("X-Admin-Key") or "")
    if not _check_admin_key_str(key):
        return Response(content=json.dumps({"ok": False, "error": "Invalid or missing Admin Key"}), status_code=401, media_type="application/json")
    enabled = bool(body.get("enabled", False))
    bot.maintenance_mode = {
        "enabled": enabled,
        "title": str(body.get("title") or "System Under Maintenance").strip()[:120],
        "message": str(body.get("message") or "We are upgrading Shine Crypto systems to serve you better. Please check back shortly.").strip()[:500],
        "eta": str(body.get("eta") or "").strip()[:80],
        "updatedAt": datetime.now(timezone.utc).isoformat()
    }
    await _save_system_row("SYSTEM_MAINTENANCE_MODE", bot.maintenance_mode)
    await manager.broadcast(bot.get_state())
    return {"ok": True, "maintenanceMode": bot.maintenance_mode}

@app.post("/api/admin/promo")
async def set_promo_card(request: Request):
    body = await request.json()
    key = str(body.get("adminKey") or request.headers.get("X-Admin-Key") or "")
    if not _check_admin_key_str(key):
        return Response(content=json.dumps({"ok": False, "error": "Invalid or missing Admin Key"}), status_code=401, media_type="application/json")
    enabled = bool(body.get("enabled", False))
    raw_link = str(body.get("linkUrl") or "").strip()
    if raw_link and not (raw_link.startswith("https://") or raw_link.startswith("http://")):
        raw_link = ""
    raw_img = str(body.get("imageUrl") or "").strip()
    if len(raw_img) > 450000:
        return Response(content=json.dumps({"ok": False, "error": "Image too large (max ~300KB compressed)"}), status_code=400, media_type="application/json")
    bot.promo_card = {
        "enabled": enabled,
        "id": (f"PROMO_{int(time.time() * 1000)}" if enabled else ""),
        "title": str(body.get("title") or "").strip()[:120],
        "message": str(body.get("message") or "").strip()[:500],
        "imageUrl": raw_img,
        "buttonText": str(body.get("buttonText") or "Open Link").strip()[:40],
        "linkUrl": raw_link[:300],
        "updatedAt": datetime.now(timezone.utc).isoformat()
    }
    await _save_system_row("SYSTEM_PROMO_CARD", bot.promo_card)
    await manager.broadcast(bot.get_state())
    return {"ok": True, "promoCard": bot.promo_card}

def _client_ip(request: Request) -> str:
    fwd = str(request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return (fwd or str(getattr(request.client, "host", "") or "unknown"))[:64]

def _log_security_event(severity: str, event_type: str, details: str, ip: str = "", wallet: str = ""):
    ev = {"ts": datetime.now(timezone.utc).isoformat(), "severity": severity, "type": event_type, "ip": str(ip or "")[:64], "wallet": str(wallet or "").lower()[:64], "details": str(details or "")[:280]}
    bot.security_logs.append(ev)
    if len(bot.security_logs) > 150:
        bot.security_logs = bot.security_logs[-150:]
    try:
        asyncio.create_task(_save_system_row("SYSTEM_SECURITY_LOGS", bot.security_logs))
    except Exception:
        pass

def _is_ip_blocked(ip: str) -> bool:
    exp = float(bot.blocked_ips.get(ip, 0) or 0)
    if exp > time.time():
        return True
    bot.blocked_ips.pop(ip, None)
    return False

def _record_failed_admin(ip: str, path: str = ""):
    now = time.time()
    arr = [t for t in bot.failed_admin_attempts.get(ip, []) if now - t < 600]
    arr.append(now)
    bot.failed_admin_attempts[ip] = arr
    if len(arr) >= 5:
        bot.blocked_ips[ip] = now + 600
        _log_security_event("HIGH", "IP_LOCKED_OUT", f"5+ failed admin key attempts on {path}; blocked 10m.", ip=ip)
    else:
        _log_security_event("MEDIUM", "ADMIN_AUTH_FAIL", f"Failed admin key attempt ({len(arr)}/5) on {path}.", ip=ip)

def _is_wallet_frozen(wallet: str) -> bool:
    w = str(wallet or "").lower().strip()
    return bool(w and w in bot.frozen_wallets)

def _touch_wallet_activity(wallet: str, reason: str = "open"):
    w = str(wallet or "").lower().strip()
    if not (w.startswith("0x") and len(w) == 42):
        return None
    now_iso = datetime.now(timezone.utc).isoformat()
    rec = bot.inactive_accounts.get(w) or {"wallet": w, "lastActivityAt": now_iso, "status": "ACTIVE", "warningSentAt": "", "warningDeadlineAt": "", "movedAmountUsdt": 0.0, "movedAt": "", "reclaimRequestedAt": "", "reclaimSig": "", "reclaimMsg": "", "reclaimedAt": ""}
    rec["lastActivityAt"] = now_iso
    if rec.get("status") == "WARNING_SENT":
        rec["status"] = "ACTIVE"
        rec["warningSentAt"] = ""
        rec["warningDeadlineAt"] = ""
    bot.inactive_accounts[w] = rec
    try:
        asyncio.create_task(_save_system_row("SYSTEM_INACTIVE_ACCOUNTS", bot.inactive_accounts))
    except Exception:
        pass
    return rec

def _days_since_iso(iso_str: str) -> int:
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, int((datetime.now(timezone.utc) - dt).total_seconds() // 86400))
    except Exception:
        return 0

@app.post("/api/account/heartbeat")
async def account_heartbeat(request: Request):
    ip = _client_ip(request)
    if _is_ip_blocked(ip):
        return Response(content=json.dumps({"ok": False, "securityWarning": True, "error": "Too many suspicious requests. Temporarily blocked."}), status_code=429, media_type="application/json")
    body = await request.json()
    w = str(body.get("wallet") or "").lower().strip()
    if not (w.startswith("0x") and len(w) == 42):
        return {"ok": False, "error": "Invalid wallet address"}
    rec = _touch_wallet_activity(w, "heartbeat")
    return {"ok": True, "account": rec, "frozen": _is_wallet_frozen(w), "frozenReason": (bot.frozen_wallets.get(w) or {}).get("reason", "") if _is_wallet_frozen(w) else ""}

@app.post("/api/account/reclaim-request")
async def submit_charity_reclaim(request: Request):
    ip = _client_ip(request)
    if _is_ip_blocked(ip):
        return Response(content=json.dumps({"ok": False, "securityWarning": True, "error": "Temporarily blocked for security review."}), status_code=429, media_type="application/json")
    body = await request.json()
    w, sig, msg_text = str(body.get("wallet") or "").lower().strip(), str(body.get("signature") or "").strip(), str(body.get("message") or "").strip()
    if not (w.startswith("0x") and len(w) == 42) or not sig or not msg_text:
        return Response(content=json.dumps({"ok": False, "error": "Wallet, message, and signature are required."}), status_code=400, media_type="application/json")
    if _is_wallet_frozen(w):
        return Response(content=json.dumps({"ok": False, "securityWarning": True, "error": "This wallet is frozen inside the app for security review."}), status_code=403, media_type="application/json")
    rec = bot.inactive_accounts.get(w)
    if not rec or rec.get("status") != "CHARITY_MOVED":
        return Response(content=json.dumps({"ok": False, "error": "No moved charity balance found for this wallet."}), status_code=404, media_type="application/json")
    try:
        from eth_account.messages import encode_defunct
        recovered = w3_deploy.eth.account.recover_message(encode_defunct(text=msg_text), signature=sig)
        if str(recovered or "").lower() != w:
            _log_security_event("HIGH", "RECLAIM_SIG_MISMATCH", "Signature mismatch on charity reclaim request.", ip=ip, wallet=w)
            return Response(content=json.dumps({"ok": False, "securityWarning": True, "error": "Signature mismatch! Suspicious attempt has been logged."}), status_code=403, media_type="application/json")
    except Exception:
        return Response(content=json.dumps({"ok": False, "error": "Invalid signature format."}), status_code=400, media_type="application/json")
    rec["status"] = "RECLAIM_PENDING"
    rec["reclaimRequestedAt"] = datetime.now(timezone.utc).isoformat()
    rec["reclaimSig"] = sig[:160]
    rec["reclaimMsg"] = msg_text[:240]
    rec["reclaimNote"] = str(body.get("note") or "").strip()[:240]
    await _save_system_row("SYSTEM_INACTIVE_ACCOUNTS", bot.inactive_accounts)
    _log_security_event("LOW", "RECLAIM_REQUESTED", f"Verified reclaim request (${rec.get('movedAmountUsdt', 0):.2f} USDT).", ip=ip, wallet=w)
    return {"ok": True, "account": rec}

@app.get("/api/admin/inactive")
async def admin_list_inactive(request: Request, adminKey: str = ""):
    ip = _client_ip(request)
    if _is_ip_blocked(ip):
        return Response(content=json.dumps({"ok": False, "error": "IP temporarily locked."}), status_code=429, media_type="application/json")
    if not _check_admin_key_str(str(adminKey or request.headers.get("X-Admin-Key") or "")):
        _record_failed_admin(ip, "/api/admin/inactive")
        return Response(content=json.dumps({"ok": False, "error": "Invalid Admin Key"}), status_code=401, media_type="application/json")
    out = []
    for w, rec in bot.inactive_accounts.items():
        item = dict(rec)
        item["daysInactive"] = _days_since_iso(rec.get("lastActivityAt", ""))
        item["eligible1Y"] = item["daysInactive"] >= 365
        out.append(item)
    out.sort(key=lambda x: (-x["daysInactive"], x.get("status", "")))
    return {"ok": True, "accounts": out, "charityPool": round(bot.charity_5pct_pool, 6)}

@app.post("/api/admin/inactive/warn")
async def admin_warn_inactive(request: Request):
    ip = _client_ip(request)
    body = await request.json()
    if not _check_admin_key_str(str(body.get("adminKey") or request.headers.get("X-Admin-Key") or "")):
        _record_failed_admin(ip, "/api/admin/inactive/warn")
        return Response(content=json.dumps({"ok": False, "error": "Invalid Admin Key"}), status_code=401, media_type="application/json")
    w = str(body.get("wallet") or "").lower().strip()
    rec = bot.inactive_accounts.get(w)
    if not rec:
        return Response(content=json.dumps({"ok": False, "error": "Account not found."}), status_code=404, media_type="application/json")
    now_dt = datetime.now(timezone.utc)
    rec["status"], rec["warningSentAt"], rec["warningDeadlineAt"] = "WARNING_SENT", now_dt.isoformat(), (now_dt + timedelta(days=30)).isoformat()
    await _save_system_row("SYSTEM_INACTIVE_ACCOUNTS", bot.inactive_accounts)
    _log_security_event("LOW", "INACTIVE_WARNING_SENT", "30-day inactivity warning sent.", ip=ip, wallet=w)
    return {"ok": True, "account": rec}

@app.post("/api/admin/inactive/cancel-warning")
async def admin_cancel_warning(request: Request):
    ip = _client_ip(request)
    body = await request.json()
    if not _check_admin_key_str(str(body.get("adminKey") or request.headers.get("X-Admin-Key") or "")):
        _record_failed_admin(ip, "/api/admin/inactive/cancel-warning")
        return Response(content=json.dumps({"ok": False, "error": "Invalid Admin Key"}), status_code=401, media_type="application/json")
    w = str(body.get("wallet") or "").lower().strip()
    rec = bot.inactive_accounts.get(w)
    if not rec:
        return Response(content=json.dumps({"ok": False, "error": "Account not found."}), status_code=404, media_type="application/json")
    rec["status"], rec["warningSentAt"], rec["warningDeadlineAt"] = "ACTIVE", "", ""
    await _save_system_row("SYSTEM_INACTIVE_ACCOUNTS", bot.inactive_accounts)
    return {"ok": True, "account": rec}

@app.post("/api/admin/inactive/move-charity")
async def admin_move_inactive_to_charity(request: Request):
    ip = _client_ip(request)
    body = await request.json()
    if not _check_admin_key_str(str(body.get("adminKey") or request.headers.get("X-Admin-Key") or "")):
        _record_failed_admin(ip, "/api/admin/inactive/move-charity")
        return Response(content=json.dumps({"ok": False, "error": "Invalid Admin Key"}), status_code=401, media_type="application/json")
    w, amt = str(body.get("wallet") or "").lower().strip(), max(0.0, round(float(body.get("amountUsdt") or 0.0), 4))
    rec = bot.inactive_accounts.get(w)
    if not rec or rec.get("status") != "WARNING_SENT" or amt <= 0:
        return Response(content=json.dumps({"ok": False, "error": "Send 30-day warning first and enter amount > 0."}), status_code=400, media_type="application/json")
    rec["status"], rec["movedAmountUsdt"], rec["movedAt"] = "CHARITY_MOVED", amt, datetime.now(timezone.utc).isoformat()
    bot.charity_5pct_pool = round(bot.charity_5pct_pool + amt, 6)
    await _save_system_row("SYSTEM_INACTIVE_ACCOUNTS", bot.inactive_accounts)
    asyncio.create_task(bot.db_sync_state(force=True))
    _log_security_event("MEDIUM", "INACTIVE_MOVED_CHARITY", f"Moved ${amt:.2f} USDT inactive ledger balance to Charity Reserve.", ip=ip, wallet=w)
    return {"ok": True, "account": rec, "charityPool": round(bot.charity_5pct_pool, 6)}

@app.post("/api/admin/inactive/approve-reclaim")
async def admin_approve_reclaim(request: Request):
    ip = _client_ip(request)
    body = await request.json()
    if not _check_admin_key_str(str(body.get("adminKey") or request.headers.get("X-Admin-Key") or "")):
        _record_failed_admin(ip, "/api/admin/inactive/approve-reclaim")
        return Response(content=json.dumps({"ok": False, "error": "Invalid Admin Key"}), status_code=401, media_type="application/json")
    w = str(body.get("wallet") or "").lower().strip()
    rec = bot.inactive_accounts.get(w)
    if not rec or rec.get("status") != "RECLAIM_PENDING":
        return Response(content=json.dumps({"ok": False, "error": "No pending reclaim request."}), status_code=404, media_type="application/json")
    amt = float(rec.get("movedAmountUsdt") or 0.0)
    bot.charity_5pct_pool = round(max(0.0, bot.charity_5pct_pool - amt), 6)
    rec["status"] = "RECLAIMED"
    rec["reclaimedAt"] = rec["lastActivityAt"] = datetime.now(timezone.utc).isoformat()
    await _save_system_row("SYSTEM_INACTIVE_ACCOUNTS", bot.inactive_accounts)
    asyncio.create_task(bot.db_sync_state(force=True))
    _log_security_event("LOW", "RECLAIM_APPROVED", f"Approved refund of ${amt:.2f} USDT from Charity Reserve.", ip=ip, wallet=w)
    return {"ok": True, "account": rec, "charityPool": round(bot.charity_5pct_pool, 6)}

@app.get("/api/admin/security")
async def admin_get_security(request: Request, adminKey: str = ""):
    ip = _client_ip(request)
    if _is_ip_blocked(ip):
        return Response(content=json.dumps({"ok": False, "error": "IP temporarily locked."}), status_code=429, media_type="application/json")
    if not _check_admin_key_str(str(adminKey or request.headers.get("X-Admin-Key") or "")):
        _record_failed_admin(ip, "/api/admin/security")
        return Response(content=json.dumps({"ok": False, "error": "Invalid Admin Key"}), status_code=401, media_type="application/json")
    active_blocks = {k: int(v - time.time()) for k, v in bot.blocked_ips.items() if v > time.time()}
    return {"ok": True, "sentinelStatus": bot.sentinel_status, "logs": list(reversed(bot.security_logs[-80:])), "frozenWallets": bot.frozen_wallets, "blockedIps": active_blocks}

@app.post("/api/admin/security/freeze")
async def admin_freeze_wallet(request: Request):
    ip = _client_ip(request)
    body = await request.json()
    if not _check_admin_key_str(str(body.get("adminKey") or request.headers.get("X-Admin-Key") or "")):
        _record_failed_admin(ip, "/api/admin/security/freeze")
        return Response(content=json.dumps({"ok": False, "error": "Invalid Admin Key"}), status_code=401, media_type="application/json")
    w, freeze = str(body.get("wallet") or "").lower().strip(), bool(body.get("freeze", True))
    if not (w.startswith("0x") and len(w) == 42):
        return Response(content=json.dumps({"ok": False, "error": "Invalid wallet address."}), status_code=400, media_type="application/json")
    if freeze:
        reason = str(body.get("reason") or "Security review hold").strip()[:160]
        bot.frozen_wallets[w] = {"reason": reason, "frozenAt": datetime.now(timezone.utc).isoformat()}
        _log_security_event("HIGH", "WALLET_FROZEN", f"Frozen inside app: {reason}", ip=ip, wallet=w)
    else:
        bot.frozen_wallets.pop(w, None)
        _log_security_event("LOW", "WALLET_UNFROZEN", "Wallet unfrozen by admin.", ip=ip, wallet=w)
    await _save_system_row("SYSTEM_FROZEN_WALLETS", bot.frozen_wallets)
    return {"ok": True, "frozenWallets": bot.frozen_wallets}

@app.post("/api/admin/security/unblock-ip")
async def admin_unblock_ip(request: Request):
    body = await request.json()
    if not _check_admin_key_str(str(body.get("adminKey") or request.headers.get("X-Admin-Key") or "")):
        return Response(content=json.dumps({"ok": False, "error": "Invalid Admin Key"}), status_code=401, media_type="application/json")
    target_ip = str(body.get("ip") or "").strip()
    bot.blocked_ips.pop(target_ip, None)
    bot.failed_admin_attempts.pop(target_ip, None)
    _log_security_event("LOW", "IP_UNBLOCKED", f"Admin unblocked IP {target_ip}.", ip=target_ip)
    return {"ok": True}

@app.post("/api/admin/security/clear-logs")
async def admin_clear_security_logs(request: Request):
    body = await request.json()
    if not _check_admin_key_str(str(body.get("adminKey") or request.headers.get("X-Admin-Key") or "")):
        return Response(content=json.dumps({"ok": False, "error": "Invalid Admin Key"}), status_code=401, media_type="application/json")
    bot.security_logs = []
    await _save_system_row("SYSTEM_SECURITY_LOGS", [])
    return {"ok": True}

async def run_security_sentinel_watchdog():
    while True:
        try:
            issues = []
            if not math.isfinite(float(bot.live_price or 0)) or float(bot.live_price or 0) < 0:
                issues.append("Abnormal live_price detected")
            if float(bot.usdt_balance or 0) < -0.01 or float(bot.charity_5pct_pool or 0) < -0.01:
                issues.append("Negative pool/balance integrity anomaly")
            if issues:
                bot.sentinel_status["anomalies"] = int(bot.sentinel_status.get("anomalies", 0)) + 1
                bot.sentinel_status["lastMessage"] = "; ".join(issues)
                bot.is_paused = True
                _log_security_event("CRITICAL", "INTEGRITY_ALERT", f"Watchdog auto-paused bots: {'; '.join(issues)}")
                await manager.broadcast(bot.get_state())
            else:
                bot.sentinel_status["lastMessage"] = "Integrity OK — monitoring active"
            bot.sentinel_status["lastCheck"] = datetime.now(timezone.utc).isoformat()
        except Exception:
            pass
        await asyncio.sleep(30)

@app.get("/api/tts")
async def get_tts_audio(text: str = "Scanning live market orderflow"):
    import urllib.parse
    clean_text = " ".join(str(text or "").replace("_", " ").strip().split())[:450]
    if not clean_text:
        clean_text = "Scanning live market orderflow."
    chunks = []
    cur = ""
    for w in clean_text.split(" "):
        if len(cur) + len(w) + 1 <= 180:
            cur = (cur + " " + w).strip()
        else:
            if cur:
                chunks.append(cur)
            cur = w
    if cur:
        chunks.append(cur)
    audio_parts = []
    timeout = aiohttp.ClientTimeout(total=10)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        for chunk in chunks:
            q = urllib.parse.quote(chunk)
            tts_url = f"https://translate.google.com/translate_tts?ie=UTF-8&client=tw-ob&tl=en&q={q}"
            try:
                async with session.get(tts_url) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        if data:
                            audio_parts.append(data)
            except Exception:
                pass
    if audio_parts:
        return Response(
            content=b"".join(audio_parts),
            media_type="audio/mpeg",
            headers={"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"}
        )
    return Response(status_code=204)

@app.get("/api/auth/nonce/{wallet}")
async def get_auth_nonce(wallet: str):
    w_raw = str(wallet or "").strip()
    if not w_raw or not Web3.is_address(w_raw):
        return {"success": False, "error": "Valid wallet required"}
    w_cs = Web3.to_checksum_address(w_raw)
    w_low = w_cs.lower()
    nonce = uuid.uuid4().hex
    now_ts = int(time.time())
    msg_text = f"Shine Protocol Auth\nWallet: {w_cs}\nNonce: {nonce}\nIssued: {now_ts}"
    auth_nonces[w_low] = {"message": msg_text, "expires": now_ts + 300}
    return {"success": True, "nonce": nonce, "message": msg_text}

@app.post("/api/auth/verify")
async def verify_auth_signature(request: Request):
    try:
        body = await request.json()
        w_raw = str(body.get("wallet") or "").strip()
        sig = str(body.get("signature") or "").strip()
        if not w_raw or not Web3.is_address(w_raw) or not sig:
            return {"success": False, "error": "Wallet and signature required"}
        if not w3_deploy:
            return {"success": False, "error": "Web3 signature verifier unavailable"}
        w_low = w_raw.lower()
        entry = auth_nonces.pop(w_low, None)
        if not entry or int(entry.get("expires", 0)) < int(time.time()):
            return {"success": False, "error": "Nonce expired or missing"}
        from eth_account.messages import encode_defunct
        recovered = w3_deploy.eth.account.recover_message(encode_defunct(text=entry["message"]), signature=sig)
        if str(recovered or "").lower() != w_low:
            return {"success": False, "error": "Signature mismatch"}
        tok, exp_ts = create_wallet_session_token(w_low)
        return {"success": True, "sessionToken": tok, "expiresAt": exp_ts, "wallet": w_low}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.post("/api/wallet/change")
async def request_verified_wallet_change(request: Request):
    try:
        body = await request.json()
        old_raw = str(body.get("oldWallet") or "").strip()
        new_raw = str(body.get("newWallet") or "").strip()
        tg_handle = str(body.get("telegram") or "").strip()[:80]
        msg_text = str(body.get("message") or "").strip()
        sig = str(body.get("signature") or "").strip()
        if not old_raw or not new_raw or not Web3.is_address(old_raw) or not Web3.is_address(new_raw):
            return {"success": False, "error": "Valid old and new EVM wallet addresses are required"}
        old_low = old_raw.lower()
        new_low = new_raw.lower()
        if old_low == new_low:
            return {"success": False, "error": "New wallet address must be different from current wallet"}
        if not msg_text or not sig or not w3_deploy:
            return {"success": False, "error": "Signed ownership message from current wallet is required"}
        if f"old: {old_low}" not in msg_text.lower() or f"new: {new_low}" not in msg_text.lower():
            return {"success": False, "error": "Signed payload mismatch"}
        ts_line = ""
        for _ln in msg_text.splitlines():
            if _ln.strip().lower().startswith("timestamp:"):
                ts_line = _ln.split(":", 1)[1].strip()
                break
        if not ts_line:
            return {"success": False, "error": "Signed timestamp is required"}
        try:
            _iso_clean = ts_line[:-1] + "+00:00" if ts_line.endswith("Z") else ts_line
            _signed_dt = datetime.fromisoformat(_iso_clean)
            if _signed_dt.tzinfo is None:
                _signed_dt = _signed_dt.replace(tzinfo=timezone.utc)
            if abs((datetime.now(timezone.utc) - _signed_dt).total_seconds()) > 600:
                return {"success": False, "error": "Signed wallet change request expired"}
        except Exception:
            return {"success": False, "error": "Invalid signed timestamp format"}
        sig_key = sig.lower()
        if sig_key in getattr(bot, "used_wallet_change_sigs", set()):
            return {"success": False, "error": "Signature already used"}
        from eth_account.messages import encode_defunct
        recovered = w3_deploy.eth.account.recover_message(encode_defunct(text=msg_text), signature=sig)
        if str(recovered or "").lower() != old_low:
            return {"success": False, "error": "Only the verified owner of the old wallet can authorize a receiving wallet change"}
        if not hasattr(bot, "used_wallet_change_sigs"):
            bot.used_wallet_change_sigs = set()
        bot.used_wallet_change_sigs.add(sig_key)
        bot.wallet_payout_overrides[old_low] = new_low
        if old_low in bot.wallet_manual_pnl:
            bot.wallet_manual_pnl[new_low] = round(bot.wallet_manual_pnl.get(new_low, 0.0) + bot.wallet_manual_pnl.pop(old_low, 0.0), 4)
        for col in (bot.wallet_active_positions, bot.wallet_open_orders, bot.auto_loops, bot.manual_trades_history):
            for item in col:
                if str(item.get("wallet") or "").lower() == old_low:
                    item["wallet"] = new_low
        for sub in getattr(bot, "copy_subscribers", []):
            if str(sub.get("wallet") or "").lower() == old_low:
                sub["wallet"] = new_low
        if old_low in airdrop_user_store:
            old_air = airdrop_user_store.pop(old_low)
            airdrop_user_store[new_low] = old_air
        try:
            session = await bot.get_http_session()
            await session.post(f"{SUPABASE_URL}/rest/v1/active_positions?on_conflict=id", json={
                "id": f"PAYOUT_WALLET_{old_low}",
                "round": 0,
                "sub_trade": 0,
                "label": json.dumps({"oldWallet": old_low, "newWallet": new_low, "telegram": tg_handle, "updatedAt": datetime.now(timezone.utc).isoformat()}),
                "entry_price": 0.0,
                "sol_amount": 0.0,
                "invested": 0.0,
                "is_macro": False,
                "target_price": 0.0
            })
        except Exception:
            pass
        return {"success": True, "oldWallet": old_low, "newWallet": new_low, "message": "Old wallet deactivated for backend payouts; verified receiving wallet updated."}
    except Exception as e:
        return {"success": False, "error": str(e)}

def fetch_onchain_shine_balance(wallet_addr: str):
    if not w3_deploy or not Web3.is_address(wallet_addr) or not Web3.is_address(bot.shine_token_address):
        return None
    try:
        abi = [{"inputs": [{"internalType": "address", "name": "account", "type": "address"}], "name": "balanceOf", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"}]
        token = w3_deploy.eth.contract(address=Web3.to_checksum_address(bot.shine_token_address), abi=abi)
        raw = token.functions.balanceOf(Web3.to_checksum_address(wallet_addr)).call()
        return round(float(raw) / 1e18, 4)
    except Exception:
        return None

@app.get("/api/airdrop/{wallet}")
async def get_airdrop_data(wallet: str):
    w_lower = str(wallet or "").lower().strip()
    onchain_shine = await asyncio.to_thread(fetch_onchain_shine_balance, w_lower)
    if w_lower in airdrop_user_store:
        obj = dict(airdrop_user_store[w_lower])
        if onchain_shine is not None:
            prev_onchain = float(obj.get("lastOnchainShine", onchain_shine))
            delta_onchain = round(onchain_shine - prev_onchain, 4)
            if abs(delta_onchain) > 0.0001:
                obj["shineBalance"] = max(0.0, round(float(obj.get("shineBalance", 0.0)) + delta_onchain, 4))
                obj["lastOnchainShine"] = onchain_shine
                airdrop_user_store[w_lower] = obj
        return obj
    try:
        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
            async with session.get(f"{SUPABASE_URL}/rest/v1/active_positions?id=eq.AIR_{w_lower}") as resp:
                if resp.status == 200:
                    rows = await resp.json()
                    if isinstance(rows, list) and len(rows) > 0:
                        row = rows[0]
                        lbl = str(row.get("label") or "")
                        extra = json.loads(lbl) if lbl.startswith("{") else {}
                        stored_bal = float(row.get("invested") or 0.0)
                        prev_onchain = extra.get("lastOnchainShine", None)
                        if prev_onchain is None:
                            eff_onchain = onchain_shine if onchain_shine is not None else 0.0
                            eff_bal = stored_bal if (stored_bal > 0 or len(extra.get("ordersHistory", [])) > 0) else eff_onchain
                            saved_onchain = eff_onchain
                        else:
                            if onchain_shine is not None:
                                delta_onchain = round(onchain_shine - float(prev_onchain), 4)
                                eff_bal = max(0.0, round(stored_bal + delta_onchain, 4)) if abs(delta_onchain) > 0.0001 else stored_bal
                                saved_onchain = onchain_shine
                            else:
                                eff_bal = stored_bal
                                saved_onchain = float(prev_onchain)
                        obj = {
                            "success": True,
                            "shineBalance": eff_bal,
                            "lastOnchainShine": saved_onchain,
                            "holdings": extra.get("holdings", []),
                            "ordersHistory": extra.get("ordersHistory", []),
                            "realizedProfit": float(row.get("sol_amount") or 0.0),
                            "profit24h": float(row.get("entry_price") or 0.0)
                        }
                        airdrop_user_store[w_lower] = obj
                        return obj
    except Exception:
        pass
    safe_onchain = onchain_shine if onchain_shine is not None else 0.0
    return {"success": True, "shineBalance": safe_onchain, "lastOnchainShine": safe_onchain, "holdings": [], "ordersHistory": [], "realizedProfit": 0.0, "profit24h": 0.0}

async def persist_airdrop_user(w_lower, obj):
    airdrop_user_store[w_lower] = obj
    try:
        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
            await session.post(f"{SUPABASE_URL}/rest/v1/active_positions?on_conflict=id", json={
                "id": f"AIR_{w_lower}",
                "round": 0,
                "sub_trade": 0,
                "label": json.dumps({"holdings": obj.get("holdings", []), "ordersHistory": obj.get("ordersHistory", [])[:100], "lastOnchainShine": float(obj.get("lastOnchainShine", 0.0))}),
                "entry_price": float(obj.get("profit24h", 0.0)),
                "sol_amount": float(obj.get("realizedProfit", 0.0)),
                "invested": float(obj.get("shineBalance", 0.0)),
                "is_macro": False,
                "target_price": 0.0
            })
    except Exception:
        pass

airdrop_wallet_locks = {}

async def credit_owner_shine_fee(fee_amt):
    if fee_amt <= 0:
        return
    async with get_airdrop_lock(bot.root_owner_address):
        bot.owner_shine_fee_pool = round(bot.owner_shine_fee_pool + fee_amt, 6)
        owner_obj = await get_airdrop_data(bot.root_owner_address)
        owner_obj["shineBalance"] = round(float(owner_obj.get("shineBalance", 0.0)) + fee_amt, 6)
        await persist_airdrop_user(bot.root_owner_address, owner_obj)
        asyncio.create_task(bot.db_save_global_div_state())

def get_airdrop_lock(w_lower):
    lk = airdrop_wallet_locks.get(w_lower)
    if lk is None:
        lk = asyncio.Lock()
        airdrop_wallet_locks[w_lower] = lk
    return lk

@app.post("/api/airdrop/buy")
async def airdrop_buy_product(request: Request):
    try:
        body = await request.json()
        wallet = str(body.get("wallet") or "").lower().strip()
        prod_id = str(body.get("prodId") or "").strip()
        qty = min(1000, max(1, int(body.get("qty") or 1)))
        if not wallet or not Web3.is_address(wallet):
            return {"success": False, "error": "Valid wallet required"}
        s_tok = extract_session_token(request) or str(body.get("sessionToken") or "").strip()
        if REQUIRE_WALLET_AUTH and not verify_wallet_session_token(s_tok, wallet):
            return {"success": False, "error": "Wallet session signature required"}
        async with get_airdrop_lock(wallet):
            return await _airdrop_buy_locked(wallet, prod_id, qty)
    except Exception as e:
        return {"success": False, "error": str(e)}

async def _airdrop_buy_locked(wallet, prod_id, qty):
    try:
        prod = next((p for p in bot.commodity_products if p["id"] == prod_id), None)
        if not prod:
            return {"success": False, "error": "Product not found"}

        user_data = await get_airdrop_data(wallet)
        cur_bal = float(user_data.get("shineBalance", 0.0))
        exec_price = round(float(prod["currentPrice"]) * 1.001, 4)
        gross_cost = round(exec_price * qty, 6)
        fee = round(gross_cost * 0.001, 6)
        total_cost = round(gross_cost + fee, 6)
        if cur_bal < total_cost:
            return {"success": False, "error": f"Insufficient SHINE. Required: {total_cost:.4f}, Available: {cur_bal:.2f}"}

        now_dt = datetime.now(timezone.utc)
        now_ts = now_dt.timestamp()
        user_data["shineBalance"] = round(cur_bal - total_cost, 6)
        holdings = list(user_data.get("holdings", []))
        hold_item = {
            "holdId": "H_" + str(uuid.uuid4())[:8],
            "prodId": prod["id"],
            "name": prod["name"],
            "buyPrice": exec_price,
            "qty": qty,
            "boughtAtTs": now_ts,
            "time": now_dt.strftime("%H:%M:%S")
        }
        holdings.append(hold_item)
        user_data["holdings"] = holdings
        orders_hist = list(user_data.get("ordersHistory", []))
        orders_hist.insert(0, {
            "type": "BUY",
            "name": prod["name"],
            "price": exec_price,
            "fee": fee,
            "total": total_cost,
            "profit": 0.0,
            "time": now_dt.strftime("%H:%M:%S")
        })
        user_data["ordersHistory"] = orders_hist[:100]

        base = float(prod["basePrice"])
        prod["currentPrice"] = round(min(base * 1.35, float(prod["currentPrice"]) * 1.002), 4)
        prod["change24h"] = round(((prod["currentPrice"] - base) / base) * 100.0, 2)
        if prod["currentPrice"] > prod["high24h"]:
            prod["high24h"] = prod["currentPrice"]
        prod["volume"] = int(prod["volume"]) + qty

        await persist_airdrop_user(wallet, user_data)
        await credit_owner_shine_fee(fee)
        asyncio.create_task(bot.db_save_commodity_state())
        return {**user_data, "execPrice": exec_price, "fee": fee, "totalCost": total_cost}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.post("/api/airdrop/sell")
async def airdrop_sell_product(request: Request):
    try:
        body = await request.json()
        wallet = str(body.get("wallet") or "").lower().strip()
        idx = int(body.get("index", -1))
        hold_id = str(body.get("holdId") or "").strip()
        if not wallet or not Web3.is_address(wallet):
            return {"success": False, "error": "Valid wallet required"}
        s_tok = extract_session_token(request) or str(body.get("sessionToken") or "").strip()
        if REQUIRE_WALLET_AUTH and not verify_wallet_session_token(s_tok, wallet):
            return {"success": False, "error": "Wallet session signature required"}
        async with get_airdrop_lock(wallet):
            return await _airdrop_sell_locked(wallet, idx, hold_id)
    except Exception as e:
        return {"success": False, "error": str(e)}

async def _airdrop_sell_locked(wallet, idx, hold_id):
    try:
        user_data = await get_airdrop_data(wallet)
        holdings = list(user_data.get("holdings", []))
        item = None
        target_idx = -1
        if hold_id:
            for i, h in enumerate(holdings):
                if h.get("holdId") == hold_id:
                    item = h
                    target_idx = i
                    break
        if item is None and 0 <= idx < len(holdings):
            item = holdings[idx]
            target_idx = idx
        if item is None:
            return {"success": False, "error": "Holding not found"}

        now_dt = datetime.now(timezone.utc)
        now_ts = now_dt.timestamp()
        bought_ts = float(item.get("boughtAtTs") or 0.0)
        if bought_ts > 0 and (now_ts - bought_ts) < 60.0:
            wait_sec = int(60.0 - (now_ts - bought_ts)) + 1
            return {"success": False, "error": f"Anti-cheat hold guard active: Please wait {wait_sec}s before selling."}

        prod = next((p for p in bot.commodity_products if p["id"] == item.get("prodId")), None)
        market_p = float(prod["currentPrice"]) if prod else float(item.get("buyPrice", 0.0))
        exec_price = round(market_p * 0.999, 4)
        qty = int(item.get("qty", 1))
        gross_ret = round(exec_price * qty, 6)
        fee = round(gross_ret * 0.001, 6)
        net_ret = round(gross_ret - fee, 6)
        buy_cost = float(item.get("buyPrice", 0.0)) * qty
        net_profit = round(net_ret - buy_cost, 4)

        holdings.pop(target_idx)
        user_data["holdings"] = holdings
        user_data["shineBalance"] = round(float(user_data.get("shineBalance", 0.0)) + net_ret, 6)
        user_data["realizedProfit"] = round(float(user_data.get("realizedProfit", 0.0)) + net_profit, 4)
        user_data["profit24h"] = round(float(user_data.get("profit24h", 0.0)) + net_profit, 4)
        orders_hist = list(user_data.get("ordersHistory", []))
        orders_hist.insert(0, {
            "type": "SELL",
            "name": item.get("name", "Product"),
            "price": exec_price,
            "fee": fee,
            "total": net_ret,
            "profit": net_profit,
            "time": now_dt.strftime("%H:%M:%S")
        })
        user_data["ordersHistory"] = orders_hist[:100]

        if prod:
            base = float(prod["basePrice"])
            prod["currentPrice"] = round(max(base * 0.75, float(prod["currentPrice"]) * 0.998), 4)
            prod["change24h"] = round(((prod["currentPrice"] - base) / base) * 100.0, 2)
            if prod["currentPrice"] < prod["low24h"]:
                prod["low24h"] = prod["currentPrice"]

        await persist_airdrop_user(wallet, user_data)
        await credit_owner_shine_fee(fee)
        asyncio.create_task(bot.db_save_commodity_state())
        return {**user_data, "execPrice": exec_price, "fee": fee, "netReturn": net_ret, "netProfit": net_profit}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.post("/api/airdrop/physical-claim")
async def airdrop_physical_claim(request: Request):
    try:
        body = await request.json()
        wallet = str(body.get("wallet") or "").lower().strip()
        idx = int(body.get("index", -1))
        hold_id = str(body.get("holdId") or "").strip()
        full_name = str(body.get("fullName") or body.get("accountName") or "Shine Member").strip()
        phone = str(body.get("phone") or "").strip()
        ship_addr = str(body.get("address") or "").strip()
        prod_override = str(body.get("productName") or "").strip()
        courier_mode = str(body.get("courier") or "TCS").strip()
        claim_qty = max(1, int(body.get("quantity") or 1))
        if not wallet or not Web3.is_address(wallet) or not phone or not ship_addr:
            return {"success": False, "error": "Valid wallet, mobile no and shipping address are required"}
        s_tok = extract_session_token(request) or str(body.get("sessionToken") or "").strip()
        if REQUIRE_WALLET_AUTH and not verify_wallet_session_token(s_tok, wallet):
            return {"success": False, "error": "Wallet session signature required"}
        async with get_airdrop_lock(wallet):
            return await _airdrop_physical_claim_locked(wallet, idx, hold_id, full_name, phone, ship_addr, prod_override, courier_mode, claim_qty)
    except Exception as e:
        return {"success": False, "error": str(e)}

async def _airdrop_physical_claim_locked(wallet, idx, hold_id, full_name, phone, ship_addr, prod_override="", courier_mode="TCS", claim_qty=1):
    try:
        user_data = await get_airdrop_data(wallet)
        holdings = list(user_data.get("holdings", []))
        item = None
        target_idx = -1
        if hold_id:
            for i, h in enumerate(holdings):
                if h.get("holdId") == hold_id:
                    item = h
                    target_idx = i
                    break
        if item is None and 0 <= idx < len(holdings):
            item = holdings[idx]
            target_idx = idx
        if item is None:
            return {"success": False, "error": "Holding not found"}

        use_qty = min(int(item.get("qty", 1)), max(1, int(claim_qty or 1)))
        prod_label = prod_override or item.get("name", "Product")
        item["claimStatus"] = "COMING_SOON"
        holdings[target_idx] = item
        user_data["holdings"] = holdings
        await persist_airdrop_user(wallet, user_data)
        return {**user_data, "claimId": "COMING_SOON", "statusMessage": "Coming Soon"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/manual-vault/info/{wallet}")
async def get_manual_vault_info(wallet: str):
    w_raw = str(wallet or "").strip()
    if not Web3.is_address(w_raw):
        return {"success": False, "error": "Invalid wallet address"}
    balances = await asyncio.to_thread(bot.fetch_vault_manual_balances_sync, w_raw)
    bnb_pool = 0.0
    try:
        if w3_deploy and Web3.is_address(bot.shine_vault_address):
            bnb_pool = round(float(w3_deploy.eth.get_balance(Web3.to_checksum_address(bot.shine_vault_address))) / 1e18, 6)
    except Exception:
        pass
    bot.recalc_manual_balance(w_raw)
    return {
        "success": True,
        "wallet": w_raw.lower(),
        "vaultAddress": bot.shine_vault_address,
        "balances": balances,
        "tokenMap": bot.get_manual_token_map(),
        "tokenPrices": bot.token_prices,
        "vaultBnbGas": bnb_pool,
        "feeBps": bot.manual_vault_fee_bps
    }

@app.get("/api/trading/principal-preview/{wallet}")
async def get_principal_claim_preview(wallet: str):
    w_raw = str(wallet or "").strip()
    if not Web3.is_address(w_raw):
        return {"success": False, "error": "Invalid wallet address"}
    w_low = w_raw.lower()
    if w_low == bot.root_owner_address:
        return {"success": True, "wallet": w_low, "releasableUsd": 0.0, "v1LockedUsd": 8.0, "lossAdjustmentUsd": 0.0, "netPayoutUsdt": 0.0, "resetSlotsCount": 0}
    all_slot_rows = await asyncio.to_thread(bot.fetch_onchain_all_slots)
    all_uniq = {}
    user_slots = {}
    for r in (all_slot_rows or []):
        rw = str(r.get("wallet_address") or "").lower().strip()
        prog_l = f"{r.get('program')}_{r.get('level')}"
        ep_c = (bot.user_claim_epochs or {}).get(rw) or {}
        if ep_c.get("principalReset") and prog_l in (ep_c.get("claimedSlotKeys") or []):
            continue
        sk = f"{rw}_{prog_l}"
        c_val = float(r.get("cost") or 0.0)
        if rw and rw != bot.root_owner_address:
            all_uniq[sk] = c_val
        if rw == w_low:
            user_slots[prog_l] = c_val
    releasable = sum(c * 0.80 for k, c in user_slots.items() if k != "V1_1")
    v1_locked = 8.0 if "V1_1" in user_slots else 0.0
    user_total_cap = releasable + v1_locked
    denom = max(bot.total_user_capital, round((sum(all_uniq.values()) * 0.80) + bot.owner_real_capital, 2))
    share_ratio = min(1.0, releasable / denom) if (releasable > 0 and denom > 0) else 0.0

    reg_pos = [p for p in bot.active_positions if not p.get("isMacro", False)]
    vip_pos = [p for k in bot.vip_bot_positions for p in bot.vip_bot_positions[k]]
    all_open = reg_pos + bot.micro_positions + bot.killer2_positions + bot.killer3_positions + bot.hyper_positions + bot.singularity_positions + vip_pos
    open_sol = sum(float(p.get("solAmount", 0.0)) for p in all_open)
    open_inv = sum(float(p.get("invested", 0.0)) for p in all_open)
    pool_unrealized = ((open_sol * bot.live_price) - open_inv) if (open_sol > 0 and bot.live_price > 0) else 0.0
    loss_adj = round(max(0.0, -pool_unrealized) * share_ratio, 4)
    slip_adj = round((open_inv * share_ratio) * 0.003, 4) if open_sol > 0 else 0.0
    net_payout = max(0.0, round(releasable - loss_adj - slip_adj, 4))
    reset_count = len([k for k in user_slots if k != "V1_1"])
    return {
        "success": True,
        "wallet": w_low,
        "totalUserCapUsd": round(user_total_cap, 2),
        "v1LockedUsd": round(v1_locked, 2),
        "releasableUsd": round(releasable, 4),
        "lossAdjustmentUsd": round(loss_adj + slip_adj, 4),
        "netPayoutUsdt": net_payout,
        "resetSlotsCount": reset_count,
        "openSolToClose": round(open_sol * share_ratio, 4)
    }

@app.post("/api/trading/principal-claim-voucher")
async def create_principal_claim_voucher(request: Request):
    if not w3_deploy or not BOT_EXECUTOR_KEY:
        return {"error": "Server principal signer not configured"}
    try:
        from eth_account.messages import encode_defunct
        body = await request.json()
        wallet_raw = str(body.get("wallet") or "").strip()
        if not Web3.is_address(wallet_raw):
            return {"error": "Invalid wallet address"}
        s_tok = extract_session_token(request) or str(body.get("sessionToken") or "").strip()
        if REQUIRE_WALLET_AUTH and not verify_wallet_session_token(s_tok, wallet_raw.lower()):
            return {"error": "Wallet session signature required"}
        prev = await get_principal_claim_preview(wallet_raw)
        if not prev.get("success") or float(prev.get("netPayoutUsdt", 0.0)) <= 0.0:
            return {"error": "No releasable capital above V1 ($8) base slot"}
        net_payout = float(prev["netPayoutUsdt"])
        vault_cs = Web3.to_checksum_address(bot.shine_vault_address)
        user_cs = Web3.to_checksum_address(wallet_raw)
        v_abi = [{"inputs": [{"internalType": "address", "name": "", "type": "address"}], "name": "principalClaimNonce", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"}]
        vc = w3_deploy.eth.contract(address=vault_cs, abi=v_abi)
        nonce_val = int(vc.functions.principalClaimNonce(user_cs).call())
        payout_wei = int(round(net_payout * 10**6)) * 10**12
        try:
            chain_id = int(w3_deploy.eth.chain_id)
        except Exception:
            chain_id = 56 if IS_MAINNET else 97
        deadline = int(datetime.now(timezone.utc).timestamp()) + 600
        raw_hash = Web3.solidity_keccak(
            ["address", "uint256", "address", "uint256", "uint256", "uint256", "string"],
            [vault_cs, chain_id, user_cs, payout_wei, nonce_val, deadline, "PRINCIPAL_CLAIM"]
        )
        signed = w3_deploy.eth.account.sign_message(encode_defunct(primitive=raw_hash), private_key=BOT_EXECUTOR_KEY)
        sig_hex = signed.signature.hex()
        if not sig_hex.startswith("0x"):
            sig_hex = "0x" + sig_hex
        return {
            "payoutUsdt": net_payout,
            "payoutWei": str(payout_wei),
            "nonce": nonce_val,
            "deadline": deadline,
            "signature": sig_hex,
            "preview": prev
        }
    except Exception as e:
        return {"error": str(e)}

@app.post("/api/trading/principal-claim-confirm")
async def confirm_principal_claim(request: Request):
    try:
        body = await request.json()
        wallet_raw = str(body.get("wallet") or "").strip()
        tx_hash = str(body.get("txHash") or "").strip()
        if not Web3.is_address(wallet_raw) or not tx_hash.startswith("0x") or len(tx_hash) != 66:
            return {"success": False, "error": "Valid wallet and txHash required"}
        w_low = wallet_raw.lower()
        s_tok = extract_session_token(request) or str(body.get("sessionToken") or "").strip()
        if REQUIRE_WALLET_AUTH and not verify_wallet_session_token(s_tok, w_low):
            return {"success": False, "error": "Wallet session signature required"}
        tx_low = tx_hash.lower()
        if tx_low in getattr(bot, "used_principal_txs", set()):
            return {"success": False, "error": "Transaction already processed"}
        if w3_deploy:
            receipt = await asyncio.to_thread(w3_deploy.eth.get_transaction_receipt, tx_hash)
            st_val = receipt.get("status", 0) if isinstance(receipt, dict) else getattr(receipt, "status", 0)
            if not receipt or int(st_val or 0) != 1:
                return {"success": False, "error": "On-chain claim transaction failed or pending"}
            tx_to = str(receipt.get("to") if isinstance(receipt, dict) else getattr(receipt, "to", "")).lower()
            if tx_to != bot.shine_vault_address.lower():
                return {"success": False, "error": "Transaction target mismatch"}
            tx_from = str((receipt.get("from") if isinstance(receipt, dict) else getattr(receipt, "from", "")) or "").lower()
            if not tx_from:
                try:
                    tx_obj = await asyncio.to_thread(w3_deploy.eth.get_transaction, tx_hash)
                    tx_from = str((tx_obj.get("from") if isinstance(tx_obj, dict) else getattr(tx_obj, "from", "")) or "").lower()
                except Exception:
                    tx_from = ""
            if tx_from != w_low:
                return {"success": False, "error": "Transaction sender does not match wallet"}
            claim_topic0 = Web3.keccak(text="BotPrincipalClaimed(address,uint256,uint256)").hex().lower()
            if not claim_topic0.startswith("0x"):
                claim_topic0 = "0x" + claim_topic0
            expected_topic1 = "0x" + w_low[2:].rjust(64, "0")
            matched_event = False
            logs_list = receipt.get("logs") if isinstance(receipt, dict) else (getattr(receipt, "logs", []) or [])
            for lg in logs_list:
                lg_addr = str((lg.get("address") if isinstance(lg, dict) else getattr(lg, "address", "")) or "").lower()
                if lg_addr != bot.shine_vault_address.lower():
                    continue
                topics = lg.get("topics") if isinstance(lg, dict) else (getattr(lg, "topics", []) or [])
                if len(topics) >= 2:
                    t0 = topics[0].hex().lower() if hasattr(topics[0], "hex") else str(topics[0]).lower()
                    t1 = topics[1].hex().lower() if hasattr(topics[1], "hex") else str(topics[1]).lower()
                    if not t0.startswith("0x"):
                        t0 = "0x" + t0
                    if not t1.startswith("0x"):
                        t1 = "0x" + t1
                    if t0 == claim_topic0 and t1 == expected_topic1:
                        matched_event = True
                        break
            if not matched_event:
                return {"success": False, "error": "BotPrincipalClaimed event not found for wallet"}
        if not hasattr(bot, "used_principal_txs"):
            bot.used_principal_txs = set()
        bot.used_principal_txs.add(tx_low)
        claimed_usd = 0.0
        if w3_deploy and bot.shine_vault_address:
            try:
                v_c = w3_deploy.eth.contract(
                    address=Web3.to_checksum_address(bot.shine_vault_address),
                    abi=[{"inputs": [{"internalType": "address", "name": "", "type": "address"}], "name": "claimedTradingProfit", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"}]
                )
                claimed_usd = float(v_c.functions.claimedTradingProfit(Web3.to_checksum_address(wallet_raw)).call()) / 1e18
            except Exception:
                claimed_usd = 0.0
        prev_claim_preview = await get_principal_claim_preview(wallet_raw)
        open_close_sol = float(prev_claim_preview.get("openSolToClose") or 0.0) if isinstance(prev_claim_preview, dict) else 0.0
        if open_close_sol > 0.001 and bot.live_price > 0:
            rem_to_close = open_close_sol
            for pos_grp in [bot.active_positions, bot.hyper_positions, bot.micro_positions, bot.killer2_positions, bot.killer3_positions, bot.singularity_positions] + list(bot.vip_bot_positions.values()):
                for p_item in list(pos_grp):
                    if rem_to_close <= 0:
                        break
                    p_sol = float(p_item.get("solAmount") or 0.0)
                    p_inv = float(p_item.get("invested") or 0.0)
                    if p_sol <= 0:
                        continue
                    if p_sol <= rem_to_close:
                        pos_grp.remove(p_item)
                        rem_to_close -= p_sol
                    else:
                        ratio_left = (p_sol - rem_to_close) / p_sol
                        p_item["solAmount"] = round(p_sol * ratio_left, 4)
                        p_item["invested"] = round(p_inv * ratio_left, 2)
                        rem_to_close = 0.0
            asyncio.create_task(bot.dispatch_dex_swap(False, open_close_sol, 0.0))
            bot.sync_portfolio_totals()
        prev_ep = bot.user_claim_epochs.get(w_low) or {}
        prev_base = float(prev_ep.get("baseUserEarned") or 0.0)
        cur_slots = await asyncio.to_thread(bot.fetch_onchain_all_slots)
        claimed_keys = sorted(set(list(prev_ep.get("claimedSlotKeys") or []) + [
            f"{s.get('program')}_{s.get('level')}"
            for s in (cur_slots or [])
            if str(s.get("wallet_address") or "").lower() == w_low and f"{s.get('program')}_{s.get('level')}" != "V1_1"
        ]))
        ep_obj = {
            "epochIso": datetime.now(timezone.utc).isoformat()[:19],
            "baseUserEarned": round(max(prev_base, claimed_usd), 6),
            "principalReset": True,
            "claimedSlotKeys": claimed_keys,
        }
        bot.user_claim_epochs[w_low] = ep_obj
        if hasattr(bot, "cached_onchain_slots"):
            bot.cached_onchain_slots["ts"] = 0.0
        ep_row = {"id": f"CLAIM_EPOCH_{w_low}", "round": 0, "sub_trade": 0, "label": json.dumps(ep_obj), "entry_price": 0.0, "sol_amount": 0.0, "invested": 0.0, "is_macro": False, "target_price": 0.0}
        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
            await session.post(f"{SUPABASE_URL}/rest/v1/active_positions?on_conflict=id", json=ep_row)
            real_slots_cap = await bot.fetch_real_vault_capital_from_slots(session)
        if real_slots_cap is not None:
            bot.total_user_capital = round(real_slots_cap + bot.owner_real_capital, 2)
        bot.recalc_bot_usdt_balance()
        await bot.db_sync_state(force=True)
        await manager.broadcast("")
        return {"success": True, "totalCapital": bot.total_user_capital, "usdtBalance": round(bot.usdt_balance, 2)}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.post("/api/trading/claim-voucher")
async def create_claim_voucher(request: Request):
    if not w3_deploy or not BOT_EXECUTOR_KEY:
        return {"error": "Server claim signer not configured"}
    try:
        from eth_account.messages import encode_defunct
        body = await request.json()
        wallet_raw = str(body.get("wallet") or "").strip()
        if not Web3.is_address(wallet_raw):
            return {"error": "Invalid wallet address"}
        w_lower = wallet_raw.lower()
        s_tok = extract_session_token(request) or str(body.get("sessionToken") or "").strip()
        if REQUIRE_WALLET_AUTH and not verify_wallet_session_token(s_tok, w_lower):
            return {"error": "Wallet session signature required"}
        user_addr = Web3.to_checksum_address(wallet_raw)
        vault_addr = Web3.to_checksum_address(bot.shine_vault_address)

        user_slot_cost = 0.0
        direct_team_cost = 0.0
        onchain_info = await asyncio.to_thread(bot.fetch_onchain_registered_members)
        onchain_wallets = onchain_info.get("wallets") or set()
        upline_map = onchain_info.get("upline_map") or {}
        direct_wallets = {dw for dw, up in upline_map.items() if up == w_lower and dw != w_lower}
        cutoff_prefix = str(bot.contract_deploy_iso or "2026-12-01T04:00:00")[:19]

        all_slot_rows = await asyncio.to_thread(bot.fetch_onchain_all_slots)
        if all_slot_rows is None:
            all_slot_rows = []
        user_uniq = {}
        team_uniq = {}
        all_uniq = {}
        v1_l4_eligible = {bot.root_owner_address}
        user_join_iso = cutoff_prefix
        team_join_iso = cutoff_prefix
        if isinstance(all_slot_rows, list):
            for r in all_slot_rows:
                rw = str(r.get("wallet_address") or "").lower().strip()
                act_at = str(r.get("activated_at") or "")
                if onchain_wallets and rw not in onchain_wallets:
                    continue
                prog_l = f"{r.get('program')}_{r.get('level')}"
                ep_c = (bot.user_claim_epochs or {}).get(rw) or {}
                if ep_c.get("principalReset") and prog_l in (ep_c.get("claimedSlotKeys") or []):
                    continue
                sk = f"{rw}_{prog_l}"
                c_val = float(r.get("cost") or 0.0)
                if str(r.get("program")) == "V1" and int(r.get("level") or 0) == 4:
                    v1_l4_eligible.add(rw)
                if rw and rw != bot.root_owner_address:
                    all_uniq[sk] = c_val
                if rw == w_lower:
                    user_uniq[sk] = c_val
                    if act_at and (user_join_iso == cutoff_prefix or act_at[:19] < user_join_iso):
                        user_join_iso = act_at[:19]
                elif rw in direct_wallets:
                    team_uniq[sk] = c_val
                    if act_at and (team_join_iso == cutoff_prefix or act_at[:19] < team_join_iso):
                        team_join_iso = act_at[:19]
        user_slot_cost = sum(user_uniq.values())
        direct_team_cost = sum(team_uniq.values())
        all_real_cap = round((sum(all_uniq.values()) * 0.80) + bot.owner_real_capital, 2)

        denom = max(bot.total_user_capital, all_real_cap)
        if denom <= 0.0:
            return {"error": "No active vault capital"}
        if w_lower == bot.root_owner_address:
            user_cap = bot.owner_real_capital
        else:
            user_cap = user_slot_cost * 0.80
        scale_ratio = min(1.0, user_cap / denom) if (user_cap > 0 and denom > 0) else 0.0
        team_cap = direct_team_cost * 0.80
        team_scale = min(1.0, team_cap / denom) if (team_cap > 0 and denom > 0) else 0.0

        ep_info = bot.user_claim_epochs.get(w_lower) or {}
        ep_iso = str(ep_info.get("epochIso") or "")[:19]
        ep_base_earned = float(ep_info.get("baseUserEarned") or 0.0)
        eff_user_start = max(user_join_iso, ep_iso) if ep_iso else user_join_iso
        ledger_src = bot.full_profit_ledger if bot.full_profit_ledger else bot.trades_history
        user_post_join_pnl = 0.0
        team_post_join_pnl = 0.0
        for tr in ledger_src:
            ord_id = str(tr.get("orderId") or "").upper()
            e_str = str(tr.get("execType") or "").upper()
            if ord_id.startswith(("MAN_", "ORD_", "ATL_", "COPY_", "CPOS_", "ID1_", "AIR9_", "CHR10_")) or any(k in e_str for k in ["MANUAL", "AUTO_LOOP", "COPY", "ROUND9_", "ROUND10_"]):
                continue
            s_str = str(tr.get("side") or "").upper()
            if "SELL" not in s_str and "EXIT" not in e_str:
                continue
            ts_str = str(tr.get("timestamp") or "")[:19]
            lbl_s = str(tr.get("label") or "").upper()
            req_cap = 8.0
            if ord_id.startswith("K12_") or "OMEGA" in lbl_s: req_cap = 624.0
            elif ord_id.startswith("K11_") or "VANGUARD" in lbl_s: req_cap = 528.0
            elif ord_id.startswith("K10_") or "PHOENIX" in lbl_s: req_cap = 440.0
            elif ord_id.startswith("K9_") or "IMPERIAL" in lbl_s: req_cap = 360.0
            elif ord_id.startswith("K8_") or "OBSIDIAN" in lbl_s: req_cap = 288.0
            elif ord_id.startswith("K7_") or "SOVEREIGN" in lbl_s: req_cap = 224.0
            elif ord_id.startswith("SNG_") or "SINGULARITY" in e_str or "SINGULARITY" in lbl_s: req_cap = 168.0
            elif ord_id.startswith("HYPER_") or "HYPER" in e_str or "HYPER" in lbl_s: req_cap = 120.0
            elif ord_id.startswith("K3_") or "KILLER3" in e_str or "KILLER_3" in e_str or "ABYSS" in e_str: req_cap = 80.0
            elif ord_id.startswith("K2_") or "KILLER2" in e_str or "KILLER_2" in e_str or "QUANTUM" in e_str: req_cap = 48.0
            elif ord_id.startswith("M_") or "MICRO" in e_str or "APEX" in e_str: req_cap = 24.0
            p_tr = float(tr.get("profit") or 0.0)
            if (not ts_str or ts_str >= eff_user_start) and user_cap >= req_cap:
                user_post_join_pnl += p_tr
            if (not ts_str or ts_str >= team_join_iso) and team_cap > 0:
                team_post_join_pnl += p_tr

        effective_pool_pnl = min(max(0.0, bot.realized_pnl), max(0.0, user_post_join_pnl)) if eff_user_start > cutoff_prefix else max(0.0, bot.realized_pnl)
        effective_team_pnl = min(max(0.0, bot.realized_pnl), max(0.0, team_post_join_pnl)) if team_join_iso > cutoff_prefix else max(0.0, bot.realized_pnl)
        is_global_eligible = (w_lower == bot.root_owner_address) or all(f"{w_lower}_V1_{lvl}" in user_uniq for lvl in [1, 2, 3, 4])
        verified_user_80 = 0.0 if (w_lower == bot.root_owner_address and bot.owner_real_capital <= 0.0) else round(effective_pool_pnl * scale_ratio, 6)
        verified_earned = round(ep_base_earned + (verified_user_80 / 0.80), 6)
        if is_global_eligible and verified_earned > 0:
            verified_global_div = round(min(verified_earned * 0.05, max(0.0, bot.global_div_1of10_pool) * scale_ratio), 6)
        else:
            verified_global_div = 0.0
        team_pool_ratio = (effective_team_pnl / max(1e-9, bot.realized_pnl)) if (bot.realized_pnl > 0 and team_join_iso > cutoff_prefix) else 1.0
        verified_team_earned = round(max(0.0, bot.upline_9of10_pool) * team_scale * min(1.0, max(0.0, team_pool_ratio)), 6)

        total_earned_wei = int(round(verified_earned * 10**6)) * 10**12
        total_team_wei = int(round(verified_team_earned * 10**6)) * 10**12
        total_global_div_wei = int(round(verified_global_div * 10**6)) * 10**12
        try:
            chain_id = int(w3_deploy.eth.chain_id)
        except Exception:
            chain_id = 56 if IS_MAINNET else 97
        deadline = int(datetime.now(timezone.utc).timestamp()) + 600

        raw_hash = Web3.solidity_keccak(
            ["address", "uint256", "address", "uint256", "uint256", "uint256", "uint256"],
            [vault_addr, chain_id, user_addr, total_earned_wei, total_team_wei, total_global_div_wei, deadline]
        )
        signable_msg = encode_defunct(primitive=raw_hash)
        signed = w3_deploy.eth.account.sign_message(signable_msg, private_key=BOT_EXECUTOR_KEY)
        sig_hex = signed.signature.hex()
        if not sig_hex.startswith("0x"):
            sig_hex = "0x" + sig_hex

        return {
            "totalEarnedWei": str(total_earned_wei),
            "totalTeamEarnedWei": str(total_team_wei),
            "totalGlobalDivWei": str(total_global_div_wei),
            "verifiedEarned": verified_earned,
            "verifiedTeam": verified_team_earned,
            "verifiedGlobalDiv": verified_global_div,
            "deadline": deadline,
            "signature": sig_hex
        }
    except Exception as e:
        return {"error": str(e)}

@app.post("/api/trading/confirm-claim")
async def confirm_claim_sync(request: Request):
    try:
        body = await request.json()
        wallet_raw = str(body.get("wallet") or "").strip()
        if not Web3.is_address(wallet_raw) or not w3_deploy:
            return {"success": False}
        user_cs = Web3.to_checksum_address(wallet_raw)
        vault_cs = Web3.to_checksum_address(bot.shine_vault_address)
        v_abi = [
            {"inputs": [{"internalType": "address", "name": "", "type": "address"}], "name": "claimedTradingProfit", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
            {"inputs": [{"internalType": "address", "name": "", "type": "address"}], "name": "claimedTeamProfit", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
            {"inputs": [{"internalType": "address", "name": "", "type": "address"}], "name": "depositedGlobalDivFromUser", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"}
        ]
        def _read_onchain():
            vc = w3_deploy.eth.contract(address=vault_cs, abi=v_abi)
            c_tr = float(vc.functions.claimedTradingProfit(user_cs).call()) / (10**18)
            c_tm = float(vc.functions.claimedTeamProfit(user_cs).call()) / (10**18)
            c_gl = float(vc.functions.depositedGlobalDivFromUser(user_cs).call()) / (10**18)
            return c_tr, c_tm, c_gl
        c_tr, c_tm, c_gl = await asyncio.to_thread(_read_onchain)
        await bot.db_sync_state(force=True)
        await manager.broadcast("")
        return {"success": True, "claimedTrading": round(c_tr, 6), "claimedTeam": round(c_tm, 6), "claimedGlobal": round(c_gl, 6)}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        await websocket.send_text(json.dumps(bot.get_state("", include_full_ledger=True)))
        while True:
            data = await websocket.receive_text()
            try:
                msg = json.loads(data)
                action = msg.get("action")
                sock_w = manager.connection_wallets.get(websocket, "") or str(msg.get("walletAddress") or "").strip()
                if msg.get("walletAddress") and action in ["MANUAL_BUY", "MANUAL_SELL", "CREATE_ORDER", "PLACE_ORDER", "ADVANCED_ORDER", "CREATE_AUTO_LOOP", "START_COPY_TRADE"]:
                    w_req = str(msg.get("walletAddress")).strip()
                    s_tok_req = str(msg.get("sessionToken") or "").strip()
                    if w_req and (not REQUIRE_WALLET_AUTH or verify_wallet_session_token(s_tok_req, w_req.lower())):
                        manager.set_wallet(websocket, w_req)
                        if verify_wallet_session_token(s_tok_req, w_req.lower()):
                            manager.set_verified_wallet(websocket, w_req)
                        sock_w = w_req
                        if Web3.is_address(w_req):
                            await asyncio.to_thread(bot.fetch_vault_manual_balances_sync, w_req)
                            if bot.wallet_usdt_map.get(w_req.lower(), 0.0) <= 0.0:
                                bal_fetched = await asyncio.to_thread(bot.fetch_wallet_usdt_balance, w_req)
                                if bal_fetched > 0 or w_req.lower() not in bot.wallet_usdt_map:
                                    bot.wallet_usdt_map[w_req.lower()] = bal_fetched
                            bot.recalc_manual_balance(w_req)
                expected_admin_key = os.environ.get("ADMIN_DEPLOY_KEY", "")
                provided_admin_key = str(msg.get("adminKey") or "")
                is_admin_req = bool(expected_admin_key and provided_admin_key and hmac.compare_digest(provided_admin_key, expected_admin_key))
                if action == "PAUSE":
                    if is_admin_req:
                        bot.is_paused = True
                        asyncio.create_task(bot.db_sync_state(force=True))
                        await manager.broadcast(bot.get_state())
                        await websocket.send_text(json.dumps({"adminResult": {"ok": True, "action": "PAUSE", "message": "All bots PAUSED."}}))
                    else:
                        await websocket.send_text(json.dumps({"adminResult": {"ok": False, "action": "PAUSE", "message": "Invalid Admin Key."}}))
                elif action == "RESUME":
                    if is_admin_req:
                        bot.is_paused = False
                        asyncio.create_task(bot.db_sync_state(force=True))
                        await manager.broadcast(bot.get_state())
                        await websocket.send_text(json.dumps({"adminResult": {"ok": True, "action": "RESUME", "message": "All bots RESUMED (ONLINE)."}}))
                    else:
                        await websocket.send_text(json.dumps({"adminResult": {"ok": False, "action": "RESUME", "message": "Invalid Admin Key."}}))
                elif action in ["SET_WALLET", "CONNECT_WALLET", "SYNC_WALLET"]:
                    w_req = str(msg.get("walletAddress") or "").strip()
                    s_tok = str(msg.get("sessionToken") or "").strip()
                    if w_req:
                        manager.set_wallet(websocket, w_req)
                        if verify_wallet_session_token(s_tok, w_req):
                            manager.set_verified_wallet(websocket, w_req)
                        sock_w = w_req
                        if Web3.is_address(w_req):
                            bal_fetched = await asyncio.to_thread(bot.fetch_wallet_usdt_balance, w_req)
                            bot.wallet_usdt_map[w_req.lower()] = bal_fetched
                            bot.recalc_manual_balance(w_req)
                            if w_req.lower() == bot.root_owner_address:
                                new_owner_cap = bot.compute_capped_owner_capital(bal_fetched)
                                if abs(new_owner_cap - bot.owner_real_capital) >= 0.01:
                                    bot.owner_real_capital = new_owner_cap
                                    try:
                                        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as s_cap:
                                            slots_now = await bot.fetch_real_vault_capital_from_slots(s_cap)
                                        if slots_now is not None:
                                            bot.total_user_capital = round(slots_now + bot.owner_real_capital, 2)
                                        else:
                                            bot.total_user_capital = round(max(bot.total_user_capital, bot.owner_real_capital), 2)
                                    except Exception:
                                        bot.total_user_capital = round(max(bot.total_user_capital, bot.owner_real_capital), 2)
                                    bot.recalc_bot_usdt_balance()
                                    asyncio.create_task(bot.db_sync_state(force=True))
                                    bot.check_and_trigger_fund_tiers()
                        await websocket.send_text(json.dumps(bot.get_state(w_req, include_full_ledger=True)))
                elif action == "DISCONNECT_WALLET":
                    manager.set_wallet(websocket, "")
                    sock_w = ""
                    await websocket.send_text(json.dumps(bot.get_state("", include_full_ledger=True)))
                def _ws_wallet_authorized(w_addr):
                    if not REQUIRE_WALLET_AUTH:
                        return True
                    w_l = str(w_addr or "").lower().strip()
                    if not w_l:
                        return False
                    s_tok = str(msg.get("sessionToken") or "").strip()
                    if verify_wallet_session_token(s_tok, w_l):
                        manager.set_verified_wallet(websocket, w_l)
                        return True
                    return manager.connection_verified_wallets.get(websocket, "") == w_l

                if action == "CONFIRM_MANUAL_DEX_TX":
                    if not sock_w or not _ws_wallet_authorized(sock_w):
                        await websocket.send_text(json.dumps({"tradeError": "Please connect your wallet first."}))
                        continue
                    tx_h = str(msg.get("txHash") or "").strip()
                    rec_id = str(msg.get("recordId") or "").strip()
                    prm_id = str(msg.get("promptId") or "").strip()
                    w_low = sock_w.lower()
                    if tx_h == "ALLOWANCE_APPROVED":
                        pend = next((d for d in bot.pending_dex_prompts if d.get("promptId") == prm_id and str(d.get("wallet") or "").lower() == w_low), None)
                        if not pend:
                            await websocket.send_text(json.dumps({"tradeError": "Pending order prompt expired."}))
                            continue
                        p_buy = str(pend.get("side") or "BUY").upper() == "BUY"
                        p_amt = float(pend.get("amountUsdt") or 0.0) if p_buy else float(pend.get("solAmount") or 0.0)
                        p_res = await bot.dispatch_user_manual_vault_swap(w_low, str(pend.get("symbol") or "SOL").upper(), p_buy, p_amt, rec_id)
                        if not p_res or p_res.get("status") != "CONFIRMED":
                            await websocket.send_text(json.dumps({"tradeError": (p_res or {}).get("error") or (p_res or {}).get("status") or "Vault swap execution failed"}))
                            continue
                        tx_h = str(p_res.get("txHash") or "")
                    else:
                        ver = await asyncio.to_thread(bot.verify_manual_dex_tx, tx_h, sock_w)
                        if not ver.get("verified"):
                            await websocket.send_text(json.dumps({"tradeError": ver.get("error", "On-chain DEX confirmation failed")}))
                            continue
                    bot.pending_dex_prompts = [d for d in bot.pending_dex_prompts if d.get("promptId") != prm_id]
                    for p in bot.wallet_active_positions:
                        if str(p.get("wallet") or "").lower() == w_low and (str(p.get("id")) == rec_id or not rec_id):
                            p["txHash"] = tx_h
                            p["onChainVerified"] = True
                            break
                    for tr in bot.manual_trades_history:
                        if str(tr.get("wallet") or "").lower() == w_low and (str(tr.get("orderId")) == rec_id or not rec_id):
                            tr["txHash"] = tx_h
                            tr["onChainVerified"] = True
                            break
                    await websocket.send_text(json.dumps(bot.get_state(sock_w)))
                elif action in ["UPGRADE_CAPITAL", "USER_LEVEL_UP"]:
                    sender_wallet = str(msg.get("walletAddress") or "").lower().strip()
                    prog_code = str(msg.get("program") or "V1").upper()
                    lvl_num = max(1, min(12, int(msg.get("level") or 1)))
                    prog_idx_map = {"V1": 1, "Q2": 2, "T3": 3, "S4": 4, "G5": 5, "N6": 6, "A7": 7, "C8": 8, "S9": 9, "K10": 10}
                    p_num = prog_idx_map.get(prog_code, 1)
                    if p_num <= 5:
                        slot_cost = float((p_num - 1) * 120 + lvl_num * 10)
                    elif p_num == 6:
                        slot_cost = float([620, 640, 660, 680, 700, 720, 740, 770, 800, 830, 860, 900][lvl_num - 1])
                    elif p_num == 7:
                        slot_cost = float(950 + (lvl_num - 1) * 30)
                    elif p_num == 8:
                        slot_cost = float(1300 + (lvl_num - 1) * 20)
                    elif p_num == 9:
                        slot_cost = float(1540 + (lvl_num - 1) * 20)
                    else:
                        slot_cost = float(1780 + (lvl_num - 1) * 20)
                    if sender_wallet and sender_wallet != bot.root_owner_address:
                        slot_ok = await asyncio.to_thread(bot.verify_user_slot_onchain, sender_wallet, prog_code, lvl_num)
                        if slot_ok:
                            bot.db_loaded = True
                            ep_u = bot.user_claim_epochs.get(sender_wallet)
                            new_sk = f"{prog_code}_{lvl_num}"
                            if ep_u and new_sk in (ep_u.get("claimedSlotKeys") or []):
                                ep_u["claimedSlotKeys"] = [k for k in ep_u["claimedSlotKeys"] if k != new_sk]
                            if hasattr(bot, "cached_onchain_slots"):
                                bot.cached_onchain_slots["ts"] = 0.0
                            async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
                                real_slots_cap = await bot.fetch_real_vault_capital_from_slots(session)
                            if real_slots_cap is not None:
                                bot.total_user_capital = round(real_slots_cap + bot.owner_real_capital, 2)
                            elif slot_cost > 0.0:
                                bot.total_user_capital = round(bot.total_user_capital + (slot_cost * 0.80), 2)
                            bot.recalc_bot_usdt_balance()
                            asyncio.create_task(bot.db_sync_state(force=True))
                            bot.check_and_trigger_fund_tiers()
                elif action == "ADMIN_BOT_BUY":
                    if not is_admin_req:
                        await websocket.send_text(json.dumps({"adminResult": {"ok": False, "action": "ADMIN_BOT_BUY", "message": "Invalid or missing Admin Key."}}))
                        continue
                    b_target = str(msg.get("bot", "HOME")).upper()
                    def _cnt_pos(bt):
                        if bt == "HOME": return len(bot.active_positions)
                        if bt == "HYPER": return len(bot.hyper_positions)
                        if bt == "MICRO": return len(bot.micro_positions)
                        if bt == "KILLER2": return len(bot.killer2_positions)
                        if bt == "KILLER3": return len(bot.killer3_positions)
                        if bt == "SINGULARITY": return len(bot.singularity_positions)
                        return len(bot.vip_bot_positions.get(bt.lower(), []))
                    before_cnt = _cnt_pos(b_target)
                    if b_target == "HOME":
                        bot.execute_buy(is_sub_trade=True)
                    elif b_target == "HYPER":
                        bot.execute_hyper_buy()
                    elif b_target == "MICRO":
                        bot.execute_micro_buy()
                    elif b_target == "KILLER2":
                        bot.execute_killer2_buy()
                    elif b_target == "KILLER3":
                        bot.execute_killer3_buy()
                    elif b_target == "SINGULARITY":
                        e_idx = int(msg.get("engineIdx", 1))
                        bot.execute_singularity_buy(engine_idx=e_idx)
                    elif b_target in {"K7", "K8", "K9", "K10", "K11", "K12"}:
                        bot.execute_vip_bot_buy(b_target.lower())
                    after_cnt = _cnt_pos(b_target)
                    await manager.broadcast(bot.get_state())
                    if after_cnt > before_cnt:
                        await websocket.send_text(json.dumps({"adminResult": {"ok": True, "action": "ADMIN_BOT_BUY", "bot": b_target, "message": f"{b_target} BUY executed successfully."}}))
                    else:
                        reason = "Bot paused" if bot.is_paused else (f"Insufficient USDT (${bot.usdt_balance:.2f})" if bot.usdt_balance < bot.get_min_order_size() else "Slot full, round locked (R9/R10), or capital below bot minimum")
                        await websocket.send_text(json.dumps({"adminResult": {"ok": False, "action": "ADMIN_BOT_BUY", "bot": b_target, "message": f"{b_target} BUY skipped: {reason}."}}))
                elif action == "ADMIN_BOT_SELL":
                    if not is_admin_req:
                        await websocket.send_text(json.dumps({"adminResult": {"ok": False, "action": "ADMIN_BOT_SELL", "message": "Invalid or missing Admin Key."}}))
                        continue
                    b_target = str(msg.get("bot", "HOME")).upper()
                    t_pos_id = str(msg.get("posId", "")).upper()
                    if b_target == "HOME":
                        for p in list(bot.active_positions):
                            if str(p.get("id", "")).upper() == t_pos_id:
                                bot.execute_sell_individual(p, force=True)
                                break
                    elif b_target == "HYPER":
                        for p in list(bot.hyper_positions):
                            if str(p.get("id", "")).upper() == t_pos_id:
                                bot.execute_hyper_sell(p, force=True)
                                break
                    elif b_target == "MICRO":
                        for p in list(bot.micro_positions):
                            if str(p.get("id", "")).upper() == t_pos_id:
                                bot.execute_micro_sell(p, force=True)
                                break
                    elif b_target == "KILLER2":
                        for p in list(bot.killer2_positions):
                            if str(p.get("id", "")).upper() == t_pos_id:
                                bot.execute_killer2_sell(p, force=True)
                                break
                    elif b_target == "KILLER3":
                        for p in list(bot.killer3_positions):
                            if str(p.get("id", "")).upper() == t_pos_id:
                                bot.execute_killer3_sell(p, force=True)
                                break
                    elif b_target == "SINGULARITY":
                        for p in list(bot.singularity_positions):
                            if str(p.get("id", "")).upper() == t_pos_id:
                                bot.execute_singularity_sell(p, force=True)
                                break
                    elif b_target in {"K7", "K8", "K9", "K10", "K11", "K12"}:
                        for p in list(bot.vip_bot_positions.get(b_target.lower(), [])):
                            if str(p.get("id", "")).upper() == t_pos_id:
                                bot.execute_vip_bot_sell(b_target.lower(), p, force=True)
                                break
                    await manager.broadcast(bot.get_state())
                    await websocket.send_text(json.dumps({"adminResult": {"ok": True, "action": "ADMIN_BOT_SELL", "bot": b_target, "message": f"{b_target} position {t_pos_id} closed."}}))
                elif action == "ADMIN_BOT_SELL_ALL":
                    if not is_admin_req:
                        await websocket.send_text(json.dumps({"adminResult": {"ok": False, "action": "ADMIN_BOT_SELL_ALL", "message": "Invalid or missing Admin Key."}}))
                        continue
                    b_target = str(msg.get("bot", "HOME")).upper()
                    if b_target == "HOME":
                        for p in list(bot.active_positions):
                            bot.execute_sell_individual(p, force=True)
                    elif b_target == "HYPER":
                        for p in list(bot.hyper_positions):
                            bot.execute_hyper_sell(p, force=True)
                    elif b_target == "MICRO":
                        for p in list(bot.micro_positions):
                            bot.execute_micro_sell(p, force=True)
                    elif b_target == "KILLER2":
                        for p in list(bot.killer2_positions):
                            bot.execute_killer2_sell(p, force=True)
                    elif b_target == "KILLER3":
                        for p in list(bot.killer3_positions):
                            bot.execute_killer3_sell(p, force=True)
                    elif b_target == "SINGULARITY":
                        for p in list(bot.singularity_positions):
                            bot.execute_singularity_sell(p, force=True)
                    elif b_target in {"K7", "K8", "K9", "K10", "K11", "K12"}:
                        for p in list(bot.vip_bot_positions.get(b_target.lower(), [])):
                            bot.execute_vip_bot_sell(b_target.lower(), p, force=True)
                    await manager.broadcast(bot.get_state())
                    await websocket.send_text(json.dumps({"adminResult": {"ok": True, "action": "ADMIN_BOT_SELL_ALL", "bot": b_target, "message": f"All {b_target} positions sell command executed."}}))
                elif action == "EDIT_ORDER_PRICE":
                    if not sock_w or not _ws_wallet_authorized(sock_w):
                        await websocket.send_text(json.dumps({"tradeError": "Please connect your wallet first."}))
                        continue
                    w_low = sock_w.lower()
                    o_id = str(msg.get("orderId") or "")
                    new_p = round(float(msg.get("newPrice", 0.0)), 6)
                    if o_id and new_p > 0:
                        for o in bot.wallet_open_orders:
                            if str(o.get("id")) == o_id and str(o.get("wallet") or "").lower() == w_low:
                                o["price"] = new_p
                                o["entryPrice"] = new_p
                                o["limitPrice"] = new_p
                                o["statusText"] = f"{o.get('orderType', 'LIMIT')} {o.get('side', 'BUY')} @ ${new_p}"
                                lbl_meta = f"ORD|{o.get('orderType','LIMIT')}|{o.get('side','BUY')}|{o.get('callbackPct',1.0)}|{o.get('activationPrice',new_p)}|{o.get('stopPrice',0.0)}|{new_p}|{1 if o.get('isActivated') else 0}|{w_low}|{o.get('symbol','SOL')}"
                                asyncio.create_task(bot.db_save_buy({
                                    "id": o_id, "round": 0, "subTrade": 0, "label": lbl_meta,
                                    "entryPrice": new_p, "solAmount": float(o.get("solAmount", 0.0)),
                                    "invested": float(o.get("invested", 0.0)), "isMacro": False, "targetPrice": float(o.get("stopPrice", new_p))
                                }, {
                                    "order_id": o_id + "_EDIT", "side": "EDIT", "price": new_p,
                                    "sol_amount": 0.0, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": f"ORDER_EDITED|{w_low}"
                                }))
                                break
                elif action == "SET_TPSL":
                    if not sock_w or not _ws_wallet_authorized(sock_w):
                        await websocket.send_text(json.dumps({"tradeError": "Please connect your wallet first."}))
                        continue
                    w_low = sock_w.lower()
                    o_id = str(msg.get("orderId") or "")
                    tp_p = round(float(msg.get("tp", 0.0)), 6)
                    sl_p = round(float(msg.get("sl", 0.0)), 6)
                    if o_id and (tp_p > 0 or sl_p > 0):
                        for o in bot.wallet_open_orders:
                            if str(o.get("id")) == o_id and str(o.get("wallet") or "").lower() == w_low:
                                o["orderType"] = "OCO"
                                o["limitPrice"] = tp_p
                                o["stopPrice"] = sl_p
                                o["activationPrice"] = round(bot.get_symbol_price(o.get("symbol", "SOL")) or bot.live_price, 6)
                                o["statusText"] = f"OCO TP ${tp_p} / SL ${sl_p}"
                                lbl_meta = f"ORD|OCO|{o.get('side','SELL')}|{o.get('callbackPct',1.0)}|{o['activationPrice']}|{sl_p}|{tp_p}|1|{w_low}|{o.get('symbol','SOL')}"
                                asyncio.create_task(bot.db_save_buy({
                                    "id": o_id, "round": 0, "subTrade": 0, "label": lbl_meta,
                                    "entryPrice": float(o.get("entryPrice", bot.live_price)), "solAmount": float(o.get("solAmount", 0.0)),
                                    "invested": float(o.get("invested", 0.0)), "isMacro": False, "targetPrice": sl_p
                                }, {
                                    "order_id": o_id + "_TPSL", "side": "EDIT", "price": tp_p,
                                    "sol_amount": 0.0, "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": f"TPSL_UPDATED|{w_low}"
                                }))
                                break
                elif action in ["MANUAL_BUY", "MANUAL_SELL", "CREATE_ORDER", "PLACE_ORDER", "ADVANCED_ORDER", "CANCEL_ORDER"]:
                    if not sock_w or not _ws_wallet_authorized(sock_w):
                        await websocket.send_text(json.dumps({"tradeError": "Please connect your wallet first."}))
                        continue
                    msg["walletAddress"] = sock_w
                    is_mkt_exec = action in ["MANUAL_BUY", "MANUAL_SELL"] or (action in ["CREATE_ORDER", "PLACE_ORDER", "ADVANCED_ORDER"] and str(msg.get("orderType", "MARKET")).upper() == "MARKET")
                    if action in ["MANUAL_BUY", "MANUAL_SELL"]:
                        msg["side"] = "BUY" if action == "MANUAL_BUY" else "SELL"
                    if is_mkt_exec and w3_deploy:
                        tx_h = str(msg.get("txHash") or "").strip()
                        sym_m = str(msg.get("symbol") or "SOL").upper().strip()
                        if not tx_h:
                            is_b = (action == "MANUAL_BUY" or str(msg.get("side", "BUY")).upper() == "BUY")
                            v_amt = float(msg.get("amount", 0.0))
                            if not is_b:
                                w_low_m = sock_w.lower()
                                v_sym_now = max(float((bot.wallet_manual_vault_balances.get(w_low_m) or {}).get(sym_m, 0.0)), float((bot.wallet_manual_direct_balances.get(w_low_m) or {}).get(sym_m, 0.0)))
                                if v_sym_now <= 0.0:
                                    await asyncio.to_thread(bot.fetch_vault_manual_balances_sync, sock_w)
                                    v_sym_now = max(float((bot.wallet_manual_vault_balances.get(w_low_m) or {}).get(sym_m, 0.0)), float((bot.wallet_manual_direct_balances.get(w_low_m) or {}).get(sym_m, 0.0)))
                                if v_sym_now > 0.0 and v_amt > v_sym_now and v_amt <= v_sym_now * 1.05:
                                    v_amt = v_sym_now
                                    msg["amount"] = v_amt
                            q_sym_m = str(msg.get("quoteSymbol") or "USDT").upper().strip()
                            sym_p_now = float(bot.get_symbol_price(sym_m) or bot.live_price or 0.0)
                            usd_check_amt = (v_amt * (0.01 if q_sym_m == "SHINE" else 1.0)) if is_b else (v_amt * sym_p_now)
                            if IS_MAINNET and usd_check_amt < 5.0:
                                await websocket.send_text(json.dumps({"tradeError": "Minimum manual trade on Mainnet is 5 USDT. Use zero-fee Swap for 1+ USDT."}))
                                continue
                            v_res = await bot.dispatch_user_manual_vault_swap(sock_w, sym_m, is_b, v_amt, str(msg.get("orderId") or ""), q_sym_m)
                            if not v_res or v_res.get("status") != "CONFIRMED":
                                st_code = str((v_res or {}).get("status") or "")
                                if (not IS_MAINNET) and st_code == "SKIPPED_NO_WEB3":
                                    msg["onChainVerified"] = False
                                else:
                                    err_detail = (v_res or {}).get("error") or st_code or "ERROR"
                                    await websocket.send_text(json.dumps({"tradeError": f"PancakeSwap failed: {err_detail}"}))
                                    continue
                            else:
                                if is_b and float(v_res.get("filledOut") or 0.0) > 0:
                                    msg["filledSol"] = float(v_res.get("filledOut"))
                                elif (not is_b) and float(v_res.get("filledOut") or 0.0) > 0:
                                    msg["filledUsdt"] = float(v_res.get("filledOut"))
                                msg["txHash"] = v_res.get("txHash", "")
                                msg["onChainVerified"] = True
                        
                        else:
                            ver = await asyncio.to_thread(bot.verify_manual_dex_tx, tx_h, sock_w)
                            if not ver.get("verified"):
                                await websocket.send_text(json.dumps({"tradeError": ver.get("error", "PancakeSwap on-chain verification failed.")}))
                                continue
                            msg["onChainVerified"] = True
                    err_msg = await bot.create_advanced_order(msg)
                    if err_msg:
                        await websocket.send_text(json.dumps({"tradeError": err_msg}))
                    else:
                        bot.recalc_manual_balance(sock_w)
                        await websocket.send_text(json.dumps(bot.get_state(sock_w)))
                        tx_ok = str(msg.get("txHash") or "").strip()
                        lbl_msg = f"PancakeSwap Swap Confirmed! Tx: {tx_ok[:10]}..." if tx_ok else "Order Placed Successfully!"
                        await websocket.send_text(json.dumps({"tradeSuccess": True, "action": action, "txHash": tx_ok, "tradeMessage": lbl_msg}))
                elif action in ["CANCEL_AUTO_LOOP", "STOP_AUTO_LOOP"]:
                    if not sock_w or not _ws_wallet_authorized(sock_w):
                        await websocket.send_text(json.dumps({"tradeError": "Please connect your wallet first."}))
                        continue
                    s_id = msg.get("slotId", "ALL")
                    bot.cancel_auto_loop_slot(s_id, sock_w)
                elif action in ["CREATE_AUTO_LOOP", "EDIT_AUTO_LOOP"]:
                    if not sock_w or not _ws_wallet_authorized(sock_w):
                        await websocket.send_text(json.dumps({"tradeError": "Please connect your wallet first."}))
                        continue
                    u_amt = float(msg.get("amount", 10.0))
                    b_trig = float(msg.get("buyTrigger", 100.0))
                    b_cb = float(msg.get("buyCallback", 0.01))
                    s_trig = float(msg.get("sellTrigger", 105.0))
                    s_cb = float(msg.get("sellCallback", 0.01))
                    a_rep = bool(msg.get("autoRepeat", True))
                    s_id = msg.get("slotId", None)
                    s_sym = str(msg.get("symbol") or "SOL").upper().strip()
                    s_qsym = str(msg.get("quoteSymbol") or "USDT").upper().strip()
                    atl_err = bot.create_auto_loop_order(u_amt, b_trig, b_cb, s_trig, s_cb, a_rep, s_id, sock_w, s_sym, s_qsym)
                    if atl_err:
                        await websocket.send_text(json.dumps({"tradeError": atl_err}))
                    else:
                        await websocket.send_text(json.dumps(bot.get_state(sock_w)))
                        await websocket.send_text(json.dumps({"tradeSuccess": True, "action": action, "tradeMessage": f"Shine Auto Trailing Started ({s_sym}/{s_qsym})!"}))
                elif action == "START_COPY_TRADE":
                    if not sock_w or not _ws_wallet_authorized(sock_w):
                        await websocket.send_text(json.dumps({"tradeError": "Please connect your wallet first."}))
                        continue
                    w_low = sock_w.lower()
                    c_amt = float(msg.get("amount", 10.0))
                    c_type = str(msg.get("botType", "VELOCITY_DCA"))
                    c_slots = min(12, max(1, int(msg.get("slotsAllowed", 1))))
                    avail_copy_bal = float(bot.wallet_manual_balance.get(w_low, bot.wallet_usdt_map.get(w_low, 0.0)))
                    if avail_copy_bal < c_amt or c_amt <= 0:
                        await websocket.send_text(json.dumps({"tradeError": f"Insufficient USDT for Elite Copy Bot (Avail: ${avail_copy_bal:.2f}, Req: ${c_amt:.2f})."}))
                        continue
                    if not hasattr(bot, "copy_subscribers"):
                        bot.copy_subscribers = []
                    sub_id = "BOT_" + str(uuid.uuid4())[:6]
                    per_slot_amt = round(c_amt / max(1, c_slots), 2)
                    bot.copy_subscribers.append({
                        "id": sub_id,
                        "wallet": w_low,
                        "botType": c_type,
                        "totalCapital": c_amt,
                        "availableReserve": c_amt,
                        "slotSize": per_slot_amt,
                        "slotsAllowed": c_slots,
                        "activeSlots": 0,
                        "realizedPnl": 0.0,
                        "activePositions": [],
                        "entryPrice": round(bot.live_price, 2),
                        "timestamp": datetime.now(timezone.utc).isoformat()
                    })
                    bot.recalc_manual_balance(w_low)
                    copy_pos = {
                        "id": sub_id,
                        "round": 0,
                        "subTrade": 0,
                        "label": f"COPY|{c_type}|{c_slots}|0.0|{w_low}",
                        "entryPrice": round(bot.live_price, 2),
                        "solAmount": 0.0,
                        "invested": round(c_amt, 2),
                        "isMacro": False,
                        "targetPrice": 0.0
                    }
                    c_log = {
                        "orderId": sub_id,
                        "wallet": w_low,
                        "side": "COPY_START",
                        "price": round(bot.live_price, 2),
                        "solAmount": 0.0,
                        "fee": 0.0,
                        "profit": 0.0,
                        "execType": f"COPY_{c_type}_RESERVED",
                        "timestamp": datetime.now(timezone.utc).isoformat()
                    }
                    bot.manual_trades_history.insert(0, c_log)
                    bot.manual_trades_history = bot.manual_trades_history[:200]
                    asyncio.create_task(bot.db_save_buy(copy_pos, {
                        "order_id": sub_id,
                        "side": "COPY_START",
                        "price": round(bot.live_price, 2),
                        "sol_amount": 0.0,
                        "fee": 0.0,
                        "profit": 0.0,
                        "round": 0,
                        "exec_type": f"COPY_{c_type}_RESERVED|{w_low}"
                    }))
                elif action == "CLOSE_COPY_TRADE":
                    if not sock_w or not _ws_wallet_authorized(sock_w):
                        await websocket.send_text(json.dumps({"tradeError": "Please connect your wallet first."}))
                        continue
                    w_low = sock_w.lower()
                    s_id = str(msg.get("subId", ""))
                    if hasattr(bot, "copy_subscribers"):
                        for sub in list(bot.copy_subscribers):
                            if sub.get("id") == s_id and str(sub.get("wallet") or "").lower() == w_low:
                                positions = sub.get("activePositions", [])
                                active_sol = sum(float(p.get("solAmount", 0.0)) for p in positions)
                                active_invested = sum(float(p.get("invested", 0.0)) for p in positions)
                                gross_sold = active_sol * bot.live_price
                                fee = gross_sold * getattr(bot, "manual_fee_pct", 0.0025)
                                net_sold = gross_sold - fee
                                raw_pos_pnl = net_sold - active_invested if active_sol > 0 else 0.0
                                owner_cut = round(raw_pos_pnl * 0.10, 4) if raw_pos_pnl > 0 else 0.0
                                pos_pnl = round(raw_pos_pnl - owner_cut, 4)
                                bot.credit_owner_fee(fee, owner_cut)
                                bot.wallet_manual_pnl[w_low] = round(bot.wallet_manual_pnl.get(w_low, 0.0) + pos_pnl, 4)
                                bot.copy_subscribers.remove(sub)
                                bot.recalc_manual_balance(w_low)
                                for p_item in positions:
                                    if p_item.get("posId"):
                                        asyncio.create_task(bot.db_save_sell_individual(p_item.get("posId"), {"order_id": p_item.get("posId") + "_SUB_CLOSED", "side": "SELL", "price": round(bot.live_price, 2), "sol_amount": float(p_item.get("solAmount", 0.0)), "fee": 0.0, "profit": 0.0, "round": 0, "exec_type": "COPY_SUB_CLOSED"}))
                                t_rec = {
                                    "orderId": s_id + "_CLOSED",
                                    "wallet": w_low,
                                    "side": "SELL",
                                    "price": round(bot.live_price, 2),
                                    "solAmount": round(active_sol, 4),
                                    "fee": round(fee, 4),
                                    "profit": round(pos_pnl, 4),
                                    "realizedPnl": round(pos_pnl, 4),
                                    "execType": "COPY_BOT_UNSUBSCRIBED",
                                    "timestamp": datetime.now(timezone.utc).isoformat()
                                }
                                bot.manual_trades_history.insert(0, t_rec)
                                bot.manual_trades_history = bot.manual_trades_history[:200]
                                db_t_rec = dict(t_rec)
                                db_t_rec["execType"] = f"COPY_BOT_UNSUBSCRIBED|{w_low}"
                                asyncio.create_task(bot.db_save_sell_individual(s_id, db_t_rec))
                                break
                await manager.broadcast("")
            except Exception:
                pass
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception:
        manager.disconnect(websocket)

async def run_backend_price_feed():
    endpoints = [
        "wss://stream.binance.com:9443/stream?streams=solusdt@trade/solusdt@bookTicker/bnbusdt@miniTicker/ethusdt@miniTicker/btcusdt@miniTicker/bnbusdt@aggTrade/ethusdt@aggTrade/btcusdt@aggTrade",
        "wss://data-stream.binance.vision/stream?streams=solusdt@trade/solusdt@bookTicker/bnbusdt@miniTicker/ethusdt@miniTicker/btcusdt@miniTicker/bnbusdt@aggTrade/ethusdt@aggTrade/btcusdt@aggTrade"
    ]
    ep_idx = 0
    last_broadcast_ts = 0.0
    while True:
        url = endpoints[ep_idx % len(endpoints)]
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(url, timeout=10.0) as ws:
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            raw_msg = json.loads(msg.data)
                            stream_name = raw_msg.get("stream", "")
                            data = raw_msg.get("data", raw_msg)
                            if "miniTicker" in stream_name:
                                sym_pair = str(data.get("s") or "").upper()
                                close_p = float(data.get("c") or 0.0)
                                if sym_pair.endswith("USDT") and close_p > 0:
                                    bot.token_prices[sym_pair[:-4]] = close_p
                                continue
                            if "bookTicker" in stream_name or ("B" in data and "A" in data and "p" not in data):
                                bid_q = float(data.get("B", 0.0))
                                ask_q = float(data.get("A", 0.0))
                                bot.process_book_ticker(bid_q, ask_q)
                                continue
                            p = 0.0
                            if "aggTrade" in stream_name:
                                sym_agg = str(data.get("s") or "").upper()
                                if sym_agg.endswith("USDT"):
                                    agg_p = float(data.get("p") or 0.0)
                                    agg_q = float(data.get("q") or 0.0)
                                    if agg_p > 0 and agg_q > 0:
                                        bot.token_prices[sym_agg[:-4]] = agg_p
                                        bot.process_multi_whale_trade(sym_agg[:-4], agg_p, agg_q, data.get("m", False))
                                continue
                            if "p" in data:
                                p = float(data["p"])
                                bot.process_market_trades([data])
                                bot.process_multi_whale_trade("SOL", p, float(data.get("q") or 0.0), data.get("m", False))
                            elif "price" in data:
                                p = float(data["price"])
                            if p > 0:
                                bot.token_prices["SOL"] = p
                                bot.update_price_tick(p)
                                now_ts = datetime.now(timezone.utc).timestamp()
                                if (now_ts - last_broadcast_ts) >= 0.4:
                                    last_broadcast_ts = now_ts
                                    await manager.broadcast("")
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
        except Exception:
            pass
        ep_idx += 1
        await asyncio.sleep(1)

async def run_multi_whale_prediction_study():
    await asyncio.sleep(2)
    hosts = ["https://api.binance.com", "https://data-api.binance.vision"]
    timeout = aiohttp.ClientTimeout(total=8)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while True:
            for sym in ("SOL", "BNB", "ETH", "BTC"):
                pair = f"{sym}USDT"
                for host in hosts:
                    try:
                        async with session.get(f"{host}/api/v3/klines?symbol={pair}&interval=15m&limit=24") as r_k:
                            if r_k.status != 200: continue
                            klines = await r_k.json()
                        async with session.get(f"{host}/api/v3/depth?symbol={pair}&limit=50") as r_d:
                            if r_d.status != 200: continue
                            depth = await r_d.json()
                        async with session.get(f"{host}/api/v3/aggTrades?symbol={pair}&limit=500") as r_t:
                            if r_t.status != 200: continue
                            trades = await r_t.json()
                            if not isinstance(klines, list) or len(klines) < 15:
                                continue
                            closes = [float(k[4]) for k in klines]
                            highs = [float(k[2]) for k in klines]
                            lows = [float(k[3]) for k in klines]
                            cur_p = closes[-1]
                            if cur_p > 0:
                                bot.token_prices[sym] = cur_p
                            gains = sum(max(0.0, closes[i] - closes[i - 1]) for i in range(len(closes) - 14, len(closes)))
                            losses = sum(max(0.0, closes[i - 1] - closes[i]) for i in range(len(closes) - 14, len(closes)))
                            rsi = 100.0 if (losses == 0 and gains > 0) else (50.0 if losses == 0 else round(100.0 - (100.0 / (1.0 + (gains / 14.0) / (losses / 14.0))), 1))
                            min_whale = 50000.0 if sym in ("BTC", "ETH") else 25000.0
                            w_buy = w_sell = tot_buy = tot_sell = 0.0
                            w_cnt = 0
                            if isinstance(trades, list):
                                for tr in trades:
                                    usd = float(tr.get("p", 0.0)) * float(tr.get("q", 0.0))
                                    is_b = not bool(tr.get("m", False))
                                    if is_b: tot_buy += usd
                                    else: tot_sell += usd
                                    if usd >= min_whale:
                                        w_cnt += 1
                                        if is_b: w_buy += usd
                                        else: w_sell += usd
                            has_w = (w_buy + w_sell) > 0
                            b_pct = (w_buy / (w_buy + w_sell)) * 100.0 if has_w else (((tot_buy / (tot_buy + tot_sell)) * 100.0) if (tot_buy + tot_sell) > 0 else 50.0)
                            net_usd = (w_buy - w_sell) if has_w else (tot_buy - tot_sell)
                            recent_low = min(lows[-12:])
                            recent_high = max(highs[-12:])
                            bid_wall_p, ask_wall_p, bid_ratio = recent_low, recent_high, 50.0
                            if isinstance(depth, dict):
                                bids = depth.get("bids", [])
                                asks = depth.get("asks", [])
                                max_b = sum_b = max_a = sum_a = 0.0
                                for b in bids:
                                    bp = float(b[0]); bu = bp * float(b[1]); sum_b += bu
                                    if bu > max_b: max_b = bu; bid_wall_p = bp
                                for a in asks:
                                    ap = float(a[0]); au = ap * float(a[1]); sum_a += au
                                    if au > max_a: max_a = au; ask_wall_p = ap
                                if (sum_b + sum_a) > 0:
                                    bid_ratio = round((sum_b / (sum_b + sum_a)) * 100.0, 1)
                            sup = max(recent_low, min(cur_p * 0.996, (bid_wall_p * 0.65) + (recent_low * 0.35)))
                            res = min(recent_high * 1.012, max(cur_p * 1.012, (ask_wall_p * 0.65) + (recent_high * 0.35)))
                            st = bot.multi_whale_stats[sym]
                            if int(st.get("whaleTrades", 0)) == 0 or w_cnt > 0:
                                st["whaleBuyPct"] = round(b_pct, 1)
                                st["whaleNetUsd"] = round(net_usd, 2)
                                st["whaleTrades"] = max(int(st.get("whaleTrades", 0)), w_cnt)
                            st["bidWallRatio"] = bid_ratio
                            st["rsi15m"] = rsi
                            st["support"] = round(sup, 2)
                            st["resistance"] = round(res, 2)
                            break
                    except Exception:
                        continue
            await asyncio.sleep(20)

async def cleanup_all_bots_24h_history():
    pkt_zone = timezone(timedelta(hours=5))
    while True:
        now_pkt = datetime.now(pkt_zone)
        target_midnight = (now_pkt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        wait_seconds = (target_midnight - now_pkt).total_seconds()
        await asyncio.sleep(wait_seconds)
        try:
            old_cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
            async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
                await session.delete(f"{SUPABASE_URL}/rest/v1/trades_history?created_at=lte.{old_cutoff}&profit=eq.0")
            await bot.db_sync_state()
            await manager.broadcast(json.dumps(bot.get_state()))
        except Exception:
            pass

async def self_keep_alive_ping():
    await asyncio.sleep(5)
    render_health_url = os.environ.get("PUBLIC_HEALTH_URL", "https://shine-crypto-bot.fastapicloud.dev/health")
    timeout = aiohttp.ClientTimeout(total=10)
    while True:
        bot.is_standby_backup = False
        try:
            try:
                owner_bal_loop = await asyncio.to_thread(bot.fetch_wallet_usdt_balance, bot.root_owner_address)
                new_owner_cap_loop = bot.compute_capped_owner_capital(owner_bal_loop)
                if new_owner_cap_loop > 0.0:
                    bot.owner_real_capital = new_owner_cap_loop
            except Exception:
                pass
            try:
                await asyncio.to_thread(bot.sync_special_wallet_balances_sync)
            except Exception:
                pass
            if w3_deploy:
                for w_conn in list(set(manager.connection_wallets.values())):
                    if Web3.is_address(w_conn):
                        bot.wallet_usdt_map[w_conn.lower()] = await asyncio.to_thread(bot.fetch_wallet_usdt_balance, w_conn)
                        bot.recalc_manual_balance(w_conn)
                if bot.connected_wallet_address:
                    bal_now = await asyncio.to_thread(bot.fetch_wallet_usdt_balance, bot.connected_wallet_address)
                    bot.wallet_onchain_usdt = bal_now
                    bot.wallet_usdt_map[bot.connected_wallet_address.lower()] = bal_now
                    bot.recalc_manual_balance()
            async with aiohttp.ClientSession(headers=SUPABASE_HEADERS, timeout=timeout) as session:
                real_slots_cap = await bot.fetch_real_vault_capital_from_slots(session)
                if real_slots_cap is not None:
                    target_total_cap = round(real_slots_cap + bot.owner_real_capital, 2)
                elif bot.owner_real_capital > 0.0:
                    target_total_cap = round(max(bot.total_user_capital, bot.owner_real_capital), 2)
                else:
                    target_total_cap = None
                if target_total_cap is not None and abs(target_total_cap - bot.total_user_capital) >= 0.01:
                    bot.total_user_capital = target_total_cap
                    bot.recalc_bot_usdt_balance()
                    await bot.db_sync_state()
                    bot.check_and_trigger_fund_tiers()
        except Exception:
            pass
        try:
            if getattr(bot, "db_loaded", False):
                await bot.db_sync_state(force=True)
            await bot.db_save_commodity_state()
        except Exception:
            pass
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(render_health_url) as resp:
                    pass
        except Exception:
            pass
        await asyncio.sleep(45)

# === SHINE_MEDIA_AND_EID_SYSTEM_START ===
import base64 as _b64_media

ALLOWED_MEDIA_SLOTS = {
    "education", "healthcare", "food", "orphanage", "women_hub",
    "airdrop_chain", "airdrop_chest", "eid_banner"
}
ALLOWED_IMAGE_MIMES = {
    "image/webp": "webp",
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg"
}
MEDIA_BUCKET = os.environ.get("SUPABASE_MEDIA_BUCKET", "shine-media")
MAX_MEDIA_BYTES = 2 * 1024 * 1024
_site_media_cache = {"data": {}, "ts": 0.0}
_eid_campaign_cache = {"data": None, "ts": 0.0}

def _is_valid_admin_request(request: Request, key_param: str = "") -> bool:
    admin_key = os.environ.get("ADMIN_DEPLOY_KEY", "")
    provided = request.headers.get("x-admin-key") or key_param or ""
    return bool(admin_key and provided and hmac.compare_digest(str(provided), str(admin_key)))

def _supabase_storage_headers(content_type: str):
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": content_type,
        "x-upsert": "true"
    }

async def _upload_media_to_supabase(slot_key: str, data_b64: str, mime_type: str):
    mime_low = str(mime_type or "image/webp").lower().strip()
    if mime_low not in ALLOWED_IMAGE_MIMES:
        return None, "Only WebP, PNG, or JPG images are allowed"
    clean_b64 = str(data_b64 or "").strip()
    if "," in clean_b64 and clean_b64.startswith("data:image/"):
        header_part, clean_b64 = clean_b64.split(",", 1)
        m_part = header_part.split(";")[0].replace("data:", "").lower().strip()
        if m_part in ALLOWED_IMAGE_MIMES:
            mime_low = m_part
    try:
        raw_bytes = _b64_media.b64decode(clean_b64, validate=True)
    except Exception:
        return None, "Invalid image base64 payload"
    if len(raw_bytes) == 0 or len(raw_bytes) > MAX_MEDIA_BYTES:
        return None, "Image size must be between 1 byte and 2 MB"
    ext = ALLOWED_IMAGE_MIMES[mime_low]
    obj_path = f"{slot_key}_{int(time.time())}.{ext}"
    upload_url = f"{SUPABASE_URL}/storage/v1/object/{MEDIA_BUCKET}/{obj_path}"
    async with aiohttp.ClientSession(headers=_supabase_storage_headers(mime_low)) as session:
        async with session.post(upload_url, data=raw_bytes) as resp:
            if resp.status not in (200, 201):
                err_txt = await resp.text()
                return None, f"Storage upload failed ({resp.status}): {err_txt[:180]}"
    public_url = f"{SUPABASE_URL}/storage/v1/object/public/{MEDIA_BUCKET}/{obj_path}"
    return public_url, None

async def _load_site_media(force: bool = False):
    now = time.time()
    if not force and _site_media_cache["data"] and (now - _site_media_cache["ts"]) < 60.0:
        return _site_media_cache["data"]
    result = {}
    try:
        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
            async with session.get(f"{SUPABASE_URL}/rest/v1/site_media?select=slot_key,image_url,title,updated_at") as resp:
                if resp.status == 200:
                    rows = await resp.json()
                    if isinstance(rows, list):
                        for r in rows:
                            sk = str(r.get("slot_key") or "").strip()
                            iu = str(r.get("image_url") or "").strip()
                            if sk and iu:
                                result[sk] = iu
    except Exception:
        pass
    _site_media_cache["data"] = result
    _site_media_cache["ts"] = now
    return result

@app.get("/api/site-media")
async def api_get_site_media():
    media = await _load_site_media(force=False)
    return {"success": True, "media": media}

@app.post("/api/admin/site-media")
async def api_admin_save_site_media(request: Request):
    if not _is_valid_admin_request(request):
        return {"success": False, "error": "Invalid admin key"}
    try:
        body = await request.json()
        slot_key = str(body.get("slotKey") or "").strip()
        if slot_key not in ALLOWED_MEDIA_SLOTS:
            return {"success": False, "error": "Invalid slotKey"}
        title = str(body.get("title") or slot_key).strip()[:120]
        image_url = str(body.get("imageUrl") or "").strip()
        image_b64 = str(body.get("imageBase64") or "").strip()
        mime_type = str(body.get("mimeType") or "image/webp").strip()
        if image_b64:
            uploaded_url, err = await _upload_media_to_supabase(slot_key, image_b64, mime_type)
            if err:
                return {"success": False, "error": err}
            image_url = uploaded_url
        if not image_url or not (image_url.startswith("https://") or image_url.startswith("http://")):
            return {"success": False, "error": "Provide imageBase64 or a valid https:// imageUrl"}
        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
            async with session.post(f"{SUPABASE_URL}/rest/v1/site_media?on_conflict=slot_key", json={
                "slot_key": slot_key,
                "image_url": image_url,
                "title": title,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }) as resp:
                if resp.status not in (200, 201, 204):
                    return {"success": False, "error": f"DB save failed ({resp.status})"}
        _site_media_cache["ts"] = 0.0
        return {"success": True, "slotKey": slot_key, "imageUrl": image_url}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.delete("/api/admin/site-media/{slot_key}")
async def api_admin_delete_site_media(slot_key: str, request: Request):
    if not _is_valid_admin_request(request):
        return {"success": False, "error": "Invalid admin key"}
    if slot_key not in ALLOWED_MEDIA_SLOTS:
        return {"success": False, "error": "Invalid slotKey"}
    try:
        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
            await session.delete(f"{SUPABASE_URL}/rest/v1/site_media?slot_key=eq.{slot_key}")
        _site_media_cache["ts"] = 0.0
        return {"success": True, "slotKey": slot_key}
    except Exception as e:
        return {"success": False, "error": str(e)}

async def _load_active_eid_campaign(force: bool = False):
    now = time.time()
    if not force and (now - _eid_campaign_cache["ts"]) < 30.0:
        return _eid_campaign_cache["data"]
    camp = None
    try:
        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
            async with session.get(f"{SUPABASE_URL}/rest/v1/eid_campaigns?id=eq.active&is_active=eq.true&limit=1") as resp:
                if resp.status == 200:
                    rows = await resp.json()
                    if isinstance(rows, list) and len(rows) > 0:
                        camp = rows[0]
    except Exception:
        pass
    _eid_campaign_cache["data"] = camp
    _eid_campaign_cache["ts"] = now
    return camp

def _calc_eid_reward(camp: dict, next_day_num: int):
    total_days = int(camp.get("total_days") or 30)
    daily_start = float(camp.get("daily_start") or 1.0)
    daily_step = float(camp.get("daily_step") or 1.0)
    eid1 = float(camp.get("eid_day1") or 50.0)
    eid2 = float(camp.get("eid_day2") or 30.0)
    eid3 = float(camp.get("eid_day3") or 20.0)
    if next_day_num <= 0:
        return 0.0, "ramzan", "Ramzan Day 1"
    if next_day_num <= total_days:
        rew = round(daily_start + (next_day_num - 1) * daily_step, 4)
        return rew, "ramzan", f"Ramzan Day {next_day_num}/{total_days}"
    eid_idx = next_day_num - total_days
    if eid_idx == 1:
        return round(eid1, 4), "eid", "Eid Day 1 Gift"
    if eid_idx == 2:
        return round(eid2, 4), "eid", "Eid Day 2 Gift"
    if eid_idx == 3:
        return round(eid3, 4), "eid", "Eid Day 3 Gift"
    return 0.0, "done", "Completed"

def _eid_total_possible(camp: dict) -> float:
    n = int(camp.get("total_days") or 30)
    a = float(camp.get("daily_start") or 1.0)
    d = float(camp.get("daily_step") or 1.0)
    ramzan_sum = (n / 2.0) * (2.0 * a + (n - 1) * d)
    eid_sum = float(camp.get("eid_day1") or 50.0) + float(camp.get("eid_day2") or 30.0) + float(camp.get("eid_day3") or 20.0)
    return round(ramzan_sum + eid_sum, 4)

async def _load_user_eid_claim(w_lower: str):
    try:
        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
            async with session.get(f"{SUPABASE_URL}/rest/v1/eid_claims?wallet=eq.{w_lower}&limit=1") as resp:
                if resp.status == 200:
                    rows = await resp.json()
                    if isinstance(rows, list) and len(rows) > 0:
                        return rows[0]
    except Exception:
        pass
    return None

@app.get("/api/eid/active")
async def api_get_active_eid(wallet: str = ""):
    camp = await _load_active_eid_campaign(force=False)
    if not camp:
        return {"success": True, "active": False}
    total_days = int(camp.get("total_days") or 30)
    max_claims = total_days + 3
    w_lower = str(wallet or "").lower().strip()
    claim_day = 0
    total_claimed = 0.0
    cooldown_sec = 0
    campaign_sig = str(camp.get("updated_at") or camp.get("start_date") or camp.get("id") or "active")
    if w_lower and Web3.is_address(w_lower):
        row = await _load_user_eid_claim(w_lower)
        if row and str(row.get("campaign_id") or "") == campaign_sig:
            claim_day = int(row.get("claim_day") or 0)
            total_claimed = float(row.get("total_claimed") or 0.0)
            last_iso = str(row.get("last_claim_at") or "").strip()
            if last_iso:
                try:
                    last_dt = datetime.fromisoformat(last_iso.replace("Z", "+00:00"))
                    elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                    if elapsed < 86400:
                        cooldown_sec = max(0, int(86400 - elapsed))
                except Exception:
                    cooldown_sec = 0
    next_day = claim_day + 1
    next_reward, phase, phase_label = _calc_eid_reward(camp, next_day)
    is_finished = claim_day >= max_claims
    return {
        "success": True,
        "active": True,
        "campaign": {
            "id": campaign_sig,
            "title": str(camp.get("title") or "RAMZAN & EID VIP GIFT"),
            "subtitle": str(camp.get("subtitle") or "Claim Daily SHINE Reward"),
            "bannerUrl": str(camp.get("banner_url") or ""),
            "totalDays": total_days,
            "eidDays": 3,
            "maxClaims": max_claims,
            "dailyStart": float(camp.get("daily_start") or 1.0),
            "dailyStep": float(camp.get("daily_step") or 1.0),
            "eidDay1": float(camp.get("eid_day1") or 50.0),
            "eidDay2": float(camp.get("eid_day2") or 30.0),
            "eidDay3": float(camp.get("eid_day3") or 20.0),
            "totalPoolPerUser": _eid_total_possible(camp),
        },
        "user": {
            "claimDay": claim_day,
            "nextDay": next_day if not is_finished else max_claims,
            "nextReward": next_reward,
            "phase": phase,
            "phaseLabel": phase_label,
            "totalClaimed": round(total_claimed, 4),
            "cooldownSeconds": cooldown_sec,
            "isFinished": is_finished,
            "canClaim": (not is_finished) and (cooldown_sec == 0)
        }
    }

@app.post("/api/admin/eid-campaign")
async def api_admin_save_eid_campaign(request: Request):
    if not _is_valid_admin_request(request):
        return {"success": False, "error": "Invalid admin key"}
    try:
        body = await request.json()
        title = str(body.get("title") or "RAMZAN & EID VIP GIFT").strip()[:100]
        subtitle = str(body.get("subtitle") or "Open Daily Gift Box for SHINE Token").strip()[:160]
        banner_url = str(body.get("bannerUrl") or "").strip()
        banner_b64 = str(body.get("bannerBase64") or "").strip()
        mime_type = str(body.get("mimeType") or "image/webp").strip()
        if banner_b64:
            uploaded_url, err = await _upload_media_to_supabase("eid_banner", banner_b64, mime_type)
            if err:
                return {"success": False, "error": err}
            banner_url = uploaded_url
        reset_claims = bool(body.get("resetClaims", False))
        now_iso = datetime.now(timezone.utc).isoformat()
        existing = await _load_active_eid_campaign(force=True)
        camp_updated = now_iso if (reset_claims or not existing) else str(existing.get("updated_at") or now_iso)
        payload = {
            "id": "active",
            "title": title,
            "subtitle": subtitle,
            "banner_url": banner_url or (str(existing.get("banner_url") or "") if existing else ""),
            "is_active": True,
            "total_days": max(1, min(60, int(body.get("totalDays") or 30))),
            "daily_start": max(0.01, float(body.get("dailyStart") or 1.0)),
            "daily_step": max(0.0, float(body.get("dailyStep") or 1.0)),
            "eid_day1": max(0.0, float(body.get("eid_day1") if "eid_day1" in body else body.get("eidDay1") or 50.0)),
            "eid_day2": max(0.0, float(body.get("eid_day2") if "eid_day2" in body else body.get("eidDay2") or 30.0)),
            "eid_day3": max(0.0, float(body.get("eid_day3") if "eid_day3" in body else body.get("eidDay3") or 20.0)),
            "start_date": str(body.get("startDate") or now_iso),
            "updated_at": camp_updated
        }
        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
            async with session.post(f"{SUPABASE_URL}/rest/v1/eid_campaigns?on_conflict=id", json=payload) as resp:
                if resp.status not in (200, 201, 204):
                    return {"success": False, "error": f"DB save failed ({resp.status})"}
        _eid_campaign_cache["ts"] = 0.0
        return {"success": True, "campaign": payload}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.delete("/api/admin/eid-campaign")
async def api_admin_delete_eid_campaign(request: Request):
    if not _is_valid_admin_request(request):
        return {"success": False, "error": "Invalid admin key"}
    try:
        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
            await session.delete(f"{SUPABASE_URL}/rest/v1/eid_campaigns?id=eq.active")
        _eid_campaign_cache["data"] = None
        _eid_campaign_cache["ts"] = 0.0
        return {"success": True, "active": False}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.post("/api/eid/claim")
async def api_claim_eid_gift(request: Request):
    try:
        body = await request.json()
        wallet = str(body.get("wallet") or "").lower().strip()
        if not wallet or not Web3.is_address(wallet):
            return {"success": False, "error": "Valid wallet required"}
        s_tok = extract_session_token(request) or str(body.get("sessionToken") or "").strip()
        if REQUIRE_WALLET_AUTH and not verify_wallet_session_token(s_tok, wallet):
            return {"success": False, "error": "Wallet session signature required"}
        camp = await _load_active_eid_campaign(force=True)
        if not camp:
            return {"success": False, "error": "No active Ramzan/Eid campaign"}
        total_days = int(camp.get("total_days") or 30)
        max_claims = total_days + 3
        campaign_sig = str(camp.get("updated_at") or camp.get("start_date") or camp.get("id") or "active")
        async with get_airdrop_lock(wallet):
            row = await _load_user_eid_claim(wallet)
            claim_day = 0
            total_claimed = 0.0
            history = []
            if row and str(row.get("campaign_id") or "") == campaign_sig:
                claim_day = int(row.get("claim_day") or 0)
                total_claimed = float(row.get("total_claimed") or 0.0)
                hist_raw = row.get("history")
                history = hist_raw if isinstance(hist_raw, list) else []
                last_iso = str(row.get("last_claim_at") or "").strip()
                if last_iso:
                    try:
                        last_dt = datetime.fromisoformat(last_iso.replace("Z", "+00:00"))
                        elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                        if elapsed < 86400:
                            rem = int(86400 - elapsed)
                            return {"success": False, "error": "Already claimed. Please wait for 24h cooldown.", "cooldownSeconds": rem}
                    except Exception:
                        pass
            if claim_day >= max_claims:
                return {"success": False, "error": "All Ramzan & Eid gifts already claimed!"}
            next_day = claim_day + 1
            reward, phase, phase_label = _calc_eid_reward(camp, next_day)
            now_iso = datetime.now(timezone.utc).isoformat()
            new_total = round(total_claimed + reward, 4)
            history.insert(0, {"day": next_day, "label": phase_label, "amount": reward, "ts": now_iso})
            claim_payload = {
                "wallet": wallet,
                "campaign_id": campaign_sig,
                "claim_day": next_day,
                "total_claimed": new_total,
                "last_claim_at": now_iso,
                "history": history[:40]
            }
            async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
                async with session.post(f"{SUPABASE_URL}/rest/v1/eid_claims?on_conflict=wallet", json=claim_payload) as resp:
                    if resp.status not in (200, 201, 204):
                        return {"success": False, "error": "Could not record claim"}
            user_obj = await get_airdrop_data(wallet)
            user_obj["shineBalance"] = round(float(user_obj.get("shineBalance", 0.0)) + reward, 4)
            orders = user_obj.get("ordersHistory")
            if not isinstance(orders, list):
                orders = []
            orders.insert(0, {
                "id": f"EID_{next_day}_{int(time.time())}",
                "type": "EID_GIFT",
                "name": phase_label,
                "amount": reward,
                "qty": 1,
                "price": reward,
                "status": "CREDITED",
                "ts": now_iso
            })
            user_obj["ordersHistory"] = orders[:100]
            await persist_airdrop_user(wallet, user_obj)
            next_after_rew, _, next_after_label = _calc_eid_reward(camp, next_day + 1)
            return {
                "success": True,
                "reward": reward,
                "claimDay": next_day,
                "phaseLabel": phase_label,
                "newShineBalance": user_obj["shineBalance"],
                "totalClaimed": new_total,
                "cooldownSeconds": 86400,
                "nextDay": min(max_claims, next_day + 1),
                "nextReward": next_after_rew,
                "nextPhaseLabel": next_after_label,
                "isFinished": next_day >= max_claims
            }
    except Exception as e:
        return {"success": False, "error": str(e)}
# === SHINE_MEDIA_AND_EID_SYSTEM_END ===

@app.get("/api/admin/reset-fresh-contract")
async def reset_fresh_contract_state(request: Request, key: str = ""):
    admin_key = os.environ.get("ADMIN_DEPLOY_KEY", "")
    provided = request.headers.get("x-admin-key") or key or ""
    if not admin_key or not provided or not hmac.compare_digest(str(provided), str(admin_key)):
        return {"status": "ERROR", "message": "Invalid admin key"}
    bot.active_positions = []
    bot.micro_positions = []
    bot.killer2_positions = []
    bot.killer3_positions = []
    bot.hyper_positions = []
    bot.singularity_positions = []
    bot.airdrop_positions = []
    bot.charity_positions = []
    bot.trades_history = []
    bot.spot_trades_history = []
    bot.micro_trades_history = []
    bot.killer2_trades_history = []
    bot.killer3_trades_history = []
    bot.hyper_trades_history = []
    bot.singularity_trades_history = []
    bot.scalp_trades_history = []
    bot.realized_pnl = 0.0
    bot.spot_realized_pnl = 0.0
    bot.micro_realized_pnl = 0.0
    bot.killer2_realized_pnl = 0.0
    bot.killer3_realized_pnl = 0.0
    bot.hyper_realized_pnl = 0.0
    bot.singularity_realized_pnl = 0.0
    bot.micro_total_trades = 0
    bot.killer2_total_trades = 0
    bot.killer3_total_trades = 0
    bot.hyper_total_trades = 0
    bot.singularity_total_trades = 0
    bot.win_trade_counter = 0
    bot.upline_9of10_pool = 0.0
    bot.global_div_1of10_pool = 0.0
    bot.owner_profit_5pct_pool = 0.0
    bot.airdrop_5pct_pool = 0.0
    bot.charity_5pct_pool = 0.0
    bot.owner_real_capital = 0.0
    bot.invested_amount = 0.0
    bot.sol_balance = 0.0
    bot.macro_vault_sol = 0.0
    bot.macro_vault_invested = 0.0
    bot.singularity_macro_sol = 0.0
    bot.singularity_macro_invested = 0.0
    bot.home_round_spent = {r: 0.0 for r in range(1, 11)}
    bot.home_round_borrowed = {r: 0.0 for r in range(1, 11)}
    bot.micro_round_spent = {r: 0.0 for r in range(1, 11)}
    bot.killer2_round_spent = {r: 0.0 for r in range(1, 11)}
    bot.killer3_round_spent = {r: 0.0 for r in range(1, 11)}
    bot.hyper_round_spent = {r: 0.0 for r in range(1, 11)}
    bot.singularity_round_spent = {r: 0.0 for r in range(1, 11)}
    bot.vip_bot_positions = {f"k{i}": [] for i in range(7, 13)}
    bot.vip_bot_trades_history = {f"k{i}": [] for i in range(7, 13)}
    bot.vip_bot_realized_pnl = {f"k{i}": 0.0 for i in range(7, 13)}
    bot.vip_bot_total_trades = {f"k{i}": 0 for i in range(7, 13)}
    bot.vip_bot_tb_active = {f"k{i}": False for i in range(7, 13)}
    bot.vip_bot_tb_stage = {f"k{i}": "IDLE" for i in range(7, 13)}
    bot.vip_bot_tb_lowest = {f"k{i}": 0.0 for i in range(7, 13)}
    bot.vip_bot_round_spent = {f"k{i}": {r: 0.0 for r in range(1, 11)} for i in range(7, 13)}
    bot.vip_bot_round_borrowed = {f"k{i}": {r: 0.0 for r in range(1, 11)} for i in range(7, 13)}
    bot.vip_bot_round_trades_done = {f"k{i}": {r: 0 for r in range(1, 11)} for i in range(7, 13)}
    cutoff_iso = bot.contract_deploy_iso
    async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as session:
        await session.delete(f"{SUPABASE_URL}/rest/v1/trades_history?created_at=lt.{cutoff_iso}")
        await session.delete(f"{SUPABASE_URL}/rest/v1/active_positions?id=like.ID1_%25")
        bot.cached_onchain_members = {"total_users": 0, "wallets": set(), "upline_map": {}, "last_id": 0, "join_iso_map": {}}
        bot.cached_onchain_slots = {"rows": [], "ts": 0.0, "total_users": 0}
        real_slots_cap = await bot.fetch_real_vault_capital_from_slots(session)
        bot.total_user_capital = float(real_slots_cap or 0.0)
        bot.usdt_balance = bot.total_user_capital
        bot.hyper_pool_balance = bot.usdt_balance
        bot.singularity_pool_balance = bot.usdt_balance
    await bot.db_save_global_div_state()
    await bot.db_sync_state(force=True)
    await manager.broadcast("")
    return {"status": "SUCCESS", "totalUserCapital": bot.total_user_capital, "activeUsers": bot.home_pool_users}

@app.get("/api/owner/sync-capital")
async def sync_owner_capital_now(request: Request, key: str = ""):
    admin_key = os.environ.get("ADMIN_DEPLOY_KEY", "")
    provided = request.headers.get("x-admin-key") or key or ""
    if not admin_key or not provided or not hmac.compare_digest(str(provided), str(admin_key)):
        return {"status": "ERROR", "message": "Unauthorized"}
    raw_bal = await asyncio.to_thread(bot.fetch_wallet_usdt_balance, bot.root_owner_address)
    capped = bot.compute_capped_owner_capital(raw_bal)
    if capped > 0.0 or bot.owner_real_capital <= 0.0:
        bot.owner_real_capital = capped
    try:
        async with aiohttp.ClientSession(headers=SUPABASE_HEADERS) as s_now:
            slots_cap = await bot.fetch_real_vault_capital_from_slots(s_now)
        if slots_cap is not None:
            bot.total_user_capital = round(slots_cap + bot.owner_real_capital, 2)
        elif bot.owner_real_capital > 0.0:
            bot.total_user_capital = round(max(bot.total_user_capital, bot.owner_real_capital), 2)
    except Exception:
        if bot.owner_real_capital > 0.0:
            bot.total_user_capital = round(max(bot.total_user_capital, bot.owner_real_capital), 2)
    bot.recalc_bot_usdt_balance()
    bot.check_and_trigger_fund_tiers()
    try:
        await bot.db_sync_state(force=True)
        await manager.broadcast("")
    except Exception:
        pass
    return {
        "ownerAddress": bot.root_owner_address,
        "usdtToken": bot.bsc_usdt_address,
        "rawOnChainUsdt": raw_bal,
        "ownerRealCapital": bot.owner_real_capital,
        "ownerBotMaxCap": bot.owner_bot_max_capital,
        "totalCapital": bot.total_user_capital,
        "usdtBalance": round(bot.usdt_balance, 2),
        "isStandbyBackup": bool(getattr(bot, "is_standby_backup", False)),
    }

@app.on_event("startup")
async def startup_event():
    await bot.load_from_database()
    try:
        if bot.owner_real_capital <= 0.0:
            owner_boot_bal = await asyncio.to_thread(bot.fetch_wallet_usdt_balance, bot.root_owner_address)
            bot.owner_real_capital = bot.compute_capped_owner_capital(owner_boot_bal)
        if bot.owner_real_capital > 0.0:
            if bot.total_user_capital < bot.owner_real_capital:
                bot.total_user_capital = round(max(bot.total_user_capital, bot.owner_real_capital), 2)
            bot.recalc_bot_usdt_balance()
            bot.check_and_trigger_fund_tiers()
    except Exception:
        pass
    try:
        await asyncio.to_thread(bot.sync_special_wallet_balances_sync)
    except Exception:
        pass
    asyncio.create_task(self_keep_alive_ping())
    asyncio.create_task(run_backend_price_feed())
    asyncio.create_task(run_multi_whale_prediction_study())
    asyncio.create_task(cleanup_all_bots_24h_history())
    asyncio.create_task(run_security_sentinel_watchdog())

try:
    import solcx
except Exception:
    pass

MNEMONIC_PHRASE = os.environ.get("MNEMONIC_PHRASE", "").strip()
BOT_EXECUTOR_KEY = os.environ.get("BOT_EXECUTOR_KEY", "").strip()

GITHUB_BASE = "https://raw.githubusercontent.com/shine762/Shine.Core.sol/main"

def send_signed_tx(tx_dict, priv_key):
    signed_tx = w3_deploy.eth.account.sign_transaction(tx_dict, private_key=priv_key)
    raw_tx = getattr(signed_tx, "raw_transaction", getattr(signed_tx, "rawTransaction", None))
    tx_hash = w3_deploy.eth.send_raw_transaction(raw_tx)
    receipt = w3_deploy.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
    return tx_hash.hex(), receipt

@app.get("/deploy-all-contracts")
async def deploy_all_system(request: Request, admin_key: str = ""):
    expected_key = os.environ.get("ADMIN_DEPLOY_KEY", "")
    provided = request.headers.get("x-admin-key") or admin_key or ""
    if not expected_key or not provided or not hmac.compare_digest(str(provided), str(expected_key)) or not MNEMONIC_PHRASE:
        return {"status": "ERROR", "message": "Unauthorized or MNEMONIC_PHRASE env missing"}
    if "solcx" not in globals() or not w3_deploy:
        return {"status": "ERROR", "message": "solcx or Web3 RPC not available"}
    account = w3_deploy.eth.account.from_mnemonic(MNEMONIC_PHRASE)
    deployer_key = account.key.hex()
    sender = account.address

    balance = w3_deploy.eth.get_balance(sender)
    if balance < w3_deploy.to_wei(0.005, 'ether'):
        return {"status": "ERROR", "message": f"Wallet {sender} mein kam az kam 0.005 tBNB hona zaroori hai!"}

    try:
        solcx.install_solc('0.8.20')
        solcx.set_solc_version('0.8.20')
    except Exception:
        pass

    gh_headers = {}
    gh_tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if gh_tok:
        gh_headers["Authorization"] = f"Bearer {gh_tok}"
    async with aiohttp.ClientSession(headers=gh_headers) as session:
        async with session.get(f"{GITHUB_BASE}/ShineCore.sol") as r1:
            if r1.status != 200:
                return {"status": "ERROR", "message": f"Failed to fetch ShineCore.sol (HTTP {r1.status})"}
            core_code = await r1.text()
        async with session.get(f"{GITHUB_BASE}/ShineVault.sol") as r2:
            if r2.status != 200:
                return {"status": "ERROR", "message": f"Failed to fetch ShineVault.sol (HTTP {r2.status})"}
            vault_code = await r2.text()

    with open("ShineCore.sol", "w") as f:
        f.write(core_code)
    with open("ShineVault.sol", "w") as f:
        f.write(vault_code)

    compiled = solcx.compile_files(["ShineCore.sol", "ShineVault.sol"], solc_version='0.8.20', optimize=True, optimize_runs=200)

    core_interface = next(v for k, v in compiled.items() if k.endswith(":ShineCore"))
    vault_interface = next(v for k, v in compiled.items() if k.endswith(":ShineVault"))

    min_dep_gwei = '0.2' if IS_MAINNET else '3'
    gas_price = max(w3_deploy.eth.gas_price, w3_deploy.to_wei(min_dep_gwei, 'gwei'))
    mock_usdt_address = Web3.to_checksum_address(bot.bsc_usdt_address)

    core_contract = w3_deploy.eth.contract(abi=core_interface['abi'], bytecode=core_interface['bin'])
    nonce = w3_deploy.eth.get_transaction_count(sender, 'pending')
    tx_core = core_contract.constructor().build_transaction({
        'from': sender,
        'nonce': nonce,
        'gas': 5000000,
        'gasPrice': gas_price
    })
    _, receipt_core = send_signed_tx(tx_core, deployer_key)
    shine_core_address = receipt_core.contractAddress

    exec_addr = w3_deploy.eth.account.from_key(BOT_EXECUTOR_KEY).address if BOT_EXECUTOR_KEY else sender
    vault_contract = w3_deploy.eth.contract(abi=vault_interface['abi'], bytecode=vault_interface['bin'])
    nonce = w3_deploy.eth.get_transaction_count(sender, 'pending')
    tx_vault = vault_contract.constructor(mock_usdt_address, shine_core_address, exec_addr).build_transaction({
        'from': sender,
        'nonce': nonce,
        'gas': 3000000,
        'gasPrice': gas_price
    })
    _, receipt_vault = send_signed_tx(tx_vault, deployer_key)
    shine_vault_address = receipt_vault.contractAddress

    core_deployed = w3_deploy.eth.contract(address=shine_core_address, abi=core_interface['abi'])
    if sender.lower() == bot.root_owner_address.lower() and Web3.is_address(bot.shine_token_address):
        nonce_tok = w3_deploy.eth.get_transaction_count(sender, 'pending')
        tx_tok = core_deployed.functions.setShineToken(Web3.to_checksum_address(bot.shine_token_address)).build_transaction({
            'from': sender,
            'nonce': nonce_tok,
            'gas': 200000,
            'gasPrice': gas_price
        })
        send_signed_tx(tx_tok, deployer_key)
    nonce = w3_deploy.eth.get_transaction_count(sender, 'pending')
    tx_link = core_deployed.functions.setVaults(
        Web3.to_checksum_address("0x1BCb5a7D8a987eADBe7fE63b4746E51Bb5B01138"),
        shine_vault_address,
        Web3.to_checksum_address("0xb371Dc77B0E8f7f4eFA06925673B3F063B531832"),
        Web3.to_checksum_address("0x546c521EF3d3E5a9fDCB9F1F50981FCb7B6AD0E9"),
        Web3.to_checksum_address("0x1BCb5a7D8a987eADBe7fE63b4746E51Bb5B01138")
    ).build_transaction({
        'from': sender,
        'nonce': nonce,
        'gas': 500000,
        'gasPrice': gas_price
    })
    send_signed_tx(tx_link, deployer_key)
    if Web3.is_address(bot.shine_token_address):
        vault_deployed = w3_deploy.eth.contract(address=shine_vault_address, abi=vault_interface['abi'])
        nonce_wl = w3_deploy.eth.get_transaction_count(sender, 'pending')
        tx_wl = vault_deployed.functions.setWhitelistedToken(Web3.to_checksum_address(bot.shine_token_address), True).build_transaction({
            'from': sender,
            'nonce': nonce_wl,
            'gas': 120000,
            'gasPrice': gas_price
        })
        send_signed_tx(tx_wl, deployer_key)

    bot.bsc_usdt_address = mock_usdt_address
    bot.shine_vault_address = shine_vault_address
    bot.shine_core_address = shine_core_address

    return {
        "status": "SUCCESS",
        "message": "Teeno contracts deploy ho gaye aur aapas mein link ho gaye!",
        "deployedBy": sender,
        "contracts": {
            "MockUSDT": mock_usdt_address,
            "ShineCore": shine_core_address,
            "ShineVault": shine_vault_address
        },
        "links": {
            "MockUSDT_BscScan": f"{BSCSCAN_BASE}/address/{mock_usdt_address}",
            "ShineCore_BscScan": f"{BSCSCAN_BASE}/address/{shine_core_address}",
            "ShineVault_BscScan": f"{BSCSCAN_BASE}/address/{shine_vault_address}"
        }
    }

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
