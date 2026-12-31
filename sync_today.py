import json, sys, os
from datetime import datetime
from collections import defaultdict
sys.stdout.reconfigure(encoding='utf-8')

# credentials מ-config.py (מקומי) או environment variables (GitHub Actions)
# תומך במספר מסדים (סניפים): DB_* ראשי, DB2_*/DB3_* אופציונליים — מתאחדים לאותו דשבורד.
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
        dbs.append({'server': srv, 'name': _val(prefix + '_NAME'),
                    'user': _val(prefix + '_USER'), 'password': _val(prefix + '_PASSWORD'),
                    'label': _val(prefix + '_LABEL')})
    if not dbs:
        raise RuntimeError("לא הוגדרו פרטי חיבור ל-DB")
    return dbs

DATABASES = _load_databases()

def _connect(cfg):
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


def collect(conn):
    """מריץ את כל השאילתות על מסד אחד ומחזיר את הנתונים הגולמיים."""
    cur = conn.cursor()

    # ── 1. לפי סניף × יום ──
    cur.execute("""
        SELECT
            CONVERT(VARCHAR(10), t.SaleTime, 23)  AS SaleDate,
            st.StoreName,
            ISNULL(SUM(t.Total), 0)               AS TotalSales,
            COUNT(DISTINCT t.TransactionID)       AS Transactions
        FROM [Transaction] t
        JOIN Store st ON t.StoreID = st.StoreID AND st.Status=1
        WHERE t.Status > -1
          AND t.TransactionType NOT IN (14, 21)
        GROUP BY CONVERT(VARCHAR(10), t.SaleTime, 23), st.StoreID, st.StoreName
        ORDER BY SaleDate, st.StoreName
    """)
    cols = [d[0] for d in cur.description]
    stores_raw = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in stores_raw:
        r['TotalSales'] = round(float(r['TotalSales']), 2)
        r['Transactions'] = int(r['Transactions'])

    # ── 2. לפי מחלקה × יום ──
    cur.execute("""
        SELECT
            CONVERT(VARCHAR(10), t.SaleTime, 23)  AS SaleDate,
            ISNULL(d.Name, N'ללא מחלקה')          AS Dept,
            SUM(te.Total)                          AS TotalSales
        FROM TransactionEntry te
        JOIN [Transaction] t  ON te.TransactionID = t.TransactionID
        JOIN Store st         ON t.StoreID = st.StoreID AND st.Status=1
        LEFT JOIN Department d ON te.DepartmentID = d.DepartmentID
        WHERE t.Status > -1 AND te.Status > -1
          AND te.TransactionEntryType NOT IN (4,10,12,16)
          AND t.TransactionType NOT IN (14, 21)
        GROUP BY CONVERT(VARCHAR(10), t.SaleTime, 23), d.Name
        ORDER BY SaleDate, TotalSales DESC
    """)
    cols = [d[0] for d in cur.description]
    depts_raw = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in depts_raw:
        r['TotalSales'] = round(float(r['TotalSales']), 2)

    # ── 3. לפי מוכר × יום ──
    cur.execute("""
        SELECT
            CONVERT(VARCHAR(10), t.SaleTime, 23)                           AS SaleDate,
            ISNULL(RTRIM(u.UserFName)+' '+RTRIM(u.UserLName), N'לא ידוע') AS SellerName,
            SUM(t.Total)                                                    AS TotalSales,
            COUNT(DISTINCT t.TransactionID)                                 AS Transactions
        FROM [Transaction] t
        JOIN Store st ON t.StoreID = st.StoreID AND st.Status=1
        LEFT JOIN Users u ON u.UserId = t.SellerID AND u.Status=1
        WHERE t.Status > -1
          AND t.TransactionType NOT IN (14, 21)
        GROUP BY CONVERT(VARCHAR(10), t.SaleTime, 23), u.UserFName, u.UserLName
        ORDER BY SaleDate, TotalSales DESC
    """)
    cols = [d[0] for d in cur.description]
    sellers_raw = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in sellers_raw:
        r['TotalSales'] = round(float(r['TotalSales']), 2)
        r['Transactions'] = int(r['Transactions'])

    # ── 4. סיכום יומי ──
    cur.execute("""
        SELECT
            CONVERT(VARCHAR(10), t.SaleTime, 23)  AS SaleDate,
            ISNULL(SUM(t.Total), 0)               AS TotalSales,
            COUNT(DISTINCT t.TransactionID)       AS Transactions
        FROM [Transaction] t
        JOIN Store st ON t.StoreID = st.StoreID AND st.Status=1
        WHERE t.Status > -1
          AND t.TransactionType NOT IN (14, 21)
        GROUP BY CONVERT(VARCHAR(10), t.SaleTime, 23)
        ORDER BY SaleDate
    """)
    cols = [d[0] for d in cur.description]
    daily = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        d['TotalSales'] = round(float(d['TotalSales']), 2)
        d['Transactions'] = int(d['Transactions'])
        daily.append(d)

    # ── 5. אמצעי תשלום × יום ──
    cur.execute("""
        SELECT SaleDate, StoreName, PayMethod, SUM(TotalAmount) AS TotalAmount, SUM(Cnt) AS Cnt
        FROM (
            SELECT
                CONVERT(VARCHAR(10), t.SaleTime, 23)                        AS SaleDate,
                st.StoreName                                                 AS StoreName,
                ISNULL(tn.TenderNameHe, CAST(te.TenderID AS NVARCHAR(10)))  AS PayMethod,
                te.Amount                                                    AS TotalAmount,
                1                                                            AS Cnt
            FROM TenderEntry te
            JOIN [Transaction] t  ON te.TransactionID = t.TransactionID
            JOIN Store st         ON t.StoreID = st.StoreID AND st.Status=1
            LEFT JOIN Tender tn   ON te.TenderID = tn.TenderID
            WHERE t.Status > -1
              AND te.Status > -1

            UNION ALL

            SELECT
                CONVERT(VARCHAR(10), t.SaleTime, 23)  AS SaleDate,
                st.StoreName                          AS StoreName,
                N'גיפטקארד סימפלי'                    AS PayMethod,
                ABS(tei.Total)                        AS TotalAmount,
                1                                     AS Cnt
            FROM TransactionEntry tei
            JOIN [Transaction] t  ON tei.TransactionID = t.TransactionID
            JOIN Store st         ON t.StoreID = st.StoreID AND st.Status=1
            WHERE t.Status > -1
              AND tei.Status > -1
              AND tei.TransactionEntryType = 18
              AND tei.Total < 0
        ) base
        GROUP BY SaleDate, StoreName, PayMethod
        ORDER BY SaleDate, TotalAmount DESC
    """)
    cols = [d[0] for d in cur.description]
    payments_raw = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in payments_raw:
        r['TotalAmount'] = round(float(r['TotalAmount']), 2)
        r['Cnt'] = int(r['Cnt'])

    # ── 5b. פירוט צ'קים × יום (לדוחות Z של הנה"ח) ──
    cur.execute("""
        SELECT
            CONVERT(VARCHAR(10), t.SaleTime, 23)      AS SaleDate,
            st.StoreName                              AS StoreName,
            te.Amount                                 AS Amount,
            ISNULL(te.No, '')                         AS CheckNo,
            CONVERT(VARCHAR(10), te.CHDueDate, 23)    AS DueDate,
            ISNULL(te.CHBankNo, '')                   AS Bank,
            ISNULL(te.CHBranchNo, '')                 AS Branch,
            ISNULL(te.CHAccountNo, '')                AS Account
        FROM TenderEntry te
        JOIN [Transaction] t ON te.TransactionID = t.TransactionID
        JOIN Store st        ON t.StoreID = st.StoreID AND st.Status=1
        JOIN Tender tn       ON te.TenderID = tn.TenderID
        WHERE t.Status > -1 AND te.Status > -1
          AND tn.TenderNameHe LIKE N'%צ%ק%'
        ORDER BY t.SaleTime
    """)
    cols = [d[0] for d in cur.description]
    checks_raw = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in checks_raw:
        r['Amount'] = round(float(r['Amount']), 2)

    # ── 6. רווחית (אם קיים) ──
    try:
        cur.execute("SELECT Year, Month, Total, Cnt, UpdatedAt FROM RivhitMonthly ORDER BY Year, Month")
        cols = [d[0] for d in cur.description]
        rivhit_raw = [dict(zip(cols, r)) for r in cur.fetchall()]
        for r in rivhit_raw:
            r['Total'] = round(float(r['Total']), 2)
            r['Cnt']   = int(r['Cnt'])
            if r['UpdatedAt']:
                r['UpdatedAt'] = r['UpdatedAt'].strftime('%d/%m/%Y %H:%M')
    except Exception as e:
        print(f"  רווחית לא זמין: {e}")
        rivhit_raw = []

    # ── 6b. חשבוניות רווחית ──
    try:
        cur.execute("""
            SELECT
                CONVERT(VARCHAR(10), HenDate, 23) AS HenDate,
                HenType, HenTypeName, HenNum, CustName, TtlMam, TtlWith,
                Sgira, SgiraSchum, ISNULL(Commnts, '') AS Commnts,
                CONVERT(VARCHAR(16), UpdatedAt, 120) AS UpdatedAt
            FROM RivhitInvoices
            ORDER BY HenDate DESC
        """)
        cols = [d[0] for d in cur.description]
        rivhit_invoices_raw = [dict(zip(cols, r)) for r in cur.fetchall()]
        for r in rivhit_invoices_raw:
            r['TtlMam']     = round(float(r['TtlMam'] or 0), 2)
            r['TtlWith']    = round(float(r['TtlWith'] or 0), 2)
            r['SgiraSchum'] = round(float(r['SgiraSchum'] or 0), 2)
            r['Sgira']      = int(r['Sgira'] or 0)
            r['HenNum']     = int(r['HenNum'])
            r['HenType']    = int(r['HenType'])
    except Exception as e:
        print(f"  חשבוניות רווחית לא זמין: {e}")
        rivhit_invoices_raw = []

    # ── 7. חשבוניות ספקים ──
    try:
        cur.execute("""
            SELECT
                CONVERT(VARCHAR(7), sd.DateT, 120)           AS YearMonth,
                ISNULL(sup.Name, N'ללא ספק')                 AS SupplierName,
                CASE sd.Type
                    WHEN 1 THEN N'חשבון' WHEN 2 THEN N'החזרה'
                    WHEN 3 THEN N'חיוב'  WHEN 4 THEN N'זיכוי'
                    ELSE CAST(sd.Type AS NVARCHAR(10))
                END                                           AS DocType,
                COUNT(DISTINCT sd.ID)                         AS DocCount,
                CAST(SUM(ISNULL(sde.ExtPrice, sde.Cost * sde.Qty)) AS DECIMAL(18,2)) AS TotalAmount
            FROM SuppliersDocs sd
            JOIN SuppliersDocsEntry sde ON sde.ID = sd.ID AND sde.Status > 0
            LEFT JOIN Supplier sup      ON sd.SupplierID = sup.SupplierID
            WHERE sd.Status > 0
              AND sd.Type NOT IN (5, 6)
              AND sd.DocStatus IN (7, 8, 9, 10)
              AND sd.DateT >= DATEADD(YEAR, -3, GETDATE())
            GROUP BY CONVERT(VARCHAR(7), sd.DateT, 120), sup.Name, sd.Type
            ORDER BY YearMonth DESC, TotalAmount DESC
        """)
        cols = [d[0] for d in cur.description]
        sup_monthly_raw = [dict(zip(cols, r)) for r in cur.fetchall()]
        for r in sup_monthly_raw:
            r['TotalAmount'] = round(float(r['TotalAmount'] or 0), 2)
            r['DocCount']    = int(r['DocCount'])

        cur.execute("""
            SELECT
                CONVERT(VARCHAR(10), sd.DateT, 23)            AS DocDate,
                ISNULL(sup.Name, N'ללא ספק')                  AS SupplierName,
                ISNULL(sd.No, N'')                             AS DocNumber,
                CASE sd.Type
                    WHEN 1 THEN N'חשבון' WHEN 2 THEN N'החזרה'
                    WHEN 3 THEN N'חיוב'  WHEN 4 THEN N'זיכוי'
                    ELSE CAST(sd.Type AS NVARCHAR(10))
                END                                            AS DocType,
                ISNULL(st.StoreName, N'')                      AS StoreName,
                sd.IsPaid                                      AS IsPaid,
                CAST(ISNULL(sd.AmountPay, 0) AS DECIMAL(18,2)) AS AmountPay,
                COUNT(sde.ID)                                  AS LineCount,
                CAST(SUM(sde.Qty) AS DECIMAL(18,1))            AS TotalQty,
                CAST(SUM(ISNULL(sde.ExtPrice, sde.Cost * sde.Qty)) AS DECIMAL(18,2)) AS TotalAmount
            FROM SuppliersDocs sd
            JOIN SuppliersDocsEntry sde ON sde.ID = sd.ID AND sde.Status > 0
            LEFT JOIN Supplier sup      ON sd.SupplierID = sup.SupplierID
            LEFT JOIN Store st          ON sd.StoreID = st.StoreID
            WHERE sd.Status > 0
              AND sd.Type NOT IN (5, 6)
              AND sd.DocStatus IN (7, 8, 9, 10)
              AND sd.DateT >= DATEADD(MONTH, -14, GETDATE())
            GROUP BY sd.DateT, sup.Name, sd.No, sd.Type, st.StoreName, sd.IsPaid, sd.AmountPay
            ORDER BY sd.DateT DESC
        """)
        cols = [d[0] for d in cur.description]
        sup_docs_raw = [dict(zip(cols, r)) for r in cur.fetchall()]
        for r in sup_docs_raw:
            r['TotalAmount'] = round(float(r['TotalAmount'] or 0), 2)
            r['TotalQty']    = round(float(r['TotalQty'] or 0), 1)
            r['AmountPay']   = round(float(r['AmountPay'] or 0), 2)
            r['LineCount']   = int(r['LineCount'])
            r['IsPaid']      = int(r['IsPaid'] or 0)
    except Exception as e:
        print(f"  ספקים לא זמין: {e}")
        sup_monthly_raw = []
        sup_docs_raw    = []

    # ── 8. שעות פעילות ──
    cur.execute("""
        SELECT
            DATEPART(HOUR, t.SaleTime)          AS Hour,
            st.StoreName,
            COUNT(DISTINCT t.TransactionID)     AS Transactions,
            CAST(ISNULL(SUM(t.Total),0) AS DECIMAL(18,2)) AS TotalSales
        FROM [Transaction] t
        JOIN Store st ON t.StoreID = st.StoreID AND st.Status=1
        WHERE t.Status > -1
          AND t.TransactionType NOT IN (14, 21)
          AND t.SaleTime >= DATEADD(DAY, -90, GETDATE())
        GROUP BY DATEPART(HOUR, t.SaleTime), st.StoreID, st.StoreName
        ORDER BY Hour, st.StoreName
    """)
    cols = [d[0] for d in cur.description]
    hours_raw = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        d['Hour']         = int(d['Hour'])
        d['Transactions'] = int(d['Transactions'])
        d['TotalSales']   = round(float(d['TotalSales']), 2)
        hours_raw.append(d)

    # ── 9. שעות עבודה (שעון נוכחות PresenceView) — כל זוגות כניסה/יציאה, 400 יום אחורה (13 חודשים) ──
    # Name/UserNo כ-CAST ל-NVARCHAR כדי למנוע ג'יבריש עברית ב-pymssql (סנכרון ענן)
    presence_raw = []
    try:
        cur.execute("""
            SELECT pv.UserID,
                   CAST(pv.Name AS NVARCHAR(200))   AS Name,
                   CAST(pv.UserNo AS NVARCHAR(50))  AS UserNo,
                   st.StoreName,
                   CAST(pv.PreDate AS DATE)         AS PreDate,
                   pv.Login1, pv.Logout1, pv.Login2, pv.Logout2, pv.Login3, pv.Logout3,
                   pv.Login4, pv.Logout4, pv.Login5, pv.Logout5, pv.Login6, pv.Logout6
            FROM PresenceView pv
            JOIN Store st ON st.StoreID = pv.StoreID AND st.Status = 1
            WHERE pv.PreDate >= DATEADD(DAY, -400, CAST(GETDATE() AS DATE))
            ORDER BY pv.PreDate DESC
        """)
        pcols = [d[0] for d in cur.description]
        def _hm(v):   return v.strftime('%H:%M') if v is not None and hasattr(v, 'strftime') else None
        def _mins(v): return v.hour * 60 + v.minute if v is not None and hasattr(v, 'hour') else None
        for row in cur.fetchall():
            d = dict(zip(pcols, row))
            punches, total_min = [], 0
            for i in range(1, 7):
                li = d.get('Login%d' % i); lo = d.get('Logout%d' % i)
                if li is None and lo is None:
                    continue
                punches.append({'in': _hm(li), 'out': _hm(lo)})
                mi, mo = _mins(li), _mins(lo)
                if mi is not None and mo is not None:
                    diff = mo - mi
                    if diff < 0: diff += 1440   # משמרת שחוצה חצות
                    total_min += diff
            if not punches:
                continue
            pd = d['PreDate']
            presence_raw.append({
                'iso':       pd.strftime('%Y-%m-%d') if hasattr(pd, 'strftime') else str(pd),
                'date':      pd.strftime('%d/%m')    if hasattr(pd, 'strftime') else str(pd),
                'StoreName': d['StoreName'],
                'name':      (d['Name'] or '').strip(),
                'no':        d['UserNo'],
                'uid':       str(d['UserID']),
                'punches':   punches,
                'hours':     round(total_min / 60.0, 2),
            })
    except Exception as e:
        print("PRESENCE_QUERY_ERROR:", repr(e))
        presence_raw = []

    # ── 10. מימושי מבצעים (25 חודשים אחורה) — לכל מבצע × חודש × סניף: כמות + סך הנחה ──
    promo_rows = []
    try:
        cur.execute("""
            SELECT p.ID AS PromoID, CAST(p.Description AS NVARCHAR(200)) AS PromoName, st.StoreName,
                   CONVERT(VARCHAR(7), t.SaleTime, 120) AS YearMonth,
                   SUM(ted.QtyInSale)  AS Qty,
                   SUM(ted.DiscAmount) AS Total
            FROM TEntryDiscount ted
            JOIN TransactionDiscounts td ON td.TDiscountID = ted.TDiscountID
            JOIN TransactionEntry te     ON te.TransactionEntryID = ted.TransactionEntryID
            JOIN [Transaction] t         ON t.TransactionID = te.TransactionID
            JOIN Store st                ON st.StoreID = t.StoreID AND st.Status = 1
            JOIN Promotion p             ON p.ID = td.PromotionID
            WHERE te.Status > -1 AND t.Status > -1
              AND ISNULL(ted.Status,0) > -1 AND ISNULL(td.Status,0) > -1
              AND t.SaleTime >= DATEADD(MONTH, -25, GETDATE())
            GROUP BY p.ID, p.Description, st.StoreName, CONVERT(VARCHAR(7), t.SaleTime, 120)
        """)
        rcols = [d[0] for d in cur.description]
        for row in cur.fetchall():
            d = dict(zip(rcols, row))
            promo_rows.append({
                'id':    d['PromoID'],
                'name':  (d['PromoName'] or '').strip(),
                'ym':    d['YearMonth'],
                'store': d['StoreName'],
                'qty':   float(d['Qty'] or 0),
                'total': float(d['Total'] or 0),
            })
    except Exception as e:
        print("PROMO_QUERY_ERROR:", repr(e))
        promo_rows = []

    return {
        'stores': stores_raw, 'depts': depts_raw, 'sellers': sellers_raw,
        'daily': daily, 'payments': payments_raw, 'hours': hours_raw,
        'checks': checks_raw,
        'rivhit': rivhit_raw, 'rivhit_invoices': rivhit_invoices_raw,
        'sup_monthly': sup_monthly_raw, 'sup_docs': sup_docs_raw,
        'presence': presence_raw, 'promo_rows': promo_rows,
    }


def _merge_sum(rows, key_fields, sum_fields):
    """מאחד שורות לפי key_fields, מסכם את sum_fields."""
    agg = {}
    order = []
    for r in rows:
        k = tuple(r[f] for f in key_fields)
        if k not in agg:
            agg[k] = dict(r); order.append(k)
        else:
            for sf in sum_fields:
                agg[k][sf] = round(agg[k].get(sf, 0) + r.get(sf, 0), 2)
    return [agg[k] for k in order]


def main():
    parts = []
    for cfg in DATABASES:
        print(f"Connecting to {cfg['name']}@{cfg['server']} ...")
        conn = _connect(cfg)
        try:
            part = collect(conn)
        finally:
            try: conn.close()
            except Exception: pass
        if cfg.get('label'):
            lbl = cfg['label']
            for r in part['stores']:
                r['StoreName'] = lbl
            for r in part['hours']:
                r['StoreName'] = lbl
            for r in part['payments']:
                r['StoreName'] = lbl
            for r in part['checks']:
                r['StoreName'] = lbl
            for r in part['presence']:
                r['StoreName'] = lbl
            for r in part['promo_rows']:
                r['store'] = lbl
        parts.append(part)
        print(f"  ✓ {cfg['name']}: {len(part['daily'])} ימים")

    # מיזוג בין הסניפים
    def cat(key): return [r for p in parts for r in p[key]]

    # סניפים: שמות שונים לכל ענף — מאחדים לפי (תאריך, סניף) ליתר ביטחון
    stores   = _merge_sum(cat('stores'),   ['SaleDate', 'StoreName'], ['TotalSales', 'Transactions'])
    # מחלקות / מוכרים / תשלומים / יומי: מסכמים בין הסניפים לכל תאריך
    depts    = _merge_sum(cat('depts'),    ['SaleDate', 'Dept'],       ['TotalSales'])
    sellers  = _merge_sum(cat('sellers'),  ['SaleDate', 'SellerName'], ['TotalSales', 'Transactions'])
    payments = _merge_sum(cat('payments'), ['SaleDate', 'StoreName', 'PayMethod'],  ['TotalAmount', 'Cnt'])
    daily    = _merge_sum(cat('daily'),    ['SaleDate'],               ['TotalSales', 'Transactions'])
    daily.sort(key=lambda d: d['SaleDate'])
    # שעות: שם סניף ייחודי לכל ענף — איחוד פשוט
    hours    = cat('hours')
    rivhit          = cat('rivhit')
    rivhit_invoices = cat('rivhit_invoices')
    sup_monthly     = cat('sup_monthly')
    sup_docs        = cat('sup_docs')
    # שעות עבודה (נוכחות): איחוד פשוט בין הסניפים
    presence        = cat('presence')

    # מבצעים: מיזוג בין הסניפים לפי שם המבצע → monthly[YearMonth][StoreName] = {qty,total}
    promo_by = {}
    for r in cat('promo_rows'):
        key = r['name'] or ('מבצע ' + str(r['id']))
        pm = promo_by.setdefault(key, {'id': r['id'], 'name': r['name'], 'monthly': {}})
        mo = pm['monthly'].setdefault(r['ym'], {})
        s  = mo.setdefault(r['store'], {'qty': 0.0, 'total': 0.0})
        s['qty'] += r['qty']; s['total'] += r['total']
    def _ptot(pm): return sum(sv['total'] for m in pm['monthly'].values() for sv in m.values())
    promos = sorted(promo_by.values(), key=lambda p: -_ptot(p))

    # ── ארגון לפי תאריך ──
    by_date = defaultdict(lambda: {'stores': [], 'depts': [], 'sellers': [], 'payments': [], 'checks': []})
    for r in stores:
        dt = r.pop('SaleDate'); by_date[dt]['stores'].append(r)
    for r in depts:
        dt = r.pop('SaleDate'); by_date[dt]['depts'].append(r)
    for r in sellers:
        dt = r.pop('SaleDate'); by_date[dt]['sellers'].append(r)
    for r in payments:
        dt = r.pop('SaleDate'); by_date[dt]['payments'].append(r)
    for r in cat('checks'):
        dt = r.pop('SaleDate'); by_date[dt]['checks'].append(r)

    # ── נטו סימפלי מהפורטל: הערך האמיתי של מימושי הגיפטקארד היום, אחרי אחוז ההנחה של הקהילה ──
    # (נכשל בשקט — אם הפורטל/סשן סימפלי לא זמין, פשוט לא נציג נטו; הברוטו מ-ARNET תמיד קיים)
    print("שולף נטו סימפלי מהפורטל (פר-יום, 60 יום)...")
    simply_net = None            # היום — לשורת אמצעי התשלום
    simply_net_days = None       # מפה לפי תאריך ISO — לכל יום שהדשבורד מציג
    try:
        import os as _os, urllib.request as _ureq, urllib.parse as _up
        _sec = _os.environ.get('EXECUTOR_SECRET')
        if _sec:
            _url = 'https://orgs.chasidim-center.co.il/api/net-simply?' + _up.urlencode({'key': _sec, 'days': '400', 'max': '5'})
            with _ureq.urlopen(_url, timeout=60) as _resp:
                _r = json.loads(_resp.read().decode('utf-8'))
            _days = _r.get('days', {}) or {}
            simply_net_days = {}
            for _k, _v in _days.items():
                try:
                    _dd, _mm, _yy = _k.split('/'); _iso = f"{_yy}-{_mm.zfill(2)}-{_dd.zfill(2)}"
                except Exception:
                    _iso = _k
                simply_net_days[_iso] = _v
            _today_iso = datetime.now().strftime('%Y-%m-%d')
            simply_net = simply_net_days.get(_today_iso)
            if isinstance(simply_net, dict):
                simply_net = dict(simply_net); simply_net['sessionOk'] = _r.get('sessionOk', True)
            print(f"  נטו סימפלי: {len(simply_net_days)} ימים | fetched={_r.get('fetched')} pending={_r.get('pending')} sessionOk={_r.get('sessionOk')}")
        else:
            print("  דילוג — EXECUTOR_SECRET לא מוגדר")
    except Exception as e:
        print("SIMPLY_NET_ERROR:", repr(e))
        simply_net = None; simply_net_days = None

    today_str = datetime.now().strftime('%Y-%m-%d')
    out = {
        'today':            today_str,
        'synced':           datetime.now().strftime('%d/%m/%Y %H:%M'),
        'daily':            daily,
        'by_date':          dict(by_date),
        'rivhit':           rivhit,
        'rivhit_invoices':  rivhit_invoices,
        'sup_monthly':      sup_monthly,
        'sup_docs':         sup_docs,
        'hours_by_store':   hours,
        'simply_net':       simply_net,
        'simply_net_days':  simply_net_days,
        'promos':           promos,
        'presence':         presence,
    }
    os.makedirs('docs', exist_ok=True)
    print("שומר today.json...")
    with open('docs/today.json', 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False)

    today_total = sum(r['TotalSales'] for r in (by_date.get(today_str, {}).get('stores') or []))
    print(f"✓ today.json — {len(by_date)} ימים | היום: ₪{today_total:,.2f} | "
          f"רווחית: {len(rivhit)} | ספקים: {len(sup_docs)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        err = str(e)
        if any(x in err for x in ('20009', 'connect', 'Connection timed out',
                                   'unavailable', 'does not exist', 'timeout',
                                   'OperationalError', 'Login failed')):
            import time
            data_file = 'docs/today.json'
            if os.path.exists(data_file):
                age_hours = (time.time() - os.path.getmtime(data_file)) / 3600
                if age_hours > 2:
                    print(f"[ALERT] DB unavailable כבר {age_hours:.1f} שעות!")
                    raise
            print(f"[SKIP] DB unavailable — {err[:120]}")
            print("Sync skipped. No files written. Exiting with code 0.")
            sys.exit(0)
        raise
