import unittest, tempfile, time, copy, json, queue, threading
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from email.parser import BytesParser
from email.policy import default
from unittest.mock import patch, Mock
from PIL import Image
from pnl_chart import summarize, render, caption
from engine import Engine, MINSK
from state import Store
from test_engine import Fake
from app import TG, StatisticsReply, command_reply

class ChartTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,12,27,13,30,tzinfo=MINSK).timestamp()
        self.midnight=datetime(2026,12,27,tzinfo=MINSK).timestamp()
    def test_same_minsk_day_and_sum(self):
        rows=[{'pnl':'0.301','closed_at':self.midnight+10},
              {'pnl':'-3.2','closed_at':self.midnight+5},
              {'pnl':'8.12','closed_at':self.midnight-1},
              {'pnl':'0.01','closed_at':self.midnight-29*86400},
              {'pnl':'999','closed_at':self.midnight-29*86400-1},
              {'pnl':'999','closed_at':self.now+1},
              {'pnl':'7'}, {'pnl':'NaN','closed_at':self.now},
              {'pnl':'20','closed_at':'bad'}]
        before=copy.deepcopy(rows)
        s=summarize(rows,MINSK,self.now,unreconciled=2)
        self.assertEqual(rows,before)
        self.assertEqual(len(s.dates),30);self.assertEqual(len(s.cumulative),31)
        self.assertEqual(s.daily[0],Decimal('.01'))
        self.assertEqual(s.daily[-2],Decimal('8.12'))
        self.assertEqual(s.daily[-1],Decimal('-2.899'))
        self.assertEqual(s.total,Decimal('5.231'));self.assertEqual(s.count,4)
        self.assertEqual((s.undated,s.invalid,s.unreconciled),(2,1,2))
        self.assertEqual(s.cumulative[0],0);self.assertEqual(s.cumulative[-1],s.total)
        self.assertIn('Записей без даты: 2',caption(s))
        self.assertIn('Закрытия без сверенного PnL: 2',caption(s))
    def test_png_negative_flat_empty(self):
        for rows in ([],[{'pnl':'-39','closed_at':self.midnight}],
                     [{'pnl':'0','closed_at':self.midnight}]):
            s=summarize(rows,MINSK,self.now)
            data=render(s)
            self.assertLess(len(data),10*1024*1024)
            with Image.open(BytesIO(data)) as im:
                self.assertEqual(im.format,'PNG');self.assertEqual(im.size,(1200,1040));im.verify()
        self.assertIn('нет сохранённых датированных сделок',caption(summarize([],MINSK,self.now)))
    def test_real_stats_command_returns_original_text_and_chart_no_state_changes(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(d,'demo');api=Fake();engine=Engine(api,store,lambda _:None,new_time_stop=False)
            try:
                engine.s['closed']=[dict(pnl='1.50',closed_at=time.time()-100),dict(pnl='-0.25',closed_at=time.time()-500)]
                store.save();before=copy.deepcopy(engine.s)
                with patch('engine.time.time',return_value=time.time()):
                    old=engine.command('/stats');reply=command_reply(engine,'/stats')
                self.assertIsInstance(reply,StatisticsReply)
                self.assertEqual(reply.text,old)
                self.assertEqual(reply.series.total,Decimal('1.25'))
                self.assertEqual(engine.s,before)
                self.assertEqual(api.created,[]);self.assertEqual(api.stop_created,[])
                self.assertIsInstance(command_reply(engine,'📊 Статистика'),StatisticsReply)
                self.assertIsInstance(command_reply(engine,'/signals'),str)
            finally:store.close()
    def test_text_even_if_summary_fails(self):
        engine=Mock();engine.command.return_value='original stats'
        with patch('app.summarize',side_effect=RuntimeError('failed')):
            self.assertEqual(command_reply(engine,'/stats'),'original stats')
    def test_delivery_order_and_chart_failure_isolated(self):
        tg=TG('fake',123,None,None)
        s=summarize([],MINSK,self.now)
        calls=[]
        tg.send=lambda t:calls.append(('text',t))
        tg.send_photo=lambda b,c:calls.append(('photo',b,c))
        tg.send_statistics(StatisticsReply('stats',s))
        self.assertEqual([x[0] for x in calls],['text','photo'])
        self.assertEqual(calls[1][1][:8],b'\x89PNG\r\n\x1a\n')
        with patch.object(tg,'send_photo',side_effect=RuntimeError('offline')):
            tg.send_statistics(StatisticsReply('stats again',s))
        self.assertEqual(calls[-1],('text','stats again'))
    def test_notify_loop_dispatches_stats_after_text(self):
        tg=TG('fake',123,queue.Queue(),queue.Queue());done=threading.Event();calls=[]
        tg.outgoing.put(StatisticsReply('stats',summarize([],MINSK,self.now)))
        tg.send=lambda t:calls.append(('text',t))
        def photo(b,c):calls.append(('photo',b));done.set()
        tg.send_photo=photo
        with patch('app.stop',done):
            thread=threading.Thread(target=tg.notify_loop);thread.start();thread.join(3)
            if thread.is_alive():done.set();thread.join(1)
        self.assertEqual([x[0] for x in calls],['text','photo'])
    def test_sendphoto_multipart_targets_only_admin(self):
        tg=TG('fake',123,None,None);resp=BytesIO(json.dumps({'ok':True,'result':{'message_id':1}}).encode())
        with patch('app.urllib.request.urlopen',return_value=resp) as net:
            tg.send_photo(b'png-data','Минск')
        req=net.call_args.args[0]
        self.assertTrue(req.full_url.endswith('/sendPhoto'))
        header=req.get_header('Content-type')
        msg=BytesParser(policy=default).parsebytes(('Content-Type: '+header+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+req.data)
        parts={p.get_param('name',header='content-disposition'):p.get_payload(decode=True) for p in msg.iter_parts()}
        self.assertEqual(parts,{'chat_id':b'123','caption':'Минск'.encode(),'photo':b'png-data'})
