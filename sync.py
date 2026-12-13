import hashlib
import json
import os
import re
import sys
from datetime import datetime
from decimal import Decimal

# credentials מ-config.py (מקומי) או environment variables (GitHub Actions)
# תומך במספר מסדים (סניפים): DB_* הוא הראשי, DB2_*/DB3_* אופציונליים — כולם מתאחדים לאותו דשבורד.
try:
    import config as _cfg
except ImportError:
    _cfg = None

def _val(name):
    if _cfg is not None and hasattr(_cfg, name):
        return getattr(_cfg, name)
    return os.environ.get(name)

def _load_databases():
    dbs = []
    for prefix in ('DB', 'DB2', 'DB3', 'DB4'):
        srv = _val(prefix + '_SERVER')
        if not srv:
            continue
        dbs.append({
            'server':   srv,
            'name':     _val(prefix + '_NAME'),
            'user':     _val(prefix + '_USER'),
            'password': _val(prefix + '_PASSWORD'),
            'label':    _val(prefix + '_LABEL'),   # תווית סניף (אופציונלי) — למניעת התנגשות שמות חנויות
        })
    if not dbs:
        raise RuntimeError("לא הוגדרו פרטי חיבור ל-DB (DB_SERVER וכו')")
    return dbs

DATABASES = _load_databases()

def _connect(cfg):
    """חיבור לDB — pyodbc על Windows, pymssql על Linux (GitHub Actions)"""
    try:
        import pyodbc
        CONN_STR = (f"DRIVER={{SQL Server}};SERVER={cfg['server']};DATABASE={cfg['name']};"
                    f"UID={cfg['user']};PWD={cfg['password']};Connection Timeout=15;")
        return pyodbc.connect(CONN_STR, timeout=15)
    except Exception:
        import pymssql
        return pymssql.connect(server=cfg['server'], user=cfg['user'],
                               password=cfg['password'], database=cfg['name'],
                               timeout=15, login_timeout=15)

BARCODE_RE = re.compile(r'^(\d{2})([A-Za-z]+)(\d{2})([A-Za-z0-9]{2})(.+)$', re.IGNORECASE)

# מחירון עלות ידני — אופציונלי. ריק = משתמשים בעלות מה-DB (AVGCost).
# אפשר למלא בעתיד לפי מחירון הספק של חסידיש: [('שם מוצר', מחיר), ...]
PRICE_LIST = []

def extract_size(barcode):
    m = BARCODE_RE.match(str(barcode or '').strip())
    return m.group(5) if m else ''

def _kdf_users(users_list, cache_path):
    """אבטחה 13/12/2026: במקום SHA-256 חשוף – PBKDF2-SHA256 עם salt אקראי לכל משתמש (150k סבבים).
    המאמת = PBKDF2(sha256hex(סיסמה)). קובץ ה-cache נשמר רק בשרת (0600), מחוץ לתיקיית האתר."""
    import os as _os, json as _json, hashlib as _hl
    try:
        cache = _json.load(open(cache_path, encoding='utf-8'))
    except Exception:
        cache = {}
    out, keep = [], {}
    for u in users_list:
        u = dict(u)
        if u.get('kdf') == 'pbkdf2':
            out.append(u); continue
        h = str(u.get('hash') or '')
        c = cache.get(h)
        if not c:
            salt = _os.urandom(16).hex()
            c = {'salt': salt, 'it': 150000,
                 'v': _hl.pbkdf2_hmac('sha256', h.encode(), bytes.fromhex(salt), 150000).hex()}
        keep[h] = c
        u.update(hash=c['v'], salt=c['salt'], it=c['it'], kdf='pbkdf2')
        out.append(u)
    try:
        fd = _os.open(cache_path, _os.O_WRONLY | _os.O_CREAT | _os.O_TRUNC, 0o600)
        with _os.fdopen(fd, 'w', encoding='utf-8') as f:
            _json.dump(keep, f)
        _os.chmod(cache_path, 0o600)
    except Exception as e:
        print('kdf cache write failed:', e)
    return out


def q(cur, sql, params=None):
    cur.execute(sql, params or [])
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]

def serial(obj):
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, datetime):
        return obj.strftime("%Y-%m-%d %H:%M")
    return str(obj)

ONHAND_CTE = """
    WITH OnHand AS (
        SELECT ItemID, StoreID, ISNULL(OnHand, 0) AS Qty
        FROM ItemStore
        WHERE Status > -1
    )
"""

def build_db(conn):
    cur = conn.cursor()

    # מטריאליזציה של OnHand פעם אחת ל-#temp — במקום להריץ את ה-CTE הכבד בכל שאילתה
    # (אותו דפוס כמו בדשבורד הראשי; ~97% פחות עומס על שרת ARNET המשותף)
    print("  Materializing #OnHand...")
    cur.execute("IF OBJECT_ID('tempdb..#OnHand') IS NOT NULL DROP TABLE #OnHand;")
    cur.execute(ONHAND_CTE + " SELECT ItemID, StoreID, Qty INTO #OnHand FROM OnHand;")
    cur.execute("CREATE INDEX ix_onhand ON #OnHand (ItemID, StoreID);")

    print("  Store summary...")
    store_summary = q(cur, f"""
        SELECT
            st.StoreName,
            st.Code AS StoreCode,
            COUNT(*) AS TotalSKUs,
            SUM(CASE WHEN oh.Qty > 0  THEN 1 ELSE 0 END) AS InStock,
            SUM(CASE WHEN oh.Qty = 0  THEN 1 ELSE 0 END) AS ZeroStock,
            SUM(CASE WHEN ist.ReorderPoint IS NOT NULL AND oh.Qty >= 0
                      AND oh.Qty <= ist.ReorderPoint AND ist.ReorderPoint > 0
                      THEN 1 ELSE 0 END) AS LowStock,
            CAST(SUM(CASE WHEN oh.Qty > 0 THEN oh.Qty ELSE 0 END) AS DECIMAL(18,1)) AS TotalUnits,
            CAST(SUM(CASE WHEN oh.Qty > 0 THEN oh.Qty * ISNULL(ist.AVGCost, 0) ELSE 0 END)
                 AS DECIMAL(18,0)) AS StockValue
        FROM #OnHand oh
        JOIN Store st ON oh.StoreID = st.StoreID AND st.Status = 1
        JOIN ItemStore ist ON oh.ItemID = ist.ItemID AND oh.StoreID = ist.StoreID
        JOIN ItemMain im ON oh.ItemID = im.ItemID AND im.Status = 1
        LEFT JOIN Department d ON im.DepartmentID1 = d.DepartmentID
        WHERE ISNULL(d.Name, '') NOT IN (N'כללי')
          AND im.Name NOT LIKE N'%כללי%'
          AND im.BarcodeNumber NOT IN ('180','240')
        GROUP BY st.StoreID, st.StoreName, st.Code, st.Sort
        ORDER BY st.Sort
    """)

    print("  Low stock items...")
    low_stock = q(cur, f"""
        SELECT TOP 300
            im.Name, im.BarcodeNumber, im.ModelNumber,
            st.StoreName,
            CAST(oh.Qty AS DECIMAL(18,1)) AS OnHand,
            CAST(ist.ReorderPoint AS DECIMAL(18,1)) AS ReorderPoint,
            CAST(COALESCE(NULLIF(ist.AVCostWithoutTax, 0), NULLIF(ist.CostWithoutTax, 0), NULLIF(ist.AVGCost / 1.18, 0)) AS DECIMAL(18,2)) AS Price,
            d.Name AS Department
        FROM #OnHand oh
        JOIN ItemStore ist ON oh.ItemID = ist.ItemID AND oh.StoreID = ist.StoreID
        JOIN ItemMain im ON oh.ItemID = im.ItemID AND im.Status = 1
        JOIN Store st ON oh.StoreID = st.StoreID AND st.Status = 1
        LEFT JOIN Department d ON im.DepartmentID1 = d.DepartmentID
        WHERE ist.ReorderPoint IS NOT NULL AND ist.ReorderPoint > 0
          AND oh.Qty >= 0 AND oh.Qty <= ist.ReorderPoint
          AND ISNULL(d.Name, '') NOT IN (N'כללי')
          AND im.Name NOT LIKE N'%כללי%'
          AND im.BarcodeNumber NOT IN ('180','240')
        ORDER BY (oh.Qty - ist.ReorderPoint) ASC, st.Sort
    """)

    print("  Department breakdown...")
    by_department = q(cur, f"""
        SELECT
            ISNULL(d.Name, N'ללא מחלקה') AS Department,
            st.StoreName,
            SUM(CASE WHEN oh.Qty > 0 THEN 1 ELSE 0 END) AS InStock,
            CAST(SUM(CASE WHEN oh.Qty > 0 THEN oh.Qty ELSE 0 END) AS DECIMAL(18,1)) AS TotalUnits,
            CAST(SUM(CASE WHEN oh.Qty > 0 THEN oh.Qty * ISNULL(ist.AVGCost, 0) ELSE 0 END)
                 AS DECIMAL(18,0)) AS Value
        FROM #OnHand oh
        JOIN ItemStore ist ON oh.ItemID = ist.ItemID AND oh.StoreID = ist.StoreID
        JOIN ItemMain im ON oh.ItemID = im.ItemID AND im.Status = 1
        JOIN Store st ON oh.StoreID = st.StoreID AND st.Status = 1
        LEFT JOIN Department d ON im.DepartmentID1 = d.DepartmentID
        WHERE oh.Qty > 0
          AND ISNULL(d.Name, '') NOT IN (N'כללי')
          AND im.Name NOT LIKE N'%כללי%'
          AND im.BarcodeNumber NOT IN ('180','240')
        GROUP BY d.Name, st.StoreName, st.Sort
        HAVING SUM(oh.Qty) > 0
        ORDER BY SUM(oh.Qty * ISNULL(ist.AVGCost, 0)) DESC
    """)

    print("  Search items...")
    flat_items = q(cur, f"""
        SELECT
            im.Name,
            im.BarcodeNumber,
            im.ModelNumber,
            st.StoreName,
            CAST(oh.Qty AS DECIMAL(18,1)) AS Qty,
            d.Name AS Department,
            CAST(COALESCE(NULLIF(ist.AVCostWithoutTax, 0), NULLIF(ist.CostWithoutTax, 0), NULLIF(ist.AVGCost / 1.18, 0)) AS DECIMAL(18,2)) AS Price
        FROM #OnHand oh
        JOIN ItemStore ist ON oh.ItemID = ist.ItemID AND oh.StoreID = ist.StoreID
        JOIN ItemMain im ON oh.ItemID = im.ItemID AND im.Status = 1
        JOIN Store st ON oh.StoreID = st.StoreID AND st.Status = 1
        LEFT JOIN Department d ON im.DepartmentID1 = d.DepartmentID
        WHERE oh.Qty > 0
          AND ISNULL(d.Name, '') NOT IN (N'כללי')
          AND im.Name NOT LIKE N'%כללי%'
          AND im.BarcodeNumber NOT IN ('180','240')
    """)

    # Group by barcode → one item with per-store quantities
    item_map = {}
    for row in flat_items:
        bc = str(row['BarcodeNumber'] or '').strip() or row['Name']
        if bc not in item_map:
            item_map[bc] = {
                'n': row['Name'],
                'b': row['BarcodeNumber'] or '',
                'mn': row['ModelNumber'] or '',
                'd': row['Department'] or '',
                'p': 0,
                's': {},
                'q': 0,
            }
        qty   = float(row['Qty'] or 0)
        price = float(row['Price'] or 0)
        item_map[bc]['s'][row['StoreName']] = qty
        item_map[bc]['q'] += qty
        # שמור את המחיר הגבוה ביותר שנמצא (כמה סניפים — עלות שונה; חלקם 0)
        if price > item_map[bc]['p']:
            item_map[bc]['p'] = price

    # --- מילוי מחירים חסרים לפי ברקוד ---
    # ברקוד: YY + עונה + דגם + צבע + מידה  (e.g. 25W0303M40)
    # רמה 1 — מפתח מלא (שנה+עונה+דגם+צבע): אותה שנה, אותו דגם וצבע
    # רמה 2 — מפתח ללא שנה (עונה+דגם+צבע): אותו דגם גם משנים אחרות
    # רמה 1: שנה+עונה+דגם+צבע  (25W0303)
    # רמה 2: עונה+דגם+צבע ללא שנה  (W0303)
    # רמה 3: דגם+צבע בלבד  (0303) — ללא שנה ועונה
    MODEL_FULL_RE    = re.compile(r'^(\d{2}[A-Za-z]+\d{2}[A-Za-z0-9]{2})', re.IGNORECASE)
    MODEL_NOYEAR_RE  = re.compile(r'^\d{2}([A-Za-z]+\d{2}[A-Za-z0-9]{2})', re.IGNORECASE)
    MODEL_NOSEAS_RE  = re.compile(r'^\d{2}[A-Za-z]+(\d{2}[A-Za-z0-9]{2})',  re.IGNORECASE)

    def build_price_map(key_re):
        pm = {}
        for item in item_map.values():
            if item['p'] > 0 and item['b']:
                m = key_re.match(str(item['b']).strip())
                if m and item['p'] > pm.get(m.group(1), 0):
                    pm[m.group(1)] = item['p']
        return pm

    price_full   = build_price_map(MODEL_FULL_RE)
    price_noyear = build_price_map(MODEL_NOYEAR_RE)
    price_noseas = build_price_map(MODEL_NOSEAS_RE)

    filled = 0
    for item in item_map.values():
        if item['p'] == 0 and item['b']:
            bc = str(item['b']).strip()
            m1 = MODEL_FULL_RE.match(bc)
            m2 = MODEL_NOYEAR_RE.match(bc)
            m3 = MODEL_NOSEAS_RE.match(bc)
            p = (price_full.get(m1.group(1))   if m1 else None) or \
                (price_noyear.get(m2.group(1))  if m2 else None) or \
                (price_noseas.get(m3.group(1))  if m3 else None)
            if p:
                item['p'] = p
                filled += 1
    print(f"  Price fill from barcode model: {filled} items filled")

    # --- מחירון ידני גובר על הכל (לפי שם מוצר) ---
    filled_pl = 0
    for item in item_map.values():
        name = item['n']
        for pl_name, pl_price in PRICE_LIST:
            if pl_name in name:
                item['p'] = pl_price
                filled_pl += 1
                break
    print(f"  Price override from price list: {filled_pl} items")

    # --- חישוב שווי מלאי מתוקן בפייתון לפי מחירון ---
    # מחליף את ערכי AVGCost שמגיעים מה-DB (לרוב 0 או נמוך)
    store_value_corrected = {}       # {store_name: float}
    dept_store_value_corrected = {}  # {(dept, store): float}
    for item in item_map.values():
        p = item['p']
        if p <= 0:
            continue
        dept = item['d'] or 'ללא מחלקה'
        for store, qty in item['s'].items():
            if qty > 0:
                store_value_corrected[store] = \
                    store_value_corrected.get(store, 0.0) + qty * p
                ds_key = (dept, store)
                dept_store_value_corrected[ds_key] = \
                    dept_store_value_corrected.get(ds_key, 0.0) + qty * p

    # עדכון store_summary — החלף StockValue מ-SQL בחישוב הנכון
    for s in store_summary:
        sv = store_value_corrected.get(s['StoreName'], 0)
        if sv > 0:
            s['StockValue'] = round(sv)

    # עדכון by_department — החלף Value
    for row in by_department:
        sv = dept_store_value_corrected.get((row['Department'], row['StoreName']), 0)
        if sv > 0:
            row['Value'] = round(sv)

    total_corrected = sum(store_value_corrected.values())
    print(f"  StockValue מתוקן: סה\"כ {total_corrected:,.0f} ₪")

    search_items = list(item_map.values())

    print("  Sales by group/size/month...")
    sales_raw = q(cur, f"""
        SELECT
            im.Name,
            im.BarcodeNumber,
            ISNULL(d.Name, N'ללא מחלקה') AS Department,
            ISNULL(ig.ItemGroupName, N'ללא קבוצה') AS GroupName,
            st.StoreName,
            CONVERT(VARCHAR(7), t.SaleTime, 120) AS YearMonth,
            SUM(te.Qty) AS QtySold
        FROM TransactionEntry te
        JOIN [Transaction] t ON te.TransactionID = t.TransactionID
        JOIN ItemStore ist ON ist.ItemStoreID = te.ItemStoreID
        JOIN ItemMain im ON im.ItemID = ist.ItemID AND im.Status = 1
        JOIN Store st ON t.StoreID = st.StoreID AND st.Status = 1
        LEFT JOIN Department d ON im.DepartmentID1 = d.DepartmentID
        LEFT JOIN (
            SELECT ItemID, ItemGroupID,
                   ROW_NUMBER() OVER (PARTITION BY ItemID ORDER BY CASE WHEN IsMainGroup=1 THEN 0 ELSE 1 END) AS rn
            FROM ItemToGroup WHERE Status = 1
        ) itg ON itg.ItemID = im.ItemID AND itg.rn = 1
        LEFT JOIN ItemGroup ig ON ig.ItemGroupID = itg.ItemGroupID AND ig.Status = 1
        WHERE te.Status > -1 AND t.Status > -1 AND ist.Status > -1
          AND te.TransactionEntryType NOT IN (4, 10, 12, 16)
          AND t.SaleTime >= DATEADD(MONTH, -13, GETDATE())
          AND ISNULL(d.Name, '') NOT IN (N'כללי')
          AND im.Name NOT LIKE N'%כללי%'
          AND im.BarcodeNumber NOT IN ('180','240')
        GROUP BY im.Name, im.BarcodeNumber, d.Name, ig.ItemGroupName,
                 st.StoreName, CONVERT(VARCHAR(7), t.SaleTime, 120)
    """)

    # Process sales: extract size & model code from barcode
    sales_map = {}
    for row in sales_raw:
        bc = str(row['BarcodeNumber'] or '').strip()
        m = BARCODE_RE.match(bc)
        size = m.group(5) if m else ''
        mc   = m.group(4) if m else ''
        key = (row['YearMonth'], row['Department'], row['GroupName'],
               row['Name'].strip(), mc, size, row['StoreName'])
        if key not in sales_map:
            sales_map[key] = 0.0
        sales_map[key] += float(row['QtySold'] or 0)

    sales_items = [
        {'ym': ym, 'dept': dept, 'g': group, 'n': name,
         'mc': mc, 'sz': size, 'st': store, 'q': round(qty)}
        for (ym, dept, group, name, mc, size, store), qty in sales_map.items()
        if qty > 0
    ]

    print("  Reports by group/size...")
    report_raw = q(cur, f"""
        SELECT
            im.Name,
            im.BarcodeNumber,
            ISNULL(d.Name, N'ללא מחלקה') AS Department,
            ISNULL(ig.ItemGroupName, N'ללא קבוצה') AS GroupName,
            st.StoreName,
            CAST(SUM(oh.Qty) AS DECIMAL(18,1)) AS Qty
        FROM #OnHand oh
        JOIN ItemStore ist ON oh.ItemID = ist.ItemID AND oh.StoreID = ist.StoreID
        JOIN ItemMain im ON oh.ItemID = im.ItemID AND im.Status = 1
        JOIN Store st ON oh.StoreID = st.StoreID AND st.Status = 1
        LEFT JOIN Department d ON im.DepartmentID1 = d.DepartmentID
        LEFT JOIN (
            SELECT ItemID, ItemGroupID,
                   ROW_NUMBER() OVER (PARTITION BY ItemID ORDER BY CASE WHEN IsMainGroup=1 THEN 0 ELSE 1 END) AS rn
            FROM ItemToGroup WHERE Status = 1
        ) itg ON itg.ItemID = im.ItemID AND itg.rn = 1
        LEFT JOIN ItemGroup ig ON ig.ItemGroupID = itg.ItemGroupID AND ig.Status = 1
        WHERE oh.Qty >= 0
          AND ISNULL(d.Name, '') NOT IN (N'כללי')
          AND im.Name NOT LIKE N'%כללי%'
          AND im.BarcodeNumber NOT IN ('180','240')
        GROUP BY im.Name, im.BarcodeNumber, d.Name, ig.ItemGroupName, st.StoreName, st.Sort
        ORDER BY st.Sort
    """)

    # Aggregate by (dept, group, name, size) — combine multiple barcodes/years
    report_map = {}
    for row in report_raw:
        bc = str(row['BarcodeNumber'] or '').strip()
        m = BARCODE_RE.match(bc)
        size = m.group(5) if m else ''
        mc   = m.group(4) if m else ''
        key = (row['Department'], row['GroupName'], row['Name'].strip(), mc, size)
        if key not in report_map:
            report_map[key] = {'stores': {}, 'total': 0.0}
        qty = float(row['Qty'] or 0)
        store = row['StoreName']
        report_map[key]['stores'][store] = report_map[key]['stores'].get(store, 0.0) + qty
        report_map[key]['total'] += qty

    report_items = [
        {'dept': dept, 'g': group, 'n': name, 'mc': mc, 'sz': size,
         's': data['stores'], 'q': data['total']}
        for (dept, group, name, mc, size), data in report_map.items()
    ]

    # ── Users (from Arnet) ──
    print("  Users...")
    STORE_CODE_MAP = {1: 'סניף ראשי', 2: 'חסידיש בית שמש', 3: 'חסידיש בני ברק'}
    cur.execute("""
        SELECT
            u.UserNo,
            CAST(u.UserName AS NVARCHAR(200)) AS UserName,
            u.Password,
            LTRIM(RTRIM(ISNULL(CAST(u.UserFName AS NVARCHAR(200)),'') + N' ' + ISNULL(CAST(u.UserLName AS NVARCHAR(200)),''))) AS FullName,
            CAST(u.IsSuperAdmin AS INT) AS IsAdmin,
            u.RoleID,
            (SELECT TOP 1 st2.Code
             FROM UserStore us2
             JOIN Store st2 ON us2.StoreID = st2.StoreID
             WHERE us2.UserID = u.UserId
             ORDER BY st2.Code) AS StoreCode
        FROM Users u
        WHERE u.IsUser = 1
        ORDER BY u.UserNo
    """)
    users_list = []
    for row in cur.fetchall():
        user_no, user_name, password, full_name, is_admin, role_id, store_code = row
        display  = (full_name or '').strip() or str(user_name or user_no or '')
        pwd_str  = str(password or '').strip()
        pwd_hash = hashlib.sha256(pwd_str.encode('utf-8')).hexdigest()
        role     = 'mgmt' if is_admin else 'emp'
        try:
            sc = int(store_code) if store_code is not None else 0
        except (ValueError, TypeError):
            sc = 0
        store = STORE_CODE_MAP.get(sc, '')
        users_list.append({
            'no':      str(user_no  or '').strip(),
            'display': display,
            'user':    str(user_name or '').strip(),
            'hash':    pwd_hash,
            'role':    role,
            'store':   store,
        })

    return {
        'store_summary': store_summary,
        'low_stock':     low_stock,
        'by_department': by_department,
        'search_items':  search_items,
        'report_items':  report_items,
        'sales_items':   sales_items,
        'users_list':    users_list,
    }


# --- מחירון מכירה לבוט הוואטסאפ (חסידיש אינה מתחזקת מלאי, לכן search.json ריק) ---
# שאילתה קלה (בלי OnHand), ורצה רק כשהקובץ ישן מ-12 שעות — כדי לא להעמיס על ARNET.
PRICES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'prices.json')  # מחוץ ל-docs: לא נחשף לאינטרנט
PRICES_MAX_AGE = 12 * 3600


def prices_stale():
    try:
        return (datetime.now().timestamp() - os.path.getmtime(PRICES_FILE)) > PRICES_MAX_AGE
    except OSError:
        return True


def build_prices(conn, store_label):
    cur = conn.cursor()
    rows = q(cur, """
        SELECT im.Name, im.BarcodeNumber, d.Name AS Department, MAX(ist.Price) AS SellPrice
        FROM ItemMain im
        JOIN ItemStore ist ON ist.ItemID = im.ItemID
        LEFT JOIN Department d ON im.DepartmentID1 = d.DepartmentID
        WHERE im.Status = 1 AND ist.Price > 0
          AND im.Name NOT LIKE N'%כללי%'
        GROUP BY im.Name, im.BarcodeNumber, d.Name
    """)
    return [{'n': (r['Name'] or '').strip(), 'b': r['BarcodeNumber'] or '', 'd': r['Department'] or '',
             'sp': float(r['SellPrice'] or 0), 'st': store_label} for r in rows]


def relabel(part, label):
    """מתייג סניף כחנות עצמאית בשם התווית, כדי שלא יתנגש עם סניפים אחרים."""
    for s in part['store_summary']:
        s['StoreName'] = label
    for s in part['by_department']:
        s['StoreName'] = label
    for it in part['sales_items']:
        it['st'] = label
    for it in part['search_items']:
        it['s'] = {label: sum(it['s'].values())}
    for it in part['report_items']:
        it['s'] = {label: sum(it['s'].values())}
    for u in part['users_list']:
        u['store'] = label
    return part


def main():
    merged = {'store_summary': [], 'low_stock': [], 'by_department': [],
              'search_items': [], 'report_items': [], 'sales_items': [], 'users_list': []}
    do_prices = prices_stale()
    price_items = []
    for cfg in DATABASES:
        print(f"Connecting to {cfg['name']}@{cfg['server']} ...")
        conn = _connect(cfg)
        try:
            part = build_db(conn)
            if do_prices:
                try:
                    price_items.extend(build_prices(conn, cfg.get('label') or 'חסידיש'))
                except Exception as e:
                    print('  prices skipped:', e)
        finally:
            try: conn.close()
            except Exception: pass
        if cfg.get('label'):
            part = relabel(part, cfg['label'])
        for k in merged:
            merged[k].extend(part[k])
        print(f"  ✓ {cfg['name']}: {len(part['sales_items'])} sales rows, {len(part['store_summary'])} stores")

    # dedupe users by (user, hash) — מונע כפילות אם אותו אדם קיים בשני סניפים
    seen = set(); uniq = []
    for u in merged['users_list']:
        key = (u['user'], u['hash'])
        if key in seen:
            continue
        seen.add(key); uniq.append(u)
    merged['users_list'] = uniq

    os.makedirs("docs", exist_ok=True)
    main_data = {
        "last_updated": datetime.now().strftime("%d/%m/%Y %H:%M"),
        "store_summary": merged['store_summary'],
        "low_stock": merged['low_stock'],
        "by_department": merged['by_department'],
    }
    with open("docs/data.json", "w", encoding="utf-8") as f:
        json.dump(main_data, f, ensure_ascii=False, default=serial)
    with open("docs/search.json", "w", encoding="utf-8") as f:
        json.dump(merged['search_items'], f, ensure_ascii=False, default=serial)
    with open("docs/reports.json", "w", encoding="utf-8") as f:
        json.dump(merged['report_items'], f, ensure_ascii=False, default=serial)
    with open("docs/sales.json", "w", encoding="utf-8") as f:
        json.dump(merged['sales_items'], f, ensure_ascii=False, default=serial)
    try:  # משתמשים נוספים שאינם ב-ARNET (extra_users.json בשרת, מחוץ ל-git)
        _extra = json.load(open('/opt/chasidish-dash/extra_users.json', encoding='utf-8'))
        merged['users_list'].extend(u for u in _extra if not any(x.get('user') == u.get('user') and x.get('hash') == u.get('hash') for x in merged['users_list']))
    except Exception as _e:
        print('extra_users skipped:', _e)
    with open("docs/users.json", "w", encoding="utf-8") as f:
        json.dump(_kdf_users(merged['users_list'], '/opt/chasidish-dash/users_kdf_cache.json'), f, ensure_ascii=False)

    if do_prices and price_items:
        os.makedirs(os.path.dirname(PRICES_FILE), exist_ok=True)
        tmp = PRICES_FILE + '.tmp'
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({'synced': datetime.now().strftime("%d/%m/%Y %H:%M"), 'items': price_items}, f, ensure_ascii=False)
        os.replace(tmp, PRICES_FILE)
        print(f"  prices: {len(price_items)} items")

    print(f"Done. {len(merged['search_items'])} search | {len(merged['report_items'])} report | {len(merged['sales_items'])} sales rows")
    for s in merged['store_summary']:
        print(f"  {s['StoreName']}: {s['InStock']} in stock / {int(s['TotalUnits'])} units / {int(s['StockValue']):,}")

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        err = str(e)
        # שגיאת חיבור לDB — בדוק כמה זמן הנתונים לא עודכנו
        if any(x in err for x in ('20009', 'connect', 'Connection timed out',
                                   'unavailable', 'does not exist', 'timeout',
                                   'OperationalError')):
            import time
            data_file = 'docs/data.json'
            if os.path.exists(data_file):
                age_hours = (time.time() - os.path.getmtime(data_file)) / 3600
                if age_hours > 2:
                    print(f"[ALERT] DB unavailable כבר {age_hours:.1f} שעות! שולח התראה.")
                    raise  # נכשל → GitHub שולח מייל
            print(f"[SKIP] DB unavailable (פחות מ-2 שעות) — {err[:120]}")
            print("Sync skipped. No files written. Exiting with code 0.")
            sys.exit(0)
        raise
