"""聯邦證券電子月對帳單 PDF → Firebase

Gmail、Firebase 寫入、重複判斷都沿用 skis_auto_import.py 的函式，這裡只負責「找信」和「解析」。

用法：
  python ubot_auto_import.py --dry-run                 # 預覽，不寫入
  python ubot_auto_import.py --auto                    # 排程模式（只印統計、疑似重複一律跳過）
  python ubot_auto_import.py --auto --dry-run          # 排程模式的解析檢查：只印筆數，不寫入
  python ubot_auto_import.py --after 2026/09/15 ...    # 指定收信日期起點（補匯入舊對帳單用）
"""
import os
import re
import sys
import unicodedata

import pdfplumber
import skis_auto_import as skis

# ── 設定 ─────────────────────────────────────────
DOWNLOAD_DIR = './ubot_pdfs'
# 月對帳單一個月一封，GitHub 排程常延遲，所以範圍放寬到 7 天；重複寄送由去重邏輯擋掉
SEARCH_BASE  = 'subject:(聯邦證券電子月對帳單) has:attachment'
DEFAULT_WINDOW = 'newer_than:7d'

# 對帳單沒有股票代號，只有名稱 → 用對照表轉代號
# key 是正規化後的名稱（全形轉半形、去空白），新標的請加在這裡
NAME_TO_CODE = {
    '元大台灣50': ('0050',   '元大台灣50'),
    '富邦台50':   ('006208', '富邦台50'),
    '台積電':     ('2330',   '台積電'),
}

RE_ROC_DATE = re.compile(r'^(\d{2,3})/(\d{2})/(\d{2})$')
RE_INT      = re.compile(r'^[\d,]+$')
RE_NUM      = re.compile(r'^[\d,]+(\.\d+)?$')

def norm(text):
    """全形轉半形（富邦台５０ → 富邦台50）"""
    return unicodedata.normalize('NFKC', text)

def to_num(tok):
    return float(tok.replace(',', ''))

def parse_trade_line(line):
    """解析一行交易明細；不是交易行回傳 None。

    欄位：成交日期 交割日期 類別 證券名稱 股數 單價 成交金額 手續費 [交易稅 …融資券欄位…] 應收付金額
    名稱可能被拆成多段（例如全形數字之間有空白），所以從左往右試：
    找到「股數 × 單價 ≈ 成交金額」的位置，前面就是名稱。"""
    toks = norm(line).split()
    if len(toks) < 9:
        return None
    m = RE_ROC_DATE.match(toks[0])
    if not m or not RE_ROC_DATE.match(toks[1]):
        return None

    # 應付金額的負號可能和數字分開（"- 4,974"），先合併
    merged = []
    for t in toks[3:]:
        if merged and merged[-1] == '-' and RE_NUM.match(t):
            merged[-1] = '-' + t
        else:
            merged.append(t)

    for k in range(1, len(merged) - 4):
        shares_t, price_t, amount_t, fee_t = merged[k:k + 4]
        if not (RE_INT.match(shares_t) and RE_NUM.match(price_t)
                and RE_INT.match(amount_t) and RE_INT.match(fee_t)):
            continue
        shares, price, amount = to_num(shares_t), to_num(price_t), to_num(amount_t)
        if shares <= 0 or abs(shares * price - amount) > max(1.0, amount * 0.001):
            continue
        rest = merged[k + 4:]
        if not rest or not all(re.match(r'^-?[\d,]+(\.\d+)?$', t) for t in rest):
            continue
        net = abs(to_num(rest[-1].lstrip('-')))
        tax = to_num(rest[0]) if len(rest) >= 2 else 0
        yr = int(m.group(1)) + 1911
        return {
            'date':     f'{yr}-{m.group(2)}-{m.group(3)}',
            'category': toks[2],
            'name':     ''.join(merged[:k]),
            'shares':   int(shares),
            'price':    price,
            'fee':      int(to_num(fee_t)),
            'tax':      int(tax),
            'net':      net,
        }
    return None

def parse_ubot_pdf(pdf_path, password=skis.PDF_PASSWORD, source=''):
    """回傳 (records, stats)；records 格式與 skis.parse_skis_pdf 相同"""
    records = []
    stats = {'no_text': False, 'unparsed': 0, 'unmapped': 0, 'unknown_type': 0}
    all_text = ''

    with pdfplumber.open(pdf_path, password=password) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ''
            all_text += text
            for line in text.split('\n'):
                line = line.strip()
                first = norm(line).split()[:1]
                if not first or not RE_ROC_DATE.match(first[0]):
                    continue
                t = parse_trade_line(line)
                if t is None:
                    stats['unparsed'] += 1
                    skis.detail(f'  ⚠️ 無法解析：{line}')
                    continue

                cat = t['category']
                if cat == '定額' or '買' in cat:
                    trade_type = '買入'
                elif '賣' in cat:
                    trade_type = '賣出'
                else:
                    stats['unknown_type'] += 1
                    skis.detail(f'  ⚠️ 不認得的類別「{cat}」：{line}')
                    continue

                key = re.sub(r'\s+', '', t['name'])
                if key not in NAME_TO_CODE:
                    stats['unmapped'] += 1
                    skis.detail(f'  ⚠️ 名稱對不到代號「{key}」，請加進 NAME_TO_CODE')
                    continue
                code, name = NAME_TO_CODE[key]

                periodic = (cat == '定額')
                remark = f"聯邦月對帳單 {'定期定額 ' if periodic else ''}{t['date']}"
                records.append({
                    '日期':           t['date'],
                    '標的代號':       code,
                    '標的名稱':       name,
                    '市場':           '台股',
                    '幣別':           'TWD',
                    '類型':           trade_type,
                    '股數':           t['shares'],
                    '單價':           t['price'],
                    '手續費':         t['fee'],
                    '交易稅':         t['tax'],
                    '賣出成本(每股)': '',
                    '總金額':         t['net'],
                    '備註':           remark,
                    '_來源':          source,
                })
                skis.detail(f"  ✅ {t['date']} {code} {name} {cat} {t['shares']}股 @{t['price']} 金額={t['net']}")

    if not all_text.strip():
        stats['no_text'] = True
    return records, stats

def main():
    dry_run  = '--dry-run' in sys.argv
    auto_run = '--auto'    in sys.argv
    skis.QUIET = auto_run   # 公開 log：排程模式不印逐筆明細

    window = DEFAULT_WINDOW
    if '--after' in sys.argv:
        after = sys.argv[sys.argv.index('--after') + 1]
        if not re.match(r'^\d{4}/\d{2}/\d{2}$', after):
            sys.exit(f'--after 格式應為 YYYY/MM/DD，收到：{after}')
        window = f'after:{after}'
    query = f'{SEARCH_BASE} {window}'

    if dry_run:
        print('🔍 聯邦：預覽模式（不會寫入 Firebase）')

    service = skis.get_gmail_service()
    pdfs = skis.download_pdfs(service, query, DOWNLOAD_DIR)
    if not pdfs:
        print('聯邦：沒有新的月對帳單')
        return

    all_records = []
    totals = {'no_text': 0, 'unparsed': 0, 'unmapped': 0, 'unknown_type': 0}
    per_pdf = []
    for pdf_path, email_date, msg_id in pdfs:
        skis.detail(f'\n📄 解析：{pdf_path}')
        records, stats = parse_ubot_pdf(pdf_path, source=msg_id)
        all_records.extend(records)
        per_pdf.append(f'{email_date:%m/%d} 收信 {len(records)} 筆')   # 只有日期與筆數，不含交易內容
        for k in totals:
            totals[k] += int(stats[k])

    print(f'聯邦：{len(pdfs)} 份對帳單，解析出 {len(all_records)} 筆交易（{"、".join(per_pdf)}）')
    if totals['no_text']:
        print(f"⚠️ 聯邦：{totals['no_text']} 份 PDF 讀不到文字（密碼錯誤或變成圖片檔），請手動確認")
    if totals['unparsed']:
        print(f"⚠️ 聯邦：{totals['unparsed']} 行交易解析失敗，可能是對帳單格式改變")
    if totals['unmapped']:
        print(f"⚠️ 聯邦：{totals['unmapped']} 筆名稱對不到代號，未匯入（請更新 NAME_TO_CODE）")
    if totals['unknown_type']:
        print(f"⚠️ 聯邦：{totals['unknown_type']} 筆類別不認得，未匯入")

    if dry_run or not all_records:
        if dry_run:
            print('聯邦：預覽完成，資料未寫入')
        return

    if not skis.FIREBASE_USER_UID or not os.path.exists(skis.SERVICE_ACCOUNT):
        print('⚠️ 聯邦：缺少 FIREBASE_UID 或 service account，跳過寫入')
        return

    imp, skip = skis.import_to_firebase(skis.FIREBASE_USER_UID, all_records, auto_run=auto_run)
    print(f'🎉 聯邦完成！匯入 {imp} 筆，跳過重複 {skip} 筆')

if __name__ == '__main__':
    main()
