import json
import io
import http.client
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from types import SimpleNamespace
from pathlib import Path
import journal as j


def e(side,qty,price,time='2026-01-01 09:30:00',fees=0,**kw):
    row=j.execution(dict(symbol='XYZ',side=side,qty=qty,price=price,time=time,fees=fees,**kw))
    row['id']=str(e.count)
    e.count+=1
    return row
e.count=0


class Calculations(unittest.TestCase):
    def test_scale_in_out(self):
        rows=[e('BUY',100,10,fees=1),e('BUY',100,12,fees=1),e('SELL',50,13,fees=.5),e('SELL',150,14,fees=1.5)]
        t=j.trades(rows)[0]
        self.assertEqual(t['entry'],11)
        self.assertEqual(t['exit'],13.75)
        self.assertEqual(t['pnl'],546)

    def test_short(self):
        self.assertEqual(j.trades([e('SS',100,15),e('BC',100,12,fees=1)])[0]['pnl'],299)

    def test_reversal_fee_allocation(self):
        rows=[e('BUY',100,10),e('SELL',150,12,fees=3),e('BUY',50,11,fees=1)]
        out=j.trades(rows)
        self.assertEqual(sorted(t['pnl'] for t in out),[48,198])
        self.assertEqual(sum(t['fees'] for t in out),4)

    def test_open_excluded(self):
        t=j.trades([e('BUY',100,10),e('SELL',50,12)])[0]
        self.assertIsNone(t['pnl'])
        self.assertEqual(t['position'],50)

    def test_missing_history_resolved(self):
        rows=[e('BUY',4,55,pos_effect='TO OPEN'),e('SELL',560,59,pos_effect='TO CLOSE')]
        self.assertTrue(all(t['incomplete'] and t['pnl'] is None for t in j.trades(rows)))
        prior=e('BUY',556,50,time='2025-12-31 09:30:00',pos_effect='TO OPEN')
        out=j.trades(rows+[prior])
        self.assertEqual(len(out),1)
        self.assertFalse(out[0]['incomplete'])
        self.assertEqual(out[0]['pnl'],5020)

    def test_multiplier_account_isolation(self):
        rows=[e('BUY',2,3,multiplier=100,account='A'),e('SELL',2,4,multiplier=100,account='A'),e('BUY',1,2,account='B')]
        out=j.trades(rows)
        self.assertEqual([t['pnl'] for t in out if t['account']=='A'],[200])
        self.assertEqual(len(out),2)

    def test_invalid_numbers(self):
        for x in ('NaN','Infinity','-1','bad'):
            with self.assertRaises(ValueError):
                e('BUY',x,10)


class Imports(unittest.TestCase):
    def test_generic_duplicates(self):
        text='symbol,time,side,qty,price\nXYZ,2026-01-01 09:30:00,BUY,10,10\nXYZ,2026-01-01 09:30:00,BUY,10,10'
        a,errors,_=j.parse_csv(text,'A')
        b,_,_=j.parse_csv(text,'A')
        self.assertEqual(errors,[])
        self.assertNotEqual(a[0]['id'],a[1]['id'])
        self.assertEqual(a,b)

    def test_das_time_only(self):
        rows,errors,_=j.parse_csv('Time,Symb,B/S,Shares,Price\n09:31:01,XYZ,B,100,10','A','2026-01-01')
        self.assertFalse(errors)
        self.assertEqual(rows[0]['time'],'2026-01-01T09:31:01')

    def test_tos_fees_and_timestamp_drift(self):
        text='''Cash Balance
DATE,TIME,TYPE,REF #,DESCRIPTION,Misc Fees,Commissions & Fees,AMOUNT,BALANCE
1/1/26,09:31:02,TRD,123,SOLD -100 XYZ @11,-0.03,-0.5,1100,1100

Account Trade History
,Exec Time,Spread,Side,Qty,Pos Effect,Symbol,Exp,Strike,Type,Price,Net Price,Order Type
,1/1/26 09:31:01,STOCK,SELL,-100,TO CLOSE,XYZ,,,ETF,11,11,LMT

Equities
'''
        rows,errors,_=j.parse_csv(text,'A')
        self.assertFalse(errors)
        self.assertEqual(float(rows[0]['fees']),.53)
        self.assertEqual(rows[0]['pos_effect'],'TO CLOSE')

    def test_unsupported_derivative_blocks(self):
        rows,errors,_=j.parse_csv('Exec Time,Side,Qty,Symbol,Price,Type\n1/1/26 09:30:00,BUY,1,XYZ,2,CALL','A')
        self.assertEqual(rows,[])
        self.assertTrue(errors)


class HTTP(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.old=j.DB
        j.DB=Path(self.tmp.name)/'test.db'
        self.server=SimpleNamespace(server_port=8765)

    def tearDown(self):
        j.DB=self.old
        # sqlite context managers commit but do not close; release CPython refs.
        import gc
        gc.collect()
        self.tmp.cleanup()

    def request(self,path,body=None,token=True):
        # Run the actual HTTP parser/handler and SQLite transaction using an
        # in-memory transport, so tests do not require local network permissions.
        payload=json.dumps(body).encode() if body is not None else b''
        headers=f'{"POST" if body is not None else "GET"} {path} HTTP/1.0\r\nHost: 127.0.0.1:8765\r\nContent-Length: {len(payload)}\r\n'
        if token:
            headers+=f'X-Edge-Token: {j.TOKEN}\r\n'
        class Transport:
            def __init__(self,data):
                self.input=io.BytesIO(data)
                self.output=bytearray()
            def makefile(self,*args):
                return self.input
            def sendall(self,data):
                self.output.extend(data)
        transport=Transport((headers+'\r\n').encode()+payload)
        j.Handler(transport,('127.0.0.1',12345),self.server)
        response=http.client.HTTPResponse(Transport(bytes(transport.output)))
        response.begin()
        data=response.read()
        if response.status>=400:
            raise urllib.error.HTTPError(path,response.status,response.reason,response.headers,io.BytesIO(data))
        return json.loads(data)

    def test_import_review_backup_restore_and_delete(self):
        csv='symbol,time,side,qty,price\nXYZ,2026-01-01 09:30:00,BUY,10,10\nXYZ,2026-01-01 09:40:00,SELL,10,11'
        body={'csv':csv,'account':'A','name':'Synthetic'}
        self.assertEqual(self.request('/api/preview',body)['new'],2)
        self.assertEqual(self.request('/api/import',body)['imported'],2)
        self.assertEqual(self.request('/api/import',body)['imported'],0)
        state=self.request('/api/state')
        t=state['trades'][0]
        self.assertEqual(t['pnl'],10)
        self.request('/api/annotate',{'id':t['id'],'notes':'Followed plan','risk':5})
        self.request('/api/day',{'date':'2026-01-01','notes':'Focused session'})
        backup=self.request('/api/backup')
        self.request('/api/delete-batch',{'id':state['batches'][0]['id']})
        self.assertEqual(self.request('/api/state')['trades'],[])
        self.request('/api/restore',{'backup':backup})
        restored=self.request('/api/state')
        self.assertEqual(restored['trades'][0]['notes'],'Followed plan')
        self.assertEqual(restored['days']['2026-01-01'],'Focused session')
        self.assertEqual(restored['trades'][0]['pnl'],10)

    def test_reject_cross_site_write(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request('/api/import',{'csv':'invalid'},token=False)
        self.assertEqual(ctx.exception.code,403)

    def test_reject_invalid_import_atomically(self):
        body={'csv':'symbol,time,side,qty,price\nXYZ,2026-01-01 09:30:00,BUY,10,10\nXYZ,bad,SELL,10,11'}
        with self.assertRaises(urllib.error.HTTPError):
            self.request('/api/import',body)
        self.assertEqual(self.request('/api/state')['trades'],[])


if __name__=='__main__':
    unittest.main()
