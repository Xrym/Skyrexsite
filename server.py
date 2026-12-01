import os
import re
import html
import json
import time
import uuid
import socket
import sqlite3
import logging
import secrets
import asyncio
import urllib.parse
from urllib.parse import urlparse
from collections import defaultdict
from typing import Optional, Dict, Any, List
import aiohttp
from aiohttp import web
import dotenv

# Sliding window rate limiters with memory self-pruning
CHAT_RATE_LIMITS = defaultdict(list)
AUTH_LOGIN_LIMITS = defaultdict(list)
AUTH_REGISTER_LIMITS = defaultdict(list)
AUTH_CODE_LIMITS = defaultdict(list)
AUTH_VERIFY_LIMITS = defaultdict(list)
CHAT_MAX_REQUESTS_PER_MINUTE = 25

# YooKassa payment gateway configuration
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "1196149").strip()
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "live_uhejMIgMudC6mPo4jRXD5hG-dRNFG8cYXvVDJEf5WVE").strip()
SUBSCRIPTION_PRICE = int(os.getenv("SUBSCRIPTION_PRICE", "490"))
SUBSCRIPTION_DAYS = int(os.getenv("SUBSCRIPTION_DAYS", "30"))

def get_client_ip(request: web.Request) -> str:
    """Securely resolves real client IP, prioritizing X-Real-IP from trusted reverse proxy (Nginx)."""
    real_ip = request.headers.get("X-Real-IP", "").strip()
    if real_ip:
        return real_ip
    xff = request.headers.get("X-Forwarded-For", "").strip()
    if xff:
        ips = [ip.strip() for ip in xff.split(",") if ip.strip()]
        if ips:
            return ips[-1] if len(ips) > 1 else ips[0]
    return request.remote or "127.0.0.1"

def check_ip_rate_limit(limits_dict: dict, ip: str, max_requests: int, window_seconds: int = 60) -> bool:
    """Enforces sliding window rate limit per IP and prunes memory when large."""
    now = time.time()
    valid_ts = [t for t in limits_dict.get(ip, []) if now - t < window_seconds]
    if len(valid_ts) >= max_requests:
        return False
    valid_ts.append(now)
    limits_dict[ip] = valid_ts
    if len(limits_dict) > 2000:
        cutoff = now - (window_seconds * 2)
        stale_keys = [k for k, ts in limits_dict.items() if not ts or ts[-1] < cutoff]
        for k in stale_keys:
            limits_dict.pop(k, None)
    return True

def check_rate_limit(ip: str) -> bool:
    """Enforces rate limiting per IP address to avoid API quota exhaustion."""
    return check_ip_rate_limit(CHAT_RATE_LIMITS, ip, max_requests=CHAT_MAX_REQUESTS_PER_MINUTE, window_seconds=60)

# Shared high-performance HTTP client session and concurrency limiter for LLM calls
_SHARED_CLIENT_SESSION: Optional[aiohttp.ClientSession] = None
MAX_CONCURRENT_LLM_REQUESTS = int(os.getenv("MAX_CONCURRENT_LLM_REQUESTS", "20"))
_LLM_SEMAPHORE: Optional[asyncio.Semaphore] = None

def get_llm_semaphore() -> asyncio.Semaphore:
    global _LLM_SEMAPHORE
    if _LLM_SEMAPHORE is None:
        _LLM_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_LLM_REQUESTS)
    return _LLM_SEMAPHORE

def get_shared_client_session() -> aiohttp.ClientSession:
    global _SHARED_CLIENT_SESSION
    if _SHARED_CLIENT_SESSION is None or _SHARED_CLIENT_SESSION.closed:
        connector = aiohttp.TCPConnector(
            limit=100,
            limit_per_host=30,
            enable_cleanup_closed=True,
            keepalive_timeout=60
        )
        _SHARED_CLIENT_SESSION = aiohttp.ClientSession(
            connector=connector,
            trust_env=True,
            timeout=aiohttp.ClientTimeout(total=75, connect=10)
        )
    return _SHARED_CLIENT_SESSION

from tg_admin_bot import TelegramAdminBot

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("skyrex_server")

# Load environment variables from .env
dotenv.load_dotenv()

DEBUG = os.getenv("DEBUG", "false").lower() == "true"
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# 1. Database & hardware tools imports
from bot_tools import search_price, format_price_results
from bot_tools.hardware_matcher import match_expert_assessment, enrich_and_rank_products, extract_chipset
from db.database import (
    seed_from_bot_db, get_stats, get_connection, get_median_prices,
    add_ai_rule, get_ai_rules, delete_ai_rule, reset_ai_rules,
    get_prompt_template, update_prompt_template, reset_prompt_template
)
from db.auth_db import (
    init_auth_db, login_user, register_user,
    get_user_by_token, logout_token,
    create_verification_code, verify_code_and_login, send_otp_email,
    create_registration_code, confirm_registration_and_login,
    request_password_reset, confirm_password_reset,
    update_user_nickname, activate_subscription,
    create_payment_record, update_payment_status, get_payment_record,
    add_support_message, get_support_messages, get_support_dialogs,
    mark_support_messages_read, send_support_reply_email,
    get_admin_payments, get_admin_users, delete_support_dialog, delete_user_by_id
)
from scraper.scheduler import BackgroundPriceScheduler

# Ensure SQLite databases are initialized & new component medians populated
seed_from_bot_db()
init_auth_db()
try:
    with get_connection() as _init_conn:
        _new_cnt = _init_conn.execute("SELECT COUNT(*) FROM median_prices WHERE COALESCE(condition, 'used') = 'new'").fetchone()[0]
        if _new_cnt == 0:
            from bot_tools.dynamic_medians import sync_new_component_medians
            _added = sync_new_component_medians(_init_conn)
            _init_conn.commit()
            logger.info(f"Populated {_added} new-component median prices on startup.")
except Exception as _e:
    logger.warning(f"Could not auto-populate new component medians on startup: {_e}")

# 2. Hardware specs detector & budget extractor
def extract_budget(text: str) -> Optional[int]:
    """Extracts target PC build budget from user prompt (e.g., '500 000 руб', '150к', 'бюджет 70000').
    For manual build optimization prompts, programmatically sums all component prices instead of
    mistaking a single component's price in parentheses for the total budget.
    """
    if not text:
        return None
    t = text.lower().replace(',', '.')

    # 1. Explicit budget keywords: 'бюджет 500 000', 'на 500 000', 'за 500 000', 'до 500 000', 'общая стоимость ...'
    m_kw = re.search(r'(?:бюджет(?:ом)?|общая\s+стоимость(?:\s+моей\s+сборки)?|итого|на|за|до|около|сумму|сумма|стоимост[ьюи])\s*:?\s*(\d[\d\s\xa0]{2,}\d|\d{4,})\s*(?:₽|руб|р)?', t)
    if m_kw:
        cleaned = re.sub(r'[\s\xa0]+', '', m_kw.group(1))
        if cleaned.isdigit():
            val = int(cleaned)
            if 3000 <= val <= 10000000:
                return val

    # 2. Patterns like '500к', '500 k', '500 тыс', '500тысяч'
    m_k = re.search(r'(\d+(?:\.\d+)?)\s*(?:к|k|тыс|тысяч)\b', t)
    if m_k:
        val = float(m_k.group(1)) * 1000
        if 3000 <= val <= 10000000:
            return int(val)

    # 3. Manual build list: programmatically sum all component prices in parentheses
    #    e.g. "Процессор: AMD Ryzen 5 5600 (9 000 ₽ руб.)"
    comp_prices = re.findall(
        r'(?:процессор|видеокарта|материнская\s+плата|оперативная\s+память|ssd|накопитель|кулер|блок\s+питания|корпус)[^:\n]*:\s*[^\n]*?\(\s*(\d[\d\s\xa0]{2,}\d|\d{4,})\s*(?:₽|руб|р)',
        t,
        re.IGNORECASE
    )
    if len(comp_prices) >= 2:
        total_manual = sum(int(re.sub(r'[\s\xa0]+', '', p)) for p in comp_prices if re.sub(r'[\s\xa0]+', '', p).isdigit())
        if 3000 <= total_manual <= 10000000:
            return total_manual

    # 4. Standalone numbers followed by 'руб' / 'р' (excluding numbers inside parentheses)
    t_no_parens = re.sub(r'\([^)]*\)', ' ', t)
    m_rub = re.search(r'(\d[\d\s\xa0]{2,}\d|\d{4,})\s*(?:₽|руб|рублей|р\b)', t_no_parens)
    if m_rub:
        cleaned = re.sub(r'[\s\xa0]+', '', m_rub.group(1))
        if cleaned.isdigit():
            val = int(cleaned)
            if 3000 <= val <= 10000000:
                return val

    return None

def detect_hardware_specs(product: dict) -> dict:
    """Detects CPU/Motherboard socket, RAM generation (DDR4/DDR5), and PSU wattage."""
    name = product.get("name", "")
    cat = product.get("category", "")
    name_upper = name.upper()
    specs = {
        "socket": None,
        "ram_type": None,
        "psu_watts": None
    }
    
    # Socket detection (case-insensitive, supports all model prefixes and micro-ATX M variants)
    if "AM5" in name_upper or re.search(r'Ryzen\s*(?:5|7|9)\s*(?:7\d{3}|8\d{3}|9\d{3})', name, re.I) or re.search(r'\b(?:X870|B850|B650|A620|X670)', name, re.I):
        specs["socket"] = "AM5"
    elif "AM4" in name_upper or re.search(r'Ryzen\s*(?:3|5|7|9)\s*(?:1\d{3}|2\d{3}|3\d{3}|4\d{3}|5\d{3})', name, re.I) or re.search(r'\b(?:B550|A520|B450|X570|A320)', name, re.I):
        specs["socket"] = "AM4"
    elif "1851" in name or re.search(r'\b(?:Z890|B860)', name, re.I) or "ULTRA 9" in name_upper or "ULTRA 7" in name_upper or "ULTRA 5" in name_upper:
        specs["socket"] = "LGA 1851"
    elif "1700" in name or re.search(r'i[3579]\s*[- ]?(?:12\d{3}|13\d{3}|14\d{3})', name, re.I) or re.search(r'\b(?:B760|Z790|H610|W680|Z690|B660)', name, re.I):
        specs["socket"] = "LGA 1700"
    elif "STR5" in name_upper or "THREADRIPPER" in name_upper:
        specs["socket"] = "sTR5"
    elif "1200" in name or re.search(r'i[3579]\s*[- ]?(?:10\d{3}|11\d{3})', name, re.I) or re.search(r'\b(?:B460|B560|H410|H510|Z490|Z590)', name, re.I):
        specs["socket"] = "LGA 1200"
    elif "1151" in name or re.search(r'i[3579]\s*[- ]?(?:6\d{3}|7\d{3}|8\d{3}|9\d{3})', name, re.I) or re.search(r'\b(?:H110|B250|B360|B365|Z370|Z390)', name, re.I):
        specs["socket"] = "LGA 1151"

    # RAM Type
    if "DDR5" in name_upper:
        specs["ram_type"] = "DDR5"
    elif "DDR4" in name_upper:
        specs["ram_type"] = "DDR4"
    elif "DDR3" in name_upper:
        specs["ram_type"] = "DDR3"
    elif specs["socket"] in ("AM5", "LGA 1851"):
        specs["ram_type"] = "DDR5"
    elif specs["socket"] in ("AM4", "LGA 1200", "LGA 1151"):
        specs["ram_type"] = "DDR4"

    # PSU Watts
    if cat == "psu":
        m_w = re.search(r'(\d{3,4})\s*(?:Вт|W|ватт)\b', name, re.I)
        if m_w:
            specs["psu_watts"] = int(m_w.group(1))

    return specs

# High-concurrency cached minimum prices per hardware category (TTL: 10 minutes)
_MARKET_MINS_CACHE: Dict[tuple, Dict[str, Any]] = {}

CATEGORY_ALLOWED_SHOPS: Dict[str, tuple] = {
    "gpu": ("Авито", "Wildberries"),
    "ram": ("Авито", "Wildberries"),
    "cpu": ("Wildberries", "Авито"),
    "ssd": ("Wildberries", "Авито", "ОнлайнТрейд"),
    "motherboard": ("Wildberries", "Авито", "DNS"),
    "psu": ("ОнлайнТрейд", "Wildberries"),
    "case": ("ОнлайнТрейд", "Wildberries"),
    "cooler": ("ОнлайнТрейд", "Wildberries"),
}

NEW_ONLY_CATEGORIES = {"psu", "case", "cooler"}


def is_shop_allowed_for_category(category: str, shop: str, used_decision: Optional[str] = None) -> bool:
    """Checks whether a shop is permitted for a given hardware category under the source matrix."""
    cat = (category or "").strip().lower()
    shop_l = (shop or "").strip().lower()
    if cat in NEW_ONLY_CATEGORIES and ("авито" in shop_l or "avito" in shop_l):
        return False
    if used_decision == "new" and ("авито" in shop_l or "avito" in shop_l):
        return False
    allowed = CATEGORY_ALLOWED_SHOPS.get(cat)
    if not allowed:
        return True
    return any(s.lower() in shop_l for s in allowed)


def get_category_shop_filter_sql(category: str, used_decision: Optional[str] = None) -> str:
    """Returns SQL AND clause enforcing allowed stores for the hardware category."""
    cat = (category or "").strip().lower()
    allowed = CATEGORY_ALLOWED_SHOPS.get(cat)
    if not allowed:
        return " AND shop NOT LIKE '%Авито%' " if used_decision == "new" else ""
    clauses = []
    for s in allowed:
        if s == "Авито":
            if cat in NEW_ONLY_CATEGORIES or used_decision == "new":
                continue
            clauses.append("shop LIKE '%Авито%'")
        else:
            clauses.append(f"shop = '{s}'")
    if not clauses:
        return " AND 1=0 "
    extra = " AND shop NOT LIKE '%Авито%' " if (cat in NEW_ONLY_CATEGORIES or used_decision == "new") else ""
    return f" AND ({' OR '.join(clauses)}){extra}"


def get_cached_market_mins(conn, used_decision: Optional[str] = None, user_ssd_cap: Optional[int] = None) -> Dict[str, int]:
    cache_key = (used_decision, user_ssd_cap)
    now = time.time()
    cached = _MARKET_MINS_CACHE.get(cache_key)
    if cached and (now - cached["ts"] < 600.0):
        return dict(cached["data"])

    market_mins = {}
    for cat in ['cpu', 'gpu', 'motherboard', 'ram', 'ssd', 'psu', 'cooler', 'case']:
        shop_clause = get_category_shop_filter_sql(cat, used_decision)
        if cat == 'case':
            row_min = conn.execute(
                f"SELECT MIN(price) FROM products WHERE category = 'case' AND (name LIKE '%XASTRA%' OR name LIKE '%xastra%') {shop_clause} AND price >= 500 AND available = 1"
            ).fetchone()
        elif cat == 'cooler':
            row_min = conn.execute(
                f"SELECT MIN(price) FROM products WHERE category = 'cooler' AND name NOT LIKE '%звуков%' AND name NOT LIKE '%videokarty%' AND name NOT LIKE '%geforce%' {shop_clause} AND price >= 500 AND available = 1"
            ).fetchone()
        elif cat == 'psu':
            row_min = conn.execute(
                f"SELECT MIN(price) FROM products WHERE category = 'psu' AND ((name LIKE '%Powercase%' AND name LIKE '%PW%') OR (name LIKE '%GamerStorm%' AND name LIKE '%PF%') OR (name LIKE '%1stPlayer%' AND name LIKE '%NGDP%')) {shop_clause} AND price >= 500 AND available = 1"
            ).fetchone()
        elif cat == 'ram':
            row_min = conn.execute(
                f"SELECT MIN(price) FROM products WHERE category = 'ram' AND (name LIKE '%DDR4%' OR name LIKE '%DDR5%') AND name NOT LIKE '%sodimm%' AND name NOT LIKE '%ноутбук%' AND name NOT LIKE '%неисправн%' {shop_clause} AND price >= 500 AND available = 1"
            ).fetchone()
        elif cat == 'ssd':
            cap_sub = ""
            if user_ssd_cap:
                cap_sub = f" AND (name LIKE '%{user_ssd_cap}%' OR name LIKE '%1tb%' OR name LIKE '%1тб%' OR name LIKE '%2tb%' OR name LIKE '%2тб%') " if user_ssd_cap >= 1024 else f" AND (name LIKE '%{user_ssd_cap}%' OR name LIKE '%512%' OR name LIKE '%500%') "
            row_min = conn.execute(
                f"SELECT MIN(price) FROM products WHERE category = 'ssd' {cap_sub} AND (name LIKE '%m.2%' OR name LIKE '%m2%' OR name LIKE '%nvme%') AND name NOT LIKE '%sata%' AND name NOT LIKE '%нерабоч%' AND name NOT LIKE '%под ремонт%' AND name NOT LIKE '%на запчаст%' {shop_clause} AND price >= 500 AND available = 1"
            ).fetchone()
            if not (row_min and row_min[0]) and cap_sub:
                row_min = conn.execute(
                    f"SELECT MIN(price) FROM products WHERE category = 'ssd' AND (name LIKE '%m.2%' OR name LIKE '%m2%' OR name LIKE '%nvme%') AND name NOT LIKE '%sata%' AND name NOT LIKE '%нерабоч%' AND name NOT LIKE '%под ремонт%' AND name NOT LIKE '%на запчаст%' {shop_clause} AND price >= 500 AND available = 1"
                ).fetchone()
        elif cat == 'gpu':
            row_min = conn.execute(
                f"SELECT MIN(price) FROM products WHERE category = 'gpu' AND name NOT LIKE '%GT210%' AND name NOT LIKE '%GT 210%' AND name NOT LIKE '%GT710%' AND name NOT LIKE '%GT 710%' AND name NOT LIKE '%GT730%' AND name NOT LIKE '%GT 730%' AND name NOT LIKE '%GT740%' AND name NOT LIKE '%GT 740%' AND name NOT LIKE '%неисправн%' AND name NOT LIKE '%на запчаст%' {shop_clause} AND price >= 500 AND available = 1"
            ).fetchone()
        elif cat == 'motherboard':
            row_min = conn.execute(
                f"SELECT MIN(price) FROM products WHERE category = 'motherboard' AND (name LIKE '%AM4%' OR name LIKE '%AM5%' OR name LIKE '%LGA 1700%' OR name LIKE '%LGA1700%' OR name LIKE '%H610%' OR name LIKE '%B760%' OR name LIKE '%A520%' OR name LIKE '%B450%' OR name LIKE '%B550%' OR name LIKE '%B650%' OR name LIKE '%A620%') {shop_clause} AND price >= 500 AND available = 1"
            ).fetchone()
        elif cat == 'cpu':
            row_min = conn.execute(
                f"SELECT MIN(price) FROM products WHERE category = 'cpu' AND (name LIKE '%Ryzen%' OR name LIKE '%Core i%' OR name LIKE '%i3%' OR name LIKE '%i5%' OR name LIKE '%i7%' OR name LIKE '%12100%' OR name LIKE '%12400%' OR name LIKE '%5500%' OR name LIKE '%5600%' OR name LIKE '%3600%') {shop_clause} AND price >= 500 AND available = 1"
            ).fetchone()
        else:
            row_min = conn.execute(
                f"SELECT MIN(price) FROM products WHERE category = ? {shop_clause} AND price >= 500 AND available = 1",
                (cat,)
            ).fetchone()
        market_mins[cat] = int(row_min[0]) if (row_min and row_min[0]) else 1000

    _MARKET_MINS_CACHE[cache_key] = {"data": market_mins, "ts": now}
    return dict(market_mins)

# 3. Dynamic context retrieval with budget awareness & hardware compatibility
def get_parsed_catalog_context(user_message: str, used_decision: Optional[str] = None, history: list = None) -> str:
    """Dynamically fetches real parsed products from SQLite catalog.db based on budget, query, and strict compatibility."""
    context_parts = []
    specific_results = []
    new_filter = " AND shop NOT LIKE '%Авито%' " if used_decision == 'new' else ""
    
    # 1. Search for specific items mentioned in user message (e.g. 'RTX 4070', 'Ryzen 7500F', 'Kingston')
    if user_message:
        raw_text = user_message.lower()
        search_terms = []

        # Find specific GPU / CPU models (e.g. "RTX 4070", "RX 7800", "GTX 1660", "Ryzen 5 7500F", "i5 13400")
        hw_patterns = [
            r'\b(?:rtx|gtx|rx|radeon|geforce)\s*\d{3,5}(?:\s*(?:ti|super|xt|xtx|gre))?\b',
            r'\b(?:ryzen\s*\d\s*\d{4}[a-z]*|ryzen\s*\d{4}[a-z]*)\b',
            r'\b(?:core\s*i[3579]\s*\d{4,5}[a-z]*|i[3579]\s*[- ]?\d{4,5}[a-z]*)\b',
            r'\b(?:b650|b550|b760|z790|z890|b850|a620|x670|x870)\b'
        ]
        for pat in hw_patterns:
            for match in re.finditer(pat, raw_text, re.IGNORECASE):
                term = match.group(0).strip()
                if term not in search_terms:
                    search_terms.append(term)

        # Bigrams of words (e.g. "kingston fury", "deepcool ak620", "be quiet")
        raw_words = [w for w in re.sub(r'[^\w\s]', ' ', user_message).split() if len(w) >= 2]
        for i in range(len(raw_words) - 1):
            pair = f"{raw_words[i]} {raw_words[i+1]}"
            if len(pair) >= 5 and pair not in search_terms and not (raw_words[i].isdigit() and raw_words[i+1].isdigit()):
                if any(k in pair.lower() for k in ['rtx', 'gtx', 'rx', 'ryzen', 'intel', 'amd', 'deepcool', 'kingston', 'asus', 'msi', 'gigabyte', 'palit', 'montech', 'cougar', 'be quiet', 'corsair', 'id-cooling', 'samsung', 'adata']):
                    search_terms.append(pair)

        # Fallback words
        stopwords = {
            'сборка', 'собери', 'купить', 'сколько', 'стоит', 'компьютер', 'привет', 'подскажи', 'рублей', 'бюджет',
            'игровой', 'игровая', 'игровые', 'игрового', 'игры', 'игра', 'гейминг', 'гейминга',
            'пк', 'комп', 'системник', 'сборки', 'сборку', 'собрать', 'подбери', 'посоветуй',
            'для', 'руб', 'рублей', 'тысяч', 'тыс', 'к', 'от', 'до', 'хороший', 'мощный', 'новый', 'нового'
        }
        for w in raw_words:
            w_lower = w.lower()
            if len(w) >= 3 and w_lower not in stopwords and not w.isdigit():
                if w not in search_terms:
                    search_terms.append(w)

        for term in search_terms[:6]:
            found = search_price(query=term, limit=4)
            for item in found:
                if not any(x['id'] == item['id'] for x in specific_results):
                    specific_results.append(item)
                    
    expert_components = get_median_prices(limit=300, condition="used")
    new_medians = get_median_prices(limit=300, condition="new")
    specific_results = enrich_and_rank_products(specific_results, expert_components)

    general_build_keywords = ['пк', 'сборк', 'собери', 'собрать', 'компьютер', 'системн', 'конфигурац']
    is_build_request = any(k in user_message.lower() for k in general_build_keywords)
    budget = extract_budget(user_message)
    
    # If this is a build request with budget, filter out specific results that exceed realistic GPU/core budget
    if budget and is_build_request:
        specific_results = [p for p in specific_results if p.get('price', 0) <= budget]
    # Enforce source matrix & strictly XASTRA cases only
    specific_results = [
        p for p in specific_results
        if is_shop_allowed_for_category(p.get('category', ''), p.get('shop', ''), used_decision)
        and (p.get('category') != 'case' or ('xastra' in p.get('name', '').lower()))
    ]

    cat_items = []
    if is_build_request or budget:
        with get_connection() as conn:
            user_ssd_cap = extract_ssd_capacity(user_message, history)

            # High-speed cached market minimum entry prices queried from catalog.db
            market_mins = get_cached_market_mins(conn, used_decision, user_ssd_cap)
            total_market_mins = sum(market_mins.values())

            supporting_cats = ['motherboard', 'cooler', 'ram', 'ssd', 'psu', 'case']
            min_supporting = sum(market_mins.get(c, 1000) for c in supporting_cats)

            if budget:
                # Rule 8: Core (GPU + CPU) gets remaining budget after supporting platform frame.
                # In gaming builds, GPU is ~68% of core budget, CPU is ~32% of core budget.
                available_core = max(budget - min_supporting, market_mins.get('cpu', 4500) + market_mins.get('gpu', 2106))
                has_core_headroom = available_core > (market_mins.get('cpu', 4500) + market_mins.get('gpu', 2106)) * 1.5
                min_gpu_price = max(int(available_core * 0.25), market_mins.get('gpu', 2106)) if has_core_headroom else market_mins.get('gpu', 2106)
                max_gpu_price = max(int(available_core * 0.68), market_mins.get('gpu', 2106))
                min_cpu_price = max(int(available_core * 0.10), market_mins.get('cpu', 4500)) if has_core_headroom else market_mins.get('cpu', 4500)
                max_cpu_price = max(int(available_core * 0.32), market_mins.get('cpu', 4500))

                # Dynamic ceilings for supporting platform components proportional to budget
                max_mb_price = max(int(budget * 0.18), market_mins.get('motherboard', 2500))
                max_ram_price = max(int(budget * 0.15), market_mins.get('ram', 4500))
                max_psu_price = max(int(budget * 0.12), market_mins.get('psu', 3000))
                max_ssd_price = max(int(budget * 0.12), market_mins.get('ssd', 1500))
                max_cooler_price = max(int(budget * 0.08), market_mins.get('cooler', 1000))
                max_case_price = max(int(budget * 0.10), market_mins.get('case', 2500))
            else:
                min_gpu_price = 0
                max_gpu_price = 9999999
                min_cpu_price = 0
                max_cpu_price = 9999999
                max_mb_price = 9999999
                max_ram_price = 9999999
                max_psu_price = 9999999
                max_ssd_price = 9999999
                max_cooler_price = 9999999
                max_case_price = 9999999

            # A. Select Candidate GPUs fitting budget (strictly Авито & Wildberries only)
            gpu_shop_filter = get_category_shop_filter_sql('gpu', used_decision)
            gpu_junk_filter = (
                " AND name NOT LIKE '%GT210%' AND name NOT LIKE '%GT 210%' "
                " AND name NOT LIKE '%GT710%' AND name NOT LIKE '%GT 710%' "
                " AND name NOT LIKE '%GT730%' AND name NOT LIKE '%GT 730%' "
                " AND name NOT LIKE '%GT740%' AND name NOT LIKE '%GT 740%' "
                " AND name NOT LIKE '%GT1030%' AND name NOT LIKE '%GT 1030%' "
                " AND name NOT LIKE '%N210%' "
                " AND name NOT LIKE '%CMP40%' AND name NOT LIKE '%CMP 40%' "
                " AND name NOT LIKE '%нерабоч%' AND name NOT LIKE '%под ремонт%' AND name NOT LIKE '%на запчаст%' "
            )
            all_gpus = [dict(r) for r in conn.execute(
                f"SELECT * FROM products WHERE category = 'gpu' AND price >= ? AND price <= ? {gpu_junk_filter} {gpu_shop_filter} ORDER BY price ASC",
                (min_gpu_price, max_gpu_price)
            ).fetchall()]
            if not all_gpus:
                all_gpus = [dict(r) for r in conn.execute(
                    f"SELECT * FROM products WHERE category = 'gpu' AND price <= ? {gpu_junk_filter} {gpu_shop_filter} ORDER BY price ASC LIMIT 20",
                    (max_gpu_price,)
                ).fetchall()]
            if not all_gpus:
                all_gpus = [dict(r) for r in conn.execute(
                    f"SELECT * FROM products WHERE category = 'gpu' {gpu_junk_filter} {gpu_shop_filter} ORDER BY price ASC LIMIT 20"
                ).fetchall()]
            
            # Sample across catalog percentiles up to max_gpu_price (from budget value to top performer)
            if len(all_gpus) > 8:
                step_g = len(all_gpus) - 1
                percentiles_g = [0, step_g // 6, 2 * step_g // 6, 3 * step_g // 6, 4 * step_g // 6, 5 * step_g // 6, step_g]
                raw_gpus = [all_gpus[i] for i in percentiles_g]
            else:
                raw_gpus = all_gpus
            cat_items.extend(enrich_and_rank_products(raw_gpus, expert_components, limit=8))

            # B. Select Candidate CPUs fitting budget (Wildberries priority + Авито, standalone CPUs only)
            cpu_shop_filter = get_category_shop_filter_sql('cpu', used_decision)
            cpu_filter_threadripper = " AND name NOT LIKE '%Threadripper%' " if (not budget or budget < 1000000) else ""
            cpu_filter_bundle = (
                " AND name NOT LIKE '%комплект%' "
                " AND name NOT LIKE '%komplekt%' "
                " AND name NOT LIKE '%материн%' "
                " AND name NOT LIKE '%плата%' "
                " AND name NOT LIKE '%plata%' "
                " AND name NOT LIKE '%motherboard%' "
                " AND name NOT LIKE '%b450%' "
                " AND name NOT LIKE '%b550%' "
                " AND name NOT LIKE '%b650%' "
                " AND name NOT LIKE '%b760%' "
                " AND name NOT LIKE '%b850%' "
                " AND name NOT LIKE '%h610%' "
                " AND name NOT LIKE '%a620%' "
                " AND name NOT LIKE '%z790%' "
                " AND name NOT LIKE '%x870%' "
                " AND name NOT LIKE '%с кулером%' "
                " AND name NOT LIKE '%s kulerom%' "
                " AND name NOT LIKE '%snowman%' "
                " AND name NOT LIKE '%vodyanka%' "
                " AND name NOT LIKE '%bashnya%' "
                " AND name NOT LIKE '%сборк%' "
                " AND name NOT LIKE '%sbork%' "
                " AND name NOT LIKE '%игровой пк%' "
                " AND name NOT LIKE '%+%' "
                " AND name NOT LIKE '%32gb%' "
                " AND name NOT LIKE '%16gb%' "
                " AND name NOT LIKE '%ddr5%' "
                " AND name NOT LIKE '%ddr4%' "
            )

            all_cpus = [dict(r) for r in conn.execute(
                f"SELECT * FROM products WHERE category = 'cpu' AND price >= ? AND price <= ? {cpu_filter_threadripper} {cpu_filter_bundle} {cpu_shop_filter} ORDER BY CASE WHEN shop = 'Wildberries' THEN 0 ELSE 1 END, price ASC",
                (min_cpu_price, max_cpu_price)
            ).fetchall()]
            if not all_cpus:
                all_cpus = [dict(r) for r in conn.execute(
                    f"SELECT * FROM products WHERE category = 'cpu' AND price <= ? {cpu_filter_threadripper} {cpu_filter_bundle} {cpu_shop_filter} ORDER BY CASE WHEN shop = 'Wildberries' THEN 0 ELSE 1 END, price ASC",
                    (max_cpu_price,)
                ).fetchall()]
            if not all_cpus:
                all_cpus = [dict(r) for r in conn.execute(f"SELECT * FROM products WHERE category = 'cpu' {cpu_filter_threadripper} {cpu_filter_bundle} {cpu_shop_filter} ORDER BY CASE WHEN shop = 'Wildberries' THEN 0 ELSE 1 END, price ASC LIMIT 20").fetchall()]

            if len(all_cpus) > 7:
                wb_cpus = [c for c in all_cpus if c.get("shop") == "Wildberries"]
                other_cpus = [c for c in all_cpus if c.get("shop") != "Wildberries"]
                other_cpus.sort(key=lambda x: x.get("price", 0))
                raw_cpus = list(wb_cpus[:3])
                if other_cpus:
                    step_c = len(other_cpus) - 1
                    percentiles_c = [0, step_c // 4, 2 * step_c // 4, 3 * step_c // 4, step_c]
                    for idx_c in percentiles_c:
                        if other_cpus[idx_c] not in raw_cpus:
                            raw_cpus.append(other_cpus[idx_c])
            else:
                raw_cpus = all_cpus

            selected_cpus = enrich_and_rank_products(raw_cpus, expert_components, limit=6)
            cat_items.extend(selected_cpus)

            # C. Detect Sockets of selected candidate CPUs to guarantee 100% MOTHERBOARD COMPATIBILITY
            candidate_sockets = set()
            for c in selected_cpus:
                specs = detect_hardware_specs(c)
                if specs["socket"]:
                    candidate_sockets.add(specs["socket"])

            # D. Select Motherboards matching candidate sockets (Wildberries, Авито, DNS)
            mb_shop_filter = get_category_shop_filter_sql('motherboard', used_decision)
            selected_mbs = []
            target_sockets_list = list(candidate_sockets) if candidate_sockets else ["AM4", "LGA 1700"]
            is_zen1 = bool(
                re.search(r'Ryzen\s*(?:3|5|7)\s*(?:1\d{3}|2\d{3})\b', user_message, re.I) or
                any(re.search(r'Ryzen\s*(?:3|5|7)\s*(?:1\d{3}|2\d{3})\b', c.get("name", ""), re.I) for c in selected_cpus) or
                any(re.search(r'Ryzen\s*(?:3|5|7)\s*(?:1\d{3}|2\d{3})\b', p.get("name", ""), re.I) for p in specific_results)
            )
            for target_socket in target_sockets_list:
                socket_kw = []
                if target_socket == "AM5":
                    socket_kw = ["%B650%", "%A620%", "%X670%", "%B850%", "%X870%", "%AM5%"]
                elif target_socket == "AM4":
                    if is_zen1:
                        # Hardware rule: Zen 1/Zen+ (Ryzen 1000/2000) are NOT supported by A520/B550 BIOS AGESA. Only B450/A320/B350
                        socket_kw = ["%B450%", "%A320%", "%B350%", "%AM4%"]
                    else:
                        socket_kw = ["%B450%", "%B550%", "%A520%", "%X570%", "%AM4%"]
                elif target_socket == "LGA 1700":
                    socket_kw = ["%H610%", "%B760%", "%Z790%", "%Z690%", "%1700%"]
                elif target_socket == "LGA 1200":
                    socket_kw = ["%H410%", "%H510%", "%B460%", "%B560%", "%1200%"]

                if socket_kw:
                    sql_kw = " OR ".join(["name LIKE ?"] * len(socket_kw))
                    rows = [dict(r) for r in conn.execute(
                        f"SELECT * FROM products WHERE category = 'motherboard' AND price <= ? AND ({sql_kw}) {mb_shop_filter} ORDER BY CASE WHEN shop = 'Wildberries' THEN 0 WHEN shop LIKE '%Авито%' THEN 1 ELSE 2 END, price ASC LIMIT 20",
                        [max_mb_price] + socket_kw
                    ).fetchall()]
                    if not rows:
                        rows = [dict(r) for r in conn.execute(
                            f"SELECT * FROM products WHERE category = 'motherboard' AND ({sql_kw}) {mb_shop_filter} ORDER BY CASE WHEN shop = 'Wildberries' THEN 0 WHEN shop LIKE '%Авито%' THEN 1 ELSE 2 END, price ASC LIMIT 20",
                            socket_kw
                        ).fetchall()]
                    compatible = []
                    for m in rows:
                        specs = detect_hardware_specs(m)
                        m_name = m.get("name", "").upper()
                        if is_zen1 and any(chip in m_name for chip in ["A520", "B550"]):
                            continue  # Firmware incompatible: Zen 1/Zen+ will not boot on A520/B550
                        if specs["socket"] == target_socket or not specs["socket"]:
                            m["detected_socket"] = target_socket
                            m["detected_ram"] = specs["ram_type"] or ("DDR5" if target_socket == "AM5" else "DDR4")
                            compatible.append(m)
                    selected_mbs.extend(enrich_and_rank_products(compatible, expert_components, limit=3, sort_by_price_desc=False))

            cat_items.extend(selected_mbs)

            # E. Detect RAM Types required by selected compatible motherboards (strictly Авито priority + Wildberries)
            ram_shop_filter = get_category_shop_filter_sql('ram', used_decision)
            required_ram_types = set(mb.get("detected_ram") for mb in selected_mbs if mb.get("detected_ram"))
            if not required_ram_types:
                required_ram_types = {"DDR4"}

            ram_junk_filter = (
                " AND name NOT LIKE '%SODIMM%' AND name NOT LIKE '%SO-DIMM%' AND name NOT LIKE '%ноутбук%' "
                " AND name NOT LIKE '%для ноут%' AND name NOT LIKE '%неисправн%' AND name NOT LIKE '%под заказ%' "
                " AND name NOT LIKE '%связка%' AND name NOT LIKE '%комплект с%' AND name NOT LIKE '%комплект материн%' "
            )

            def get_ram_capacity(name):
                m_cap = re.search(r'(\d+)\s*(?:гб|gb)\b', name, re.I)
                if m_cap:
                    return int(m_cap.group(1))
                return 16

            def is_clean_ram(name: str) -> bool:
                nl = name.lower()
                bad = ["sodimm", "so-dimm", "ноутбук", "для ноут", "неисправн", "под заказ", "связка", "комплект с", "на запчаст", "на запчасти"]
                return not any(b in nl for b in bad)

            selected_rams = []
            for r_type in required_ram_types:
                kw = "%ddr5%" if r_type == "DDR5" else "%ddr4%"
                rows = [dict(r) for r in conn.execute(
                    f"SELECT * FROM products WHERE category = 'ram' AND name LIKE ? AND price <= ? {ram_shop_filter} ORDER BY CASE WHEN shop LIKE '%Авито%' THEN 0 ELSE 1 END, price ASC LIMIT 30",
                    (kw, max_ram_price)
                ).fetchall()]
                if not rows:
                    rows = [dict(r) for r in conn.execute(
                        f"SELECT * FROM products WHERE category = 'ram' AND name LIKE ? {ram_shop_filter} ORDER BY CASE WHEN shop LIKE '%Авито%' THEN 0 ELSE 1 END, price ASC LIMIT 30",
                        (kw,)
                    ).fetchall()]
                filtered_r = []
                for r in rows:
                    if not is_clean_ram(r.get("name", "")):
                        continue
                    specs = detect_hardware_specs(r)
                    cap = get_ram_capacity(r.get("name", ""))
                    r["detected_capacity"] = cap
                    r["detected_ram"] = r_type
                    filtered_r.append(r)
                # Sort: largest capacity first, then Avito priority (when allowed), then lowest price
                filtered_r.sort(key=lambda x: (
                    -x.get("detected_capacity", 16),
                    0 if ('Авито' in x.get('shop', '') and used_decision != 'new') else 1,
                    x.get("price", 0)
                ))
                selected_rams.extend(enrich_and_rank_products(filtered_r, expert_components, limit=3, sort_by_price_desc=None))

            cat_items.extend(selected_rams)

            # F. Select PSUs fitting budget (STRICTLY NEW from ОнлайнТрейд / Wildberries; whitelisted models)
            psu_shop_filter = get_category_shop_filter_sql('psu', used_decision)
            has_flagship_gpu = any(
                any(k in g.get("name", "").upper() for k in ["5080", "5090", "4080", "4090", "3080", "3090", "7900 XTX", "7900XTX", "7900 XT"])
                for g in raw_gpus
            )

            if has_flagship_gpu:
                # Flagship GPUs strictly require ATX 3.1 80+ Gold (1stPlayer NGDP 850W/1000W); PF Bronze prohibited
                psu_whitelist = " AND (name LIKE '%1STPLAYER%' AND name LIKE '%NGDP%' AND name NOT LIKE '%1200%') "
            else:
                psu_whitelist = """
                    AND (
                        (name LIKE '%Powercase%' AND (name LIKE '%PW500%' OR name LIKE '%PW600%' OR name LIKE '%PW700%' OR name LIKE '%PW 500%' OR name LIKE '%PW 600%' OR name LIKE '%PW 700%' OR name LIKE '%PW-500%' OR name LIKE '%PW-600%' OR name LIKE '%PW-700%'))
                        OR (name LIKE '%GAMERSTORM%' AND (name LIKE '%PF600%' OR name LIKE '%PF650%' OR name LIKE '%PF700%' OR name LIKE '%PF750%' OR name LIKE '%PF800%' OR name LIKE '%PF850%' OR name LIKE '%PF 600%' OR name LIKE '%PF 650%' OR name LIKE '%PF 700%' OR name LIKE '%PF 750%' OR name LIKE '%PF 800%' OR name LIKE '%PF 850%' OR name LIKE '%PF%X%' OR name LIKE '%PF%D%'))
                        OR (name LIKE '%1STPLAYER%' AND name LIKE '%NGDP%' AND name NOT LIKE '%1200%')
                    )
                """
            raw_psus = [dict(r) for r in conn.execute(
                f"SELECT * FROM products WHERE category = 'psu' AND price <= ? {psu_whitelist} {psu_shop_filter} ORDER BY price ASC LIMIT 20",
                (max_psu_price,)
            ).fetchall()]
            if not raw_psus:
                raw_psus = [dict(r) for r in conn.execute(f"SELECT * FROM products WHERE category = 'psu' {psu_whitelist} {psu_shop_filter} ORDER BY price ASC LIMIT 20").fetchall()]
            diverse_psus = []
            seen_p_ids = set()
            for p in sorted(raw_psus, key=lambda x: x.get("price", 0)):
                if p["id"] not in seen_p_ids:
                    diverse_psus.append(p)
                    seen_p_ids.add(p["id"])
                    if len(diverse_psus) >= 2:
                        break
            for p in enrich_and_rank_products(raw_psus, expert_components, limit=5):
                if p["id"] not in seen_p_ids:
                    diverse_psus.append(p)
                    seen_p_ids.add(p["id"])
                    if len(diverse_psus) >= 5:
                        break
            cat_items.extend(diverse_psus if diverse_psus else enrich_and_rank_products(raw_psus, expert_components, limit=5))

            # G. Select SSDs fitting budget (Wildberries & Авито main, ОнлайнТрейд rare; strictly M.2 NVMe)
            ssd_shop_filter = get_category_shop_filter_sql('ssd', used_decision)
            ssd_filter = (
                " AND (name LIKE '%m.2%' OR name LIKE '%m2%' OR name LIKE '%nvme%') "
                " AND name NOT LIKE '%sata%' "
                " AND name NOT LIKE '%msata%' "
                " AND name NOT LIKE '%нерабоч%' "
                " AND name NOT LIKE '%под ремонт%' "
                " AND name NOT LIKE '%на запчаст%' "
                " AND name NOT LIKE '%диски%' "
                " AND name NOT LIKE '%m225%' "
                " AND name NOT LIKE '%ngff%' "
                " AND name NOT LIKE '%/ 256%' "
                " AND name NOT LIKE '%/ 512%' "
            )

            # Check if user explicitly asked for SSD capacity in message or history
            user_ssd_cap = extract_ssd_capacity(user_message, history)

            if user_ssd_cap:
                min_ssd_cap = user_ssd_cap
                cap_filter = f" AND (name LIKE '%{user_ssd_cap}%' OR name LIKE '%1tb%' OR name LIKE '%1тб%' OR name LIKE '%2tb%' OR name LIKE '%2тб%') " if user_ssd_cap >= 1024 else f" AND (name LIKE '%{user_ssd_cap}%' OR name LIKE '%512%' OR name LIKE '%500%') "
                raw_ssds = [dict(r) for r in conn.execute(
                    f"SELECT * FROM products WHERE category = 'ssd' {ssd_filter} {cap_filter} {ssd_shop_filter} AND price <= ? ORDER BY CASE WHEN shop = 'Wildberries' THEN 0 WHEN shop LIKE '%Авито%' THEN 1 ELSE 2 END, price ASC LIMIT 25",
                    (max_ssd_price,)
                ).fetchall()]
                if not raw_ssds:
                    # Keep user requested capacity even if slightly exceeding dynamic max_ssd_price
                    raw_ssds = [dict(r) for r in conn.execute(
                        f"SELECT * FROM products WHERE category = 'ssd' {ssd_filter} {cap_filter} {ssd_shop_filter} ORDER BY CASE WHEN shop = 'Wildberries' THEN 0 WHEN shop LIKE '%Авито%' THEN 1 ELSE 2 END, price ASC LIMIT 25"
                    ).fetchall()]
            else:
                min_ssd_cap = 256
                # Provide a variety of SSD capacities (512GB, 1TB) so neural network can choose dynamically
                raw_ssds = [dict(r) for r in conn.execute(
                    f"SELECT * FROM products WHERE category = 'ssd' {ssd_filter} {ssd_shop_filter} AND price <= ? ORDER BY CASE WHEN shop = 'Wildberries' THEN 0 WHEN shop LIKE '%Авито%' THEN 1 ELSE 2 END, price ASC LIMIT 30",
                    (max_ssd_price,)
                ).fetchall()]
                if not raw_ssds:
                    raw_ssds = [dict(r) for r in conn.execute(
                        f"SELECT * FROM products WHERE category = 'ssd' {ssd_filter} {ssd_shop_filter} ORDER BY CASE WHEN shop = 'Wildberries' THEN 0 WHEN shop LIKE '%Авито%' THEN 1 ELSE 2 END, price ASC LIMIT 30"
                    ).fetchall()]

            def get_ssd_capacity(name):
                m_tb = re.search(r'(\d+)\s*(?:тб|tb)\b', name, re.I)
                if m_tb:
                    return int(m_tb.group(1)) * 1024
                m_gb = re.search(r'(\d{3,4})\s*(?:гб|gb)\b', name, re.I)
                if m_gb:
                    return int(m_gb.group(1))
                return 512

            for s in raw_ssds:
                s["detected_capacity"] = get_ssd_capacity(s.get("name", ""))

            if user_ssd_cap:
                valid_ssds = [
                    s for s in raw_ssds 
                    if s.get("detected_capacity", 0) == user_ssd_cap or (user_ssd_cap == 1024 and 960 <= s.get("detected_capacity", 0) <= 1024)
                ]
            else:
                valid_ssds = [
                    s for s in raw_ssds 
                    if (s.get("detected_capacity", 0) >= min_ssd_cap and (min_ssd_cap < 512 or re.search(r'(?:512|500|1000|1024|1\s*тб|1\s*tb)', s.get("name", ""), re.I)))
                ]
            if not valid_ssds:
                valid_ssds = raw_ssds

            # Sort candidate SSDs: highest capacity first, then WB/Avito before OT, then lowest price
            ranked_ssds = sorted(valid_ssds, key=lambda x: (
                -x["detected_capacity"],
                0 if x.get("shop") == "Wildberries" else (1 if "Авито" in x.get("shop", "") else 2),
                x.get("price", 0)
            ))

            diverse_ssds = []
            seen_ids = set()
            # 1. Best value by volume (largest capacity with lowest price)
            for s in ranked_ssds:
                if s["id"] not in seen_ids:
                    diverse_ssds.append(s)
                    seen_ids.add(s["id"])
                    if len(diverse_ssds) >= 3:
                        break

            # 2. Add variety of price points (budget to higher) so bot sees different price tiers
            for s in sorted(valid_ssds, key=lambda x: x.get("price", 0)):
                if s["id"] not in seen_ids:
                    diverse_ssds.append(s)
                    seen_ids.add(s["id"])
                    if len(diverse_ssds) >= 6:
                        break

            cat_items.extend(enrich_and_rank_products(diverse_ssds, expert_components, limit=6, sort_by_price_desc=None))

            # H. Select Coolers fitting budget (STRICTLY NEW from ОнлайнТрейд / Wildberries)
            cooler_shop_filter = get_category_shop_filter_sql('cooler', used_decision)
            cooler_filter = (
                "WHERE category = 'cooler' "
                "AND name NOT LIKE '%звуков%' AND url NOT LIKE '%zvukovye_karty%' AND name NOT LIKE '%audio%' "
                "AND url NOT LIKE '%videokarty%' AND name NOT LIKE '%geforce%' AND name NOT LIKE '%radeon%' "
                "AND name NOT LIKE '%rtx%' AND name NOT LIKE '%gtx%'"
            )
            has_hot_cpu = any(
                any(k in c.get("name", "").upper() for k in ["7800X3D", "9800X3D", "7900", "7950", "9900", "9950", "13700", "14700", "13900", "14900", "I7", "I9", "RYZEN 7", "RYZEN 9"])
                for c in selected_cpus
            )

            if has_hot_cpu:
                # Hot & flagship CPUs strictly require dual-tower coolers or AIO
                row_min_dual = conn.execute(
                    f"SELECT MIN(price) FROM products WHERE category = 'cooler' AND (name LIKE '%AK620%' OR name LIKE '%AG620%' OR name LIKE '%PEERLESS%' OR name LIKE '%ASSASSIN%' OR name LIKE '%PHANTOM%' OR name LIKE '%СЖО%' OR name LIKE '%AIO%') {cooler_shop_filter} AND price >= 500 AND available = 1"
                ).fetchone()
                min_cooler_price = int(row_min_dual[0]) if (row_min_dual and row_min_dual[0]) else 3500
                cooler_filter += " AND (name LIKE '%AK620%' OR name LIKE '%AG620%' OR name LIKE '%PEERLESS%' OR name LIKE '%ASSASSIN%' OR name LIKE '%PHANTOM%' OR name LIKE '%FROZEN%' OR name LIKE '%AIO%' OR name LIKE '%СЖО%' OR price >= 4000) "
            else:
                min_cooler_price = market_mins.get('cooler', 683)

            raw_coolers = [dict(r) for r in conn.execute(
                f"SELECT * FROM products {cooler_filter} {cooler_shop_filter} AND price >= ? AND price <= ? ORDER BY price ASC LIMIT 20",
                (min_cooler_price, max_cooler_price)
            ).fetchall()]
            if not raw_coolers:
                raw_coolers = [dict(r) for r in conn.execute(
                    f"SELECT * FROM products {cooler_filter} {cooler_shop_filter} AND price <= ? ORDER BY price ASC LIMIT 20",
                    (max_cooler_price,)
                ).fetchall()]
            cat_items.extend(enrich_and_rank_products(raw_coolers, expert_components, limit=5, sort_by_price_desc=False))

            # I. Select Cases directly from catalog (strictly XASTRA brand, ОнлайнТрейд / Wildberries)
            case_shop_filter = get_category_shop_filter_sql('case', used_decision)
            xastra_filter = " AND (name LIKE '%XASTRA%' OR name LIKE '%xastra%') "
            raw_cases = [dict(r) for r in conn.execute(
                f"SELECT * FROM products WHERE category = 'case' {xastra_filter} {case_shop_filter} AND price <= ? ORDER BY price ASC LIMIT 20",
                (max_case_price,)
            ).fetchall()]
            if not raw_cases:
                raw_cases = [dict(r) for r in conn.execute(
                    f"SELECT * FROM products WHERE category = 'case' {xastra_filter} {case_shop_filter} ORDER BY price ASC LIMIT 20"
                ).fetchall()]
            if raw_cases:
                cat_items.extend(enrich_and_rank_products(raw_cases, expert_components, limit=5, sort_by_price_desc=False))

    # 0. Provide dynamically calculated medians directly from the database (products / Avito)
    from bot_tools.dynamic_medians import calculate_component_median_from_db

    matched_expert_medians = []
    seen_chips = set()

    extracted_chips = set()
    for term in search_terms:
        c = extract_chipset(term)
        if c:
            extracted_chips.add(c)
    msg_chip = extract_chipset(user_message)
    if msg_chip:
        extracted_chips.add(msg_chip)

    # Also extract chipsets of candidate GPUs and CPUs in cat_items so dynamic medians are ALWAYS included for builds
    for item in cat_items:
        if item.get("category") in ("gpu", "cpu") or "Авито" in item.get("shop", ""):
            c = extract_chipset(item.get("name", ""))
            if c:
                extracted_chips.add(c)

    # 1. Primary: Calculate real-time dynamic median directly from live Avito listings in catalog.db
    for chip in extracted_chips:
        db_stat = calculate_component_median_from_db(chip, condition="used")
        if db_stat and db_stat.get("median", 0) > 0:
            matched_expert_medians.append({
                "componentname": chip,
                "price": db_stat["median"],
                "comment": f"Динамически рассчитано по {db_stat['count']} реальным объявлениям Авито: от {db_stat['min']:,} до {db_stat['max']:,} ₽"
            })
            seen_chips.add(chip)

    # 2. Check median_prices (used) in database for any items not covered above
    for exp in expert_components:
        exp_name = exp.get("componentname", "")
        exp_chip = extract_chipset(exp_name)
        if exp_chip and exp_chip in extracted_chips and exp_chip not in seen_chips:
            matched_expert_medians.append(exp)
            seen_chips.add(exp_chip)

    if not matched_expert_medians and specific_results:
        for p in specific_results:
            p_chip = extract_chipset(p.get("name", ""))
            if p_chip and p_chip not in seen_chips:
                db_stat = calculate_component_median_from_db(p_chip, p.get("category", ""), condition="used")
                if db_stat and db_stat.get("median", 0) > 0:
                    matched_expert_medians.append({
                        "componentname": p_chip,
                        "price": db_stat["median"],
                        "comment": f"Динамически рассчитано по {db_stat['count']} реальным объявлениям Авито: от {db_stat['min']:,} до {db_stat['max']:,} ₽"
                    })
                    seen_chips.add(p_chip)

    # 3. Also gather NEW component median prices (Wildberries / ОнлайнТрейд) for single-item price queries & reference
    matched_new_medians = []
    seen_new_chips = set()
    for chip in extracted_chips:
        new_stat = calculate_component_median_from_db(chip, condition="new")
        if new_stat and new_stat.get("median", 0) > 0:
            matched_new_medians.append({
                "componentname": chip,
                "price": new_stat["median"],
                "comment": f"Медиана новых ({new_stat['count']} товаров WB/ОнлайнТрейд: {new_stat['min']:,} – {new_stat['max']:,} ₽)"
            })
            seen_new_chips.add(chip)
    for nm in new_medians:
        nm_name = nm.get("componentname", "")
        nm_chip = extract_chipset(nm_name)
        if nm_chip and nm_chip in extracted_chips and nm_chip not in seen_new_chips:
            matched_new_medians.append(nm)
            seen_new_chips.add(nm_chip)
        elif not is_build_request and any(w in nm_name.lower() for w in user_message.lower().split() if len(w) >= 3):
            if nm_name.lower() not in seen_new_chips:
                matched_new_medians.append(nm)
                seen_new_chips.add(nm_name.lower())

    if matched_expert_medians:
        context_parts.append("=== МЕДИАННЫЕ ЦЕНЫ ИЗ БАЗЫ ДАННЫХ (АВИТО Б/У) ===")
        for exp in matched_expert_medians:
            p_str = f"{exp['price']:,} руб".replace(",", " ")
            comm = f" — {exp['comment']}" if exp.get('comment') else ""
            context_parts.append(f"• {exp['componentname']}: {p_str}{comm}")

    if matched_new_medians:
        context_parts.append("=== МЕДИАННЫЕ ЦЕНЫ НА НОВЫЕ КОМПЛЕКТУЮЩИЕ (WILDBERRIES / ОНЛАЙНТРЕЙД) ===")
        for nm in matched_new_medians:
            p_str = f"{nm['price']:,} руб".replace(",", " ")
            comm = f" — {nm['comment']}" if nm.get('comment') else ""
            context_parts.append(f"• {nm['componentname']} (новый): {p_str}{comm}")

    if matched_expert_medians or matched_new_medians:
        context_parts.append(
            "⚠️ ПРАВИЛО МЕДИАННЫХ ЦЕН: При ответе на вопрос о цене или стоимости конкретного компонента (как Б/У, так и нового) "
            "СТРОГО опирайся на указанные выше медианные цены из таблицы median_prices и актуальные товары каталога! "
            "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО завышать или занижать медиану ради подгонки под бюджет!"
        )

    all_products = specific_results + [p for p in cat_items if not any(x['id'] == p['id'] for x in specific_results)]
    
    if all_products:
        budget_header = f" ПОД БЮДЖЕТ {budget:,} РУБ" if budget else ""
        context_parts.append(f"=== АКТУАЛЬНЫЕ ЦЕНЫ И НАЛИЧИЕ ИЗ КАТАЛОГА (АВИТО, WILDBERRIES, ОНЛАЙНТРЕЙД){budget_header} ===")
        if budget:
            context_parts.append(
                f"🧠 ОБЯЗАТЕЛЬНЫЙ ЭТАП ПРЕДВАРИТЕЛЬНОГО РАСЧЕТА И АНАЛИЗА (В УМЕ ПЕРЕД ВЫДАЧЕЙ ОТВЕТА):\n"
                f"1. ПРОВЕРКА СОВМЕСТИМОСТИ СОКЕТА И ПЛАТФОРМЫ:\n"
                f"   - Определи сокет и микроархитектуру выбранного процессора (например, AM4 Zen 1 vs Zen 3, AM5, LGA1700).\n"
                f"   - Выбирай материнскую плату ИСКЛЮЧИТЕЛЬНО совместимую по сокету и чипсету:\n"
                f"     * Для AM4: для Ryzen 1000/2000 (Ryzen 5 1600, 2600) — СТРОГО A320 или B450! Платы A520 и B550 категорически запрещены (нет поддержки в BIOS, ПК не запустится)!\n"
                f"     * Для AM4: для Ryzen 3000/4000/5000 (Ryzen 3600, 5500, 5600) — A520, B450 или B550.\n"
                f"     * Для AM5 — строго AM5: B650/A620; для LGA1700 — строго H610/B760!\n"
                f"   - Поколение оперативной памяти ОБЯЗАНО в точности совпадать с материнской платой (DDR4 к DDR4, DDR5 к DDR5)!\n\n"
                f"2. ПОДБОР НАКОПИТЕЛЯ (SSD M.2 NVMe):\n"
                f"   - Если клиент в запросе прямо указал желаемый объем накопителя (например: 512 ГБ, 1 ТБ или 2 ТБ) — СТРОГО выбирай SSD запрошенного пользователем объема!\n"
                f"   - Если клиент не указал объем, выбирай оптимальный объем накопителя динамически под доступный бюджет и баланс сборки из переданного каталога, чтобы не урезать ключевую мощность видеокарты и процессора.\n\n"
                f"3. ДИНАМИЧЕСКИЙ МАТЕМАТИЧЕСКИЙ РАСЧЕТ ОСТАТКА НА ВИДЕОКАРТУ:\n"
                f"   - Сложи реальные актуальные цены 7 базовых компонентов из переданного каталога:\n"
                f"     База = Цена(Процессор) + Цена(Материнская плата) + Цена(Кулер) + Цена(ОЗУ) + Цена(SSD) + Цена(Блок питания) + Цена(Корпус).\n"
                f"   - Вычисли максимально допустимый остаток бюджета на видеокарту: Доступно_на_GPU = {budget:,} руб - База.\n"
                f"   - Выбери из каталога видеокарту, цена которой СТРОГО МЕНЬШЕ или РАВНА полученному остатку (Цена(GPU) <= Доступно_на_GPU)!\n"
                f"   - КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО брать видеокарту дороже вычисленного остатка, иначе сумма превысит бюджет!\n"
                f"   - КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО заниматься искусственной «подгонкой под бюджет» и раздувать цены на ОЗУ, SSD, БП или корпус XASTRA (цены на корпуса XASTRA бери строго из переданного каталога товаров без искусственного завышения!). Весь оставшийся бюджет направляй в максимально мощную видеокарту из каталога! Если видеокарта дешевле остатка — остаток честно пиши отдельной строкой 'Остаток от бюджета: X руб.' без накрутки цен на детали!\n\n"
                f"4. ИТОГОВАЯ МАТЕМАТИЧЕСКАЯ ПРОВЕРКА:\n"
                f"   - В сборке ОБЯЗАНЫ присутствовать строго ВСЕ 8 пронумерованных компонентов: 1. Процессор, 2. Материнская плата, 3. Кулер, 4. Память, 5. Видеокарта, 6. SSD, 7. Блок питания, 8. Корпус!\n"
                f"   - Точная сумма ВСЕХ 8 позиций ОБЯЗАНА БЫТЬ строго меньше или равна {budget:,} руб (Сумма <= {budget:,} руб)!\n"
                f"   - В строке 'Точная суммарная стоимость:' выведи математически точную сумму цен всех 8 выбранных позиций.\n"
                f"   - КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО превышать этот лимит даже на 1 рубль, начинать пересчитывать сборку на ходу ('Стоп, пересчитываем...') или писать в примечании оправдания!\n"
                f"   - Сразу выведи ОДИН идеальный вариант, который строго укладывается в {budget:,} руб, без ошибок в арифметике и без повторных пересчётов!\n\n"
                f"5. СТРОГИЕ ИСТОЧНИКИ КОМПЛЕКТУЮЩИХ И ПРИОРИТЕТЫ (согласно регламенту Skyrex):\n"
                f"   - Видеокарты: ТОЛЬКО Авито (Б/У) и Wildberries (на остальных площадках цены преимущественно завышены)\n"
                f"   - Оперативная память: Авито (Б/У — приоритет) и Wildberries (на WB цены ненамного выше)\n"
                f"   - Процессоры: Wildberries (приоритет — особенно выгодные цены при заказе из-за рубежа, например Ryzen 5 5600) и Авито (Б/У)\n"
                f"   - SSD: основные источники — Wildberries и Авито (Б/У); ОнлайнТрейд используется в редких случаях\n"
                f"   - Материнские платы: основные источники — Wildberries и Авито (Б/У); DNS — дополнительный источник\n"
                f"   - Блоки питания (PSU): ТОЛЬКО НОВЫЕ из ОнлайнТрейд или Wildberries (только модели Powercase PW, GamerStorm PF600X+, 1stPlayer NGDP; обычные DeepCool и Б/У БП с Авито КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНЫ!)\n"
                f"   - Кулеры для процессоров: ТОЛЬКО НОВЫЕ из ОнлайнТрейд или Wildberries (обе площадки; Б/У с Авито запрещены)\n"
                f"   - Корпус: ТОЛЬКО НОВЫЕ из ОнлайнТрейд или Wildberries (обе площадки; только бренд XASTRA!). ОБЯЗАТЕЛЬНО оформляй пункт 8 активной кликабельной HTML-ссылкой из каталога: <a href='ССЫЛКА_ИЗ_КАТАЛОГА' target='_blank'>Корпус XASTRA Модель</a> с указанием магазина в скобках: (Wildberries) или (ОнлайнТрейд). Категорически запрещено оставлять корпус обычным текстом без ссылки!"
            )
        if budget and budget < total_market_mins:
            context_parts.append(
                f"⚠️ ПРАВИЛО НЕДОСТАТОЧНОГО БЮДЖЕТА ({budget:,} РУБ):\n"
                f"1. Заявленного бюджета ({budget:,} руб.) недостаточно, чтобы покрыть даже минимальные рыночные цены каталога и вторичного рынка для всех 8 обязательных компонентов (динамический суммарный минимум по базе составляет {total_market_mins:,} руб.).\n"
                f"2. ПРАВИЛО ЧЕСТНОГО БЮДЖЕТА: КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО занижать цены компонентов или обещать сборку за {budget:,} руб., а затем насчитывать большую сумму!\n"
                f"   - Встроенную графику (APU) мы не предлагаем — предлагаем только полноценные ПК с дискретной видеокартой.\n"
                f"   - СРАЗУ в первой же строчке честно предупреди клиента: 'Собрать полноценный игровой компьютер с дискретной видеокартой за данный бюджет ({budget:,} руб.) невозможно, так как даже по минимальным рыночным ценам вторичного рынка сумма 8 обязательных компонентов превышает эту сумму. Минимальный честный порог входа для полноценной работоспособной сборки составляет около {total_market_mins:,} руб. Ниже представлена оптимальная конфигурация под этот минимальный порог входа:' — и выведи сборку строго по актуальным минимальным ценам каталога!\n"
                f"   - В конце сборки укажи отдельной строкой: 'Не хватает до минимального порога: {total_market_mins - budget:,} руб.' (разница между суммой сборки и бюджетом клиента)."
            )
        # Partition into category buckets
        cpus = [p for p in all_products if p.get('category') == 'cpu']
        gpus = [p for p in all_products if p.get('category') == 'gpu']
        mbs = [p for p in all_products if p.get('category') == 'motherboard']
        rams = [p for p in all_products if p.get('category') == 'ram']
        psus = [p for p in all_products if p.get('category') == 'psu']
        ssds = [p for p in all_products if p.get('category') == 'ssd']
        coolers = [p for p in all_products if p.get('category') == 'cooler']
        cases = [p for p in all_products if p.get('category') == 'case']

        def format_product_line(p):
            specs = detect_hardware_specs(p)
            spec_tags = []
            if specs["socket"]:
                socket_platform = ""
                if specs["socket"] in ("AM4", "AM5"):
                    socket_platform = " (AMD Ryzen)"
                elif specs["socket"] in ("LGA 1700", "LGA 1851", "LGA 1200"):
                    socket_platform = " (Intel Core)"
                spec_tags.append(f"Сокет: {specs['socket']}{socket_platform}")
            if specs["ram_type"]:
                spec_tags.append(f"Память: {specs['ram_type']}")
            if specs["psu_watts"]:
                spec_tags.append(f"Мощность: {specs['psu_watts']}W")
            tag_str = f" [{ ' | '.join(spec_tags) }]" if spec_tags else ""

            price_str = f"{p['price']:,} руб".replace(",", " ")
            old_str = f" (старая цена: {p['old_price']:,} руб)".replace(",", " ") if p.get('old_price') else ""
            product_url = p.get('url') if p.get('url') and str(p['url']).startswith('http') else make_marketplace_search_url(p.get('shop', ''), p['name'])
            return f"- [{p.get('shop', 'ОнлайнТрейд')}] {p['name']}. Цена: {price_str}{old_str}{tag_str}. Ссылка: {product_url}"

        # 1. CPUs
        if cpus:
            context_parts.append("\n=== 1. ПРОЦЕССОРЫ (CPU) ===")
            for p in cpus[:6]:
                context_parts.append(format_product_line(p))

        # 2. Motherboards partitioned by platform
        mbs_am5 = [m for m in mbs if m.get("detected_socket") == "AM5"]
        mbs_am4 = [m for m in mbs if m.get("detected_socket") == "AM4"]
        mbs_lga1700 = [m for m in mbs if m.get("detected_socket") == "LGA 1700"]
        mbs_other = [m for m in mbs if m not in mbs_am5 and m not in mbs_am4 and m not in mbs_lga1700]

        if mbs_am5:
            context_parts.append("\n=== 2. МАТЕРИНСКИЕ ПЛАТЫ ДЛЯ AMD RYZEN AM5 (СТРОГО ДЛЯ CPU НА СОКЕТЕ AM5 И ПАМЯТИ DDR5) ===")
            for p in mbs_am5[:3]:
                context_parts.append(format_product_line(p))

        if mbs_am4:
            context_parts.append("\n=== 3. МАТЕРИНСКИЕ ПЛАТЫ ДЛЯ AMD RYZEN AM4 (СТРОГО ДЛЯ CPU НА СОКЕТЕ AM4 И ПАМЯТИ DDR4) ===")
            for p in mbs_am4[:3]:
                context_parts.append(format_product_line(p))

        if mbs_lga1700:
            context_parts.append("\n=== 4. МАТЕРИНСКИЕ ПЛАТЫ ДЛЯ INTEL LGA 1700 ===")
            for p in mbs_lga1700[:3]:
                context_parts.append(format_product_line(p))

        if mbs_other and not (mbs_am5 or mbs_am4 or mbs_lga1700):
            context_parts.append("\n=== МАТЕРИНСКИЕ ПЛАТЫ ===")
            for p in mbs_other[:3]:
                context_parts.append(format_product_line(p))

        # 3. RAM partitioned by generation
        rams_ddr5 = [r for r in rams if r.get("detected_ram") == "DDR5"]
        rams_ddr4 = [r for r in rams if r.get("detected_ram") == "DDR4"]
        rams_other = [r for r in rams if r not in rams_ddr5 and r not in rams_ddr4]

        if rams_ddr5:
            context_parts.append("\n=== 5. ОПЕРАТИВНАЯ ПАМЯТЬ DDR5 (СТРОГО ДЛЯ ПЛАТФОРМЫ AM5 И ПЛАТ LGA 1700 DDR5) ===")
            for p in rams_ddr5[:3]:
                context_parts.append(format_product_line(p))

        if rams_ddr4:
            context_parts.append("\n=== 6. ОПЕРАТИВНАЯ ПАМЯТЬ DDR4 (СТРОГО ДЛЯ ПЛАТФОРМЫ AM4 И ПЛАТ LGA 1700 DDR4) ===")
            for p in rams_ddr4[:3]:
                context_parts.append(format_product_line(p))

        if rams_other and not (rams_ddr5 or rams_ddr4):
            context_parts.append("\n=== ОПЕРАТИВНАЯ ПАМЯТЬ ===")
            for p in rams_other[:3]:
                context_parts.append(format_product_line(p))

        # 4. GPUs
        if gpus:
            context_parts.append("\n=== 7. ВИДЕОКАРТЫ (GPU) ===")
            for p in gpus[:8]:
                context_parts.append(format_product_line(p))

        # 5. SSDs
        if ssds:
            context_parts.append("\n=== 8. НАКОПИТЕЛИ SSD M.2 NVMe ===")
            for p in ssds[:5]:
                context_parts.append(format_product_line(p))

        # 6. PSUs
        if psus:
            context_parts.append("\n=== 9. БЛОКИ ПИТАНИЯ (PSU: GAMERSTORM / POWERCASE / 1STPLAYER NGDP) ===")
            for p in psus[:4]:
                context_parts.append(format_product_line(p))

        # 7. Coolers
        if coolers:
            context_parts.append("\n=== 10. КУЛЕРЫ ДЛЯ ПРОЦЕССОРА ===")
            for p in coolers[:4]:
                context_parts.append(format_product_line(p))

        # 8. Cases
        if cases:
            context_parts.append("\n=== 11. КОРПУСА ДЛЯ ПК (СТРОГО ТОЛЬКО БРЕНД XASTRA) ===")
            for p in cases[:6]:
                context_parts.append(format_product_line(p))

    return "\n".join(context_parts)

def make_marketplace_search_url(shop: str, name: str) -> str:
    """Формирует универсальную ссылку на поисковую строку маркетплейса с введенным названием компонента."""
    clean_name = re.sub(r'<[^>]+>', '', name).strip()
    clean_name = re.sub(r'(?i)\(б/у\)|б/у', '', clean_name).strip()
    clean_name = re.sub(r'(?i)\b(компьютерный|компьютерная|компьютерное|для компьютера|для пк)\b', '', clean_name)
    clean_name = re.sub(r'\s+', ' ', clean_name).strip()
    if not clean_name:
        clean_name = "комплектующие для пк"

    encoded = urllib.parse.quote_plus(clean_name)
    shop_lower = (shop or "").lower()

    if "wildberries" in shop_lower or "вайлдберриз" in shop_lower:
        return f"https://www.wildberries.ru/catalog/0/search.aspx?search={encoded}"
    elif "онлайн" in shop_lower or "online" in shop_lower:
        return f"https://www.onlinetrade.ru/catalogue/?query={encoded}"
    elif "dns" in shop_lower or "днс" in shop_lower:
        return f"https://www.dns-shop.ru/search/?q={encoded}"
    else:
        return f"https://www.avito.ru/all?q={encoded}"

def clean_single_final_build(raw: str) -> str:
    """Гарантирует, что ответ содержит ровно ОДНУ чистовую конфигурацию,
    срезая любые промежуточные черновые попытки ('Ой, секунду! Это превышает...', 'Давайте пересоберем...').
    """
    if not raw:
        return raw

    pattern = re.compile(r'(?:<br\s*/?>|\n|^)\s*(?:<li>)?\s*(?:<b>)?\s*1\.\s*(?:<b>)?\s*(?:Процессор|CPU)', re.IGNORECASE)
    matches = list(pattern.finditer(raw))
    if len(matches) <= 1:
        return raw

    first_match = matches[0]
    last_match = matches[-1]

    intro = raw[:first_match.start()].strip()
    intro = re.sub(r'(?:<br\s*/?>|\n)*\s*(?:Вот|Ниже|Конфигурация).*?:\s*$', '', intro, flags=re.IGNORECASE | re.DOTALL).strip()
    final_build = raw[last_match.start():].strip()

    return f"{intro}\n\n<b>Вот оптимальная конфигурация ПК под ваш бюджет:</b>\n{final_build}"

def auto_fit_build_to_budget(text: str, budget: int, used_decision: Optional[str] = None) -> str:
    """Если сгенерированная моделью сборка превышает бюджет пользователя,
    детерминированно и динамически подбирает GPU/SSD из базы данных (catalog.db),
    гарантируя строгое соблюдение бюджета: Итого <= Бюджет.
    ZERO hardcoding — все компоненты и цены берутся из SQLite.
    """
    if not text or not budget or budget <= 0:
        return text

    normalized = re.sub(r'<\/?(?:li|ul|ol)[^>]*>', '\n', text)
    normalized = re.sub(r'<br\s*\/?>', '\n', normalized)
    lines = normalized.split('\n')

    item_pattern = re.compile(
        r'^\s*(?:<[^>]+>)*\s*(\d+)[\.\)]\s*(?:<[^>]+>)*\s*(.*?)\s*(?:—|–|-)\s*([\d\s\xa0]{3,})\s*(?:руб|₽)',
        re.IGNORECASE
    )

    items = {}
    for line in lines:
        m = item_pattern.search(line.strip())
        if m:
            num = int(m.group(1))
            if 1 <= num <= 8:
                raw_p = re.sub(r'[\s\xa0]', '', m.group(3))
                if raw_p.isdigit():
                    p_val = int(raw_p)
                    if 500 <= p_val <= 300000:
                        items[num] = {"name": m.group(2).strip(), "price": p_val, "raw_line": line.strip()}

    if len(items) < 4:
        return text

    exact_sum = sum(x["price"] for x in items.values())
    if exact_sum <= budget:
        return text

    logger.info(f"Auto-fit budget enforcer: Build total {exact_sum:,} ₽ exceeds budget {budget:,} ₽ by {exact_sum - budget:,} ₽. Adjusting...")

    gpu_item = items.get(5)
    if not gpu_item:
        return text

    base_without_gpu = exact_sum - gpu_item["price"]
    available_for_gpu = budget - base_without_gpu

    is_strictly_new = (used_decision == "new")
    target_cond = "new" if is_strictly_new else "used"
    target_shop = "Wildberries" if is_strictly_new else "Авито"
    cond_suffix = "(новый)" if is_strictly_new else "(Б/У)"

    from db.database import get_connection

    with get_connection() as conn:
        cur = conn.cursor()

        # 1. Если остатка на видеокарту недостаточно для текущей видеокарты,
        # проверяем возможность динамической оптимизации памяти (32 ГБ -> 16 ГБ того же поколения)
        if available_for_gpu < gpu_item["price"]:
            ram_item = items.get(4)
            if ram_item:
                ram_nl = ram_item["name"].lower()
                if "ddr5" in ram_nl:
                    cur.execute(
                        "SELECT componentname, price FROM median_prices WHERE type = 'ram' AND COALESCE(condition, 'used') = ? AND componentname LIKE '%ddr5%' AND price < ? ORDER BY price ASC LIMIT 1",
                        (target_cond, ram_item["price"])
                    )
                else:
                    cur.execute(
                        "SELECT componentname, price FROM median_prices WHERE type = 'ram' AND COALESCE(condition, 'used') = ? AND componentname LIKE '%ddr4%' AND price < ? ORDER BY price ASC LIMIT 1",
                        (target_cond, ram_item["price"])
                    )
                ram_row = cur.fetchone()
                if ram_row:
                    new_ram_name, new_ram_price = ram_row
                    base_without_gpu -= (ram_item["price"] - new_ram_price)
                    available_for_gpu = budget - base_without_gpu
                    old_ram_line = ram_item["raw_line"]
                    new_ram_url = make_marketplace_search_url(target_shop, new_ram_name)
                    new_ram_line = f"4. Оперативная память (RAM): <a href='{new_ram_url}' target='_blank'>{new_ram_name} {cond_suffix}</a> — {new_ram_price:,} руб.".replace(',', ' ')
                    ram_line_pattern = re.compile(
                        r'(\b4[\.\)]\s*)(?:<[^>]+>)*\s*Оперативная\s+память[^\n<]*(?:—|–|-)\s*[\d\s\xa0]{3,}\s*(?:руб|₽)[^\n<]*',
                        re.IGNORECASE
                    )
                    if ram_line_pattern.search(text):
                        text = ram_line_pattern.sub(new_ram_line, text, count=1)
                    elif old_ram_line in text:
                        text = text.replace(old_ram_line, new_ram_line)

        # 2. Если остатка на GPU всё ещё недостаточно, проверяем возможность замены накопителя на более доступный
        if available_for_gpu < gpu_item["price"]:
            ssd_item = items.get(6)
            if ssd_item:
                cur.execute(
                    "SELECT componentname, price FROM median_prices WHERE type = 'ssd' AND COALESCE(condition, 'used') = ? AND price < ? ORDER BY price ASC LIMIT 1",
                    (target_cond, ssd_item["price"])
                )
                ssd_row = cur.fetchone()
                if ssd_row:
                    new_ssd_name, new_ssd_price = ssd_row
                    base_without_gpu -= (ssd_item["price"] - new_ssd_price)
                    available_for_gpu = budget - base_without_gpu
                    old_ssd_line = ssd_item["raw_line"]
                    new_ssd_url = make_marketplace_search_url(target_shop, new_ssd_name)
                    new_ssd_line = f"6. Накопитель: <a href='{new_ssd_url}' target='_blank'>{new_ssd_name} {cond_suffix}</a> — {new_ssd_price:,} руб.".replace(',', ' ')
                    ssd_line_pattern = re.compile(
                        r'(\b6[\.\)]\s*)(?:<[^>]+>)*\s*Накопитель[^\n<]*(?:—|–|-)\s*[\d\s\xa0]{3,}\s*(?:руб|₽)[^\n<]*',
                        re.IGNORECASE
                    )
                    if ssd_line_pattern.search(text):
                        text = ssd_line_pattern.sub(new_ssd_line, text, count=1)
                    elif old_ssd_line in text:
                        text = text.replace(old_ssd_line, new_ssd_line)

        # 3. Подбираем лучшую видеокарту под оставшийся бюджет
        cur.execute("""
            SELECT componentname, price 
            FROM median_prices 
            WHERE type = 'gpu' AND COALESCE(condition, 'used') = ? AND price <= ? 
            ORDER BY price DESC 
            LIMIT 1
        """, (target_cond, available_for_gpu))
        best_gpu = cur.fetchone()

    if best_gpu:
        new_gpu_name, new_gpu_price = best_gpu
        old_gpu_line = gpu_item["raw_line"]
        new_gpu_url = make_marketplace_search_url(target_shop, new_gpu_name)
        new_gpu_line = f"5. Видеокарта (GPU): <a href='{new_gpu_url}' target='_blank'>{new_gpu_name} {cond_suffix}</a> — {new_gpu_price:,} руб.".replace(',', ' ')
        
        gpu_line_pattern = re.compile(
            r'(\b5[\.\)]\s*)(?:<[^>]+>)*\s*Видеокарта[^\n<]*(?:—|–|-)\s*[\d\s\xa0]{3,}\s*(?:руб|₽)[^\n<]*',
            re.IGNORECASE
        )
        if gpu_line_pattern.search(text):
            text = gpu_line_pattern.sub(new_gpu_line, text, count=1)
        elif old_gpu_line in text:
            text = text.replace(old_gpu_line, new_gpu_line)

        old_chip = extract_chipset(gpu_item["name"])
        new_chip = extract_chipset(new_gpu_name)
        if old_chip and new_chip and old_chip.lower() != new_chip.lower():
            old_num_m = re.search(r'\d{3,4}', old_chip)
            if old_num_m:
                on = old_num_m.group(0)
                text = re.sub(
                    r'\b(?:(?:GeForce|NVIDIA|AMD|Radeon)\s+)?(?:RTX|GTX|RX)\s*' + on + r'(?:\s*(?:Ti|Super|XT|XTX|GRE))?\b|\b(?:RTX|GTX|RX)' + on + r'\b',
                    new_chip,
                    text,
                    flags=re.IGNORECASE
                )
            else:
                text = re.sub(re.escape(old_chip), new_chip, text, flags=re.IGNORECASE)

    # Убираем любые отговорки нейросети о превышении бюджета или торге на вторичном рынке
    text = re.sub(r'Однако из-за[^\n]*(?:превысил|превышает)[^\n]*', '', text, flags=re.IGNORECASE)
    text = re.sub(r'([Тт]екущая|[Ии]тоговая|[Ээ]та)\s+сумма\s+[^\n]*(?:превысила|превышает)[^\n]*', '', text, flags=re.IGNORECASE)
    text = re.sub(r'[Сс]умма сборки[^\n]*(?:превысила|превышает)[^\n]*', '', text, flags=re.IGNORECASE)
    text = re.sub(r'[Сс]борка превышает[^\n]*', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\s*\([Сс] уч[её]том торга[^\)]*\)', '', text)
    return text

def sync_gpu_mentions_in_narrative(text: str) -> str:
    """Гарантирует, что во вводном тексте и в 'Примечании эксперта'
    упоминается ИСКЛЮЧИТЕЛЬНО та видеокарта, которая фактически выбрана в пункте 5 сборки.
    Устраняет любые расхождения (например, RTX 3070 / RTX3070 в тексте при наличии RTX 3060 в списке).
    """
    if not text:
        return text

    gpu_line_match = re.search(r'(\b5[\.\)]\s*(?:<[^>]+>)*\s*Видеокарта.*?(?=(?:<br\s*\/?>|\n|$)))', text, re.I)
    if not gpu_line_match:
        return text

    gpu_line = gpu_line_match.group(1)

    m_chip = re.search(r'\b(?:RTX|GTX|RX)\s*\d{3,4}(?:\s*(?:Ti|Super|XT|XTX|GRE))?\b', gpu_line, re.I)
    if not m_chip:
        return text

    actual_chip = m_chip.group(0).strip()
    m_num = re.search(r'\d{3,4}', actual_chip)
    if not m_num:
        return text
    actual_num = m_num.group(0)

    pattern = re.compile(
        r'\b(?:(?:GeForce|NVIDIA|AMD|Radeon)\s+)?(RTX|GTX|RX)\s*(\d{3,4}(?:\s*(?:Ti|Super|XT|XTX|GRE))?)\b|\b(RTX|GTX|RX)(\d{3,4})\b',
        re.I
    )

    def replace_conflicting_chips(segment: str) -> str:
        def repl(m):
            num_part = m.group(2) or m.group(4)
            full_match = m.group(0)
            if actual_num not in num_part:
                return actual_chip
            return full_match
        return pattern.sub(repl, segment)

    start_idx = gpu_line_match.start()
    end_idx = gpu_line_match.end()

    before_part = text[:start_idx]
    line_part = text[start_idx:end_idx]
    after_part = text[end_idx:]

    new_before = replace_conflicting_chips(before_part)
    new_after = replace_conflicting_chips(after_part)

    return new_before + line_part + new_after


def extract_build_sum(text: str) -> tuple:
    """Extracts (matched_item_count, exact_sum) from numbered PC build items 1..8."""
    if not text:
        return 0, 0
    normalized = re.sub(r'<\/?(?:li|ul|ol)[^>]*>', '\n', text)
    normalized = re.sub(r'<br\s*\/?>', '\n', normalized)
    normalized = re.sub(r'([^\n>])\s*((?:<[^>]+>)*\s*\b[1-8]\.\s*(?:<[^>]+>)*[А-ЯA-Z])', r'\1\n\2', normalized)
    item_pattern = re.compile(
        r'^\s*(?:<[^>]+>)*\s*([1-8])[\.\)]\s*(?:<[^>]+>)*\s*(.*?)\s*(?:—|–|-)\s*([\d\s\xa0]{3,})\s*(?:руб|₽)',
        re.IGNORECASE
    )
    unique_pos = {}
    for line in normalized.split('\n'):
        m = item_pattern.search(line.strip())
        if m:
            num = int(m.group(1))
            raw_p = re.sub(r'[\s\xa0]', '', m.group(3))
            if raw_p.isdigit():
                p_val = int(raw_p)
                if 500 <= p_val <= 300000:
                    unique_pos[num] = p_val
    return len(unique_pos), sum(unique_pos.values())

def sync_exact_total_sum(text: str, budget: Optional[int] = None, used_decision: Optional[str] = None) -> str:
    """Парсит цены из всех позиций сборки (Процессор, Плата, Кулер, Память, Видеокарта, SSD, БП, Корпус)
    и заменяет строку 'Точная суммарная стоимость:' на математически точную сумму без галлюцинаций.
    Если передан budget и сумма сборки превышает бюджет, автоматически и детерминированно подбирает
    компоненты из базы данных catalog.db, гарантируя строгое соблюдение бюджета.
    """
    if not text:
        return text

    if budget and budget > 0:
        text = auto_fit_build_to_budget(text, budget, used_decision=used_decision)

    expert_gpu_medians = []
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT componentname, price FROM median_prices WHERE type = 'gpu' AND COALESCE(condition, 'used') = 'used'")
            expert_gpu_medians = cur.fetchall()
    except Exception:
        expert_gpu_medians = []

    # Ищем строки нумерованных позиций сборки: например '1. Процессор ... — 10 800 руб.'
    # Поддерживаем как разделение по переводам строк, так и по <br> / <li> и склеенные пункты
    normalized = re.sub(r'<\/?(?:li|ul|ol)[^>]*>', '\n', text)
    normalized = re.sub(r'<br\s*\/?>', '\n', normalized)
    normalized = re.sub(r'([^\n>])\s*((?:<[^>]+>)*\s*\b[1-8]\.\s*(?:<[^>]+>)*[А-ЯA-Z])', r'\1\n\2', normalized)
    lines = normalized.split('\n')
    item_prices = []

    item_pattern = re.compile(
        r'^\s*(?:<[^>]+>)*\s*(\d+)[\.\)]\s*(?:<[^>]+>)*\s*(.*?)\s*(?:—|–|-)\s*([\d\s\xa0]{3,})\s*(?:руб|₽)',
        re.IGNORECASE
    )

    for line in lines:
        line_clean = line.strip()
        m = item_pattern.search(line_clean)
        if m:
            num = int(m.group(1))
            if 1 <= num <= 8:
                raw_p = re.sub(r'[\s\xa0]', '', m.group(3))
                if raw_p.isdigit():
                    p_val = int(raw_p)
                    # Enforce verified expert medians for secondary GPUs (prevent hallucinated/understated prices like 3500 for RX 580)
                    if num == 5 and expert_gpu_medians:
                        item_name = m.group(2)
                        for exp_name, exp_price in expert_gpu_medians:
                            chip_exp = extract_chipset(exp_name)
                            if chip_exp and chip_exp.lower() in item_name.lower():
                                if p_val < int(exp_price * 0.85):
                                    old_p_str = m.group(3)
                                    new_p_str = f"{exp_price:,}".replace(",", " ")
                                    text = re.sub(
                                        rf'(\b5[\.\)][^\n<]*?(?:—|–|-)\s*){re.escape(old_p_str)}(\s*(?:руб|₽))',
                                        rf'\g<1>{new_p_str}\g<2>',
                                        text,
                                        flags=re.IGNORECASE
                                    )
                                    p_val = exp_price
                                    break
                    if 500 <= p_val <= 300000:
                        item_prices.append((num, p_val))

    # Если распознано минимум 4 компонента сборки, считаем точную сумму
    if len(item_prices) >= 4:
        unique_pos = {}
        for num, p in item_prices:
            unique_pos[num] = p

        exact_sum = sum(unique_pos.values())
        formatted_sum = f"{exact_sum:,} руб.".replace(",", " ")

        # 1. Удаляем любые старые строки "Остаток от бюджета", чтобы избежать дублирования
        text = re.sub(
            r'(?:<br\s*\/?>|\n)?\s*(?:<b>)?\s*Остаток от бюджета[^:\n<—–-]*[:—–-]?(?:<\/b>)?(?:\s*<br\s*\/?>|\s*\n|\s)*(?:<b>)?\s*[\d\s\xa0]{1,}(?:\s*руб\.?|₽)?\s*(?:<\/b>)?',
            '',
            text,
            flags=re.IGNORECASE
        )

        # 2. Формируем единый блок итоговой стоимости и остатка
        if budget and budget >= exact_sum and (budget - exact_sum) > 0:
            rem = budget - exact_sum
            rem_str = f"{rem:,} руб.".replace(",", " ")
            total_replacement = f"<b>Точная суммарная стоимость:</b> <b>{formatted_sum}</b><br>Остаток от бюджета: <b>{rem_str}</b>"
        else:
            total_replacement = f"<b>Точная суммарная стоимость:</b> <b>{formatted_sum}</b>"

        # Очищаем возможные фейковые приписки о превышении бюджета или невозможности уложиться, если сборка вошла в бюджет
        if budget and exact_sum <= budget:
            text = re.sub(
                r'(?:<br\s*\/?>|\n)?\s*(?:<b>)?\s*(?:Превышение бюджета|Не хватает до минимального порога)[^:\n<—–-]*[:—–-]?(?:<\/b>)?\s*[\d\s\xa0]+(?:\s*руб\.?|₽)?\s*(?:<\/b>)?',
                '',
                text,
                flags=re.IGNORECASE
            )
            text = re.sub(
                r'Уважаемый клиент,\s*к сожалению,\s*в жесткий лимит.*?составляет\s*[\d\s\xa0]+\s*рублей\.?',
                '',
                text,
                flags=re.IGNORECASE | re.DOTALL
            )
            text = re.sub(
                r'Собрать полноценный игровой компьютер[^\n<]*?(?:невозможно|превышает эту сумму)[^\n<]*(?:<br\s*\/?>|\n)?',
                '',
                text,
                flags=re.IGNORECASE
            )

        # 3. Регулярное выражение для захвата ЛЮБОГО блока суммы (включая многократные цены/переводы строк)
        total_block_pattern = re.compile(
            r'(?:<b>)?\s*(?:Точная суммарная стоимость|Итоговая стоимость|Суммарная стоимость|Стоимость сборки|Итого)(?:<\/b>)?\s*[:—–-]?\s*(?:<\/b>)?(?:\s*<br\s*\/?>|\s*\n|\s)*(?:(?:<b>)?\s*[\d\s\xa0]{3,}(?:\s*руб\.?|₽)?\s*(?:<\/b>)?(?:\s*<br\s*\/?>|\s)*)+',
            re.IGNORECASE
        )

        replaced_total = False
        def total_replacer(m):
            nonlocal replaced_total
            if not replaced_total:
                replaced_total = True
                return total_replacement
            return ""

        if total_block_pattern.search(text):
            text = total_block_pattern.sub(total_replacer, text)
        else:
            text += f"\n\n{total_replacement}"

    # 4. Двойная дедупликация любых случайно склеенных цен в тексте (с учетом неразрывных пробелов и тегов)
    price_dup_pattern = re.compile(
        r'((?:<b>)?\s*[\d\s\xa0]{3,}\s*(?:руб\.?|₽)\s*(?:<\/b>)?)\s*(?:<br\s*\/?>)?\s*(?:<b>)?\s*([\d\s\xa0]{3,}\s*(?:руб\.?|₽))\s*(?:<\/b>)?',
        re.IGNORECASE
    )
    def repl_dup(m):
        p1 = re.sub(r'\D', '', m.group(1))
        p2 = re.sub(r'\D', '', m.group(2))
        if p1 and p2 and p1 == p2:
            return m.group(1)
        return m.group(0)

    text = price_dup_pattern.sub(repl_dup, text)
    text = price_dup_pattern.sub(repl_dup, text)

    return text

def get_xastra_catalog_cases():
    """Возвращает список корпусов XASTRA из catalog.db."""
    try:
        from db.database import get_connection
        with get_connection() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT name, price, shop, url FROM products WHERE category = 'case' AND (name LIKE '%XASTRA%' OR name LIKE '%xastra%') ORDER BY price ASC"
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        logger.error(f"Error fetching XASTRA cases: {e}")
        return []

def find_matching_xastra_case(line_text: str, cases: list) -> Optional[dict]:
    if not cases:
        return None
    line_upper = line_text.upper()
    prefers_ot = 'ОНЛАЙН' in line_upper or 'ONLINE' in line_upper
    prefers_wb = 'WILDBERRIES' in line_upper or 'ВАЙЛД' in line_upper or 'WB' in line_upper

    # 1. Match specific model + shop preference
    for c in cases:
        m = re.search(r'\b(A\d{3}[A-Z]?|Q\d{3}[A-Z]?|QW\d{3}[A-Z]?)\b', c['name'], re.I)
        if m and m.group(1).upper() in line_upper:
            if prefers_ot and 'Онлайн' in c.get('shop', ''):
                return c
            if prefers_wb and 'Wildberries' in c.get('shop', ''):
                return c

    # 2. Match specific model regardless of shop
    for c in cases:
        m = re.search(r'\b(A\d{3}[A-Z]?|Q\d{3}[A-Z]?|QW\d{3}[A-Z]?)\b', c['name'], re.I)
        if m and m.group(1).upper() in line_upper:
            return c

    # 3. Match by shop if specified
    if prefers_ot:
        ot_cases = [c for c in cases if 'Онлайн' in c.get('shop', '')]
        if ot_cases:
            return ot_cases[0]

    # 4. Fallback to cheapest/default case (usually A305M)
    return cases[0]

def ensure_case_link_and_shop(text: str) -> str:
    """Гарантирует, что пункт 8 (Корпус) всегда имеет активную кликабельную ссылку на Wildberries или ОнлайнТрейд
    и содержит указание магазина в скобках.
    """
    if not text:
        return text

    cases = get_xastra_catalog_cases()
    if not cases:
        return text

    case_regex = re.compile(
        r'((?:^|<br\s*/?>|\n)\s*(?:<li>)?\s*(?:<b>)?\s*(?:8[\.\)]\s*(?:<b>)?\s*(?:Корпус(?:\s+для\s+ПК)?)?|(?:Корпус(?:\s+для\s+ПК)?))\s*:?(?:</b>)?\s*)(.*?)(?=(?:<br|\n|</li>|$))',
        re.I
    )

    def repl(m):
        prefix = m.group(1)
        body = m.group(2)
        visible_text = re.sub(r'<[^>]+>', '', body)
        has_shop_in_text = bool(re.search(r'\b(wildberries|вайлдберриз|онлайнтрейд|онлайн-трейд)\b', visible_text, re.I))

        c = find_matching_xastra_case(body, cases)
        real_price = c.get('price', 3359) if c else 3359
        threshold = max(5500, int(real_price * 1.35))

        # Если ссылка уже есть, проверяем наличие подписи магазина и корректируем цену, если она искусственно завышена
        if '<a ' in body:
            if not has_shop_in_text:
                m_href = re.search(r'href=[\'"]([^\'"]+)[\'"]', body)
                if m_href:
                    if 'wildberries.ru' in m_href.group(1):
                        body = re.sub(r'(</a>)', r'\1 (Wildberries)', body)
                    elif 'onlinetrade.ru' in m_href.group(1):
                        body = re.sub(r'(</a>)', r'\1 (ОнлайнТрейд)', body)
            # Проверяем, не завысил ли ИИ цену корпуса (подгонка под бюджет)
            m_price = re.search(r'(\s*(?:—|–|-)\s*([\d\s\xa0]+)\s*(?:руб|₽).*)', body, re.I)
            if m_price:
                raw_digits = re.sub(r'[^\d]', '', m_price.group(2))
                parsed_p = int(raw_digits) if raw_digits else 0
                if parsed_p > threshold or parsed_p < 1500:
                    corrected_price = f' — {real_price:,} руб.'.replace(',', ' ')
                    body = body[:m_price.start(1)] + corrected_price
            return prefix + body

        # Если ссылки нет, находим подходящий корпус XASTRA и формируем ссылку
        if not c:
            return prefix + body

        m_price = re.search(r'(\s*(?:—|–|-)\s*([\d\s\xa0]+)\s*(?:руб|₽).*)', body, re.I)
        raw_digits = re.sub(r'[^\d]', '', m_price.group(2)) if m_price else ''
        parsed_p = int(raw_digits) if raw_digits else 0

        if not m_price or parsed_p > threshold or parsed_p < 1500:
            price_part = f' — {real_price:,} руб.'.replace(',', ' ')
        else:
            price_part = m_price.group(1)

        raw_name = body[:m_price.start()].strip() if m_price else body.strip()
        raw_name = re.sub(r'<\/?b>', '', raw_name).strip()
        raw_name = re.sub(r'(?i)\s*\((?:wildberries|онлайнтрейд|вайлдберриз)\)', '', raw_name).strip()
        price_part = re.sub(r'(?i)\s*\((?:wildberries|онлайнтрейд|вайлдберриз)\)', '', price_part).rstrip()
        if not raw_name or len(raw_name) < 3:
            raw_name = f'Корпус XASTRA {c["name"]}'

        return f'{prefix}<a href="{c["url"]}" target="_blank">{raw_name}</a> ({c["shop"]}){price_part}'

    return case_regex.sub(repl, text)

def get_approved_catalog_psus():
    """Возвращает список новых одобренных блоков питания из ОнлайнТрейд и Wildberries."""
    try:
        from db.database import get_connection
        with get_connection() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT name, price, shop, url FROM products WHERE category = 'psu' AND shop IN ('ОнлайнТрейд', 'Wildberries') ORDER BY price ASC"
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        logger.error(f"Error fetching approved PSUs: {e}")
        return []


def find_matching_approved_psu(line_text: str, psus: list) -> Optional[dict]:
    """Подбирает подходящий новый блок питания из каталога ОнлайнТрейд / Wildberries."""
    if not psus:
        return None
    line_upper = line_text.upper()
    prefers_wb = 'WILDBERRIES' in line_upper or 'ВАЙЛД' in line_upper or 'WB' in line_upper
    prefers_ot = 'ОНЛАЙН' in line_upper or 'ONLINE' in line_upper

    def shop_rank(p):
        s = p.get('shop', '')
        if prefers_wb and 'Wildberries' in s:
            return 0
        if prefers_ot and 'Онлайн' in s:
            return 0
        return 1

    # 1. Exact series/wattage tokens (e.g. NGDP 850, PF650X, PW600)
    m_model = re.search(r'\b(PW[- ]?\d{3}|PF[- ]?\d{3}[XD]?|NGDP)\b', line_upper)
    m_watts = re.search(r'\b(500|550|600|650|700|750|800|850|1000)\s*(?:W|ВТ)\b', line_upper) or re.search(r'\b(500|550|600|650|700|750|800|850|1000)\b', line_upper)
    target_watts = m_watts.group(1) if m_watts else None

    candidates = []
    if m_model:
        token = re.sub(r'[\s\-]+', '', m_model.group(1))
        for p in psus:
            p_clean = re.sub(r'[\s\-]+', '', p['name'].upper())
            if token in p_clean and (not target_watts or target_watts in p_clean):
                candidates.append(p)
    if not candidates and target_watts:
        for p in psus:
            if target_watts in p['name']:
                candidates.append(p)
    if not candidates:
        candidates = list(psus)

    candidates.sort(key=lambda p: (shop_rank(p), p.get('price', 999999)))
    return candidates[0] if candidates else None


def ensure_psu_link_and_shop(text: str) -> str:
    """Гарантирует, что пункт 7 (Блок питания) ВСЕГДА новый из ОнлайнТрейд или Wildberries
    (НИКОГДА не Авито / Б/У) и имеет активную ссылку и подпись магазина.
    """
    if not text:
        return text

    psus = get_approved_catalog_psus()

    psu_regex = re.compile(
        r'((?:^|<br\s*/?>|\n)\s*(?:<li>)?\s*(?:<b>)?\s*(?:7[\.\)]\s*(?:<b>)?\s*(?:Блок\s+питания(?:\s*\(PSU\))?)?|(?:Блок\s+питания(?:\s*\(PSU\))?))\s*:?(?:</b>)?\s*)(.*?)(?=(?:<br|\n|</li>|$))',
        re.I
    )

    def repl(m):
        prefix = m.group(1)
        body = m.group(2)
        visible_text = re.sub(r'<[^>]+>', '', body)

        has_avito_or_used = bool(re.search(r'avito\.ru|авито|\(б\/у\)|\bб\/у\b', body, re.I))
        has_link = '<a ' in body
        has_new_shop = bool(re.search(r'\b(онлайнтрейд|онлайн-трейд|onlinetrade|wildberries|вайлдберриз|\bwb\b)\b', visible_text, re.I))

        m_price = re.search(r'(\s*(?:—|–|-)\s*([\d\s\xa0]+)\s*(?:руб|₽).*)', body, re.I)
        price_part = m_price.group(1) if m_price else ""
        raw_name = body[:m_price.start()].strip() if m_price else body.strip()

        clean_name = re.sub(r'<[^>]+>', '', raw_name)
        clean_name = re.sub(r'\((?:новый|новое|б\/у|бу|авито|онлайнтрейд|wildberries)\)', '', clean_name, flags=re.I)
        clean_name = re.sub(r'(?i)\b(?:на\s+)?авито\b', '', clean_name)
        clean_name = re.sub(r'\s+', ' ', clean_name).strip()

        if has_link and not has_avito_or_used:
            if not has_new_shop:
                m_href = re.search(r'href=[\'"]([^\'"]+)[\'"]', body)
                if m_href:
                    href = m_href.group(1)
                    if 'wildberries.ru' in href:
                        body = re.sub(r'(</a>)', r'\1 (Wildberries)', body)
                    else:
                        body = re.sub(r'(</a>)', r'\1 (ОнлайнТрейд)', body)
            return prefix + body

        matched_psu = find_matching_approved_psu(clean_name, psus)
        if matched_psu:
            final_name = clean_name if (clean_name and len(clean_name) >= 5 and not has_avito_or_used) else matched_psu["name"]
            url = matched_psu["url"]
            shop = matched_psu["shop"]
            if has_avito_or_used or not m_price:
                price_part = f' — {matched_psu["price"]:,} руб.'.replace(',', ' ')
            else:
                price_part = re.sub(r'(?i)\s*\((?:б\/у|авито)\)', '', price_part).rstrip()
            return f'{prefix}<a href="{url}" target="_blank">{final_name}</a> ({shop}){price_part}'

        shop = "Wildberries" if re.search(r'wildberries|вайлдберриз|\bwb\b', visible_text, re.I) else "ОнлайнТрейд"
        url = make_marketplace_search_url(shop, clean_name or "GamerStorm PF650X")
        price_part = re.sub(r'(?i)\s*\((?:б\/у|авито)\)', '', price_part).rstrip()
        return f'{prefix}<a href="{url}" target="_blank">{clean_name or "Блок питания"}</a> ({shop}){price_part}'

    return psu_regex.sub(repl, text)


def ensure_cooler_link_and_shop(text: str) -> str:
    """Гарантирует, что пункт 3 (Кулер для процессора) всегда имеет активную кликабельную ссылку
    на ОнлайнТрейд или Wildberries с явной подписью магазина в скобках (ОнлайнТрейд)/(Wildberries).
    Кулеры всегда новые — Авито/Б/У не допускается.
    """
    if not text:
        return text

    cooler_regex = re.compile(
        r'((?:^|<br\s*/?>|\n)\s*(?:<li>)?\s*(?:<b>)?\s*(?:3[\.\)]\s*(?:<b>)?\s*(?:Кулер(?:\s+для\s+процессора)?)?|(?:Кулер(?:\s+для\s+процессора)?))\s*:?(?:</b>)?\s*)(.*?)(?=(?:<br|\n|</li>|$))',
        re.I
    )

    def repl(m):
        prefix = m.group(1)
        body = m.group(2)
        visible_text = re.sub(r'<[^>]+>', '', body)

        has_avito_or_used = bool(re.search(r'avito\.ru|авито|\(б\/у\)|\bб\/у\b', body, re.I))
        has_link = '<a ' in body
        has_new_shop = bool(re.search(r'\b(онлайнтрейд|онлайн-трейд|onlinetrade|wildberries|вайлдберриз|\bwb\b)\b', visible_text, re.I))

        # Extract price part
        m_price = re.search(r'(\s*(?:—|–|-)\s*[\d\s\xa0]+\s*(?:руб|₽).*)', body, re.I)
        price_part = m_price.group(1) if m_price else ""
        raw_name = body[:m_price.start()].strip() if m_price else body.strip()

        if has_link and not has_avito_or_used:
            if not has_new_shop:
                m_href = re.search(r'href=[\'"]([^\'"]+)[\'"]', body)
                if m_href:
                    href = m_href.group(1)
                    if 'wildberries.ru' in href:
                        body = re.sub(r'(</a>)', r'\1 (Wildberries)', body)
                    else:
                        body = re.sub(r'(</a>)', r'\1 (ОнлайнТрейд)', body)
            return prefix + body

        clean_name = re.sub(r'<[^>]+>', '', raw_name)
        clean_name = re.sub(r'\((?:новый|новое|б\/у|бу|авито)\)', '', clean_name, flags=re.I)
        clean_name = re.sub(r'(?i)\b(?:на\s+)?авито\b', '', clean_name)
        clean_name = re.sub(r'\s+', ' ', clean_name).strip()

        shop = "Wildberries" if re.search(r'wildberries|вайлдберриз|\bwb\b', visible_text, re.I) else "ОнлайнТрейд"
        url = make_marketplace_search_url(shop, clean_name)
        price_part = re.sub(r'(?i)\s*\((?:б\/у|авито)\)', '', price_part).rstrip()

        return f'{prefix}<a href="{url}" target="_blank">{clean_name}</a> ({shop}){price_part}'

    return cooler_regex.sub(repl, text)

def sanitize_ai_html(text: str) -> str:
    """Removes any dangerous HTML tags, attributes, event handlers, and javascript: links."""
    if not text:
        return ""
    # 1. Strip dangerous tags with content
    text = re.sub(
        r'<\s*(?:script|iframe|object|embed|style|link|meta|form|input|button|svg|canvas|base|applet)[^>]*>[\s\S]*?<\s*\/\s*(?:script|iframe|object|embed|style|link|meta|form|input|button|svg|canvas|base|applet)\s*>',
        '',
        text,
        flags=re.IGNORECASE
    )
    # 2. Strip dangerous self-closing/standalone tags
    text = re.sub(
        r'<\s*(?:script|iframe|object|embed|style|link|meta|form|input|button|svg|canvas|base|applet|img)[^>]*\/?>',
        '',
        text,
        flags=re.IGNORECASE
    )
    # 3. Strip all on* event handlers (e.g. onload=, onerror=, onclick=)
    text = re.sub(r'\s+on[a-zA-Z]+\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+)', '', text, flags=re.IGNORECASE)
    # 4. Strip dangerous URI schemes in href attributes (javascript:, data:, vbscript:)
    text = re.sub(r'(href\s*=\s*[\'"])(?:javascript|data|vbscript):[^\'"]*([\'"])', r'\1#\2', text, flags=re.IGNORECASE)
    return text

def clean_marketplace_links(text: str, budget: Optional[int] = None, used_decision: Optional[str] = None) -> str:
    """Гарантирует, что ВСЕ ссылки (Авито, Wildberries, ОнлайнТрейд, DNS) ведут на страницу поиска
    по названию компонента в поисковой строке, либо на прямые карточки каталога (XASTRA).
    Также синхронизирует итоговую сумму с математически точным расчетом позиций и контролирует бюджет.
    """
    if not text:
        return text

    text = sanitize_ai_html(text)
    text = clean_single_final_build(text)

    # 0. Удаляем псевдокнопки с цветными кружками-эмодзи (🟢/🔵)
    text = re.sub(r'(?:<br\s*\/?>|\n)?\s*[•\*\-]?[ \t]*[«"\'\s]*[🟢🔵][^\n<]+', '', text)

    # 1. Заменяем любые упоминания 'Deepcool GAMERSTORM' / 'DeepCool GAMERSTORM' / 'DeepCool PF...' на 'GamerStorm'
    text = re.sub(r'(?i)deepcool\s+gamerstorm', 'GamerStorm', text)
    text = re.sub(r'(?i)deepcool\s*(pf\d+[xd]?)', r'GamerStorm \1', text)
    # 1b. Исправляем частую опечатку нейросети и лишнее экранирование скобок в URL
    text = re.sub(r'(?i)операционн(ую|ой|ая)\s+памят', r'оперативн\1 памят', text)
    text = text.replace(r'\(', '(').replace(r'\)', ')')

    # 2. Преобразование Markdown-ссылок [текст](url) в чистый HTML
    def md_link_replacer(match):
        title = match.group(1).strip()
        url = match.group(2).strip().replace(r'\(', '(').replace(r'\)', ')')
        shop = "Авито"
        if "wildberries.ru" in url:
            shop = "Wildberries"
            if "/catalog/" in url:
                return f"<a href='{url}' target='_blank'>{title}</a>"
        elif "onlinetrade.ru" in url:
            shop = "ОнлайнТрейд"
            if "/catalogue/" in url:
                return f"<a href='{url}' target='_blank'>{title}</a>"
        elif "dns-shop.ru" in url:
            shop = "DNS"

        # Защита от галлюцинаций модели, оборачивающей целые абзацы в квадратные скобки
        if len(title) > 80 or '\n' in title or title.count('.') >= 2:
            search_url = make_marketplace_search_url(shop, shop)
            return f"{title} <a href='{search_url}' target='_blank'>{shop}</a>"

        search_url = make_marketplace_search_url(shop, title)
        return f"<a href='{search_url}' target='_blank'>{title}</a>"

    text = re.sub(r'\[([^\]]+)\]\((https?://.*?)\)(?=\s*(?:—|–|-|\n|<br|$|\.))', md_link_replacer, text)
    text = re.sub(r'\[([^\]]+)\]\((https?://[^\)]+)\)', md_link_replacer, text)

    # 3. Коррекция HTML-ссылок <a href='...'>текст</a>
    def html_link_replacer(match):
        full_tag = match.group(0)
        href = match.group(1)
        inner_text = match.group(2).strip()

        shop = "Авито"
        if "wildberries.ru" in href:
            shop = "Wildberries"
            if "/catalog/" in href:
                return f"<a href='{href}' target='_blank'>{inner_text}</a>"
        elif "onlinetrade.ru" in href:
            shop = "ОнлайнТрейд"
            if "/catalogue/" in href:
                return f"<a href='{href}' target='_blank'>{inner_text}</a>"
        elif "dns-shop.ru" in href:
            shop = "DNS"
        elif "avito.ru" in href:
            shop = "Авито"
        else:
            return full_tag

        # Защита от случайно обернутых абзацев
        if len(inner_text) > 80 or '\n' in inner_text or inner_text.count('.') >= 2:
            search_url = make_marketplace_search_url(shop, shop)
            return f"{inner_text} <a href='{search_url}' target='_blank'>{shop}</a>"

        search_url = make_marketplace_search_url(shop, inner_text)
        return f"<a href='{search_url}' target='_blank'>{inner_text}</a>"

    html_a_pattern = re.compile(r"<a\s+[^>]*href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)
    text = html_a_pattern.sub(html_link_replacer, text)

    # 3b. Обязательное форматирование корпуса (строго XASTRA с активной ссылкой и магазином)
    text = ensure_case_link_and_shop(text)
    # 3c. Обязательное форматирование кулера (строго новый: ссылка и подпись ОнлайнТрейд/Wildberries)
    text = ensure_cooler_link_and_shop(text)
    # 3d. Обязательное форматирование блока питания (строго новый: ссылка и подпись ОнлайнТрейд/Wildberries, никогда Б/У)
    text = ensure_psu_link_and_shop(text)

    # 4. Предотвращение слипания ключевых блоков текста (Точная сумма, Примечание, Советы по проверке)
    text = re.sub(
        r'([^\n>])\s*(<b>\s*)?(Точная суммарная стоимость|Примечание эксперта|Примечание|При покупке комплектующих|При покупке с Авито|Остаток от бюджета)',
        r'\1<br><br>\2\3',
        text,
        flags=re.IGNORECASE
    )
    # Предотвращение слипания нумерованных позиций сборки (руб.2. Материнская плата -> руб.<br>2. Материнская плата)
    text = re.sub(r'([^\n>])\s*((?:<[^>]+>)*\s*\b\d+\.\s*(?:<[^>]+>)*[А-ЯA-Z])', r'\1<br>\2', text)
    # Предотвращение слипания заголовка конфигурации (.Конфигурация -> .<br><br>Конфигурация)
    text = re.sub(r'([^\n>])\s*(Конфигурация ПК под ваш бюджет|Вот сбалансированная|Вот оптимальная)', r'\1<br><br>\2', text, flags=re.IGNORECASE)

    # 5. Математически точная синхронизация итоговой суммы и жесткий контроль бюджета
    text = sync_exact_total_sum(text, budget=budget, used_decision=used_decision)

    # 5.1. Синхронизация упоминаний видеокарты во всем тексте с реальным пунктом 5
    text = sync_gpu_mentions_in_narrative(text)

    # 6. Финальная очистка от любых потенциально опасных тегов и скриптов
    text = sanitize_ai_html(text)

    return text

def extract_ssd_capacity(message: str, history: list = None) -> Optional[int]:
    """
    Detects user requested SSD capacity in GB (256, 512, 1024, 2048)
    from current message or dialogue history.
    """
    text_corpus = []
    if history:
        for msg in history:
            if msg.get("sender") == "user":
                text_corpus.append(msg.get("text", "").lower())
    if message:
        text_corpus.append(message.lower())

    for text in reversed(text_corpus):
        if re.search(r'\b(?:2\s*тб|2\s*tb|2000\s*(?:гб|gb)?|2\s*терабайт)\b', text, re.I):
            return 2048
        if re.search(r'\b(?:1\s*тб|1\s*tb|1000\s*(?:гб|gb)?|1024\s*(?:гб|gb)?|терабайт|1\s*терабайт)\b', text, re.I):
            return 1024
        if re.search(r'\b(?:512\s*(?:гб|gb)?|500\s*(?:гб|gb)?|полтерабайт)\b', text, re.I):
            return 512
        if re.search(r'\b(?:256\s*(?:гб|gb)?|250\s*(?:гб|gb)?|128\s*(?:гб|gb)?)\b', text, re.I):
            return 256
    return None

def check_used_decision(message: str, history: list = None) -> Optional[str]:
    """
    Checks if the user has agreed to or refused used (Б/У) components.
    Returns:
      'used' - user agreed to use used/Б/У parts.
      'new'  - user wants only brand-new components from retail stores.
      None   - user hasn't made a decision yet (needs to be asked).
    """
    text_corpus = []
    if history:
        for msg in history:
            if msg.get("sender") == "user":
                text_corpus.append(msg.get("text", "").lower())
    if message:
        text_corpus.append(message.lower())

    full_text = " ".join(text_corpus)
    last_msg = (message or "").strip().lower()

    # Приоритетное согласие на Б/У (даже если в вопросе или тексте звучало 'новое')
    used_override_patterns = [
        r'\b(?:бу\s+можно|можно\s+б/?у|согласен\s+на\s+б/?у|давай\s+б/?у|б/?у\s+(?:пойдет|норм|подойдет|ок|хорошо))\b',
        r'\b(?:да,\s*можно\s+б/?у|да\s+можно\s+б/?у|лучше\s+б/?у)\b'
    ]
    for p in used_override_patterns:
        if re.search(p, full_text):
            return 'used'

    # 1. Отказ от Б/У / Строго новые детали из магазина
    refusal_patterns = [
        r'\bтолько\s+нов',
        r'\bтолько\s+из\s+магазин',
        r'\b(?:из|в)\s+магазин',
        r'\bбез\s+б/?у\b',
        r'\bне\s+(?:хочу|надо|нужно|желательно)\s+б/?у\b',
        r'\bб/?у\s+не\s+(?:хочу|надо|нужно|предлагай)',
        r'\bникаких?\s+б/?у\b',
        r'\bисключительно\s+нов',
        r'\bновые?\s+с\s+гарантией\b',
        r'\bлучше\s+нов',
        r'\bстрого\s+нов',
        r'\bновое\b',
        r'\bновые\b',
        r'\bновый\b'
    ]
    for p in refusal_patterns:
        if re.search(p, full_text):
            return 'new'

    # 2. Согласие на проверенные Б/У комплектующие
    accept_patterns = [
        r'\bможно\s+б/?у\b',
        r'\bб/?у\s+можно\b',
        r'\bсогласен\s+на\s+б/?у\b',
        r'\bдавай\s+б/?у\b',
        r'\bб/?у\s+(?:давай|ок|пойдет|подходит|нормально|подойдет|норм|вариант)\b',
        r'\bс\s+авито\b',
        r'\b(?:со?\s+)?вторичк',
        r'\bиспользовать\s+б/?у\b',
        r'\bда,\s*можно\b',
        r'\bмаксимум\s+(?:фпс|fps)\b',
        r'\bлучше\s+б/?у\b',
        r'\bб/?у\b',
        r'\bбу\b'
    ]
    for p in accept_patterns:
        if re.search(p, full_text):
            return 'used'

    # Короткие утвердительные или отрицательные ответы на предыдущий вопрос консультанта
    if history and any(msg.get("sender") in ("assistant", "model", "bot") for msg in history):
        if re.search(r'^(?:да|давай|можно|согласен|ок|okay|хорошо|конечно|ага|не против|пойдет)\b', last_msg):
            return 'used'
        if re.search(r'^(?:нет|не надо|не хочу)\b', last_msg):
            return 'new'

    return None

def is_pc_build_request(message: str, history: list = None) -> bool:
    """Detects whether the current prompt or active dialogue is a PC build request."""
    build_keywords = ['пк', 'сборк', 'собери', 'собрать', 'компьютер', 'системн', 'конфигурац']
    msg_lower = (message or "").lower()
    if any(k in msg_lower for k in build_keywords):
        return True
    if extract_budget(message) is not None:
        return True
    if history:
        for msg in reversed(history[-4:]):
            if msg.get("sender") == "user":
                m_text = msg.get("text", "").lower()
                if any(k in m_text for k in build_keywords) or extract_budget(m_text) is not None:
                    return True
    return False

# 4. Format database into highly descriptive instructions for LLM
def build_system_instruction(dynamic_context="", user_message="", history=None, used_decision=None):
    from db.database import (
        get_ai_rules,
        get_median_prices,
        get_prompt_template,
    )

    try:
        used_medians = get_median_prices(limit=150, condition="used")
        new_medians = get_median_prices(limit=150, condition="new")
    except Exception as error:
        logger.error("Error loading median prices: %s", error)
        used_medians = []
        new_medians = []

    ai_rules = get_ai_rules(active_only=True)
    base_prompt = get_prompt_template("assistant_system")

    rules_text = ""
    if ai_rules:
        rules_text = (
            "=== ДОПОЛНИТЕЛЬНЫЕ ОПЕРАТИВНЫЕ ПРАВИЛА И ОГРАНИЧЕНИЯ (ОТ АДМИНИСТРАТОРА) ===\n"
            "Администратор установил следующие дополнительные правила и ограничения. Они имеют высший приоритет над базовыми рекомендациями:\n\n"
        )
        for r in ai_rules:
            rule_id = r.get("id", "")
            title = r.get("title") or "Оперативное правило"
            rule_text = r.get("rule_text", "").strip()
            rules_text += f"• [Правило #{rule_id} — {title}]: {rule_text}\n\n"

    catalog_text = ""
    filtered_used_medians = [
        c for c in (used_medians or [])
        if (c.get('type') or '').strip().lower() not in NEW_ONLY_CATEGORIES
    ]
    if filtered_used_medians:
        catalog_text += "=== МЕДИАННЫЕ РЫНОЧНЫЕ ЦЕНЫ КОМПЛЕКТУЮЩИХ (АВИТО Б/У) ===\n\n"
        for component in filtered_used_medians:
            comp_name = component.get('componentname', 'Без названия')
            avito_query = urllib.parse.quote_plus(comp_name)
            avito_url = f"https://www.avito.ru/all?q={avito_query}"
            catalog_text += f"- {comp_name} ({component.get('type', 'other').upper()}). "
            if component.get('price'):
                catalog_text += f"Медианная рыночная цена: {component['price']} руб. "
            catalog_text += f"Ссылка на поиск Авито: {avito_url}.\n"

    if new_medians:
        catalog_text += "\n=== МЕДИАННЫЕ РЫНОЧНЫЕ ЦЕНЫ НА НОВЫЕ КОМПЛЕКТУЮЩИЕ (WILDBERRIES / ОНЛАЙНТРЕЙД) ===\n\n"
        for component in new_medians:
            comp_name = component.get('componentname', 'Без названия')
            catalog_text += f"- {comp_name} ({component.get('type', 'other').upper()}, новый). "
            if component.get('price'):
                catalog_text += f"Медианная цена нового: {component['price']} руб.\n"

    prompt_sections = [base_prompt.strip()]
    if rules_text:
        prompt_sections.append(rules_text.strip())
    if catalog_text:
        prompt_sections.append(catalog_text.strip())
    if dynamic_context:
        prompt_sections.append(dynamic_context.strip())

    is_build_req = is_pc_build_request(user_message, history)
    if is_build_req:
        user_ssd_cap = extract_ssd_capacity(user_message, history)
        if used_decision is None:
            prompt_sections.append(
                "🚨 КРИТИЧЕСКИ ВАЖНОЕ ПРАВИЛО — ОБЯЗАТЕЛЬНОЕ СОГЛАСОВАНИЕ Б/У ПЕРЕД ВЫДАЧЕЙ СБОРКИ:\n"
                "Пользователь запросил сборку ПК или указал бюджет, но ЕЩЁ НЕ УТОЧНИЛ, согласен ли он на использование проверенных Б/У комплектующих!\n"
                "ТЫ КАТЕГОРИЧЕСКИ НЕ ДОЛЖЕН СЕЙЧАС ВЫВОДИТЬ СПИСОК 8 КОМПОНЕНТОВ СБОРКИ И НЕ ДОЛЖЕН ВЫВОДИТЬ ИТОГОВУЮ СУММУ!\n\n"
                "Твоя задача СЕЙЧАС — ответить клиенту вежливо, профессионально и убедительно обычным живым текстом БЕЗ КНОПОК И БЕЗ СПИСКОВ С КНОПКАМИ:\n"
                "1. Подтверди бюджет клиента (например: 'Отличный бюджет для сборки!').\n"
                "2. Объясни, почему стоит рассмотреть проверенные Б/У комплектующие (особенно видеокарту и процессор):\n"
                "   - Цены на новые комплектующие в розничных магазинах сейчас очень высокие из-за наценок, пошлин и логистики.\n"
                "   - Если покупать всё только новым в магазине, львиная доля бюджета уйдет на магазинные наценки, и видеокарту придется взять слабую.\n"
                "   - Использование проверенных Б/У комплектующих со вторичного рынка (Авито) позволяет получить ЗНАЧИТЕЛЬНО больше игровой производительности и гораздо выше FPS за тот же бюджет (например, мощную карту RTX 3070 или RTX 4070 вместо базовой магазинной затычки).\n"
                "3. Задай клиенту ОДИН понятный вопрос обычным текстом, чтобы он сам написал ответ своими словами:\n"
                "   «Подскажите, рассматриваете ли вы проверенные Б/У комплектующие (с Авито) ради максимальной мощности и FPS, или собираем строго на 100% новых деталях из магазина с официальной гарантией?»\n\n"
                "Вопрос об объеме накопителя (SSD) сейчас НЕ задавай — объем накопителя подбирай динамически под бюджет сборки, а клиент сможет скорректировать его позже.\n"
                "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО рисовать имитацию кнопок или списки с кружками-кнопками вида «🟢 Да, можно Б/У...» / «🔵 Только новые...»! Просто задай вопрос обычным текстом, чтобы пользователь сам написал свой ответ своими словами (например: 'можно бу' или 'только новое').\n"
                "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО писать состав сборки (1. Процессор, 2. Плата...) в этом ответе! Сначала получи ответ клиента!"
            )
        elif used_decision == 'used':
            user_budget = extract_budget(user_message)
            if not user_budget and history:
                for msg in reversed(history):
                    if msg.get("sender") == "user":
                        b = extract_budget(msg.get("text", ""))
                        if b:
                            user_budget = b
                            break
            budget_clause = f" в {user_budget:,} руб.".replace(",", " ") if user_budget else ""
            budget_guidance = ""
            if user_budget:
                budget_guidance = (
                    f"\n\nПРИНЦИП БАЛАНСИРОВКИ ДЛЯ БЮДЖЕТА {user_budget:,} РУБ:\n"
                    f"- Сбалансируй платформу и видеокарту согласно Правилу 8: оптимизируй стоимость каркаса (платформа, память DDR4/DDR5 16 ГБ), чтобы направить максимум средств в наиболее производительную игровую видеокарту под реальный остаток бюджета!\n"
                    f"- В примечании эксперта и в описании сборки ОБЯЗАТЕЛЬНО описывай ИСКЛЮЧИТЕЛЬНО ту видеокарту, которую ты фактически включил в пункт 5 сборки! Категорически запрещено упоминать в тексте одну видеокарту, если в пункте 5 выбрана другая!\n"
                    f"- Итоговая сумма ВСЕХ 8 компонентов обязана быть СТРОГО <= {user_budget:,} руб. без учета торга!".replace(",", " ")
                )
            prompt_sections.append(
                f"✅ КЛИЕНТ СОГЛАСЕН НА ИСПОЛЬЗОВАНИЕ Б/У КОМПЛЕКТУЮЩИХ:\n"
                f"Сформируй лучшую сборку под бюджет{budget_clause}, используя мощные проверенные Б/У комплектующие (особенно видеокарту и ОЗУ с Авито, процессор с Wildberries или Авито) для максимума FPS!\n"
                f"ВАЖНО: Блок питания (PSU), кулер и корпус (ТОЛЬКО XASTRA) ВСЕГДА подбираются СТРОГО НОВЫМИ из ОнлайнТрейд или Wildberries — Б/У БП с Авито КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНЫ!\n"
                f"Строго соблюдай все 8 нумерованных позиций, матрицу источников и точный бюджет!"
                f"{budget_guidance}"
            )
        elif used_decision == 'new':
            prompt_sections.append(
                "🔵 КЛИЕНТ ВЫБРАЛ СТРОГО НОВЫЕ КОМПЛЕКТУЮЩИЕ ИЗ МАГАЗИНА:\n"
                "Сформируй сборку ИСКЛЮЧИТЕЛЬНО из новых комплектующих (Wildberries, ОнлайнТрейд, DNS). КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать Авито и Б/У позиции!\n"
                "Строго соблюдай все 8 нумерованных позиций, точный бюджет и корпус ТОЛЬКО бренда XASTRA!"
            )

        if used_decision is not None and "оптимизируй мою ручную сборку" in (user_message or "").lower():
            prompt_sections.append(
                "🔧 РЕЖИМ ОПТИМИЗАЦИИ РУЧНОЙ СБОРКИ КЛИЕНТА:\n"
                "Клиент передал свою текущую конфигурацию из визуализатора. Проанализируй её: "
                "если клиент заменил компонент (например, видеокарту) или спросил, что лучше — честно оцени замену, "
                "сохрани совместимую основу и оптимизируй сборку в рамках её суммарного бюджета (не сбрасывая класс ПК к более дешёвому)."
            )

        if used_decision is not None and user_ssd_cap:
            cap_str = f"{user_ssd_cap // 1024} ТБ" if user_ssd_cap >= 1024 else f"{user_ssd_cap} ГБ"
            prompt_sections.append(
                f"💾 ЖЕЛАЕМЫЙ ОБЪЕМ НАКОПИТЕЛЯ: пользователь явно запросил объем SSD M.2 NVMe {cap_str}. "
                f"В пункте 6 сборки (Накопитель) ОБЯЗАТЕЛЬНО выбери накопитель строго объема {cap_str}!"
            )

        if used_decision is not None:
            prompt_sections.append(
                "💬 ОБЯЗАТЕЛЬНЫЙ ВОПРОС КЛИЕНТУ В КОНЦЕ СБОРКИ:\n"
                "В самом конце каждого ответа с готовой конфигурацией ПК (после Примечания эксперта и советов по проверке) ОБЯЗАТЕЛЬНО сделай двойной отступ <br><br> и вежливо спроси клиента живым текстом, что бы он хотел изменить или скорректировать в этой сборке (например: увеличить объем SSD накопителя, добавить оперативной памяти, выбрать другую видеокарту или изменить корпус)."
            )

    return "\n\n".join(prompt_sections)


def strip_html_for_history(text: str) -> str:
    """Removes HTML formatting tags from historical messages so LLM receives clean tokens."""
    if not text:
        return ""
    t = re.sub(r'<br\s*/?>', '\n', text, flags=re.I)
    t = re.sub(r'<a\s+[^>]*href=[\'"]([^\'"]+)[\'"][^>]*>(.*?)</a>', r'\2 (\1)', t, flags=re.I | re.S)
    t = re.sub(r'<[^>]+>', '', t)
    return t.strip()


def get_active_proxy(provider: str) -> Optional[str]:
    """Detects and returns active proxy configuration or None if unreachable/disabled."""
    llm_proxy = os.getenv("LLM_PROXY", "").strip() or None
    if llm_proxy and llm_proxy.lower() in ("none", "direct", "false", "off", "no"):
        llm_proxy = None

    if llm_proxy:
        try:
            p = urlparse(llm_proxy)
            p_host = p.hostname or "127.0.0.1"
            p_port = p.port or (443 if p.scheme == "https" else 80)
            with socket.create_connection((p_host, p_port), timeout=0.3):
                pass
        except Exception:
            logger.warning(f"Configured LLM proxy {llm_proxy} is unreachable. Falling back to direct connection.")
            llm_proxy = None

    if not llm_proxy and provider != "ollama":
        env_proxy = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
        if env_proxy:
            try:
                p = urlparse(env_proxy)
                p_host = p.hostname or "127.0.0.1"
                p_port = p.port or (443 if p.scheme == "https" else 80)
                with socket.create_connection((p_host, p_port), timeout=0.3):
                    llm_proxy = env_proxy
            except Exception:
                pass

        if not llm_proxy:
            for test_port in (2080, 10809, 7890, 10808):
                try:
                    with socket.create_connection(("127.0.0.1", test_port), timeout=0.2):
                        llm_proxy = f"http://127.0.0.1:{test_port}"
                        break
                except Exception:
                    pass
    return llm_proxy


def get_fallback_config():
    """Returns fallback provider configuration if configured in .env."""
    fb_key = os.getenv("FALLBACK_LLM_API_KEY", "").strip()
    if not fb_key:
        return None
    fb_provider = os.getenv("FALLBACK_LLM_PROVIDER", "openrouter").strip().lower()
    fb_model = os.getenv("FALLBACK_LLM_MODEL", "").strip() or "openrouter/free"
    fb_base_url = os.getenv("FALLBACK_LLM_BASE_URL", "").strip()
    if not fb_base_url:
        if fb_provider == "openrouter":
            fb_base_url = "https://openrouter.ai/api/v1"
        elif fb_provider == "groq":
            fb_base_url = "https://api.groq.com/openai/v1"
        else:
            fb_base_url = "https://openrouter.ai/api/v1"
    fb_url = f"{fb_base_url.rstrip('/')}/chat/completions"
    return {
        "provider": fb_provider,
        "api_key": fb_key,
        "model": fb_model,
        "url": fb_url
    }


async def _execute_openai_chat(session, config: dict, messages: list, proxy: str | None, user_budget: int | None = None, used_decision: str | None = None) -> str | None:
    """Executes a non-streaming chat completion with an OpenAI-compatible provider (e.g. OpenRouter)."""
    headers = {
        "Authorization": f"Bearer {config['api_key']}",
        "HTTP-Referer": "https://skyrex.ai",
        "X-Title": "Skyrex Computers AI",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config["model"],
        "messages": messages,
        "temperature": 0.7,
        "max_tokens": 4096
    }
    try:
        logger.info(f"Sending fallback request to {config['provider']} ({config['model']}, Proxy: {proxy or 'direct'})...")
        async with session.post(config["url"], json=payload, headers=headers, proxy=proxy, timeout=75) as resp:
            if resp.status == 200:
                result = await resp.json()
                raw_text = result["choices"][0]["message"]["content"]
                return clean_marketplace_links(raw_text, budget=user_budget, used_decision=used_decision)
            else:
                err_text = await resp.text()
                logger.error(f"Fallback {config['provider']} API returned status {resp.status}: {err_text}")
    except Exception as e:
        logger.error(f"Fallback {config['provider']} execution failed: {e}")
    return None


async def _stream_openai_chat(session, config: dict, messages: list, proxy: str | None):
    """Streams chat completion tokens from an OpenAI-compatible provider (e.g. OpenRouter)."""
    headers = {
        "Authorization": f"Bearer {config['api_key']}",
        "HTTP-Referer": "https://skyrex.ai",
        "X-Title": "Skyrex Computers AI",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config["model"],
        "messages": messages,
        "temperature": 0.7,
        "max_tokens": 4096,
        "stream": True
    }
    try:
        logger.info(f"Streaming fallback request to {config['provider']} ({config['model']}, Proxy: {proxy or 'direct'})...")
        async with session.post(config["url"], json=payload, headers=headers, proxy=proxy, timeout=75) as resp:
            if resp.status != 200:
                err_text = await resp.text()
                logger.error(f"Fallback {config['provider']} streaming error ({resp.status}): {err_text}")
                yield f"⚠️ Ошибка резервного провайдера ({resp.status})."
                return

            async for line_bytes in resp.content:
                line = line_bytes.decode('utf-8', errors='ignore').strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    parsed = json.loads(data_str)
                    choices = parsed.get("choices", [])
                    if choices:
                        delta = choices[0].get("delta", {})
                        t = delta.get("content", "")
                        if t:
                            yield t
                except Exception:
                    pass
    except Exception as e:
        logger.error(f"Fallback {config['provider']} stream connection error: {e}")
        yield f"⚠️ Ошибка соединения с резервным сервисом ({type(e).__name__})."


# 3. Call LLM provider with retry & timeout protection
async def call_llm(message: str, history: list) -> str:
    provider = os.getenv("LLM_PROVIDER", "openrouter").lower()
    api_key = os.getenv("LLM_API_KEY", "").strip()
    model = os.getenv("LLM_MODEL", "").strip()
    
    # Validation
    if not api_key and provider != "ollama":
        return (
            "⚠️ <b>Сервер запущен, но не настроен API-ключ.</b><br><br>"
            "Пожалуйста, откройте файл <code>.env</code> в корне папки <code>skyrex-main</code> "
            "и укажите ваш действующий API-ключ в переменной <code>LLM_API_KEY</code>.<br>"
            "Если вы хотите использовать бесплатный вариант, зарегистрируйтесь на <a href='https://openrouter.ai' target='_blank'>OpenRouter</a> "
            "или <a href='https://aistudio.google.com' target='_blank'>Google AI Studio (Gemini)</a>."
        )

    # Setup Defaults
    if provider == "gemini":
        if not model:
            model = "gemini-flash-lite-latest"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    else:
        # OpenAI-compatible setup
        if provider == "openrouter":
            base_url = os.getenv("LLM_BASE_URL", "https://openrouter.ai/api/v1")
            if not model:
                model = "meta-llama/llama-3.3-70b-instruct:free"
        elif provider == "groq":
            base_url = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
            if not model:
                model = "llama-3.3-70b-versatile"
        elif provider == "ollama":
            base_url = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")
            if not model:
                model = "qwen2.5:7b"
        else:
            base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
            if not model:
                model = "gpt-4o-mini"
                
        url = f"{base_url.rstrip('/')}/chat/completions"

    used_decision = check_used_decision(message, history)
    user_budget = extract_budget(message)
    if not user_budget and history:
        for msg in reversed(history):
            if msg.get("sender") == "user":
                b = extract_budget(msg.get("text", ""))
                if b:
                    user_budget = b
                    break

    dynamic_context = await asyncio.to_thread(
        get_parsed_catalog_context, message, used_decision, history
    )
    system_instruction = await asyncio.to_thread(
        build_system_instruction,
        dynamic_context,
        message,
        history,
        used_decision
    )
    llm_proxy = get_active_proxy(provider)

    session = get_shared_client_session()
    semaphore = get_llm_semaphore()
    async with semaphore:
        try:
            if provider == "gemini":
                contents = []
                for msg in history:
                    role = "user" if msg.get("sender") == "user" else "model"
                    contents.append({
                        "role": role,
                        "parts": [{"text": strip_html_for_history(msg.get("text", ""))}]
                    })
                contents.append({
                    "role": "user",
                    "parts": [{"text": message}]
                })
                
                payload = {
                    "systemInstruction": {
                        "parts": [{"text": system_instruction}]
                    },
                    "contents": contents,
                    "generationConfig": {
                        "temperature": 0.7,
                        "maxOutputTokens": 8192,
                        "thinkingConfig": {"thinkingBudget": 512}
                    }
                }
                
                models_to_try = [model]
                for fb in ["gemini-flash-lite-latest", "gemini-2.5-flash", "gemini-1.5-flash"]:
                    if fb not in models_to_try:
                        models_to_try.append(fb)

                last_error = ""
                for try_model in models_to_try:
                    try_url = f"https://generativelanguage.googleapis.com/v1beta/models/{try_model}:generateContent?key={api_key}"
                    for attempt in range(2):
                        logger.info(f"Sending request to Gemini API (Model: {try_model}, Attempt: {attempt+1}, Proxy: {llm_proxy or 'direct'})...")
                        try:
                            async with session.post(try_url, json=payload, proxy=llm_proxy, timeout=75) as resp:
                                if resp.status == 200:
                                    result = await resp.json()
                                    candidates = result.get("candidates", [])
                                    if candidates:
                                        parts = candidates[0].get("content", {}).get("parts", [])
                                        non_thought_texts = [
                                            p["text"] for p in parts
                                            if isinstance(p, dict) and p.get("text") and not p.get("thought")
                                        ]
                                        joined_text = "".join(non_thought_texts).strip()
                                        if joined_text:
                                            return clean_marketplace_links(joined_text, budget=user_budget, used_decision=used_decision)
                                last_error = f"Status {resp.status}"
                                if resp.status in (429, 503, 500):
                                    await asyncio.sleep(1.5)
                                    continue
                                break
                        except Exception as req_err:
                            last_error = str(req_err)
                            await asyncio.sleep(1.0)

                fb_config = get_fallback_config()
                if fb_config:
                    logger.warning(f"Primary Gemini failed ({last_error}). Triggering automatic fallback to {fb_config['provider']} ({fb_config['model']})...")
                    messages = [{"role": "system", "content": system_instruction}]
                    for msg in history:
                        role = "user" if msg.get("sender") == "user" else "assistant"
                        messages.append({"role": role, "content": strip_html_for_history(msg.get("text", ""))})
                    messages.append({"role": "user", "content": message})
                    fb_proxy = get_active_proxy(fb_config["provider"])
                    fb_res = await _execute_openai_chat(session, fb_config, messages, fb_proxy, user_budget, used_decision)
                    if fb_res:
                        return fb_res

                return f"⚠️ Сервер Gemini временно перегружен ({last_error}). Пожалуйста, попробуйте отправить запрос еще раз."
            else:
                messages = [{"role": "system", "content": system_instruction}]
                for msg in history:
                    role = "user" if msg.get("sender") == "user" else "assistant"
                    messages.append({"role": role, "content": strip_html_for_history(msg.get("text", ""))})
                messages.append({"role": "user", "content": message})
                
                payload = {
                    "model": model,
                    "messages": messages,
                    "temperature": 0.7,
                    "max_tokens": 2048
                }
                
                headers = {}
                if provider != "ollama":
                    headers["Authorization"] = f"Bearer {api_key}"
                
                if provider == "openrouter":
                    headers["HTTP-Referer"] = "https://skyrex.ai"
                    headers["X-Title"] = "Skyrex Computers AI"
                
                logger.info(f"Sending request to OpenAI-compatible {provider} API (Model: {model}, Proxy: {llm_proxy or 'direct'})...")
                async with session.post(url, json=payload, headers=headers, proxy=llm_proxy, timeout=75) as resp:
                    if resp.status != 200:
                        err_text = await resp.text()
                        logger.error(f"{provider.upper()} API returned status {resp.status}: {err_text}")
                        fb_config = get_fallback_config()
                        if fb_config and fb_config["provider"] != provider:
                            logger.warning(f"Primary {provider} returned status {resp.status}. Triggering fallback...")
                            fb_proxy = get_active_proxy(fb_config["provider"])
                            fb_res = await _execute_openai_chat(session, fb_config, messages, fb_proxy, user_budget, used_decision)
                            if fb_res:
                                return fb_res
                        return f"⚠️ Ошибка {provider.upper()} API ({resp.status}). Убедитесь, что лимиты и ключ в порядке."
                    
                    result = await resp.json()
                    try:
                        raw_text = result["choices"][0]["message"]["content"]
                        return clean_marketplace_links(raw_text, budget=user_budget, used_decision=used_decision)
                    except (KeyError, IndexError) as e:
                        logger.error(f"Failed to parse OpenAI response: {e}, structure: {result}")
                        return "⚠️ Не удалось извлечь ответ из нейросети."
                        
        except Exception as e:
            logger.error(f"Connection error to {provider}: {e}")
            fb_config = get_fallback_config()
            if fb_config:
                logger.warning(f"Primary connection error ({e}). Triggering fallback to {fb_config['provider']} ({fb_config['model']})...")
                try:
                    messages = [{"role": "system", "content": system_instruction}]
                    for msg in history:
                        role = "user" if msg.get("sender") == "user" else "assistant"
                        messages.append({"role": role, "content": strip_html_for_history(msg.get("text", ""))})
                    messages.append({"role": "user", "content": message})
                    fb_proxy = get_active_proxy(fb_config["provider"])
                    fb_res = await _execute_openai_chat(session, fb_config, messages, fb_proxy, user_budget, used_decision)
                    if fb_res:
                        return fb_res
                except Exception as fb_err:
                    logger.error(f"Fallback call error: {fb_err}")
            return f"⚠️ Не удалось подключиться к серверу нейросети ({type(e).__name__}). Проверьте соединение с интернетом."


# 4. Stream LLM tokens (Server-Sent Events)
async def stream_llm(message: str, history: list):
    """Streams LLM tokens chunk by chunk for OpenRouter/OpenAI/Gemini."""
    provider = os.getenv("LLM_PROVIDER", "openrouter").lower()
    api_key = os.getenv("LLM_API_KEY", "").strip()
    model = os.getenv("LLM_MODEL", "").strip()

    if not api_key and provider != "ollama":
        yield (
            "⚠️ <b>Сервер запущен, но не настроен API-ключ.</b><br><br>"
            "Пожалуйста, откройте файл <code>.env</code> в корне папки <code>skyrex-main</code> "
            "и укажите ваш действующий API-ключ в переменной <code>LLM_API_KEY</code>."
        )
        return

    # Setup Defaults
    if provider == "gemini":
        if not model:
            model = "gemini-flash-lite-latest"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?key={api_key}&alt=sse"
    else:
        if provider == "openrouter":
            base_url = os.getenv("LLM_BASE_URL", "https://openrouter.ai/api/v1")
            if not model:
                model = "meta-llama/llama-3.3-70b-instruct:free"
        elif provider == "groq":
            base_url = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
            if not model:
                model = "llama-3.3-70b-versatile"
        elif provider == "ollama":
            base_url = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")
            if not model:
                model = "qwen2.5:7b"
        else:
            base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
            if not model:
                model = "gpt-4o-mini"
        url = f"{base_url.rstrip('/')}/chat/completions"

    used_decision = check_used_decision(message, history)
    user_budget = extract_budget(message)
    if not user_budget and history:
        for msg in reversed(history):
            if msg.get("sender") == "user":
                b = extract_budget(msg.get("text", ""))
                if b:
                    user_budget = b
                    break

    dynamic_context = await asyncio.to_thread(
        get_parsed_catalog_context, message, used_decision, history
    )
    system_instruction = await asyncio.to_thread(
        build_system_instruction,
        dynamic_context,
        message,
        history,
        used_decision
    )
    llm_proxy = get_active_proxy(provider)

    session = get_shared_client_session()
    semaphore = get_llm_semaphore()
    connected = False
    async with semaphore:
        try:
            if provider == "gemini":
                contents = []
                for msg in history:
                    role = "user" if msg.get("sender") == "user" else "model"
                    contents.append({
                        "role": role,
                        "parts": [{"text": strip_html_for_history(msg.get("text", ""))}]
                    })
                contents.append({"role": "user", "parts": [{"text": message}]})

                payload = {
                    "systemInstruction": {"parts": [{"text": system_instruction}]},
                    "contents": contents,
                    "generationConfig": {
                        "temperature": 0.7,
                        "maxOutputTokens": 8192,
                        "thinkingConfig": {"thinkingBudget": 512}
                    }
                }
                models_to_try = [model]
                for fb in ["gemini-flash-lite-latest", "gemini-2.5-flash", "gemini-1.5-flash"]:
                    if fb not in models_to_try:
                        models_to_try.append(fb)

                for try_model in models_to_try:
                    try_url = f"https://generativelanguage.googleapis.com/v1beta/models/{try_model}:streamGenerateContent?key={api_key}&alt=sse"
                    for attempt in range(2):
                        logger.info(f"Streaming request to Gemini API (Model: {try_model}, Attempt: {attempt+1}, Proxy: {llm_proxy or 'direct'})...")
                        try:
                            async with session.post(try_url, json=payload, proxy=llm_proxy, timeout=75) as resp:
                                if resp.status == 200:
                                    async for line_bytes in resp.content:
                                        line = line_bytes.decode('utf-8', errors='ignore').strip()
                                        if not line or not line.startswith("data:"):
                                            continue
                                        data_str = line[5:].strip()
                                        try:
                                            parsed = json.loads(data_str)
                                            if parsed.get("error"):
                                                logger.warning(f"Mid-stream Gemini error: {parsed['error']}")
                                                yield "<br><br>⚠️ <i>[Ответ временно приостановлен из-за нагрузки на сервер Gemini. Нажмите «Продолжай»]</i>"
                                                return
                                            candidates = parsed.get("candidates", [])
                                            if candidates:
                                                parts = candidates[0].get("content", {}).get("parts", [])
                                                for part in parts:
                                                    if part.get("thought"):
                                                        continue
                                                    t = part.get("text", "")
                                                    if t and (connected or t.strip()):
                                                        connected = True
                                                        yield t
                                        except Exception:
                                            pass
                                    if connected:
                                        return
                                elif resp.status in (429, 503, 500):
                                    await asyncio.sleep(1.5)
                                    continue
                                break
                        except Exception as stream_err:
                            logger.warning(f"Stream connect attempt failed: {stream_err}")
                            await asyncio.sleep(1.0)
                    if connected:
                        return

                if not connected:
                    fb_config = get_fallback_config()
                    if fb_config:
                        logger.warning(f"Primary Gemini stream failed. Triggering automatic fallback to {fb_config['provider']} ({fb_config['model']})...")
                        messages = [{"role": "system", "content": system_instruction}]
                        for msg in history:
                            role = "user" if msg.get("sender") == "user" else "assistant"
                            messages.append({"role": role, "content": strip_html_for_history(msg.get("text", ""))})
                        messages.append({"role": "user", "content": message})
                        fb_proxy = get_active_proxy(fb_config["provider"])
                        async for chunk in _stream_openai_chat(session, fb_config, messages, fb_proxy):
                            yield chunk
                        return

                yield "⚠️ Сервис нейросети временно испытывает пиковую нагрузку. Пожалуйста, повторите запрос через несколько секунд."
            else:
                messages = [{"role": "system", "content": system_instruction}]
                for msg in history:
                    role = "user" if msg.get("sender") == "user" else "assistant"
                    messages.append({"role": role, "content": strip_html_for_history(msg.get("text", ""))})
                messages.append({"role": "user", "content": message})

                payload = {
                    "model": model,
                    "messages": messages,
                    "temperature": 0.7,
                    "max_tokens": 2048,
                    "stream": True
                }
                headers = {}
                if provider != "ollama":
                    headers["Authorization"] = f"Bearer {api_key}"
                if provider == "openrouter":
                    headers["HTTP-Referer"] = "https://skyrex.ai"
                    headers["X-Title"] = "Skyrex Computers AI"

                async with session.post(url, json=payload, headers=headers, proxy=llm_proxy, timeout=75) as resp:
                    if resp.status != 200:
                        err_text = await resp.text()
                        logger.error(f"{provider.upper()} API streaming error ({resp.status}): {err_text}")
                        fb_config = get_fallback_config()
                        if fb_config and fb_config["provider"] != provider:
                            logger.warning(f"Primary {provider} streaming returned {resp.status}. Triggering fallback...")
                            fb_proxy = get_active_proxy(fb_config["provider"])
                            async for chunk in _stream_openai_chat(session, fb_config, messages, fb_proxy):
                                yield chunk
                            return
                        yield f"⚠️ Ошибка {provider.upper()} API ({resp.status})."
                        return

                    async for line_bytes in resp.content:
                        line = line_bytes.decode('utf-8', errors='ignore').strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            parsed = json.loads(data_str)
                            choices = parsed.get("choices", [])
                            if choices:
                                delta = choices[0].get("delta", {})
                                t = delta.get("content", "")
                                if t:
                                    connected = True
                                    yield t
                        except Exception:
                            pass
        except Exception as e:
            logger.error(f"Stream connection error to {provider}: {e}")
            fb_config = get_fallback_config()
            if fb_config and not connected:
                logger.warning(f"Primary stream error ({e}). Triggering fallback to {fb_config['provider']} ({fb_config['model']})...")
                try:
                    messages = [{"role": "system", "content": system_instruction}]
                    for msg in history:
                        role = "user" if msg.get("sender") == "user" else "assistant"
                        messages.append({"role": role, "content": strip_html_for_history(msg.get("text", ""))})
                    messages.append({"role": "user", "content": message})
                    fb_proxy = get_active_proxy(fb_config["provider"])
                    async for chunk in _stream_openai_chat(session, fb_config, messages, fb_proxy):
                        yield chunk
                    return
                except Exception as fb_err:
                    logger.error(f"Fallback stream error: {fb_err}")
            yield f"⚠️ Ошибка соединения с нейросетью ({type(e).__name__})."

# Optional background price auto-updater (can be enabled via .env)
auto_scraper_enabled = os.getenv("ENABLE_AUTO_SCRAPER", "false").lower() in ("true", "1", "yes")
if auto_scraper_enabled:
    scheduler = BackgroundPriceScheduler(interval_hours=int(os.getenv("SCRAPER_INTERVAL_HOURS", 12)))
    scheduler.start()
    logger.info("Background price scheduler enabled.")

# 4. Request handlers
async def handle_search_price(request):
    """API endpoint for sub-millisecond price lookups by query or category."""
    try:
        query = request.query.get("q", "").strip()
        category = request.query.get("category", "").strip() or None
        shop = request.query.get("shop", "").strip() or None
        max_price_raw = request.query.get("max_price", "").strip()
        max_price = int(max_price_raw) if max_price_raw.isdigit() else None
        limit = min(max(int(request.query.get("limit", 10)), 1), 50)
        
        results = await asyncio.to_thread(
            search_price, query=query, category=category, shop=shop, max_price=max_price, limit=limit
        )
        return web.json_response({
            "query": query,
            "count": len(results),
            "results": results,
            "formatted": format_price_results(results)
        })
    except Exception as e:
        logger.error(f"Error in handle_search_price: {e}")
        err_msg = str(e) if DEBUG else "Ошибка при поиске по каталогу."
        return web.json_response({"error": err_msg}, status=500)


# Security & CORS Middleware: Handles preflight, blocks sensitive files & sets security headers
@web.middleware
async def security_middleware(request, handler):
    origin = request.headers.get("Origin", "")

    # 1. Allowed CORS origins check
    allowed_origin_patterns = [
        r'^https?://(?:www\.)?skyrex\.pro(?::\d+)?$',
        r'^https?://87\.120\.84\.33(?::\d+)?$',
        r'^https?://localhost(?::\d+)?$',
        r'^https?://127\.0\.0\.1(?::\d+)?$',
    ]
    is_allowed_origin = False
    if origin:
        for pat in allowed_origin_patterns:
            if re.match(pat, origin, re.IGNORECASE):
                is_allowed_origin = True
                break

    cors_origin = origin if is_allowed_origin else "https://skyrex.pro"

    # Handle CORS Preflight OPTIONS requests for all API endpoints
    if request.method == "OPTIONS":
        return web.Response(status=204, headers={
            "Access-Control-Allow-Origin": cors_origin,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS, PUT, DELETE",
            "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Requested-With, Accept, Origin",
            "Access-Control-Allow-Credentials": "true" if is_allowed_origin else "false",
            "Access-Control-Max-Age": "86400"
        })

    # Decode path twice to defend against URL-encoded and double-encoded traversal attempts
    raw_path = request.path
    decoded_path = urllib.parse.unquote(urllib.parse.unquote(raw_path)).lower()

    # 2. Block attempts to view sensitive system, source, database, and configuration files
    blocked_patterns = [
        '..', '.env', '.db', '.sqlite', '.py', '.bat', '.sh', '.git',
        '.key', '.pem', '.log', '.jsonl', '.yml', '.yaml', '.sql',
        'bot_db.js', 'catalog.db', 'users.db', 'requirements.txt', '__pycache__',
        'id_rsa', 'shadow', 'passwd'
    ]
    if any(b in decoded_path for b in blocked_patterns):
        client_ip = get_client_ip(request)
        logger.warning(f"Blocked unauthorized access attempt to sensitive file: {request.path} from {client_ip}")
        return web.Response(text="403 Forbidden: Access Denied", status=403)

    try:
        response = await handler(request)
    except web.HTTPException as ex:
        response = ex

    # 3. Set hardened security and CORS headers
    response.headers["Access-Control-Allow-Origin"] = cors_origin
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS, PUT, DELETE"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With, Accept, Origin"
    if is_allowed_origin:
        response.headers["Access-Control-Allow-Credentials"] = "true"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; "
        "connect-src 'self' https:; "
        "font-src 'self' data:; "
        "frame-ancestors 'self'; "
        "object-src 'none'; "
        "base-uri 'self';"
    )
    return response


# Auth Request Handlers
async def handle_auth_register(request):
    """Directly registers a new user with username and password in users.db."""
    client_ip = get_client_ip(request)
    if not check_ip_rate_limit(AUTH_REGISTER_LIMITS, client_ip, max_requests=5, window_seconds=60):
        return web.json_response(
            {"success": False, "error": "⏳ Слишком много регистраций с вашего IP. Пожалуйста, подождите минуту."},
            status=429
        )
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный формат данных."}, status=400)

    try:
        username = str(data.get("username") or data.get("login") or "").strip()
        password = str(data.get("password") or "")
        if len(username) > 32:
            return web.json_response({"success": False, "error": "Логин не должен превышать 32 символа."}, status=400)
        if len(password) > 128:
            return web.json_response({"success": False, "error": "Пароль не должен превышать 128 символов."}, status=400)

        result = await asyncio.to_thread(register_user, username, password)
        status = 200 if result.get("success") else 400
        return web.json_response(result, status=status)
    except Exception as e:
        logger.error(f"Error in handle_auth_register: {e}")
        err_msg = str(e) if DEBUG else "Ошибка при регистрации. Пожалуйста, попробуйте снова."
        return web.json_response({"success": False, "error": err_msg}, status=500)

async def handle_auth_login(request):
    """Authenticates user with username and password against users.db."""
    client_ip = get_client_ip(request)
    if not check_ip_rate_limit(AUTH_LOGIN_LIMITS, client_ip, max_requests=10, window_seconds=60):
        return web.json_response(
            {"success": False, "error": "⏳ Слишком много попыток входа. Пожалуйста, подождите минуту перед следующей попыткой."},
            status=429
        )
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный формат данных."}, status=400)

    try:
        username = str(data.get("username") or data.get("login") or "").strip()
        password = str(data.get("password") or "")
        if len(username) > 64 or len(password) > 128:
            return web.json_response({"success": False, "error": "Неверный логин или пароль."}, status=401)

        result = await asyncio.to_thread(login_user, username, password)
        status = 200 if result.get("success") else 401
        return web.json_response(result, status=status)
    except Exception as e:
        logger.error(f"Error in handle_auth_login: {e}")
        err_msg = str(e) if DEBUG else "Ошибка авторизации. Пожалуйста, попробуйте снова."
        return web.json_response({"success": False, "error": err_msg}, status=500)

async def handle_auth_register_request(request):
    """Initiates registration by creating OTP code and sending confirmation email."""
    client_ip = get_client_ip(request)
    if not check_ip_rate_limit(AUTH_REGISTER_LIMITS, client_ip, max_requests=5, window_seconds=60):
        return web.json_response(
            {"success": False, "error": "⏳ Слишком много запросов регистрации. Пожалуйста, подождите минуту."},
            status=429
        )
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный формат данных."}, status=400)

    email = str(data.get("email") or "").strip().lower()
    password = str(data.get("password") or "")
    nickname = str(data.get("nickname") or "").strip()

    ok, code, err = await asyncio.to_thread(create_registration_code, email, password, nickname)
    if not ok:
        return web.json_response({"success": False, "error": err or "Не удалось начать регистрацию."}, status=400)

    # Send confirmation email
    mail_ok, mail_err = await asyncio.to_thread(send_otp_email, email, code, "register")
    if not mail_ok:
        logger.error(f"Failed to send registration confirmation to {email}: {mail_err}")
        return web.json_response({"success": False, "error": mail_err or "Ошибка отправки письма с кодом."}, status=500)

    return web.json_response({
        "success": True,
        "message": f"Код подтверждения регистрации отправлен на почту {email}."
    })

async def handle_auth_register_confirm(request):
    """Verifies confirmation code and finalizes user registration with password."""
    client_ip = get_client_ip(request)
    if not check_ip_rate_limit(AUTH_VERIFY_LIMITS, client_ip, max_requests=10, window_seconds=60):
        return web.json_response(
            {"success": False, "error": "⏳ Слишком много попыток ввода кода. Подождите минуту."},
            status=429
        )
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный формат данных."}, status=400)

    email = str(data.get("email") or "").strip().lower()
    code = str(data.get("code") or "").strip()

    if not email or not code:
        return web.json_response({"success": False, "error": "Укажите email и код подтверждения."}, status=400)

    result = await asyncio.to_thread(confirm_registration_and_login, email, code)
    status = 200 if result.get("success") else 400
    return web.json_response(result, status=status)

async def handle_auth_reset_request(request):
    """Generates password reset OTP code and sends it to user email."""
    client_ip = get_client_ip(request)
    if not check_ip_rate_limit(AUTH_CODE_LIMITS, client_ip, max_requests=5, window_seconds=60):
        return web.json_response(
            {"success": False, "error": "⏳ Слишком много запросов сброса пароля. Подождите минуту."},
            status=429
        )
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный формат данных."}, status=400)

    email = str(data.get("email") or "").strip().lower()
    ok, code, err = await asyncio.to_thread(request_password_reset, email)
    if not ok:
        return web.json_response({"success": False, "error": err or "Пользователь не найден."}, status=400)

    mail_ok, mail_err = await asyncio.to_thread(send_otp_email, email, code, "reset")
    if not mail_ok:
        logger.error(f"Failed to send reset code to {email}: {mail_err}")
        return web.json_response({"success": False, "error": mail_err or "Ошибка отправки письма."}, status=500)

    return web.json_response({
        "success": True,
        "message": f"Код для сброса пароля отправлен на {email}."
    })

async def handle_auth_reset_confirm(request):
    """Verifies reset code, sets new password, and logs user in."""
    client_ip = get_client_ip(request)
    if not check_ip_rate_limit(AUTH_VERIFY_LIMITS, client_ip, max_requests=10, window_seconds=60):
        return web.json_response(
            {"success": False, "error": "⏳ Слишком много попыток ввода кода. Подождите минуту."},
            status=429
        )
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный формат данных."}, status=400)

    email = str(data.get("email") or "").strip().lower()
    code = str(data.get("code") or "").strip()
    password = str(data.get("password") or "")

    result = await asyncio.to_thread(confirm_password_reset, email, code, password)
    status = 200 if result.get("success") else 400
    return web.json_response(result, status=status)

async def handle_auth_me(request):
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if "Bearer " in auth_header else ""
    user = await asyncio.to_thread(get_user_by_token, token) if token else None
    if not user:
        return web.json_response({"authenticated": False}, status=401)
    return web.json_response({"authenticated": True, "user": user})

async def handle_auth_logout(request):
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if "Bearer " in auth_header else ""
    if token:
        await asyncio.to_thread(logout_token, token)
    return web.json_response({"success": True})

async def handle_auth_send_code(request):
    """Generates a 6-digit OTP code and sends it via Mail.ru SMTP."""
    client_ip = get_client_ip(request)
    if not check_ip_rate_limit(AUTH_CODE_LIMITS, client_ip, max_requests=5, window_seconds=60):
        return web.json_response(
            {"success": False, "error": "⏳ Слишком много запросов кода с вашего IP. Пожалуйста, подождите минуту."},
            status=429
        )
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный формат данных."}, status=400)

    email = str(data.get("email") or "").strip().lower()
    if not email:
        return web.json_response({"success": False, "error": "Укажите адрес электронной почты."}, status=400)

    ok, code, err = await asyncio.to_thread(create_verification_code, email)
    if not ok:
        return web.json_response({"success": False, "error": err or "Не удалось создать код."}, status=400)

    # Send email in worker thread
    mail_ok, mail_err = await asyncio.to_thread(send_otp_email, email, code)
    if not mail_ok:
        logger.error(f"Failed to send OTP code to {email}: {mail_err}")
        return web.json_response({"success": False, "error": mail_err or "Ошибка отправки письма. Попробуйте снова."}, status=500)

    return web.json_response({
        "success": True,
        "message": f"Код подтверждения успешно отправлен на почту {email}."
    })

async def handle_auth_verify_code(request):
    """Verifies OTP code and authenticates user."""
    client_ip = get_client_ip(request)
    if not check_ip_rate_limit(AUTH_VERIFY_LIMITS, client_ip, max_requests=10, window_seconds=60):
        return web.json_response(
            {"success": False, "error": "⏳ Слишком много попыток ввода кода. Пожалуйста, подождите минуту."},
            status=429
        )
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный формат данных."}, status=400)

    email = str(data.get("email") or "").strip().lower()
    code = str(data.get("code") or "").strip()

    if not email or not code:
        return web.json_response({"success": False, "error": "Укажите email и код подтверждения."}, status=400)

    result = await asyncio.to_thread(verify_code_and_login, email, code)
    status = 200 if result.get("success") else 400
    return web.json_response(result, status=status)

async def handle_auth_update_nickname(request):
    """Updates active user display nickname."""
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if "Bearer " in auth_header else ""
    current_user = await asyncio.to_thread(get_user_by_token, token) if token else None

    if not current_user:
        return web.json_response({"success": False, "error": "Необходима авторизация."}, status=401)

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный формат данных."}, status=400)

    new_nickname = str(data.get("nickname") or "").strip()
    result = await asyncio.to_thread(update_user_nickname, current_user["id"], new_nickname)
    status = 200 if result.get("success") else 400
    return web.json_response(result, status=status)

async def handle_payment_create(request):
    """Creates a payment in YooKassa for user subscription."""
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if "Bearer " in auth_header else ""
    current_user = await asyncio.to_thread(get_user_by_token, token) if token else None

    if not current_user:
        return web.json_response({"success": False, "error": "Необходима авторизация."}, status=401)

    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        logger.error("YooKassa credentials are not configured in environment.")
        return web.json_response({"success": False, "error": "Платежный шлюз временно недоступен."}, status=503)

    user_email = current_user.get("username", "").strip()
    # Only include receipt if username is a valid email (required by YooKassa for fiscalization)
    import re as _re
    _is_email = bool(_re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', user_email))
    idempotence_key = str(uuid.uuid4())

    payload = {
        "amount": {
            "value": f"{SUBSCRIPTION_PRICE:.2f}",
            "currency": "RUB"
        },
        "capture": True,
        "confirmation": {
            "type": "redirect",
            "return_url": "https://skyrex.pro/?payment=success"
        },
        "description": f"Оплата премиум подписки Skyrex Computers ({SUBSCRIPTION_DAYS} дней)",
        "metadata": {
            "user_id": str(current_user["id"]),
            "email": user_email,
            "days": str(SUBSCRIPTION_DAYS)
        }
    }

    if _is_email:
        payload["receipt"] = {
            "customer": {"email": user_email},
            "items": [
                {
                    "description": f"Премиум доступ Skyrex ({SUBSCRIPTION_DAYS} дней)",
                    "quantity": "1.00",
                    "amount": {"value": f"{SUBSCRIPTION_PRICE:.2f}", "currency": "RUB"},
                    "vat_code": 1,
                    "payment_subject": "service",
                    "payment_mode": "full_prepayment"
                }
            ]
        }

    try:
        auth = aiohttp.BasicAuth(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
        headers = {
            "Idempotence-Key": idempotence_key,
            "Content-Type": "application/json"
        }
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post("https://api.yookassa.ru/v3/payments", json=payload, auth=auth, headers=headers) as resp:
                resp_data = await resp.json()
                if resp.status not in (200, 201):
                    logger.error(f"YooKassa error response: {resp_data}")
                    err_msg = resp_data.get("description") or "Ошибка создания платежа в ЮKassa."
                    return web.json_response({"success": False, "error": err_msg}, status=400)

        payment_id = resp_data.get("id")
        confirmation = resp_data.get("confirmation", {})
        confirmation_url = confirmation.get("confirmation_url")
        status = resp_data.get("status", "pending")

        if not confirmation_url or not payment_id:
            return web.json_response({"success": False, "error": "Не удалось получить ссылку на оплату."}, status=500)

        await asyncio.to_thread(
            create_payment_record,
            payment_id,
            current_user["id"],
            SUBSCRIPTION_PRICE,
            "RUB",
            status,
            confirmation_url,
            payload["description"]
        )

        return web.json_response({
            "success": True,
            "payment_id": payment_id,
            "confirmation_url": confirmation_url,
            "payment_url": confirmation_url
        })
    except Exception as e:
        logger.error(f"Error in handle_payment_create: {e}")
        return web.json_response({"success": False, "error": f"Ошибка соединения с платежным шлюзом: {str(e)}"}, status=500)

async def handle_payment_webhook(request):
    """Receives and processes notifications from YooKassa."""
    try:
        data = await request.json()
    except Exception:
        return web.Response(text="Bad Request", status=400)

    event_type = data.get("event")
    payment_obj = data.get("object", {})

    if event_type == "payment.succeeded":
        payment_id = payment_obj.get("id")
        metadata = payment_obj.get("metadata", {})
        user_id_str = metadata.get("user_id")
        days = int(metadata.get("days") or SUBSCRIPTION_DAYS)
        amount_info = payment_obj.get("amount", {})
        amount_val = amount_info.get("value", str(SUBSCRIPTION_PRICE))

        if payment_id and user_id_str:
            try:
                user_id = int(user_id_str)
                await asyncio.to_thread(update_payment_status, payment_id, "succeeded")
                user_profile = await asyncio.to_thread(activate_subscription, user_id, days)
                logger.info(f"Subscription activated for user {user_id} ({days} days) via YooKassa payment {payment_id}")
            except Exception as ex:
                logger.error(f"Error activating subscription from webhook: {ex}")

    elif event_type == "payment.canceled":
        payment_id = payment_obj.get("id")
        if payment_id:
            await asyncio.to_thread(update_payment_status, payment_id, "canceled")

    return web.json_response({"status": "ok"})

async def handle_payment_check(request):
    """Checks user subscription and recent payment status."""
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if "Bearer " in auth_header else ""
    current_user = await asyncio.to_thread(get_user_by_token, token) if token else None

    if not current_user:
        return web.json_response({"success": False, "error": "Необходима авторизация."}, status=401)

    return web.json_response({
        "success": True,
        "subscribed": bool(current_user.get("subscribed")),
        "subscriptionExpires": current_user.get("subscriptionExpires"),
        "role": current_user.get("role")
    })

async def handle_support_send(request):
    """Handles sending a support message (from client to admin or admin replying to client)."""
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if "Bearer " in auth_header else ""
    current_user = await asyncio.to_thread(get_user_by_token, token) if token else None

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный формат данных."}, status=400)

    raw_msg = str(data.get("message") or "").strip()
    if not raw_msg:
        return web.json_response({"success": False, "error": "Текст сообщения не может быть пустым."}, status=400)

    is_admin = current_user and current_user.get("role") == "admin"

    if is_admin:
        # Admin is replying to a specific customer thread
        target_email = str(data.get("email") or "").strip().lower()
        if not target_email or "@" not in target_email:
            return web.json_response({"success": False, "error": "Не указан корректный email получателя."}, status=400)

        res = await asyncio.to_thread(add_support_message, target_email, raw_msg, "admin", current_user["id"])
        await asyncio.to_thread(mark_support_messages_read, target_email, "admin")

        # Send email notification to customer via Mail.ru SMTP in worker thread
        asyncio.create_task(asyncio.to_thread(send_support_reply_email, target_email, raw_msg))
        return web.json_response({"success": True, "message": res.get("message")})
    else:
        # Client sending message to support
        user_email = (current_user.get("username") if current_user else str(data.get("email") or "")).strip().lower()
        if not user_email or "@" not in user_email:
            return web.json_response({"success": False, "error": "Пожалуйста, укажите ваш email для получения ответа."}, status=400)

        user_id = current_user["id"] if current_user else None
        res = await asyncio.to_thread(add_support_message, user_email, raw_msg, "user", user_id)
        return web.json_response({"success": True, "message": res.get("message")})

async def handle_support_messages(request):
    """Returns conversation history for client or admin."""
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if "Bearer " in auth_header else ""
    current_user = await asyncio.to_thread(get_user_by_token, token) if token else None

    is_admin = current_user and current_user.get("role") == "admin"
    query_email = request.query.get("email", "").strip().lower()

    if is_admin:
        email = query_email or (current_user["username"] if current_user else "")
    else:
        email = (current_user["username"] if current_user else query_email)

    if not email:
        return web.json_response({"messages": [], "email": ""})

    messages = await asyncio.to_thread(get_support_messages, email)
    if is_admin:
        await asyncio.to_thread(mark_support_messages_read, email, "admin")
    else:
        await asyncio.to_thread(mark_support_messages_read, email, "user")

    return web.json_response({"messages": messages, "email": email})

async def handle_support_dialogs(request):
    """Admin-only: returns all active client conversations with unread counters."""
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if "Bearer " in auth_header else ""
    current_user = await asyncio.to_thread(get_user_by_token, token) if token else None

    if not current_user or current_user.get("role") != "admin":
        return web.json_response({"error": "Доступ разрешен только администраторам."}, status=403)

    dialogs = await asyncio.to_thread(get_support_dialogs)
    return web.json_response({"dialogs": dialogs})

# ==========================================
# Web Admin Panel Endpoints (100% on-site)
# ==========================================

async def _check_admin(request):
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if "Bearer " in auth_header else ""
    current_user = await asyncio.to_thread(get_user_by_token, token) if token else None
    if not current_user or current_user.get("role") != "admin":
        return None
    return current_user

async def handle_admin_rules_list(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    rules = await asyncio.to_thread(get_ai_rules, False)
    return web.json_response({"success": True, "rules": rules})

async def handle_admin_rules_add(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный JSON."}, status=400)
    rule_text = str(data.get("rule_text") or "").strip()
    title = str(data.get("title") or "").strip()
    if not rule_text:
        return web.json_response({"success": False, "error": "Текст правила обязателен."}, status=400)
    rule_id = await asyncio.to_thread(add_ai_rule, rule_text, title, admin.get("username", "admin"))
    return web.json_response({"success": True, "rule_id": rule_id})

async def handle_admin_rules_delete(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный JSON."}, status=400)
    rule_id = int(data.get("rule_id") or 0)
    ok = await asyncio.to_thread(delete_ai_rule, rule_id)
    return web.json_response({"success": ok})

async def handle_admin_rules_reset(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    count = await asyncio.to_thread(reset_ai_rules)
    return web.json_response({"success": True, "deleted_count": count})

async def handle_admin_prompt_get(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    prompt = await asyncio.to_thread(get_prompt_template, "assistant_system")
    return web.json_response({"success": True, "prompt": prompt})

async def handle_admin_prompt_update(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный JSON."}, status=400)
    new_prompt = str(data.get("prompt") or "").strip()
    if not new_prompt:
        return web.json_response({"success": False, "error": "Текст промпта не может быть пустым."}, status=400)
    await asyncio.to_thread(update_prompt_template, "assistant_system", new_prompt)
    return web.json_response({"success": True})

async def handle_admin_prompt_reset(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    await asyncio.to_thread(reset_prompt_template, "assistant_system")
    prompt = await asyncio.to_thread(get_prompt_template, "assistant_system")
    return web.json_response({"success": True, "prompt": prompt})

def _infer_compatibility(comp_type: str, name: str) -> dict:
    """Infer physical compatibility tags (socket, ram_type) from component type and name."""
    u = (name or "").upper()
    if comp_type == "cpu":
        if any(k in u for k in ("7500", "7600", "7700", "7800", "7900", "7950", "8400", "8500", "8600", "8700", "9600", "9700", "9800", "9900", "9950", "AM5")):
            return {"socket": "AM5", "ram_types": ["DDR5"]}
        if any(k in u for k in ("12100", "12400", "12600", "12700", "12900", "13100", "13400", "13600", "13700", "13900", "14100", "14400", "14600", "14700", "14900", "LGA1700")):
            return {"socket": "LGA1700", "ram_types": ["DDR4", "DDR5"]}
        if any(k in u for k in ("10100", "10400", "10600", "10700", "10900", "11400", "11600", "11700", "11900", "LGA1200")):
            return {"socket": "LGA1200", "ram_types": ["DDR4"]}
        if any(k in u for k in ("3770", "3570", "2600K", "LGA1155")):
            return {"socket": "LGA1155", "ram_types": ["DDR3"]}
        if any(k in u for k in ("RYZEN", "2600", "3600", "5500", "5600", "5700", "5800", "5900", "AM4")):
            return {"socket": "AM4", "ram_types": ["DDR4"]}
        return {}
    if comp_type == "motherboard":
        ram_type = "DDR5" if "DDR5" in u else ("DDR3" if "DDR3" in u else "DDR4")
        if any(k in u for k in ("AM5", "B650", "A620", "X670", "B850", "X870")):
            return {"socket": "AM5", "ram_type": "DDR5"}
        if any(k in u for k in ("LGA1700", "H610", "B660", "B760", "Z690", "Z790")):
            return {"socket": "LGA1700", "ram_type": ram_type}
        if any(k in u for k in ("LGA1200", "H410", "B460", "H510", "B560", "Z490", "Z590")):
            return {"socket": "LGA1200", "ram_type": "DDR4"}
        if any(k in u for k in ("AM4", "A320", "B450", "A520", "B550", "X570")):
            return {"socket": "AM4", "ram_type": "DDR4"}
        return {"ram_type": ram_type}
    if comp_type == "ram":
        if "DDR5" in u:
            return {"ram_type": "DDR5"}
        if "DDR3" in u:
            return {"ram_type": "DDR3"}
        return {"ram_type": "DDR4"}
    return {}


async def handle_public_components(request):
    """Public endpoint returning median_prices components with compatibility metadata (no auth required)."""
    raw = await asyncio.to_thread(get_median_prices, 300)
    components = []
    for item in raw:
        ctype = (item.get("type") or "").strip().lower()
        name = item.get("componentname") or ""
        cond = (item.get("condition") or "used").strip().lower()
        compat = _infer_compatibility(ctype, name)
        components.append({
            "id": item.get("id"),
            "type": ctype,
            "name": name,
            "price": item.get("price") or 0,
            "condition": "new" if cond == "new" else "used",
            "condition_label": "Новое" if cond == "new" else "Б/У",
            **compat
        })
    return web.json_response({"success": True, "components": components})


async def handle_admin_components_list(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    components = await asyncio.to_thread(get_median_prices, 300)
    return web.json_response({"success": True, "components": components})

async def handle_admin_catalog_list(request):
    """Read-only view of the main products table for admin panel."""
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    category = request.rel_url.query.get("category", "")
    shop = request.rel_url.query.get("shop", "")
    limit = min(int(request.rel_url.query.get("limit", 300)), 1000)

    def _fetch():
        try:
            with get_connection() as conn:
                q = "SELECT id, name, category, price, shop, url FROM products WHERE 1=1"
                params = []
                if category:
                    q += " AND category = ?"
                    params.append(category)
                if shop:
                    q += " AND shop LIKE ?"
                    params.append(f"%{shop}%")
                q += " ORDER BY category, price ASC LIMIT ?"
                params.append(limit)
                rows = conn.execute(q, params).fetchall()
                result = []
                for r in rows:
                    result.append({
                        "id": str(r["id"]),
                        "name": r["name"] or "",
                        "category": r["category"] or "",
                        "price": float(r["price"]) if r["price"] is not None else 0,
                        "shop": r["shop"] or "",
                        "url": r["url"] or ""
                    })
                return result, None
        except Exception as ex:
            return [], str(ex)

    products, err = await asyncio.to_thread(_fetch)
    if err:
        logger.error(f"handle_admin_catalog_list error: {err}")
        return web.json_response({"success": False, "error": f"Ошибка базы данных: {err}"}, status=500)
    return web.json_response({"success": True, "products": products, "total": len(products)})

async def handle_admin_payments_list(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    payments = await asyncio.to_thread(get_admin_payments, 50)
    return web.json_response({"success": True, "payments": payments})

async def handle_admin_users_list(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    users = await asyncio.to_thread(get_admin_users, 50)
    return web.json_response({"success": True, "users": users})

async def handle_admin_subscription_activate(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный JSON."}, status=400)
    user_id = int(data.get("user_id") or 0)
    days = int(data.get("days") or 30)
    if not user_id:
        return web.json_response({"success": False, "error": "ID пользователя обязателен."}, status=400)
    user_profile = await asyncio.to_thread(activate_subscription, user_id, days)
    return web.json_response({"success": True, "user": user_profile})

async def handle_admin_stats(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    db_stats = await asyncio.to_thread(get_stats)
    payments = await asyncio.to_thread(get_admin_payments, 100)
    users = await asyncio.to_thread(get_admin_users, 500)
    dialogs = await asyncio.to_thread(get_support_dialogs)
    active_sub_count = sum(1 for u in users if u.get("subscribed"))
    total_rev = sum(int(p["amount"]) for p in payments if p.get("status") == "succeeded")
    return web.json_response({
        "success": True,
        "catalog_stats": db_stats,
        "users_count": len(users),
        "active_subscribers": active_sub_count,
        "dialogs_count": len(dialogs),
        "total_revenue": total_rev,
        "payments_count": len(payments)
    })

async def handle_admin_support_delete(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный JSON."}, status=400)
    email = str(data.get("email") or "").strip().lower()
    ok = await asyncio.to_thread(delete_support_dialog, email)
    return web.json_response({"success": ok})

async def handle_admin_user_delete(request):
    admin = await _check_admin(request)
    if not admin:
        return web.json_response({"success": False, "error": "Доступ запрещен."}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Некорректный JSON."}, status=400)
    user_id = int(data.get("user_id") or 0)
    if not user_id:
        return web.json_response({"success": False, "error": "user_id обязателен."}, status=400)
    # Prevent admin from deleting themselves
    if user_id == admin.get("id"):
        return web.json_response({"success": False, "error": "Нельзя удалить собственный аккаунт."}, status=400)
    ok = await asyncio.to_thread(delete_user_by_id, user_id)
    return web.json_response({"success": ok})

async def handle_chat(request):
    try:
        # Rate limit per IP address
        remote_ip = get_client_ip(request)
        if not check_ip_rate_limit(CHAT_RATE_LIMITS, remote_ip, max_requests=CHAT_MAX_REQUESTS_PER_MINUTE, window_seconds=60):
            return web.json_response(
                {"response": "⏳ Слишком много запросов. Пожалуйста, подождите минуту перед следующим сообщением."},
                status=429
            )

        # Check authorization token (mandatory for chat access)
        auth_header = request.headers.get("Authorization", "")
        token = auth_header.replace("Bearer ", "").strip() if "Bearer " in auth_header else ""
        current_user = await asyncio.to_thread(get_user_by_token, token) if token else None

        if not current_user:
            return web.json_response(
                {
                    "response": "🔒 Для общения с ИИ-консультантом необходимо войти или зарегистрироваться.",
                    "error": "unauthorized"
                },
                status=401
            )

        # Check subscription status (Option A: mandatory paid subscription, admin exempt)
        is_admin = current_user.get("role") == "admin"
        is_subscribed = bool(current_user.get("subscribed"))
        if not is_admin and not is_subscribed:
            return web.json_response(
                {
                    "response": f"🔒 Для общения с ИИ-консультантом и подбора ПК необходима активная подписка ({SUBSCRIPTION_PRICE} ₽ / 30 дней). Оформите подписку для продолжения.",
                    "error": "subscription_required",
                    "price": SUBSCRIPTION_PRICE
                },
                status=403
            )

        try:
            data = await request.json()
        except Exception:
            return web.json_response({"response": "Некорректный формат запроса (ожидался JSON)."}, status=400)

        message = data.get("message", "")
        if not isinstance(message, str) or not message.strip():
            return web.json_response({"response": "Сообщение не может быть пустым."})

        message = message.strip()
        if len(message) > 4000:
            return web.json_response({"response": "Сообщение слишком длинное (максимум 4000 символов)."}, status=400)

        history_raw = data.get("history", [])
        if not isinstance(history_raw, list):
            history_raw = []
        history = []
        for h in history_raw[-15:]:
            if isinstance(h, dict) and "text" in h and "sender" in h:
                h_text = str(h.get("text", ""))[:4000]
                history.append({"sender": str(h.get("sender", "user")), "text": h_text})

        wants_stream = bool(data.get("stream", False))
        wants_stream = bool(data.get("stream", False))
        
        if not message:
            return web.json_response({"response": "Сообщение не может быть пустым."})

        user_budget = extract_budget(message)
        if not user_budget and history:
            for msg in reversed(history):
                if msg.get("sender") == "user":
                    b = extract_budget(msg.get("text", ""))
                    if b:
                        user_budget = b
                        break

        if wants_stream:
            response = web.StreamResponse(
                status=200,
                reason='OK',
                headers={
                    'Content-Type': 'text/event-stream; charset=utf-8',
                    'Cache-Control': 'no-cache',
                    'Connection': 'keep-alive',
                    'Access-Control-Allow-Origin': '*',
                }
            )
            await response.prepare(request)
            try:
                is_build_with_budget = bool(
                    user_budget
                    and is_pc_build_request(message, history)
                    and check_used_decision(message, history) is not None
                )
                if is_build_with_budget:
                    # Variant A: Two-stage buffered build generation & budget verification
                    raw_stage1 = await call_llm(message, history)
                    final_raw = raw_stage1
                    if raw_stage1 and not raw_stage1.startswith("⚠️"):
                        cnt, exact_sum = extract_build_sum(raw_stage1)
                        if cnt >= 4 and exact_sum > user_budget:
                            # Check if budget is realistically achievable based on dynamic market mins
                            used_dec = check_used_decision(message, history)
                            ssd_cap = extract_ssd_capacity(message, history)
                            try:
                                with get_connection() as _mconn:
                                    _mins = get_cached_market_mins(_mconn, used_dec, ssd_cap)
                                    _total_min = sum(_mins.values())
                            except Exception:
                                _total_min = 0

                            if user_budget >= _total_min:
                                logger.info(
                                    f"Two-stage build rebalance: Stage 1 sum {exact_sum:,} > budget {user_budget:,}. "
                                    f"Requesting LLM Stage 2 rebalance..."
                                )
                                retry_history = list(history) + [
                                    {"sender": "user", "text": message},
                                    {"sender": "bot", "text": raw_stage1}
                                ]
                                retry_msg = (
                                    f"Твоя предложенная сборка суммарно стоит {exact_sum:,} руб., что превышает бюджет клиента "
                                    f"({user_budget:,} руб.) на {exact_sum - user_budget:,} руб. "
                                    f"Пересобери конфигурацию заново из каталога так, чтобы сохранить максимальный игровой баланс "
                                    f"(используй только разрешенные новые БП из ОнлайнТрейд/WB, не Б/У БП с Авито, и корпус XASTRA), "
                                    f"строго уложиться в {user_budget:,} руб. (сумма <= {user_budget:,} руб.), "
                                    f"и полностью обнови 'Примечание эксперта' под новую сборку. Сразу выведи итоговый вариант."
                                )
                                raw_stage2 = await call_llm(retry_msg, retry_history)
                                if raw_stage2 and not raw_stage2.startswith("⚠️"):
                                    final_raw = raw_stage2

                    used_dec_for_links = check_used_decision(message, history)
                    final_text = clean_marketplace_links(final_raw, budget=user_budget, used_decision=used_dec_for_links)
                    payload = json.dumps({"final": final_text}, ensure_ascii=False)
                    await response.write(f"data: {payload}\n\n".encode('utf-8'))
                else:
                    full_stream_chunks = []
                    async for chunk in stream_llm(message, history):
                        full_stream_chunks.append(chunk)
                        payload = json.dumps({"chunk": chunk}, ensure_ascii=False)
                        await response.write(f"data: {payload}\n\n".encode('utf-8'))

                    accumulated = "".join(full_stream_chunks)
                    if accumulated and not accumulated.startswith("⚠️"):
                        used_dec_for_links = check_used_decision(message, history)
                        final_text = clean_marketplace_links(accumulated, budget=user_budget, used_decision=used_dec_for_links)
                        if final_text and final_text != accumulated:
                            payload = json.dumps({"final": final_text}, ensure_ascii=False)
                            await response.write(f"data: {payload}\n\n".encode('utf-8'))

                await response.write(b"data: [DONE]\n\n")
            except Exception as se:
                logger.error(f"Error during streaming: {se}")
                payload = json.dumps({"error": str(se)}, ensure_ascii=False)
                await response.write(f"data: {payload}\n\n".encode('utf-8'))
            await response.write_eof()
            return response
            
        ai_response = await call_llm(message, history)
        return web.json_response({"response": ai_response})
    except Exception as e:
        logger.error(f"Error handling chat request: {e}")
        err_msg = f"⚠️ Внутренняя ошибка сервера: {str(e)}" if DEBUG else "⚠️ Произошла ошибка при обработке запроса. Пожалуйста, попробуйте снова позже."
        return web.json_response({"response": err_msg}, status=500)

async def handle_index(request):
    resp = web.FileResponse(os.path.join(PROJECT_ROOT, 'index.html'))
    resp.headers["Cache-Control"] = "no-cache"
    return resp

async def handle_safe_static(request):
    """Serves strictly whitelisted client-side scripts and stylesheets with high-performance caching headers."""
    filename = request.match_info.get('filename')
    allowed_files = {
        'style.css': 'style.css',
        'app.js': 'app.js',
        'auth.js': 'auth.js',
        'chat_bot.js': 'chat_bot.js',
        'rig_visualizer.js': 'rig_visualizer.js',
        'favicon.svg': 'favicon.svg',
        'favicon.ico': 'favicon.ico',
        'favicon-96x96.png': 'favicon-96x96.png',
        'apple-touch-icon.png': 'apple-touch-icon.png',
        'robots.txt': 'robots.txt',
        'sitemap.xml': 'sitemap.xml'
    }
    if filename not in allowed_files:
        return web.Response(text="404 Not Found", status=404)
    file_path = os.path.join(PROJECT_ROOT, allowed_files[filename])
    resp = web.FileResponse(file_path)
    resp.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
    return resp

# 5. Initialize application
async def init_app():
    app = web.Application(middlewares=[security_middleware], client_max_size=1024 * 512)
    
    # API endpoints
    app.router.add_post('/api/chat', handle_chat)
    app.router.add_get('/api/search_price', handle_search_price)
    app.router.add_get('/api/public/components', handle_public_components)
    
    # Real Authentication API (Password Login, Registration with Email OTP, Password Reset)
    app.router.add_post('/api/auth/login', handle_auth_login)
    app.router.add_post('/api/auth/register-request', handle_auth_register_request)
    app.router.add_post('/api/auth/register-confirm', handle_auth_register_confirm)
    app.router.add_post('/api/auth/reset-request', handle_auth_reset_request)
    app.router.add_post('/api/auth/reset-confirm', handle_auth_reset_confirm)
    app.router.add_post('/api/auth/send-code', handle_auth_send_code)
    app.router.add_post('/api/auth/verify-code', handle_auth_verify_code)
    app.router.add_post('/api/auth/nickname', handle_auth_update_nickname)
    app.router.add_post('/api/auth/register', handle_auth_register)
    app.router.add_get('/api/auth/me', handle_auth_me)
    app.router.add_post('/api/auth/logout', handle_auth_logout)

    # YooKassa Payment API
    app.router.add_post('/api/payments/create', handle_payment_create)
    app.router.add_post('/api/payments/webhook', handle_payment_webhook)
    app.router.add_get('/api/payments/check', handle_payment_check)

    # Customer Support & Helpdesk API
    app.router.add_post('/api/support/send', handle_support_send)
    app.router.add_get('/api/support/messages', handle_support_messages)
    app.router.add_get('/api/support/dialogs', handle_support_dialogs)

    # Full Web Admin Panel API (100% On-Site Administration)
    app.router.add_get('/api/admin/rules', handle_admin_rules_list)
    app.router.add_post('/api/admin/rules/add', handle_admin_rules_add)
    app.router.add_post('/api/admin/rules/delete', handle_admin_rules_delete)
    app.router.add_post('/api/admin/rules/reset', handle_admin_rules_reset)
    app.router.add_get('/api/admin/prompt', handle_admin_prompt_get)
    app.router.add_post('/api/admin/prompt/update', handle_admin_prompt_update)
    app.router.add_post('/api/admin/prompt/reset', handle_admin_prompt_reset)
    app.router.add_get('/api/admin/components', handle_admin_components_list)
    app.router.add_get('/api/admin/catalog', handle_admin_catalog_list)
    app.router.add_get('/api/admin/products', handle_admin_catalog_list)
    app.router.add_get('/api/admin/payments', handle_admin_payments_list)
    app.router.add_get('/api/admin/users', handle_admin_users_list)
    app.router.add_post('/api/admin/subscriptions/activate', handle_admin_subscription_activate)
    app.router.add_get('/api/admin/stats', handle_admin_stats)
    app.router.add_post('/api/admin/support/delete', handle_admin_support_delete)
    app.router.add_post('/api/admin/users/delete', handle_admin_user_delete)
    
    # Public API for median prices & rules (non-blocking)
    async def handle_median_prices(request):
        from db.database import get_median_prices
        components = await asyncio.to_thread(get_median_prices, 300)
        return web.json_response({"components": components})

    async def handle_ai_rules(request):
        from db.database import get_ai_rules
        rules = await asyncio.to_thread(get_ai_rules, True)
        return web.json_response({"rules": rules})

    app.router.add_get('/api/median-prices', handle_median_prices)
    app.router.add_get('/api/expert-components', handle_median_prices)
    app.router.add_get('/api/ai-rules', handle_ai_rules)

    # HTML pages
    app.router.add_get('/', handle_index)
    app.router.add_get('/index.html', handle_index)
    
    # Explicitly whitelisted assets ONLY (Never expose project root!)
    app.router.add_get(r'/{filename:(?:style\.css|app\.js|auth\.js|chat_bot\.js|rig_visualizer\.js|favicon\.svg|favicon\.ico|favicon-96x96\.png|apple-touch-icon\.png|robots\.txt|sitemap\.xml)}', handle_safe_static)
    assets_dir = os.path.join(PROJECT_ROOT, 'assets')
    if os.path.exists(assets_dir):
        app.router.add_static('/assets/', path=assets_dir)

    # Cleanup shared HTTP client session on server shutdown
    async def cleanup_shared_session(app_instance):
        global _SHARED_CLIENT_SESSION
        if _SHARED_CLIENT_SESSION and not _SHARED_CLIENT_SESSION.closed:
            await _SHARED_CLIENT_SESSION.close()
            _SHARED_CLIENT_SESSION = None
            logger.info("Shared LLM client session closed cleanly.")

    app.on_cleanup.append(cleanup_shared_session)

    # Background Telegram Admin Bot (disabled in favor of on-site web admin panel)
    run_tg = os.getenv("RUN_TG_BOT_IN_SERVER", "false").lower() in ("true", "1", "yes")
    tg_token = os.getenv("TG_BOT_TOKEN", "").strip()
    if tg_token and run_tg:
        tg_bot = TelegramAdminBot(token=tg_token)
        async def start_tg(app_instance):
            app_instance['tg_bot_task'] = asyncio.create_task(tg_bot.start())
            logger.info("Telegram Admin Bot launched in background.")

        async def stop_tg(app_instance):
            await tg_bot.stop()
            if 'tg_bot_task' in app_instance:
                app_instance['tg_bot_task'].cancel()
                try:
                    await app_instance['tg_bot_task']
                except asyncio.CancelledError:
                    pass
            logger.info("Telegram Admin Bot stopped cleanly.")

        app.on_startup.append(start_tg)
        app.on_cleanup.append(stop_tg)
        
    return app

def app_factory():
    """Universal factory entrypoint for Gunicorn or WSGI/ASGI runners."""
    return asyncio.run(init_app())

if __name__ == '__main__':
    port = int(os.getenv("PORT", 5000))
    host = os.getenv("HOST", "0.0.0.0")
    logger.info(f"Starting Skyrex AI Server on http://{host}:{port} (Local: http://localhost:{port})...")
    web.run_app(init_app(), host=host, port=port)
