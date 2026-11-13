"""Edge Journal: dependency-free, localhost-only trading journal."""
import csv
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
from collections import defaultdict, deque
from datetime import datetime
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get('EDGE_DB', ROOT / 'data' / 'journal.sqlite3'))
TOKEN = secrets.token_urlsafe(32)


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def connect():
    DB.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB, factory=ClosingConnection)
    db.row_factory = sqlite3.Row
    db.executescript('''
    CREATE TABLE IF NOT EXISTS executions (
      id TEXT PRIMARY KEY, account TEXT NOT NULL, symbol TEXT NOT NULL,
      time TEXT NOT NULL, side TEXT NOT NULL, qty TEXT NOT NULL,
      price TEXT NOT NULL, fees TEXT NOT NULL, multiplier TEXT NOT NULL,
      batch TEXT NOT NULL, pos_effect TEXT NOT NULL DEFAULT '');
    CREATE TABLE IF NOT EXISTS annotations (id TEXT PRIMARY KEY, strategy TEXT,
      tags TEXT, notes TEXT, risk TEXT);
    CREATE TABLE IF NOT EXISTS days (date TEXT PRIMARY KEY, notes TEXT);
    CREATE TABLE IF NOT EXISTS batches (id TEXT PRIMARY KEY, name TEXT, created TEXT);
    ''')
    if 'pos_effect' not in [r[1] for r in db.execute('PRAGMA table_info(executions)')]:
        db.execute("ALTER TABLE executions ADD COLUMN pos_effect TEXT NOT NULL DEFAULT ''")
    return db


def dec(value, name, minimum=Decimal('0')):
    try:
        number = Decimal(str(value).replace(',', '').replace('$', '').strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f'{name}: enter a valid number')
    if not number.is_finite() or number < minimum or number > Decimal('1000000000000'):
        raise ValueError(f'{name}: number is out of range')
    return number


def timestamp(value):
    value = str(value).strip()
    for fmt in ('%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M:%S',
                '%m/%d/%y %H:%M:%S', '%m/%d/%Y %H:%M:%S', '%m/%d/%Y %I:%M:%S %p'):
        try:
            return datetime.strptime(value, fmt).isoformat(timespec='seconds')
        except ValueError:
            pass
    raise ValueError(f'Unrecognized execution date/time: {value}. Include a date and seconds.')


def execution(row, account='Main'):
    side = str(row.get('side', '')).strip().upper()
    side = {'B':'BUY', 'BOT':'BUY', 'BC':'BUY', 'BUY TO COVER':'BUY', 'BUY_TO_COVER':'BUY',
            'S':'SELL', 'SLD':'SELL', 'SS':'SELL', 'SHRT':'SELL', 'SSHRT':'SELL', 'SHORT':'SELL',
            'SELL SHORT':'SELL', 'SELL_SHORT':'SELL'}.get(side, side)
    if side not in ('BUY', 'SELL'):
        raise ValueError(f'Unrecognized side: {side}')
    symbol = str(row.get('symbol', '')).strip().upper()
    if not symbol or len(symbol) > 80:
        raise ValueError('Symbol is required (maximum 80 characters)')
    qty = dec(row.get('qty', ''), 'Quantity', Decimal('0.00000001'))
    price = dec(row.get('price', ''), 'Price')
    fees = dec(row.get('fees', 0) or 0, 'Fees')
    multiplier = dec(row.get('multiplier', 1) or 1, 'Multiplier', Decimal('0.00000001'))
    account = str(row.get('account') or account).strip()
    if not account or len(account) > 100:
        raise ValueError('Account is required (maximum 100 characters)')
    return dict(account=account, symbol=symbol, time=timestamp(row['time']), side=side,
                qty=str(qty.normalize()), price=str(price.normalize()),
                fees=str(fees.normalize()), multiplier=str(multiplier.normalize()), pos_effect=str(row.get('pos_effect','')))


ALIASES = {'symbol':['symbol','symb','ticker'], 'time':['time','exec time','datetime','date/time','execution time'],
           'side':['side','action','b/s','buy/sell'], 'qty':['qty','quantity','shares','share'],
           'price':['price','exec price','execution price'], 'fees':['fees','commission','commissions'],
           'account':['account','account name'], 'multiplier':['multiplier'], 'pos_effect':['pos_effect','pos effect']}


def parse_csv(text, account, date=''):
    """Read generic/DAS executions or the Account Trade History section of TOS."""
    rows = list(csv.reader(io.StringIO(text.lstrip('\ufeff'))))
    header_index = None
    columns = {}
    for i, row in enumerate(rows):
        normalized = [c.strip().lower() for c in row]
        candidate = {key:next((normalized.index(a) for a in aliases if a in normalized), None)
                     for key, aliases in ALIASES.items()}
        if all(candidate[k] is not None for k in ('symbol','time','side','qty','price')):
            header_index, columns = i, candidate
            break
    if header_index is None:
        raise ValueError('No execution table found. Need Symbol, Time (or Exec Time), Side, Qty, Price. Use the CSV template.')
    header = [c.strip().lower() for c in rows[header_index]]
    result, errors, warnings = [], [], []
    cash_fees = defaultdict(deque)
    for row in rows:
        if len(row) >= 9 and row[2].strip() == 'TRD':
            match = re.fullmatch(r'(BOT|SOLD)\s+[+-]([\d,.]+)\s+(\S+)\s+@([\d,.]+)',row[4].strip())
            if match:
                side, qty, symbol, price = match.groups()
                key = (timestamp(row[0]+' '+row[1]),symbol,'BUY' if side=='BOT' else 'SELL',str(Decimal(qty.replace(',','')).normalize()),str(Decimal(price.replace(',','')).normalize()))
                fee = sum((abs(Decimal(v.replace(',','').replace('$','').replace('(','-').replace(')',''))) for v in row[5:7] if v.strip()),Decimal(0))
                cash_fees[key].append(fee)
    has_cash_fees = bool(cash_fees)
    if columns['fees'] is None and not has_cash_fees:
        warnings.append('No fee column found. Fees will be zero; net P&L excludes any broker fees not in this file.')
    previous_time = ''
    for i, row in enumerate(rows[header_index+1:], header_index+2):
        if not any(c.strip() for c in row):
            if result or errors:
                break
            continue
        if len(row) < max(columns[k] for k in ('symbol','time','side','qty','price'))+1:
            if len(row) == 1 and result:
                break  # next statement section
            errors.append(f'Row {i}: incomplete execution row')
            continue
        raw = {key:row[col].strip() for key,col in columns.items() if col is not None and col < len(row)}
        try:
            # TOS groups executions, leaving repeated Exec Time cells blank.
            if not raw.get('time') and 'exec time' in header:
                raw['time'] = previous_time
            previous_time = raw.get('time', '')
            if ':' in raw.get('time', '') and not any(c in raw['time'] for c in ('/', '-', 'T')):
                row_date = row[header.index('date')].strip() if 'date' in header else date
                if not row_date:
                    raise ValueError('Time-only export: select its trading date before previewing')
                raw['time'] = row_date + ' ' + raw['time']
            raw['qty'] = raw.get('qty', '').lstrip('+-')
            if 'type' in header:
                instrument = row[header.index('type')].strip().upper()
                if instrument not in ('', 'STOCK', 'STK', 'EQUITY', 'ETF'):
                    raise ValueError(f'{instrument} needs a unique contract symbol and explicit multiplier; use the generic template')
            parsed = execution(raw, account)
            if has_cash_fees:
                key = tuple(parsed[k] for k in ('time','symbol','side','qty','price'))
                if not cash_fees[key]:
                    matches = [k for k,v in cash_fees.items() if v and k[1:] == key[1:] and abs((datetime.fromisoformat(k[0])-datetime.fromisoformat(key[0])).total_seconds()) <= 2]
                    if len(matches) != 1:
                        raise ValueError('Execution could not be uniquely matched to Cash Balance fees')
                    key = matches[0]
                parsed['fees'] = str(cash_fees[key].popleft().normalize())
            result.append(parsed)
        except (ValueError, KeyError) as exc:
            errors.append(f'Row {i}: {exc}')
    if not result and not errors:
        errors.append('No executions found')
    if has_cash_fees:
        warnings.append('Matched commissions and miscellaneous fees from the Cash Balance section. P&L uses execution prices; broker cash rounding may differ by cents.')
    warnings.append('Import complete opening history for carried positions. Open trades are excluded from closed-trade statistics. Times are shown exactly as exported; no timezone conversion.')
    counts = defaultdict(int)
    for row in result:
        identity = json.dumps(row, sort_keys=True)
        counts[identity] += 1
        row['id'] = hashlib.sha256((identity + ':' + str(counts[identity])).encode()).hexdigest()
    return result, errors, warnings


def trades(executions, annotations=None):
    """Aggregate executions from flat to flat, splitting position reversals."""
    states, completed, incomplete = {}, [], set()
    for e in sorted(executions, key=lambda x:x['time']):
        key = (e['account'], e['symbol'], e['multiplier'])
        qty, price, fee, mult = (Decimal(e[k]) for k in ('qty','price','fees','multiplier'))
        signed = qty if e['side'] == 'BUY' else -qty
        current = states.get(key, {}).get('position',Decimal(0))
        if e.get('pos_effect','').upper() == 'TO CLOSE' and (current*signed >= 0 or abs(signed)>abs(current)):
            incomplete.add(key)
        remaining = signed
        while remaining:
            s = states.get(key)
            if s is None:
                s = dict(id=e['id']+('r' if remaining != signed else ''), account=e['account'],
                         symbol=e['symbol'], multiplier=float(mult), opened=e['time'], closed=None,
                         side='Long' if remaining > 0 else 'Short', position=Decimal(0),
                         cash=Decimal(0), fees=Decimal(0), entry_value=Decimal(0), exit_value=Decimal(0),
                         quantity=Decimal(0), exit_qty=Decimal(0), executions=[])
                states[key] = s
            opening = not s['position'] or s['position'] * remaining > 0
            part = remaining if opening else (min(abs(remaining), abs(s['position'])) * (1 if remaining > 0 else -1))
            allocation = fee * abs(part) / qty
            s['cash'] -= part * price * mult
            s['fees'] += allocation
            s['position'] += part
            if opening:
                s['quantity'] += abs(part)
                s['entry_value'] += abs(part) * price
            else:
                s['exit_qty'] += abs(part)
                s['exit_value'] += abs(part) * price
            s['executions'].append(dict(e, qty=str(abs(part)), fees=str(allocation)))
            remaining -= part
            if s['position'] == 0:
                s['closed'] = e['time']
                completed.append(s)
                del states[key]
    out = []
    for s in completed + list(states.values()):
        s['incomplete'] = (s['account'],s['symbol'],str(Decimal(str(s['multiplier'])).normalize())) in incomplete
        s['entry'] = float(s['entry_value']/s['quantity'])
        s['exit'] = float(s['exit_value']/s['exit_qty']) if s['exit_qty'] else None
        s['pnl'] = float(s['cash']-s['fees']) if s['closed'] else None
        s['gross'] = float(s['cash']) if s['closed'] else None
        if s['incomplete']:
            s['pnl'] = s['gross'] = None
        s['duration'] = round((datetime.fromisoformat(s['closed'])-datetime.fromisoformat(s['opened'])).total_seconds()/60, 1) if s['closed'] else None
        for k in ('position','cash','fees','entry_value','exit_value','quantity','exit_qty'):
            s[k] = float(s[k])
        s.update((annotations or {}).get(s['id'], {}))
        out.append(s)
    return sorted(out, key=lambda s:s['opened'], reverse=True)


def state(db):
    executions = [dict(r) for r in db.execute('SELECT rowid AS sequence,* FROM executions ORDER BY time,rowid')]
    annotations = {r['id']:dict(r) for r in db.execute('SELECT * FROM annotations')}
    return dict(trades=trades(executions, annotations), batches=[dict(r) for r in db.execute('SELECT b.*,count(e.id) AS count FROM batches b LEFT JOIN executions e ON b.id=e.batch GROUP BY b.id ORDER BY created DESC')],
                days={r['date']:r['notes'] for r in db.execute('SELECT * FROM days')})


def insert(db, rows, name):
    batch = secrets.token_hex(12)
    count = 0
    for row in rows:
        count += db.execute('INSERT OR IGNORE INTO executions VALUES (:id,:account,:symbol,:time,:side,:qty,:price,:fees,:multiplier,:batch,:pos_effect)', dict(row,batch=batch)).rowcount
    if count:
        db.execute('INSERT INTO batches VALUES (?,?,?)', (batch,name,datetime.now().isoformat()))
    return count


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, status=200, content_type='application/json', filename=None):
        body = json.dumps(data).encode() if content_type == 'application/json' else data
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
        if filename:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def valid_host(self):
        return self.headers.get('Host') in (f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}')

    def do_GET(self):
        if not self.valid_host():
            return self.reply({'error':'Invalid host'},403)
        path = urlparse(self.path).path
        if path == '/api/health':
            return self.reply({'application':'edge-journal','version':1})
        if path == '/api/state':
            with connect() as db:
                return self.reply(dict(state(db), token=TOKEN))
        if path == '/api/backup':
            with connect() as db:
                data = {t:[dict(r) for r in db.execute(f'SELECT * FROM {t}')] for t in ('executions','annotations','days','batches')}
            return self.reply(json.dumps(dict(version=1, **data),indent=2).encode(),content_type='application/octet-stream', filename='edge-journal-backup.json')
        if path == '/api/export':
            with connect() as db:
                rows = [dict(r) for r in db.execute('SELECT account,symbol,time,side,qty,price,fees,multiplier,pos_effect FROM executions ORDER BY time,rowid')]
            output = io.StringIO()
            writer = csv.DictWriter(output,fieldnames=['account','symbol','time','side','qty','price','fees','multiplier','pos_effect'])
            writer.writeheader()
            for row in rows:
                # Guard spreadsheet formula injection in user-supplied text.
                writer.writerow({k:("'"+v if k in ('account','symbol') and v.startswith(('=','+','-','@')) else v) for k,v in row.items()})
            return self.reply(output.getvalue().encode(),content_type='text/csv',filename='edge-executions.csv')
        files = {'/':'index.html','/app.js':'app.js','/style.css':'style.css','/template.csv':'template.csv'}
        if path not in files:
            return self.reply({'error':'Not found'},404)
        kind = {'/':'text/html','/app.js':'application/javascript','/style.css':'text/css','/template.csv':'text/csv'}[path]
        self.reply((ROOT/'static'/files[path]).read_bytes(),content_type=kind)

    def do_POST(self):
        if not self.valid_host() or self.headers.get('X-Edge-Token') != TOKEN:
            return self.reply({'error':'Reload the app to reconnect.'},403)
        try:
            size = int(self.headers.get('Content-Length',0))
            if size > 15_000_000:
                raise ValueError('File is too large (15 MB maximum)')
            body = json.loads(self.rfile.read(size))
            with connect() as db:
                if self.path in ('/api/preview','/api/import'):
                    rows, errors, warnings = parse_csv(body['csv'],body.get('account','Main'),body.get('date',''))
                    existing = {r[0] for r in db.execute('SELECT id FROM executions')}
                    fresh = [r for r in rows if r['id'] not in existing]
                    if self.path == '/api/preview':
                        all_rows = [dict(r) for r in db.execute('SELECT rowid AS sequence,* FROM executions')]+fresh
                        missing = sorted({t['symbol'] for t in trades(all_rows) if t['incomplete']})
                        if missing:
                            warnings.append('Missing opening history: '+', '.join(missing)+'. These symbols are excluded from P&L until prior executions are imported.')
                        return self.reply(dict(rows=rows[:12],count=len(rows),new=len(fresh),duplicates=len(rows)-len(fresh),errors=errors,warnings=warnings))
                    if errors:
                        raise ValueError('Import blocked: correct all preview errors first.')
                    count = insert(db, rows, str(body.get('name','CSV import'))[:200])
                    return self.reply({'imported':count})
                if self.path == '/api/manual':
                    base = dict(body)
                    entry = execution(dict(base,time=body['opened'],price=body['entry'],fees=body.get('fees',0),side='BUY' if body['direction']=='Long' else 'SELL'))
                    exit_row = execution(dict(base,time=body['closed'],price=body['exit'],fees=0,side='SELL' if body['direction']=='Long' else 'BUY'))
                    if exit_row['time'] < entry['time']:
                        raise ValueError('Exit must be on or after entry.')
                    for row in (entry,exit_row):
                        row['id'] = secrets.token_hex(32)
                    insert(db,[entry,exit_row],'Manual trade')
                    return self.reply({'ok':True})
                if self.path == '/api/annotate':
                    risk = str(dec(body.get('risk',0) or 0,'Initial risk'))
                    db.execute('INSERT OR REPLACE INTO annotations VALUES (?,?,?,?,?)',
                               (body['id'],str(body.get('strategy',''))[:200],str(body.get('tags',''))[:1000],str(body.get('notes',''))[:100000],risk))
                elif self.path == '/api/day':
                    datetime.strptime(body['date'],'%Y-%m-%d')
                    db.execute('INSERT OR REPLACE INTO days VALUES (?,?)',(body['date'],str(body['notes'])[:100000]))
                elif self.path == '/api/delete-batch':
                    db.execute('DELETE FROM executions WHERE batch=?',(body['id'],))
                    db.execute('DELETE FROM batches WHERE id=?',(body['id'],))
                elif self.path == '/api/restore':
                    backup = body['backup']
                    if backup.get('version') != 1:
                        raise ValueError('Unsupported backup format')
                    # Validate every execution before the transaction changes anything.
                    for row in backup['executions']:
                        execution(row)
                    for table, fields in [('executions',['id','account','symbol','time','side','qty','price','fees','multiplier','batch','pos_effect']),
                                          ('annotations',['id','strategy','tags','notes','risk']),('days',['date','notes']),('batches',['id','name','created'])]:
                        for row in backup[table]:
                            db.execute(f'INSERT OR IGNORE INTO {table} ({",".join(fields)}) VALUES ({",".join("?" for _ in fields)})', [row[k] for k in fields])
                else:
                    return self.reply({'error':'Not found'},404)
            self.reply({'ok':True})
        except (ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            self.reply({'error':str(exc)},400)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--port',type=int,default=8765)
    args = parser.parse_args()
    with connect():
        pass
    server = ThreadingHTTPServer(('127.0.0.1',args.port),Handler)
    print(f'Edge Journal running at http://127.0.0.1:{args.port}',flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()
