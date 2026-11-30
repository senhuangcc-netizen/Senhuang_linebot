import os
import json
import threading
import psycopg2
from psycopg2.extras import DictCursor
from psycopg2.pool import ThreadedConnectionPool

_pool_lock = threading.Lock()
_db_pool = None
_pool_dsn = None
_tz_initialized_conns = set()


class _PooledConnection:
    """包裝連線池借出的 psycopg2 連線，使既有的 conn.close() 呼叫能安全歸還連線至連線池。"""

    def __init__(self, pool, conn):
        self._pool = pool
        self._conn = conn
        self._returned = False

    def cursor(self, *args, **kwargs):
        return self._conn.cursor(*args, **kwargs)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        if self._returned:
            return
        self._returned = True
        is_broken = bool(getattr(self._conn, "closed", 0))
        if not is_broken:
            try:
                self._conn.rollback()
            except Exception:
                is_broken = True
        try:
            self._pool.putconn(self._conn, close=is_broken)
        except Exception:
            try:
                self._conn.close()
            except Exception:
                pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


def close_db_pool():
    """關閉目前資料庫連線池（供測試或服務結束使用）。"""
    global _db_pool, _pool_dsn
    with _pool_lock:
        if _db_pool is not None:
            try:
                _db_pool.closeall()
            except Exception:
                pass
            _db_pool = None
            _pool_dsn = None
        _tz_initialized_conns.clear()


def get_connection():
    global _db_pool, _pool_dsn
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("WARNING: DATABASE_URL not found. Database functionality will fail if not deployed on Railway with DB attached.")
        return None

    with _pool_lock:
        if _db_pool is None or _pool_dsn != db_url:
            if _db_pool is not None:
                try:
                    _db_pool.closeall()
                except Exception:
                    pass
            max_conns = int(os.getenv("DB_POOL_MAX", "15"))
            _db_pool = ThreadedConnectionPool(
                minconn=1,
                maxconn=max_conns,
                dsn=db_url,
                cursor_factory=DictCursor,
            )
            _pool_dsn = db_url
            _tz_initialized_conns.clear()
        pool = _db_pool

    conn = pool.getconn()
    if getattr(conn, "closed", 0):
        pool.putconn(conn, close=True)
        conn = pool.getconn()

    conn_id = id(conn)
    if conn_id not in _tz_initialized_conns:
        try:
            with conn.cursor() as cur:
                cur.execute("SET TIMEZONE='Asia/Taipei';")
            conn.commit()
            _tz_initialized_conns.add(conn_id)
        except Exception as e:
            print(f"Failed to set database session timezone: {e}")
    return _PooledConnection(pool, conn)

def init_db():
    conn = get_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            # 建立使用者表
            # user_id: Line User ID
            # current_mode: AI 或 HUMAN
            # usage_month: 紀錄當前使用月份 (格式 'YYYY-MM')
            # usage_count: 該月份已使用次數
            cur.execute('''
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    current_mode TEXT DEFAULT 'HUMAN',
                    usage_month TEXT,
                    usage_count INTEGER DEFAULT 0
                )
            ''')
            # 擴充新欄位: 購買額度
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS purchased_quota INTEGER DEFAULT 0;")
            # 擴充新欄位: 會員等級
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_tier TEXT DEFAULT 'FREE';")
            # 擴充新欄位: 訂閱到期日
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_expiry TEXT;")
            # 擴充新欄位: LINE暱稱
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name TEXT;")
            
            # 建立支付訂單對照表 (用於藍新 NotifyURL 不帶參數時的對照)
            cur.execute('''
                CREATE TABLE IF NOT EXISTS payment_orders (
                    order_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    plan_id TEXT NOT NULL,
                    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            # 擴充欄位以利追蹤實際金流支付狀態
            cur.execute("ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS trade_no TEXT;")
            cur.execute("ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS amount INTEGER;")
            cur.execute("ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'PENDING';")
            cur.execute("ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS pay_time TEXT;")
            
            # 建立 A.A.D 歷史檢測紀錄表
            cur.execute('''
                CREATE TABLE IF NOT EXISTS diagnosis_records (
                    id SERIAL PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    display_name TEXT,
                    category TEXT,
                    title TEXT,
                    probability INTEGER,
                    valuation_text TEXT,
                    val_min BIGINT,
                    val_max BIGINT,
                    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            # 擴充新欄位: 健檢評分卡圖片檔名、狀態、完整報告、結構化四維度明細與專家覆核欄位（純新增欄位，不影響既有帳目資料）
            cur.execute("ALTER TABLE diagnosis_records ADD COLUMN IF NOT EXISTS card_filename TEXT;")
            cur.execute("ALTER TABLE diagnosis_records ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'COMPLETED';")
            cur.execute("ALTER TABLE diagnosis_records ADD COLUMN IF NOT EXISTS report_text TEXT;")
            cur.execute("ALTER TABLE diagnosis_records ADD COLUMN IF NOT EXISTS details_json JSONB;")
            cur.execute("ALTER TABLE diagnosis_records ADD COLUMN IF NOT EXISTS expert_verdict TEXT;")
            cur.execute("ALTER TABLE diagnosis_records ADD COLUMN IF NOT EXISTS expert_note TEXT;")
            cur.execute("ALTER TABLE diagnosis_records ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;")

            # 建立金流交易冪等紀錄表（防止藍新/綠界重試通知導致重複加點）
            cur.execute('''
                CREATE TABLE IF NOT EXISTS processed_transactions (
                    tx_key TEXT PRIMARY KEY,
                    order_id TEXT,
                    user_id TEXT NOT NULL,
                    gateway TEXT NOT NULL,
                    plan_id TEXT,
                    trade_no TEXT,
                    amount INTEGER,
                    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            
            # 執行資料庫欄位遷移：將既存的 TIMESTAMP 改為 TIMESTAMPTZ 並指定以 UTC 解析
            cur.execute("""
                SELECT data_type FROM information_schema.columns 
                WHERE table_name = 'diagnosis_records' AND column_name = 'created_at';
            """)
            row = cur.fetchone()
            if row and row['data_type'] == 'timestamp without time zone':
                cur.execute("ALTER TABLE diagnosis_records ALTER COLUMN created_at TYPE TIMESTAMPTZ USING created_at AT TIME ZONE 'UTC';")
                print("Successfully migrated diagnosis_records.created_at to TIMESTAMPTZ")
                
            cur.execute("""
                SELECT data_type FROM information_schema.columns 
                WHERE table_name = 'payment_orders' AND column_name = 'created_at';
            """)
            row = cur.fetchone()
            if row and row['data_type'] == 'timestamp without time zone':
                cur.execute("ALTER TABLE payment_orders ALTER COLUMN created_at TYPE TIMESTAMPTZ USING created_at AT TIME ZONE 'UTC';")
                print("Successfully migrated payment_orders.created_at to TIMESTAMPTZ")

        conn.commit()
        print("Database initialized successfully.")
    except Exception as e:
        print(f"Database initialization error: {e}")
    finally:
        conn.close()

def get_user_mode(user_id):
    conn = get_connection()
    if not conn:
        return "AI"  # 預設為 AI
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_mode FROM users WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            if row and row['current_mode']:
                return row['current_mode']
            return "AI"
    finally:
        conn.close()

def set_user_mode(user_id, mode):
    conn = get_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO users (user_id, current_mode)
                VALUES (%s, %s)
                ON CONFLICT (user_id) 
                DO UPDATE SET current_mode = EXCLUDED.current_mode
            """, (user_id, mode))
        conn.commit()
    finally:
        conn.close()

def get_user_status_data(user_id, month_str):
    """取得用戶詳細狀態、月用量與相關配額，用於主邏輯判斷"""
    conn = get_connection()
    if not conn:
        return {"tier": "FREE", "free_limit": 3, "usage": 0, "purchased": 0, "current_mode": "HUMAN"}
    try:
        with conn.cursor() as cur:
            # 確認用戶存在
            cur.execute("SELECT current_mode, usage_month, usage_count, purchased_quota, subscription_tier, subscription_expiry FROM users WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            
            if not row:
                return {"tier": "FREE", "free_limit": 3, "usage": 0, "purchased": 0, "current_mode": "HUMAN"}
            
            tier = row['subscription_tier'] or 'FREE'
            expiry = row['subscription_expiry']
            
            import datetime
            if expiry:
                try:
                    exp_date = datetime.datetime.strptime(expiry, '%Y-%m-%d %H:%M:%S')
                    tz_tw = datetime.timezone(datetime.timedelta(hours=8))
                    tw_now = datetime.datetime.now(tz_tw).replace(tzinfo=None)
                    if tw_now > exp_date:
                        tier = 'FREE' # 過期退回 FREE
                except:
                    pass

            # 計算當前等級的免費上限
            limits = {'FREE': 3, 'BASIC': 8, 'ADVANCED': 50, 'BUSINESS': 150, 'ADMIN': 99999}
            free_limit = limits.get(tier, 3)

            # 額度自動刷新與週期重置邏輯 (支援免費會員與付費/年約會員按專屬重置日 YYYY-MM-DD 自動重置)
            usage = row['usage_count'] or 0
            
            tz_tw = datetime.timezone(datetime.timedelta(hours=8))
            now = datetime.datetime.now(tz_tw)
            today_str = now.strftime('%Y-%m-%d')
            
            # 如果沒有 usage_month，先初始化為今日
            if not row['usage_month']:
                usage_month_str = today_str
                cur.execute("UPDATE users SET usage_month = %s WHERE user_id = %s", (today_str, user_id))
                conn.commit()
            else:
                usage_month_str = row['usage_month']

            # 相容舊版 'YYYY-MM' 格式，補上 '-01' 以便解析
            if len(usage_month_str) == 7:
                usage_month_str = f"{usage_month_str}-01"
                
            try:
                last_reset_date = datetime.datetime.strptime(usage_month_str, '%Y-%m-%d').date()
            except ValueError:
                last_reset_date = now.date()

            current_date = now.date()
            
            # 計算下一次重置日期 (last_reset_date 的下個月同日，若下個月天數不足則取最後一天)
            def get_next_reset_date(start_date):
                year = start_date.year
                month = start_date.month + 1
                if month > 12:
                    month = 1
                    year += 1
                day = start_date.day
                import calendar
                last_day_of_month = calendar.monthrange(year, month)[1]
                if day > last_day_of_month:
                    day = last_day_of_month
                return datetime.date(year, month, day)

            # 循環計算，直至下一次重置日大於今日，藉此找出最新應重置的基準日
            next_reset = get_next_reset_date(last_reset_date)
            should_reset = False
            while current_date >= next_reset:
                should_reset = True
                last_reset_date = next_reset
                next_reset = get_next_reset_date(last_reset_date)
                
            if should_reset:
                usage = 0
                write_date = last_reset_date.strftime('%Y-%m-%d')
                cur.execute("UPDATE users SET usage_month = %s, usage_count = 0 WHERE user_id = %s", (write_date, user_id))
                conn.commit()

            return {
                "tier": tier,
                "free_limit": free_limit,
                "usage": usage,
                "purchased": row['purchased_quota'] or 0,
                "current_mode": row['current_mode'] or "HUMAN",
                "expiry": expiry
            }
    finally:
        conn.close()

def consume_quota(user_id, month_str):
    """
    動態扣除額度 (優先扣月免費、再扣買斷額度)，透過資料列鎖確保高併發帳務正確性。
    回傳: (is_success, 剩餘月免費用量, 剩餘買斷額度, was_purchased)
    """
    import datetime

    # 先執行月度重置檢查與方案期限判定
    data = get_user_status_data(user_id, month_str)
    free_limit = int(data.get("free_limit", 3))

    conn = get_connection()
    if not conn:
        return (False, 0, 0, False)
    try:
        tz_tw = datetime.timezone(datetime.timedelta(hours=8))
        today_str = datetime.datetime.now(tz_tw).strftime('%Y-%m-%d')

        with conn.cursor() as cur:
            # 確保新用戶資料列存在後再鎖定更新
            cur.execute("""
                INSERT INTO users (user_id, usage_month, usage_count, purchased_quota)
                VALUES (%s, %s, 0, 0)
                ON CONFLICT (user_id) DO NOTHING
            """, (user_id, today_str))

            cur.execute("""
                SELECT usage_count, purchased_quota
                FROM users
                WHERE user_id = %s
                FOR UPDATE
            """, (user_id,))
            row = cur.fetchone()
            usage = int((row['usage_count'] if row else data.get("usage", 0)) or 0)
            purchased = int((row['purchased_quota'] if row else data.get("purchased", 0)) or 0)

            if usage < free_limit:
                new_usage = usage + 1
                new_purchased = purchased
                was_purchased = False
            elif purchased > 0:
                new_usage = usage
                new_purchased = purchased - 1
                was_purchased = True
            else:
                conn.commit()
                return (False, 0, 0, False)

            cur.execute("""
                UPDATE users
                SET usage_count = %s, purchased_quota = %s
                WHERE user_id = %s
            """, (new_usage, new_purchased, user_id))
        conn.commit()

        return (True, max(0, free_limit - new_usage), new_purchased, was_purchased)
    finally:
        conn.close()

def refund_quota(user_id, month_str, was_purchased):
    """
    退還扣除的額度 (當健檢後續推送失敗或出錯時原子回滾)
    """
    conn = get_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT usage_count, purchased_quota
                FROM users
                WHERE user_id = %s
                FOR UPDATE
            """, (user_id,))
            row = cur.fetchone()
            if not row:
                return
            usage = int(row['usage_count'] or 0)
            purchased = int(row['purchased_quota'] or 0)

            if was_purchased:
                new_usage = usage
                new_purchased = purchased + 1
            else:
                new_usage = max(0, usage - 1)
                new_purchased = purchased

            cur.execute("""
                UPDATE users
                SET usage_count = %s, purchased_quota = %s
                WHERE user_id = %s
            """, (new_usage, new_purchased, user_id))
        conn.commit()
    finally:
        conn.close()

def add_purchased_quota(user_id, amount):
    """由綠界 Webhook 若訂單是購買單次額度時呼叫"""
    conn = get_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO users (user_id, purchased_quota)
                VALUES (%s, %s)
                ON CONFLICT (user_id) 
                DO UPDATE SET purchased_quota = users.purchased_quota + EXCLUDED.purchased_quota
            """, (user_id, amount))
        conn.commit()
    finally:
        conn.close()

def update_subscription(user_id, tier, expiry_str_or_add_months=1):
    """由綠界 Webhook 若訂單是訂閱/包月時呼叫"""
    import datetime
    
    conn = get_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            tz_tw = datetime.timezone(datetime.timedelta(hours=8))
            now = datetime.datetime.now(tz_tw)
            next_month = now + datetime.timedelta(days=30)
            
            if isinstance(expiry_str_or_add_months, str):
                expiry_str = expiry_str_or_add_months
            else:
                expiry_str = next_month.strftime('%Y-%m-%d %H:%M:%S')
                
            today_str = now.strftime('%Y-%m-%d')

            cur.execute("""
                INSERT INTO users (user_id, subscription_tier, subscription_expiry, usage_count, usage_month)
                VALUES (%s, %s, %s, 0, %s)
                ON CONFLICT (user_id) 
                DO UPDATE SET 
                    subscription_tier = EXCLUDED.subscription_tier,
                    subscription_expiry = EXCLUDED.subscription_expiry,
                    usage_count = 0,
                    usage_month = EXCLUDED.usage_month
            """, (user_id, tier, expiry_str, today_str))
        conn.commit()
    finally:
        conn.close()

def create_payment_order(order_id, user_id, plan_id, amount=0):
    conn = get_connection()
    if not conn: return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO payment_orders (order_id, user_id, plan_id, amount, status) 
                VALUES (%s, %s, %s, %s, 'PENDING')
            """, (order_id, user_id, plan_id, amount))
        conn.commit()
    finally:
        conn.close()

def update_payment_order_status(order_id, status, trade_no=None, pay_time=None, amount=None):
    if order_id and "_" in order_id:
        order_id = order_id.split("_")[0]
    conn = get_connection()
    if not conn: return
    try:
        with conn.cursor() as cur:
            if amount is not None:
                cur.execute("""
                    UPDATE payment_orders 
                    SET status = %s, trade_no = %s, pay_time = %s, amount = %s 
                    WHERE order_id = %s
                """, (status, trade_no, pay_time, int(amount), order_id))
            else:
                cur.execute("""
                    UPDATE payment_orders 
                    SET status = %s, trade_no = %s, pay_time = %s 
                    WHERE order_id = %s
                """, (status, trade_no, pay_time, order_id))
        conn.commit()
    finally:
        conn.close()

def get_payment_order(order_id):
    if order_id and "_" in order_id:
        order_id = order_id.split("_")[0]
        
    conn = get_connection()
    if not conn: return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, plan_id, status, trade_no, amount FROM payment_orders WHERE order_id = %s", (order_id,))
            return cur.fetchone()
    finally:
        conn.close()


def claim_payment_transaction(tx_key, order_id, user_id, gateway, plan_id=None, trade_no=None, amount=None):
    """原子鎖定交易識別鍵，防止金流 Webhook 重試造成重複加點或重複處理。"""
    if order_id and "_" in order_id:
        order_id = order_id.split("_")[0]
    conn = get_connection()
    if not conn:
        return True
    try:
        clean_amount = None
        if amount is not None and str(amount).strip() != "":
            try:
                clean_amount = int(amount)
            except (TypeError, ValueError):
                clean_amount = None

        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO processed_transactions (tx_key, order_id, user_id, gateway, plan_id, trade_no, amount)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tx_key) DO NOTHING
                RETURNING tx_key
            """, (tx_key, order_id, user_id, gateway, plan_id, trade_no, clean_amount))
            row = cur.fetchone()
        conn.commit()
        return row is not None
    finally:
        conn.close()


def release_payment_transaction(tx_key):
    """若入帳過程在完成前發生異常，釋放交易鎖以便金流重試補入帳。"""
    conn = get_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM processed_transactions WHERE tx_key = %s", (tx_key,))
        conn.commit()
    finally:
        conn.close()

def manual_update_user(user_id, tier, purchased_quota, subscription_expiry, usage_count=None, usage_month=None):
    conn = get_connection()
    if not conn: return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO users (user_id, subscription_tier, purchased_quota, subscription_expiry, usage_count, usage_month)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id) 
                DO UPDATE SET 
                    subscription_tier = EXCLUDED.subscription_tier,
                    purchased_quota = EXCLUDED.purchased_quota,
                    subscription_expiry = EXCLUDED.subscription_expiry,
                    usage_count = EXCLUDED.usage_count,
                    usage_month = EXCLUDED.usage_month
            """, (user_id, tier, purchased_quota, subscription_expiry or None, usage_count, usage_month or None))
        conn.commit()
    finally:
        conn.close()

def update_user_display_name(user_id, display_name):
    conn = get_connection()
    if not conn: return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO users (user_id, display_name)
                VALUES (%s, %s)
                ON CONFLICT (user_id) 
                DO UPDATE SET display_name = EXCLUDED.display_name
            """, (user_id, display_name))
        conn.commit()
    finally:
        conn.close()

def get_all_users():
    conn = get_connection()
    if not conn: return []
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT user_id, display_name, current_mode, usage_month, usage_count, purchased_quota, subscription_tier, subscription_expiry 
                FROM users 
                ORDER BY 
                    CASE subscription_tier
                        WHEN 'ADMIN' THEN 1
                        WHEN 'BUSINESS' THEN 2
                        WHEN 'ADVANCED' THEN 3
                        WHEN 'BASIC' THEN 4
                        ELSE 5
                    END ASC, 
                    user_id
            """)
            rows = cur.fetchall()
            return [dict(row) for row in rows]
    finally:
        conn.close()

def get_user_diagnoses(user_id):
    conn = get_connection()
    if not conn: return []
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, category, title, probability, valuation_text, val_min, val_max, card_filename,
                       details_json, expert_verdict, expert_note,
                       TO_CHAR(created_at, 'YYYY/MM/DD HH24:MI:SS') as formatted_date
                FROM diagnosis_records
                WHERE user_id = %s AND status = 'COMPLETED'
                ORDER BY created_at DESC
            """, (user_id,))
            return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()

def get_user_payment_orders(user_id):
    conn = get_connection()
    if not conn: return []
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT order_id, plan_id, created_at, trade_no, amount, status, pay_time
                FROM payment_orders
                WHERE user_id = %s
                ORDER BY created_at DESC
            """, (user_id,))
            return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()

def get_all_payment_orders():
    conn = get_connection()
    if not conn: return []
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.order_id, p.user_id, p.plan_id, p.created_at, p.trade_no, p.amount, p.status, p.pay_time, u.display_name
                FROM payment_orders p
                LEFT JOIN users u ON p.user_id = u.user_id
                ORDER BY p.created_at DESC
            """)
            rows = cur.fetchall()
            return [dict(row) for row in rows]
    finally:
        conn.close()

def get_user_display_name(user_id):
    conn = get_connection()
    if not conn: return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT display_name FROM users WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            if row and row['display_name']:
                return row['display_name']
            return None
    finally:
        conn.close()

def add_diagnosis_record(user_id, display_name, category, title, probability, valuation_text, val_min, val_max, card_filename=None):
    conn = get_connection()
    if not conn: return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO diagnosis_records (user_id, display_name, category, title, probability, valuation_text, val_min, val_max, card_filename, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'COMPLETED')
            """, (user_id, display_name, category, title, probability, valuation_text, val_min, val_max, card_filename))
        conn.commit()
    finally:
        conn.close()

def create_pending_diagnosis(user_id, display_name):
    conn = get_connection()
    if not conn: return None
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO diagnosis_records (user_id, display_name, status)
                VALUES (%s, %s, 'PENDING')
                RETURNING id
            """, (user_id, display_name))
            row = cur.fetchone()
            conn.commit()
            return row['id'] if row else None
    finally:
        conn.close()

def complete_diagnosis_record(record_id, category, title, probability, valuation_text, val_min, val_max, card_filename, report_text, details_json=None):
    conn = get_connection()
    if not conn: return
    try:
        serialized_details = json.dumps(details_json, ensure_ascii=False) if details_json is not None else None
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE diagnosis_records 
                SET category = %s, title = %s, probability = %s, valuation_text = %s, 
                    val_min = %s, val_max = %s, card_filename = %s, report_text = %s,
                    details_json = %s::jsonb, status = 'COMPLETED'
                WHERE id = %s
            """, (category, title, probability, valuation_text, val_min, val_max, card_filename, report_text, serialized_details, record_id))
            conn.commit()
    finally:
        conn.close()


def update_diagnosis_review(record_id, expert_verdict, expert_note=None):
    """更新專人實體覆核結果（僅異動檢測紀錄覆核欄位，完全不影響帳務資料）。"""
    allowed = {"", "GENUINE", "FAKE", "UNCERTAIN"}
    verdict_norm = (expert_verdict or "").strip().upper()
    if verdict_norm not in allowed:
        raise ValueError("Invalid expert_verdict")

    conn = get_connection()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            if verdict_norm == "":
                cur.execute("""
                    UPDATE diagnosis_records
                    SET expert_verdict = NULL, expert_note = NULL, reviewed_at = NULL
                    WHERE id = %s
                    RETURNING id
                """, (record_id,))
            else:
                cur.execute("""
                    UPDATE diagnosis_records
                    SET expert_verdict = %s, expert_note = %s, reviewed_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                    RETURNING id
                """, (verdict_norm, (expert_note or "").strip() or None, record_id))
            row = cur.fetchone()
            conn.commit()
            return row is not None
    finally:
        conn.close()

def fail_diagnosis_record(record_id):
    conn = get_connection()
    if not conn: return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE diagnosis_records 
                SET status = 'FAILED'
                WHERE id = %s
            """, (record_id,))
            conn.commit()
    finally:
        conn.close()

def get_latest_diagnosis_record(user_id):
    conn = get_connection()
    if not conn: return None
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, status, report_text, card_filename, category, title, probability, valuation_text 
                FROM diagnosis_records
                WHERE user_id = %s
                ORDER BY id DESC
                LIMIT 1
            """, (user_id,))
            row = cur.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()

def get_analytics_summary(date_range='30days'):
    conn = get_connection()
    if not conn:
        return {
            "total": 0, "avg_prob": 0, "total_val": 0,
            "categories": {}, "probabilities": {}, "timeline": [],
            "review_stats": {"reviewed_total": 0, "genuine_count": 0, "fake_count": 0, "uncertain_count": 0, "accuracy_pct": None}
        }
        
    time_filter = "WHERE status = 'COMPLETED'"
    if date_range == 'today':
        time_filter = "WHERE status = 'COMPLETED' AND created_at >= CURRENT_DATE"
    elif date_range == '7days':
        time_filter = "WHERE status = 'COMPLETED' AND created_at >= CURRENT_DATE - INTERVAL '7 days'"
    elif date_range == '30days':
        time_filter = "WHERE status = 'COMPLETED' AND created_at >= CURRENT_DATE - INTERVAL '30 days'"
    elif date_range == 'month':
        time_filter = "WHERE status = 'COMPLETED' AND created_at >= DATE_TRUNC('month', CURRENT_DATE)"
        
    try:
        with conn.cursor() as cur:
            # 1. 基礎指標
            cur.execute(f"SELECT COUNT(*), COALESCE(AVG(probability), 0), COALESCE(SUM(val_max), 0) FROM diagnosis_records {time_filter}")
            row = cur.fetchone()
            total = row[0] or 0
            avg_prob = row[1] or 0
            total_val = row[2] or 0
            
            # 2. 分類統計
            cur.execute(f"SELECT category, COUNT(*) FROM diagnosis_records {time_filter} GROUP BY category")
            categories = {r[0] or "其他": r[1] for r in cur.fetchall()}
            
            # 3. 機率區間統計
            cur.execute(f"""
                SELECT 
                    CASE 
                        WHEN probability < 30 THEN '10%-30%'
                        WHEN probability < 50 THEN '30%-50%'
                        WHEN probability < 70 THEN '50%-70%'
                        WHEN probability < 85 THEN '70%-85%'
                        ELSE '85%-95%'
                    END as prob_range,
                    COUNT(*)
                FROM diagnosis_records
                {time_filter}
                GROUP BY 
                    CASE 
                        WHEN probability < 30 THEN '10%-30%'
                        WHEN probability < 50 THEN '30%-50%'
                        WHEN probability < 70 THEN '50%-70%'
                        WHEN probability < 85 THEN '70%-85%'
                        ELSE '85%-95%'
                    END
            """)
            probabilities = {r[0]: r[1] for r in cur.fetchall()}
            
            # 4. 每日趨勢
            days_interval = "30 days"
            if date_range == '7days':
                days_interval = "7 days"
            elif date_range == 'today':
                days_interval = "1 day"
            elif date_range == 'month':
                days_interval = "31 days"
            elif date_range == 'all':
                days_interval = "90 days"
                
            cur.execute(f"""
                SELECT TO_CHAR(created_at, 'YYYY-MM-DD') as date, COUNT(*)
                FROM diagnosis_records
                WHERE status = 'COMPLETED' AND created_at >= CURRENT_DATE - INTERVAL '{days_interval}'
                GROUP BY TO_CHAR(created_at, 'YYYY-MM-DD')
                ORDER BY date ASC
            """)
            timeline = [{"date": r[0], "count": r[1]} for r in cur.fetchall()]

            # 5. 專家覆核與 AI 命中率統計
            cur.execute(f"""
                SELECT
                    COUNT(*) FILTER (WHERE expert_verdict IN ('GENUINE', 'FAKE', 'UNCERTAIN')),
                    COUNT(*) FILTER (WHERE expert_verdict = 'GENUINE'),
                    COUNT(*) FILTER (WHERE expert_verdict = 'FAKE'),
                    COUNT(*) FILTER (WHERE expert_verdict = 'UNCERTAIN'),
                    COUNT(*) FILTER (WHERE (expert_verdict = 'GENUINE' AND probability >= 50) OR (expert_verdict = 'FAKE' AND probability < 50)),
                    COUNT(*) FILTER (WHERE expert_verdict IN ('GENUINE', 'FAKE'))
                FROM diagnosis_records
                {time_filter}
            """)
            rev_row = cur.fetchone()
            reviewed_total = int(rev_row[0] or 0)
            genuine_count = int(rev_row[1] or 0)
            fake_count = int(rev_row[2] or 0)
            uncertain_count = int(rev_row[3] or 0)
            matched_count = int(rev_row[4] or 0)
            binary_total = int(rev_row[5] or 0)
            accuracy_pct = round(matched_count / binary_total * 100, 1) if binary_total > 0 else None

            return {
                "total": total,
                "avg_prob": round(float(avg_prob), 1),
                "total_val": int(total_val),
                "categories": categories,
                "probabilities": probabilities,
                "timeline": timeline,
                "review_stats": {
                    "reviewed_total": reviewed_total,
                    "genuine_count": genuine_count,
                    "fake_count": fake_count,
                    "uncertain_count": uncertain_count,
                    "accuracy_pct": accuracy_pct,
                }
            }
    finally:
        conn.close()

def get_recent_diagnoses(date_range='all', limit=50):
    conn = get_connection()
    if not conn: return []
    
    time_filter = "WHERE status = 'COMPLETED'"
    if date_range == 'today':
        time_filter = "WHERE status = 'COMPLETED' AND created_at >= CURRENT_DATE"
    elif date_range == '7days':
        time_filter = "WHERE status = 'COMPLETED' AND created_at >= CURRENT_DATE - INTERVAL '7 days'"
    elif date_range == '30days':
        time_filter = "WHERE status = 'COMPLETED' AND created_at >= CURRENT_DATE - INTERVAL '30 days'"
    elif date_range == 'month':
        time_filter = "WHERE status = 'COMPLETED' AND created_at >= DATE_TRUNC('month', CURRENT_DATE)"
        
    try:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT id, user_id, display_name, category, title, probability, valuation_text, val_min, val_max, card_filename,
                       details_json, expert_verdict, expert_note,
                       TO_CHAR(reviewed_at, 'YYYY-MM-DD HH24:MI:SS') as reviewed_at_str,
                       TO_CHAR(created_at, 'YYYY-MM-DD HH24:MI:SS') as formatted_date
                FROM diagnosis_records
                {time_filter}
                ORDER BY created_at DESC
                LIMIT %s
            """, (limit,))
            rows = cur.fetchall()
            return [dict(row) for row in rows]
    finally:
        conn.close()

def get_vip_leaderboard(limit=10):
    conn = get_connection()
    if not conn: return []
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT r.user_id, COALESCE(u.display_name, r.display_name, '隱藏藏家') as display_name, COALESCE(u.subscription_tier, 'FREE') as subscription_tier, COUNT(*) as count
                FROM diagnosis_records r
                LEFT JOIN users u ON r.user_id = u.user_id
                WHERE r.status = 'COMPLETED'
                GROUP BY r.user_id, u.display_name, r.display_name, u.subscription_tier
                ORDER BY count DESC
                LIMIT %s
            """, (limit,))
            rows = cur.fetchall()
            return [dict(row) for row in rows]
    finally:
        conn.close()
