"""数据库模块 — MySQL 生产环境 / SQLite 开发环境"""
import os
from pathlib import Path
from contextlib import contextmanager

DB_TYPE = os.getenv("DB_TYPE", "sqlite")  # sqlite / mysql

if DB_TYPE == "mysql":
    import pymysql
    DB_CONFIG = {
        "host": os.getenv("DB_HOST", "localhost"),
        "port": int(os.getenv("DB_PORT", "3306")),
        "user": os.getenv("DB_USER", "root"),
        "password": os.getenv("DB_PASSWORD", ""),
        "database": os.getenv("DB_NAME", "videolens"),
        "charset": "utf8mb4",
    }
else:
    DB_DIR = Path(__file__).parent / "data"
    DB_DIR.mkdir(exist_ok=True)
    DB_PATH = str(DB_DIR / "app.db")


@contextmanager
def get_db():
    if DB_TYPE == "mysql":
        conn = pymysql.connect(**DB_CONFIG, cursorclass=pymysql.cursors.DictCursor)
    else:
        import sqlite3
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row

    try:
        yield conn
    finally:
        conn.close()


def _migrate_sqlite(db):
    """SQLite 自动加新字段（不影响已有数据）"""
    import sqlite3
    try:
        for col, typ in [("task_id", "TEXT DEFAULT ''"), ("result_summary", "TEXT DEFAULT ''")]:
            try:
                db.execute(f"ALTER TABLE usage_logs ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:
                pass  # 字段已存在
        db.commit()
    except:
        pass

def init_db():
    if DB_TYPE == "mysql":
        # 先建库
        import pymysql
        conn = pymysql.connect(
            host=DB_CONFIG["host"], port=DB_CONFIG["port"],
            user=DB_CONFIG["user"], password=DB_CONFIG["password"],
            charset="utf8mb4"
        )
        try:
            with conn.cursor() as cur:
                cur.execute(f"CREATE DATABASE IF NOT EXISTS `{DB_CONFIG['database']}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            conn.commit()
        finally:
            conn.close()

    with get_db() as db:
        if DB_TYPE == "mysql":
            cur = db.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    email VARCHAR(255) UNIQUE NOT NULL,
                    hashed_password TEXT NOT NULL,
                    plan VARCHAR(20) DEFAULT 'free',
                    credits INT DEFAULT 3,
                    stripe_customer_id VARCHAR(255),
                    stripe_subscription_id VARCHAR(255),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS usage_logs (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    task_id VARCHAR(20) DEFAULT '',
                    video_name VARCHAR(500) DEFAULT '',
                    duration_sec INT DEFAULT 0,
                    modules VARCHAR(100) DEFAULT '',
                    result_summary TEXT,
                    success TINYINT DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_user_id (user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS feedback (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    `key` VARCHAR(100) UNIQUE NOT NULL,
                    value TEXT NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS password_resets (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    token VARCHAR(100) UNIQUE NOT NULL,
                    expires_at TIMESTAMP NOT NULL,
                    used TINYINT DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    paypal_order_id VARCHAR(255) NOT NULL,
                    pack_id VARCHAR(20) DEFAULT '',
                    pack_name VARCHAR(50) DEFAULT '',
                    credits INT DEFAULT 0,
                    amount DECIMAL(10,2) DEFAULT 0,
                    currency VARCHAR(10) DEFAULT 'USD',
                    status VARCHAR(20) DEFAULT 'pending',
                    capture_id VARCHAR(255) DEFAULT '',
                    refund_id VARCHAR(255) DEFAULT '',
                    refund_amount DECIMAL(10,2) DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                    INDEX idx_user (user_id),
                    INDEX idx_paypal (paypal_order_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS credit_usage (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    task_id VARCHAR(20) DEFAULT '',
                    video_name VARCHAR(500) DEFAULT '',
                    modules VARCHAR(100) DEFAULT '',
                    credits_used INT DEFAULT 1,
                    remaining_credits INT DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_usage_user (user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
            cur.close()
            # 迁移：给 users 表加 google 相关字段
            try:
                cur = db.cursor()
                cur.execute("ALTER TABLE users ADD COLUMN google_id VARCHAR(255) DEFAULT ''")
                cur.close()
            except: pass
            try:
                cur = db.cursor()
                cur.execute("ALTER TABLE users ADD COLUMN avatar_url TEXT")
                cur.close()
            except: pass
        else:
            import sqlite3
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT UNIQUE NOT NULL,
                    hashed_password TEXT NOT NULL,
                    plan TEXT DEFAULT 'free',
                    credits INTEGER DEFAULT 3,
                    stripe_customer_id TEXT,
                    stripe_subscription_id TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            CREATE TABLE IF NOT EXISTS usage_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                task_id TEXT DEFAULT '',
                video_name TEXT DEFAULT '',
                duration_sec INTEGER DEFAULT 0,
                modules TEXT DEFAULT '',
                result_summary TEXT DEFAULT '',
                success INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key TEXT UNIQUE NOT NULL,
                    value TEXT NOT NULL
                );
            CREATE TABLE IF NOT EXISTS password_resets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token TEXT UNIQUE NOT NULL,
                expires_at TIMESTAMP NOT NULL,
                used INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                paypal_order_id TEXT NOT NULL,
                pack_id TEXT DEFAULT '',
                pack_name TEXT DEFAULT '',
                credits INTEGER DEFAULT 0,
                amount REAL DEFAULT 0,
                currency TEXT DEFAULT 'USD',
                status TEXT DEFAULT 'pending',
                capture_id TEXT DEFAULT '',
                refund_id TEXT DEFAULT '',
                refund_amount REAL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS credit_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                task_id TEXT DEFAULT '',
                video_name TEXT DEFAULT '',
                modules TEXT DEFAULT '',
                credits_used INTEGER DEFAULT 1,
                remaining_credits INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """)
        db.commit()

    # 兼容旧表：尝试加新字段
    if DB_TYPE != "mysql":
        with get_db() as db:
            _migrate_sqlite(db)

    with get_db() as db:
        # 默认设置
        defaults = [
            ("deepseek_api_key", os.getenv("DEEPSEEK_API_KEY", "")),
            ("deepseek_base_url", os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")),
            ("openai_api_key", os.getenv("OPENAI_API_KEY", "")),
            ("site_name", "VideoLens AI"),
            ("stripe_secret_key", os.getenv("STRIPE_SECRET_KEY", "")),
            ("stripe_webhook_secret", os.getenv("STRIPE_WEBHOOK_SECRET", "")),
            ("stripe_price_id_pro", os.getenv("STRIPE_PRICE_ID_PRO", "")),
            ("stripe_price_id_enterprise", os.getenv("STRIPE_PRICE_ID_ENT", "")),
        ]
        if DB_TYPE == "mysql":
            cur = db.cursor()
            for k, v in defaults:
                if v:
                    cur.execute("INSERT IGNORE INTO settings (`key`, value) VALUES (%s, %s)", (k, v))
            cur.close()
        else:
            for k, v in defaults:
                if v:
                    db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
        db.commit()


def get_setting(key: str, default: str = "") -> str:
    with get_db() as db:
        r = db_fetchone(db, "SELECT value FROM settings WHERE `key` = ?", (key,))
        return r[0] if r else default

# ── 统一查询接口（自动适配 MySQL %s / SQLite ?）──
def _placeholder(sql: str) -> str:
    """MySQL 用 %s，SQLite 用 ?"""
    return sql.replace("?", "%s") if DB_TYPE == "mysql" else sql

def db_execute(db, sql: str, params=()) -> int:
    sql = _placeholder(sql)
    cur = db.cursor()
    cur.execute(sql, params)
    return cur.lastrowid

def db_fetchone(db, sql: str, params=()):
    sql = _placeholder(sql)
    cur = db.cursor()
    cur.execute(sql, params)
    return cur.fetchone()

def db_fetchall(db, sql: str, params=()):
    sql = _placeholder(sql)
    cur = db.cursor()
    cur.execute(sql, params)
    return cur.fetchall()
