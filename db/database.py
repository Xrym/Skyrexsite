import sqlite3
import os
import re
import json
import time
import logging
from typing import List, Dict, Any, Optional

logger = logging.getLogger("skyrex_db")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(PROJECT_ROOT, "catalog.db")

_DB_INITIALIZED = False
_EXPERT_TABLES_INITIALIZED = False

# High-concurrency in-memory caches (cleared automatically on writes or TTL expiry)
_MEDIAN_PRICES_CACHE: Dict[str, Any] = {"data": None, "ts": 0.0}
_AI_RULES_CACHE: Dict[bool, Dict[str, Any]] = {}
_PROMPT_TEMPLATE_CACHE: Dict[str, str] = {}

def invalidate_db_cache():
    """Clears in-memory caches for median prices, AI rules, and prompt templates."""
    global _MEDIAN_PRICES_CACHE, _AI_RULES_CACHE, _PROMPT_TEMPLATE_CACHE
    _MEDIAN_PRICES_CACHE = {"data": None, "ts": 0.0}
    _AI_RULES_CACHE.clear()
    _PROMPT_TEMPLATE_CACHE.clear()

def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")  # High concurrency
    conn.execute("PRAGMA busy_timeout = 20000;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    return conn

def init_db(force: bool = False):
    """Initializes tables and FTS5 full-text search indexes."""
    global _DB_INITIALIZED
    if _DB_INITIALIZED and not force:
        return
    with get_connection() as conn:
        cursor = conn.cursor()
        
        # 1. Main products table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id TEXT PRIMARY KEY,
                shop TEXT NOT NULL,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                price INTEGER NOT NULL,
                old_price INTEGER,
                available BOOLEAN NOT NULL DEFAULT 1,
                url TEXT NOT NULL,
                city_id TEXT NOT NULL DEFAULT 'moscow',
                warranty TEXT,
                mark INTEGER,
                comment TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        
        # 2. Indexes for fast category/price/shop filtering
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_products_category ON products(category);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_products_price ON products(price);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_products_shop ON products(shop);")
        
        # 3. FTS5 Virtual Table for sub-millisecond keyword/fuzzy search
        cursor.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS products_fts USING fts5(
                id UNINDEXED,
                name,
                category,
                shop,
                tokenize='unicode61 remove_diacritics 2'
            );
        """)
        
        # 4. Automatic purge of misclassified junk (sound cards, GPUs in cooler category)
        cursor.execute("""
            DELETE FROM products_fts WHERE id IN (
                SELECT id FROM products 
                WHERE url LIKE '%zvukovye_karty%' 
                   OR name LIKE '%звуков%' 
                   OR name LIKE '%audio usb%' 
                   OR (category = 'cooler' AND (url LIKE '%videokarty%' OR name LIKE '%geforce%' OR name LIKE '%radeon%' OR name LIKE '%rtx%' OR name LIKE '%gtx%'))
            );
        """)
        cursor.execute("""
            DELETE FROM products 
            WHERE url LIKE '%zvukovye_karty%' 
               OR name LIKE '%звуков%' 
               OR name LIKE '%audio usb%' 
               OR (category = 'cooler' AND (url LIKE '%videokarty%' OR name LIKE '%geforce%' OR name LIKE '%radeon%' OR name LIKE '%rtx%' OR name LIKE '%gtx%'));
        """)

        # 5. Automatic purge of CPU bundles / combos (CPU + motherboard / cooler / whole PC)
        cpu_bundle_filter = """
            category = 'cpu' AND (
                name LIKE '%комплект%' OR name LIKE '%komplekt%' OR name LIKE '%komlpekt%' OR name LIKE '%combo%' OR name LIKE '%bundle%'
                OR name LIKE '%материн%' OR name LIKE '%плата%' OR name LIKE '%plata%' OR name LIKE '%motherboard%' OR name LIKE '%мать%'
                OR name LIKE '%b450%' OR name LIKE '%b550%' OR name LIKE '%b650%' OR name LIKE '%b760%' OR name LIKE '%b850%' OR name LIKE '%b840%' 
                OR name LIKE '%h610%' OR name LIKE '%h510%' OR name LIKE '%h410%' OR name LIKE '%a520%' OR name LIKE '%a620%' OR name LIKE '%z790%' OR name LIKE '%z690%' OR name LIKE '%x570%' OR name LIKE '%x670%' OR name LIKE '%x870%'
                OR name LIKE '%с кулером%' OR name LIKE '%s kulerom%' OR name LIKE '%с охлажд%' OR name LIKE '%snowman%' OR name LIKE '%vodyanka%' OR name LIKE '%водянка%' OR name LIKE '%bashnya%' OR name LIKE '%башня%'
                OR name LIKE '%сборк%' OR name LIKE '%sbork%' OR name LIKE '%готовые сборки%' OR name LIKE '%игровой пк%' OR name LIKE '%igrovoy pk%'
                OR name LIKE '%+%' OR name LIKE '%32gb%' OR name LIKE '%16gb%' OR name LIKE '%ddr5%' OR name LIKE '%ddr4%'
            )
        """
        cursor.execute(f"DELETE FROM products_fts WHERE id IN (SELECT id FROM products WHERE {cpu_bundle_filter});")
        cursor.execute(f"DELETE FROM products WHERE {cpu_bundle_filter};")

        # 6. Automatic purge of unapproved PSUs (keep only Powercase PW, GamerStorm PF >=600W, 1STPLAYER NGDP <=1000W)
        #    and strictly disallow used/Avito items for new-only categories (psu, cooler, case)
        psu_junk_filter = """
            category = 'psu' AND NOT (
                (name LIKE '%Powercase%' AND (name LIKE '%PW500%' OR name LIKE '%PW600%' OR name LIKE '%PW700%' OR name LIKE '%PW 500%' OR name LIKE '%PW 600%' OR name LIKE '%PW 700%' OR name LIKE '%PW-500%' OR name LIKE '%PW-600%' OR name LIKE '%PW-700%'))
                OR ((name LIKE '%GAMERSTORM%' OR name LIKE '%Deepcool%' OR name LIKE '%DeepCool%') AND (name LIKE '%PF600%' OR name LIKE '%PF650%' OR name LIKE '%PF700%' OR name LIKE '%PF750%' OR name LIKE '%PF800%' OR name LIKE '%PF850%' OR name LIKE '%PF 600%' OR name LIKE '%PF 650%' OR name LIKE '%PF 700%' OR name LIKE '%PF 750%' OR name LIKE '%PF 800%' OR name LIKE '%PF 850%'))
                OR (name LIKE '%1STPLAYER%' AND name LIKE '%NGDP%' AND name NOT LIKE '%1200%')
            )
        """
        cursor.execute(f"DELETE FROM products_fts WHERE id IN (SELECT id FROM products WHERE {psu_junk_filter});")
        cursor.execute(f"DELETE FROM products WHERE {psu_junk_filter};")

        new_only_avito_filter = """
            category IN ('psu', 'cooler', 'case') AND (shop LIKE '%Авито%' OR url LIKE '%avito%')
        """
        cursor.execute(f"DELETE FROM products_fts WHERE id IN (SELECT id FROM products WHERE {new_only_avito_filter});")
        cursor.execute(f"DELETE FROM products WHERE {new_only_avito_filter};")

        # 7. Automatic purge of stale products not updated for > 15 days
        cursor.execute("""
            DELETE FROM products_fts WHERE id IN (
                SELECT id FROM products WHERE updated_at < datetime('now', '-15 days')
            );
        """)
        cursor.execute("DELETE FROM products WHERE updated_at < datetime('now', '-15 days');")

        conn.commit()
    logger.info(f"Database initialized at {DB_PATH}")

def cleanup_stale_products(max_age_days: int = 15) -> int:
    """
    Removes products that have not been re-scraped or updated within max_age_days (default: 15).
    Keeps FTS5 full-text index in sync. If a product is re-scraped, its updated_at is bumped
    and the 15-day countdown restarts.
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT count(*) FROM products WHERE updated_at < datetime('now', ?)",
            (f"-{max_age_days} days",)
        )
        count = cursor.fetchone()[0]
        if count > 0:
            cursor.execute(
                "DELETE FROM products_fts WHERE id IN (SELECT id FROM products WHERE updated_at < datetime('now', ?))",
                (f"-{max_age_days} days",)
            )
            cursor.execute(
                "DELETE FROM products WHERE updated_at < datetime('now', ?)",
                (f"-{max_age_days} days",)
            )
            conn.commit()
            logger.info(f"Purged {count} stale products not updated in {max_age_days} days.")
        return count

def upsert_products(products: List[Dict[str, Any]]):
    """Inserts or updates a batch of products and keeps FTS5 index in sync."""
    if not products:
        return
        
    with get_connection() as conn:
        cursor = conn.cursor()
        for p in products:
            cat = p.get("category", "other").lower()
            name_l = p.get("name", "").lower()
            url_l = p.get("url", "").lower()

            # Strict guard against sound cards and non-coolers
            if cat == "cooler":
                if any(bad in name_l for bad in ["звуков", "звук", "audio usb"]) or "zvukovye_karty" in url_l:
                    continue
                if "videokarty" in url_l or any(bad in name_l for bad in ["geforce", "radeon", "rtx", "gtx"]):
                    continue

            # Strict guard against CPU combos/bundles (motherboards, coolers, whole PC builds)
            if cat == "cpu":
                cpu_bad = [
                    "комплект", "komplekt", "komlpekt", "combo", "bundle",
                    "материн", "плата", "plata", "motherboard", "мать",
                    "b450", "b550", "b650", "b760", "b850", "b840", "h610", "h510", "h410", "a520", "a620", "z790", "z690", "x570", "x670", "x870",
                    "с кулером", "s kulerom", "с охлажд", "snowman", "vodyanka", "водянка", "bashnya", "башня",
                    "сборк", "sbork", "готовые сборки", "игровой пк", "igrovoy pk",
                    "+", "32gb", "16gb", "ddr5", "ddr4"
                ]
                if any(bad in name_l for bad in cpu_bad):
                    continue

            # Strict guard against used/Avito items for new-only categories (psu, cooler, case)
            if cat in ("psu", "cooler", "case") and ("авито" in p.get("shop", "").lower() or "avito" in url_l):
                continue

            # Strict guard for PSUs: only Powercase PW, GamerStorm PF (>=600W), 1STPLAYER NGDP (<=1000W)
            if cat == "psu":
                is_pw = "powercase" in name_l and bool(re.search(r'\bpw[- ]?\d{3}', name_l))
                is_pf = ("gamerstorm" in name_l or "deepcool" in name_l) and bool(re.search(r'\bpf[- ]?(?:600|650|700|750|800|850)', name_l))
                is_ngdp = "1stplayer" in name_l and "ngdp" in name_l and "1200" not in name_l
                if not (is_pw or is_pf or is_ngdp):
                    continue

            p_data = {
                "id": p["id"],
                "shop": p.get("shop", "DNS"),
                "name": p["name"],
                "category": p.get("category", "other"),
                "price": int(p["price"]),
                "old_price": int(p["old_price"]) if p.get("old_price") else None,
                "available": 1 if p.get("available", True) else 0,
                "url": p.get("url", ""),
                "city_id": p.get("city_id", "moscow"),
                "warranty": p.get("warranty", "36 мес."),
                "mark": p.get("mark"),
                "comment": p.get("comment", ""),
                "rating": p.get("rating"),
                "feedback_count": p.get("feedback_count") if p.get("feedback_count") is not None else p.get("feedbacks")
            }
            
            cursor.execute("""
                INSERT INTO products (
                    id, shop, name, category, price, old_price, available, url, city_id, warranty, mark, comment, rating, feedback_count, updated_at
                ) VALUES (
                    :id, :shop, :name, :category, :price, :old_price, :available, :url, :city_id, :warranty, :mark, :comment, :rating, :feedback_count, CURRENT_TIMESTAMP
                )
                ON CONFLICT(id) DO UPDATE SET
                    price = excluded.price,
                    old_price = excluded.old_price,
                    available = excluded.available,
                    url = excluded.url,
                    warranty = excluded.warranty,
                    mark = excluded.mark,
                    comment = excluded.comment,
                    rating = excluded.rating,
                    feedback_count = excluded.feedback_count,
                    updated_at = CURRENT_TIMESTAMP;
            """, p_data)
            
            # Keep FTS5 in sync: delete old entry if present, insert new
            cursor.execute("DELETE FROM products_fts WHERE id = ?", (p_data["id"],))
            cursor.execute("""
                INSERT INTO products_fts (id, name, category, shop)
                VALUES (?, ?, ?, ?)
            """, (p_data["id"], p_data["name"], p_data["category"], p_data["shop"]))
            
        conn.commit()
    cleanup_stale_products(max_age_days=15)
    _DB_INITIALIZED = True

def cleanup_static_dns():
    """Removes previously seeded static DNS catalog items (43 components)."""
    with get_connection() as conn:
        conn.execute("DELETE FROM products WHERE id LIKE 'dns_%';")
        conn.execute("DELETE FROM products_fts WHERE id LIKE 'dns_%';")
        conn.commit()
    logger.info("Removed static DNS components from database.")

def seed_from_bot_db():
    """Initializes the product catalog and AI configuration tables."""
    init_db()
    cleanup_static_dns()
    init_expert_tables()

def init_expert_tables(force: bool = False):
    """Initializes expert components, AI rules, and prompt templates."""
    global _EXPERT_TABLES_INITIALIZED
    if _EXPERT_TABLES_INITIALIZED and not force:
        return
    with get_connection() as conn:
        cursor = conn.cursor()

        # Migrate legacy expert_components table -> median_prices
        tables = {r[0] for r in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "expert_components" in tables and "median_prices" not in tables:
            cursor.execute("ALTER TABLE expert_components RENAME TO median_prices;")
            logger.info("Migrated table: expert_components -> median_prices")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS median_prices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL,
                componentname TEXT NOT NULL,
                mark INTEGER DEFAULT 8,
                price INTEGER NOT NULL,
                condition TEXT NOT NULL DEFAULT 'used',
                comment TEXT,
                analogue TEXT,
                created_by TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cols = [r[1].lower() for r in cursor.execute("PRAGMA table_info(median_prices)").fetchall()]
        if "condition" not in cols:
            cursor.execute("ALTER TABLE median_prices ADD COLUMN condition TEXT NOT NULL DEFAULT 'used';")
            logger.info("Migrated median_prices: added condition column ('used'/'new').")
        if "minprice" in cols:
            try:
                cursor.execute("ALTER TABLE median_prices DROP COLUMN minprice;")
            except Exception as e:
                logger.warning(f"Could not drop minprice column: {e}")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_median_type ON median_prices(type);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_median_price ON median_prices(price);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_median_condition ON median_prices(condition);")

        # AI learning rules / prompt directives
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ai_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                rule_text TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_by TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS prompt_templates (
                name TEXT PRIMARY KEY,
                prompt_text TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        from db.prompt_defaults import DEFAULT_PROMPTS, DEFAULT_AI_RULES

        for prompt_name, prompt_text in DEFAULT_PROMPTS.items():
            cursor.execute(
                """
                INSERT OR IGNORE INTO prompt_templates (name, prompt_text)
                VALUES (?, ?)
                """,
                (prompt_name, prompt_text),
            )

        rules_count = cursor.execute("SELECT COUNT(*) FROM ai_rules").fetchone()[0]
        if rules_count == 0:
            for rule in DEFAULT_AI_RULES:
                cursor.execute(
                    """
                    INSERT INTO ai_rules (title, rule_text, is_active, created_by)
                    VALUES (?, ?, ?, ?)
                    """,
                    (rule["title"], rule["rule_text"], 1, "system"),
                )

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS app_migrations (
                name TEXT PRIMARY KEY,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        cleanup_migration = "clear_legacy_used_components"
        migration_applied = cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (cleanup_migration,),
        ).fetchone()
        if not migration_applied:
            cursor.execute("DELETE FROM median_prices")
            prompt_row = cursor.execute(
                "SELECT prompt_text FROM prompt_templates WHERE name = 'assistant_system'"
            ).fetchone()
            if prompt_row:
                old_rule = next(
                    (
                        line for line in prompt_row["prompt_text"].splitlines()
                        if line.startswith("6. ТОЛЬКО НОВЫЕ КОМПЛЕКТУЮЩИЕ:")
                    ),
                    None,
                )
                if old_rule:
                    restored_rule = next(
                        line for line in DEFAULT_PROMPTS["assistant_system"].splitlines()
                        if line.startswith("6. ВТОРИЧНЫЙ РЫНОК / SKYREX:")
                    )
                    prompt_text = prompt_row["prompt_text"].replace(old_rule, restored_rule)
                    cursor.execute(
                        """
                        UPDATE prompt_templates
                        SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE name = 'assistant_system'
                        """,
                        (prompt_text,),
                    )
            parser_row = cursor.execute(
                "SELECT prompt_text FROM prompt_templates WHERE name = 'telegram_parser'"
            ).fetchone()
            if parser_row and "только правила поведения ИИ-консультанта" in parser_row["prompt_text"]:
                cursor.execute(
                    """
                    UPDATE prompt_templates
                    SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE name = 'telegram_parser'
                    """,
                    (DEFAULT_PROMPTS["telegram_parser"],),
                )
            cursor.execute(
                "INSERT INTO app_migrations (name) VALUES (?)",
                (cleanup_migration,),
            )
            logger.info("Cleared legacy used components; manual component entry remains enabled.")

        parser_example_migration = "fix_legacy_telegram_parser_example"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (parser_example_migration,),
        ).fetchone():
            parser_row = cursor.execute(
                "SELECT prompt_text FROM prompt_templates WHERE name = 'telegram_parser'"
            ).fetchone()
            if parser_row:
                parser_text = parser_row["prompt_text"]
                parser_text = parser_text.replace(
                    '"intent": "add_component" | "add_rule" | "clarify_needed",',
                    '"intent": "add_component",',
                )
                parser_text = parser_text.replace(
                    '"category": "gpu" | "cpu" | "motherboard" | "ram" | "ssd" | "psu" | "case" | "cooler" | "other",',
                    '"category": "gpu",',
                )
                if parser_text != parser_row["prompt_text"]:
                    cursor.execute(
                        """
                        UPDATE prompt_templates
                        SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE name = 'telegram_parser'
                        """,
                        (parser_text,),
                    )

            cursor.execute(
                "INSERT INTO app_migrations (name) VALUES (?)",
                (parser_example_migration,),
            )

        prompt_migration_v2 = "remove_stale_wildberries_prompt_rule_v2"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (prompt_migration_v2,),
        ).fetchone():
            prompt_row = cursor.execute(
                "SELECT prompt_text FROM prompt_templates WHERE name = 'assistant_system'"
            ).fetchone()
            if prompt_row:
                prompt_lines = prompt_row["prompt_text"].splitlines(keepends=True)
                filtered_lines = [
                    line for line in prompt_lines
                    if "Wildberries чуть дешевле." not in line
                ]
                if len(filtered_lines) != len(prompt_lines):
                    cursor.execute(
                        """
                        UPDATE prompt_templates
                        SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE name = 'assistant_system'
                        """,
                        ("".join(filtered_lines),),
                    )
            cursor.execute("INSERT INTO app_migrations (name) VALUES (?)", (prompt_migration_v2,))

        parser_migration = "fix_telegram_parser_prompt_v1"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (parser_migration,),
        ).fetchone():
            parser_row = cursor.execute(
                "SELECT prompt_text FROM prompt_templates WHERE name = 'telegram_parser'"
            ).fetchone()
            if parser_row and "Допустимые значения" not in parser_row["prompt_text"]:
                parser_lines = parser_row["prompt_text"].splitlines(keepends=True)
                insert_at = next(
                    (
                        index for index, line in enumerate(parser_lines)
                        if line.startswith("ПРАВИЛА КЛАССИФИКАЦИИ:")
                    ),
                    None,
                )
                if insert_at is not None:
                    allowed_values = (
                        'Допустимые значения intent: "add_component", "add_rule", "clarify_needed".\n'
                        'Допустимые значения component.category: "gpu", "cpu", "motherboard", "ram", '
                        '"ssd", "psu", "case", "cooler", "other".\n\n'
                    )
                    parser_lines.insert(insert_at, allowed_values)
                    cursor.execute(
                        """
                        UPDATE prompt_templates
                        SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE name = 'telegram_parser'
                        """,
                        ("".join(parser_lines),),
                    )
            cursor.execute("INSERT INTO app_migrations (name) VALUES (?)", (parser_migration,))

        avito_prompt_migration = "update_assistant_system_avito_search_rules_v1"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (avito_prompt_migration,),
        ).fetchone():
            cursor.execute(
                """
                UPDATE prompt_templates
                SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                WHERE name = 'assistant_system'
                """,
                (DEFAULT_PROMPTS["assistant_system"],),
            )
            cursor.execute(
                "INSERT INTO app_migrations (name) VALUES (?)",
                (avito_prompt_migration,),
            )
            logger.info("Migrated assistant_system prompt template with Avito search rules.")

        opinion_prompt_migration = "update_assistant_system_opinion_priority_v1"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (opinion_prompt_migration,),
        ).fetchone():
            cursor.execute(
                """
                UPDATE prompt_templates
                SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                WHERE name = 'assistant_system'
                """,
                (DEFAULT_PROMPTS["assistant_system"],),
            )
            cursor.execute(
                "INSERT INTO app_migrations (name) VALUES (?)",
                (opinion_prompt_migration,),
            )
            logger.info("Migrated assistant_system prompt template with expert opinion priorities.")

        opinion_parser_migration = "update_telegram_parser_opinion_flow_v1"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (opinion_parser_migration,),
        ).fetchone():
            cursor.execute(
                """
                UPDATE prompt_templates
                SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                WHERE name = 'telegram_parser'
                """,
                (DEFAULT_PROMPTS["telegram_parser"],),
            )
            cursor.execute(
                "INSERT INTO app_migrations (name) VALUES (?)",
                (opinion_parser_migration,),
            )
            logger.info("Migrated telegram_parser prompt template with opinion flow.")

        card_integrity_migration = "update_assistant_system_card_integrity_v1"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (card_integrity_migration,),
        ).fetchone():
            cursor.execute(
                """
                UPDATE prompt_templates
                SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                WHERE name = 'assistant_system'
                """,
                (DEFAULT_PROMPTS["assistant_system"],),
            )
            cursor.execute(
                "INSERT INTO app_migrations (name) VALUES (?)",
                (card_integrity_migration,),
            )
            logger.info("Migrated assistant_system prompt template with product card integrity rule.")

        budget_honesty_migration = "update_assistant_system_budget_honesty_v1"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (budget_honesty_migration,),
        ).fetchone():
            cursor.execute(
                """
                UPDATE prompt_templates
                SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                WHERE name = 'assistant_system'
                """,
                (DEFAULT_PROMPTS["assistant_system"],),
            )
            cursor.execute(
                "INSERT INTO app_migrations (name) VALUES (?)",
                (budget_honesty_migration,),
            )
            logger.info("Migrated assistant_system prompt template with platform unity and budget honesty rules.")

        modular_rules_migration = "migrate_prompts_to_modular_rules_v1"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (modular_rules_migration,),
        ).fetchone():
            cursor.execute(
                """
                UPDATE prompt_templates
                SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                WHERE name = 'assistant_system'
                """,
                (DEFAULT_PROMPTS["assistant_system"],),
            )
            cursor.execute("DELETE FROM ai_rules")
            cursor.execute("DELETE FROM sqlite_sequence WHERE name = 'ai_rules'")
            for rule in DEFAULT_AI_RULES:
                cursor.execute(
                    """
                    INSERT INTO ai_rules (title, rule_text, is_active, created_by)
                    VALUES (?, ?, ?, ?)
                    """,
                    (rule["title"], rule["rule_text"], 1, "system"),
                )
            cursor.execute(
                "INSERT INTO app_migrations (name) VALUES (?)",
                (modular_rules_migration,),
            )
            logger.info(
                "Migrated system prompt to modular AI rules (%d rules seeded).",
                len(DEFAULT_AI_RULES),
            )

        autonomous_migration = "migrate_to_avito_medians_and_autonomous_evaluation_v1"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (autonomous_migration,),
        ).fetchone():
            cursor.execute(
                """
                UPDATE prompt_templates
                SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                WHERE name = 'assistant_system'
                """,
                (DEFAULT_PROMPTS["assistant_system"],),
            )
            cursor.execute("DELETE FROM ai_rules")
            cursor.execute("DELETE FROM sqlite_sequence WHERE name = 'ai_rules'")
            for rule in DEFAULT_AI_RULES:
                cursor.execute(
                    """
                    INSERT INTO ai_rules (title, rule_text, is_active, created_by)
                    VALUES (?, ?, ?, ?)
                    """,
                    (rule["title"], rule["rule_text"], 1, "system"),
                )
            cursor.execute("""
                UPDATE median_prices
                SET mark = NULL,
                    comment = 'Медианный рыночный ориентир цен (Авито Б/У)',
                    analogue = '',
                    updated_at = CURRENT_TIMESTAMP
            """)
            cursor.execute(
                "INSERT INTO app_migrations (name) VALUES (?)",
                (autonomous_migration,),
            )
            logger.info("Applied migration: migrate_to_avito_medians_and_autonomous_evaluation_v1")

        master_prompt_migration = "migrate_system_rules_to_core_master_prompt_v1"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (master_prompt_migration,),
        ).fetchone():
            cursor.execute(
                """
                UPDATE prompt_templates
                SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                WHERE name = 'assistant_system'
                """,
                (DEFAULT_PROMPTS["assistant_system"],),
            )
            cursor.execute("DELETE FROM ai_rules WHERE created_by = 'system'")
            cursor.execute("DELETE FROM sqlite_sequence WHERE name = 'ai_rules'")
            cursor.execute(
                "INSERT INTO app_migrations (name) VALUES (?)",
                (master_prompt_migration,),
            )
            logger.info("Applied migration: migrate_system_rules_to_core_master_prompt_v1")

        source_matrix_migration = "enforce_source_matrix_and_new_only_psu_v1"
        if not cursor.execute(
            "SELECT 1 FROM app_migrations WHERE name = ?",
            (source_matrix_migration,),
        ).fetchone():
            cursor.execute("""
                DELETE FROM median_prices
                WHERE lower(trim(type)) IN ('psu', 'cooler', 'case')
                  AND COALESCE(condition, 'used') = 'used'
            """)
            cursor.execute(
                """
                UPDATE prompt_templates
                SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
                WHERE name = 'assistant_system'
                """,
                (DEFAULT_PROMPTS["assistant_system"],),
            )
            cursor.execute(
                "INSERT INTO app_migrations (name) VALUES (?)",
                (source_matrix_migration,),
            )
            logger.info("Applied migration: enforce_source_matrix_and_new_only_psu_v1")

        conn.commit()
    _EXPERT_TABLES_INITIALIZED = True

def _normalized_expert_component_name(component_type: str, component_name: str) -> str:
    """Normalizes equivalent GPU names for matching expert catalog entries."""
    name = re.sub(r"\s+", " ", component_name).strip().casefold()
    if component_type.strip().casefold() == "gpu":
        prefixes = (
            "nvidia geforce ",
            "geforce ",
            "nvidia ",
            "amd radeon ",
            "radeon ",
            "amd ",
        )
        for prefix in prefixes:
            if name.startswith(prefix):
                name = name[len(prefix):]
                break
    return name


def upsert_median_price(data: Dict[str, Any]) -> int:
    """Adds or updates a median price entry identified by type, condition, and name."""
    init_expert_tables()
    component_type = data.get("type", "other")
    component_name = data.get("name") or data.get("componentname", "Без названия")
    condition = (data.get("condition") or "used").strip().lower()
    if condition not in ("used", "new"):
        condition = "used"
    values = (
        component_type,
        component_name,
        data.get("mark", 8),
        int(data.get("price", 0)),
        condition,
        data.get("comment", ""),
        data.get("analogue", ""),
        data.get("created_by", ""),
    )

    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("""
            SELECT id, componentname, updated_at
            FROM median_prices
            WHERE lower(trim(type)) = lower(trim(?))
              AND COALESCE(condition, 'used') = ?
            ORDER BY updated_at DESC, id DESC
        """, (component_type, condition))
        existing_ids = [
            row["id"]
            for row in cursor.fetchall()
            if _normalized_expert_component_name(component_type, row["componentname"])
            == _normalized_expert_component_name(component_type, component_name)
        ]

        if existing_ids:
            component_id = existing_ids[0]
            cursor.execute("""
                UPDATE median_prices
                SET type = ?, componentname = ?, mark = ?, price = ?, condition = ?,
                    comment = ?, analogue = ?, created_by = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (*values, component_id))
            if len(existing_ids) > 1:
                duplicate_ids = existing_ids[1:]
                placeholders = ",".join("?" for _ in duplicate_ids)
                cursor.execute(
                    f"DELETE FROM median_prices WHERE id IN ({placeholders})",
                    duplicate_ids,
                )
        else:
            cursor.execute("""
                INSERT INTO median_prices (
                    type, componentname, mark, price, condition, comment, analogue, created_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """, values)
            component_id = cursor.lastrowid

        conn.commit()
        invalidate_db_cache()
        return component_id

def get_median_prices(limit: int = 200, condition: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieves the latest median price entries (cached in memory).
    Optional condition filter: 'used' (Avito) or 'new' (retail stores).
    """
    if limit <= 0:
        return []

    global _MEDIAN_PRICES_CACHE
    now = time.time()
    if _MEDIAN_PRICES_CACHE["data"] is None or (now - _MEDIAN_PRICES_CACHE["ts"] >= 300.0):
        init_expert_tables()
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, type, componentname, mark, price, COALESCE(condition, 'used') AS condition,
                       comment, analogue, created_by, created_at, updated_at
                FROM median_prices
                ORDER BY updated_at DESC, id DESC
            """)
            rows = cursor.fetchall()

        components = []
        seen = set()
        for row in rows:
            component = dict(row)
            key = (
                component["type"].strip().casefold(),
                component["condition"],
                _normalized_expert_component_name(
                    component["type"],
                    component["componentname"],
                ),
            )
            if key in seen:
                continue
            seen.add(key)
            component.pop("updated_at")
            components.append(component)

        _MEDIAN_PRICES_CACHE = {"data": components, "ts": now}

    data = _MEDIAN_PRICES_CACHE["data"]
    if condition:
        data = [c for c in data if c.get("condition") == condition]
    return [dict(c) for c in data[:limit]]

def delete_median_price(comp_id: int) -> bool:
    """Deletes a median price entry by ID."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM median_prices WHERE id = ?", (comp_id,))
        conn.commit()
        invalidate_db_cache()
        return cursor.rowcount > 0

def add_ai_rule(rule_text: str, title: str = "", created_by: str = "") -> int:
    """Inserts an AI directive/rule."""
    init_expert_tables()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO ai_rules (title, rule_text, created_by)
            VALUES (?, ?, ?)
        """, (title or rule_text[:40], rule_text, created_by))
        conn.commit()
        invalidate_db_cache()
        return cursor.lastrowid

def get_prompt_template(name: str) -> str:
    """Returns a stored prompt template, seeding defaults when needed (cached in memory)."""
    if name in _PROMPT_TEMPLATE_CACHE:
        return _PROMPT_TEMPLATE_CACHE[name]

    init_expert_tables()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT prompt_text FROM prompt_templates WHERE name = ?",
            (name,),
        ).fetchone()
    if row is None:
        raise KeyError(f"Unknown prompt template: {name}")
    _PROMPT_TEMPLATE_CACHE[name] = row["prompt_text"]
    return row["prompt_text"]

def update_prompt_template(name: str, prompt_text: str) -> None:
    """Updates an existing prompt template without creating unknown prompt types."""
    if not prompt_text.strip():
        raise ValueError("Prompt text cannot be empty.")
    init_expert_tables()
    with get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE prompt_templates
            SET prompt_text = ?, updated_at = CURRENT_TIMESTAMP
            WHERE name = ?
            """,
            (prompt_text, name),
        )
        if cursor.rowcount == 0:
            raise KeyError(f"Unknown prompt template: {name}")
        conn.commit()
        invalidate_db_cache()

def reset_prompt_template(name: str) -> None:
    """Restores a prompt template to its original default text."""
    from db.prompt_defaults import DEFAULT_PROMPTS

    if name not in DEFAULT_PROMPTS:
        raise KeyError(f"Unknown prompt template: {name}")
    update_prompt_template(name, DEFAULT_PROMPTS[name])

def get_ai_rules(active_only: bool = True) -> List[Dict[str, Any]]:
    """Retrieves AI learning rules (cached in memory)."""
    global _AI_RULES_CACHE
    now = time.time()
    cached = _AI_RULES_CACHE.get(active_only)
    if cached and (now - cached["ts"] < 300.0):
        return [dict(r) for r in cached["data"]]

    init_expert_tables()
    with get_connection() as conn:
        cursor = conn.cursor()
        query = "SELECT id, title, rule_text, is_active, created_by, created_at FROM ai_rules"
        if active_only:
            query += " WHERE is_active = 1"
        query += " ORDER BY id ASC"
        cursor.execute(query)
        rows = cursor.fetchall()
        rules = [dict(r) for r in rows]

    _AI_RULES_CACHE[active_only] = {"data": rules, "ts": now}
    return [dict(r) for r in rules]

def delete_ai_rule(rule_id: int) -> bool:
    """Deletes an AI rule by ID."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM ai_rules WHERE id = ?", (rule_id,))
        conn.commit()
        invalidate_db_cache()
        return cursor.rowcount > 0

def reset_ai_rules() -> int:
    """Clears custom operational rules added by the administrator."""
    init_expert_tables()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM ai_rules")
        deleted_count = cursor.rowcount
        cursor.execute("DELETE FROM sqlite_sequence WHERE name = 'ai_rules'")
        conn.commit()
        invalidate_db_cache()
        return deleted_count

def get_stats() -> Dict[str, Any]:
    """Returns database size and breakdown by shops/categories."""
    init_db()
    init_expert_tables()
    with get_connection() as conn:
        total = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        by_shop = dict(conn.execute("SELECT shop, COUNT(*) FROM products GROUP BY shop").fetchall())
        by_cat = dict(conn.execute("SELECT category, COUNT(*) FROM products GROUP BY category").fetchall())
        median_count = conn.execute("SELECT COUNT(*) FROM median_prices").fetchone()[0]
        rules_count = conn.execute("SELECT COUNT(*) FROM ai_rules WHERE is_active = 1").fetchone()[0]
        return {
            "total_products": total,
            "by_shop": by_shop,
            "by_category": by_cat,
            "median_prices_count": median_count,
            "ai_rules_count": rules_count
        }


def get_catalog_items(
    category: str = "all",
    source: str = "all",
    query: str = "",
    page: int = 1,
    page_size: int = 5
) -> Dict[str, Any]:
    """Returns paginated items from unified products table with category, source, and search filters."""
    init_db()
    with get_connection() as conn:
        conditions = []
        params = []
        if category and category != "all":
            conditions.append("category = ?")
            params.append(category.lower())
            if category.lower() == "cooler":
                conditions.append("url NOT LIKE '%zvukovye_karty%' AND name NOT LIKE '%звуков%' AND url NOT LIKE '%videokarty%' AND name NOT LIKE '%geforce%' AND name NOT LIKE '%radeon%'")
            elif category.lower() == "cpu":
                conditions.append("(name NOT LIKE '%комплект%' AND name NOT LIKE '%komplekt%' AND name NOT LIKE '%материн%' AND name NOT LIKE '%плата%' AND name NOT LIKE '%plata%' AND name NOT LIKE '%motherboard%' AND name NOT LIKE '%b450%' AND name NOT LIKE '%b550%' AND name NOT LIKE '%b650%' AND name NOT LIKE '%b760%' AND name NOT LIKE '%b850%' AND name NOT LIKE '%h610%' AND name NOT LIKE '%a620%' AND name NOT LIKE '%z790%' AND name NOT LIKE '%x870%' AND name NOT LIKE '%с кулером%' AND name NOT LIKE '%s kulerom%' AND name NOT LIKE '%snowman%' AND name NOT LIKE '%vodyanka%' AND name NOT LIKE '%bashnya%' AND name NOT LIKE '%сборк%' AND name NOT LIKE '%sbork%' AND name NOT LIKE '%игровой пк%' AND name NOT LIKE '%+%' AND name NOT LIKE '%32gb%' AND name NOT LIKE '%16gb%' AND name NOT LIKE '%ddr5%' AND name NOT LIKE '%ddr4%')")
            elif category.lower() == "psu":
                conditions.append("""(
                    (name LIKE '%Powercase%' AND (name LIKE '%PW500%' OR name LIKE '%PW600%' OR name LIKE '%PW700%' OR name LIKE '%PW 500%' OR name LIKE '%PW 600%' OR name LIKE '%PW 700%' OR name LIKE '%PW-500%' OR name LIKE '%PW-600%' OR name LIKE '%PW-700%'))
                    OR ((name LIKE '%GAMERSTORM%' OR name LIKE '%Deepcool%' OR name LIKE '%DeepCool%') AND (name LIKE '%PF600%' OR name LIKE '%PF650%' OR name LIKE '%PF700%' OR name LIKE '%PF750%' OR name LIKE '%PF800%' OR name LIKE '%PF850%' OR name LIKE '%PF 600%' OR name LIKE '%PF 650%' OR name LIKE '%PF 700%' OR name LIKE '%PF 750%' OR name LIKE '%PF 800%' OR name LIKE '%PF 850%'))
                    OR (name LIKE '%1STPLAYER%' AND name LIKE '%NGDP%' AND name NOT LIKE '%1200%')
                )""")
        if source == "new":
            conditions.append("shop NOT LIKE '%Авито%'")
        elif source == "used":
            conditions.append("shop LIKE '%Авито%'")
        if query and query.strip():
            conditions.append("(name LIKE ? OR category LIKE ?)")
            q_clean = f"%{query.strip()}%"
            params.extend([q_clean, q_clean])

        where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        count_sql = f"SELECT COUNT(*) FROM products {where_clause}"
        total = conn.execute(count_sql, params).fetchone()[0]

        total_pages = max(1, (total + page_size - 1) // page_size)
        curr_page = max(1, min(page, total_pages))
        offset = (curr_page - 1) * page_size

        items_sql = f"""
            SELECT id, shop, name, category, price, old_price, available, url 
            FROM products 
            {where_clause} 
            ORDER BY price ASC 
            LIMIT ? OFFSET ?
        """
        rows = conn.execute(items_sql, params + [page_size, offset]).fetchall()
        items = [
            {
                "id": r[0],
                "shop": r[1],
                "name": r[2],
                "category": r[3],
                "price": r[4],
                "old_price": r[5],
                "available": r[6],
                "url": r[7],
            }
            for r in rows
        ]
        return {
            "total": total,
            "page": curr_page,
            "total_pages": total_pages,
            "items": items,
        }

