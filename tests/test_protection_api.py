import unittest
from unittest.mock import patch
from bybit import Bybit,DEMO_URL
from strategy import D,protection_price,eligible_lock,exit_net,STOP_SLIP
class ProtectionApiTests(unittest.TestCase):
    def test_conditional_stop_payload_long_and_short(self):
        api=Bybit('demo','test')
        with patch.object(api,'call',return_value={'orderId':'test'}) as call:
            for side,dir in [('Sell',2),('Buy',1)]:
                api.protective_stop('ABCUSDT',side,'10','abc','10.04')
                path,p,post=call.call_args.args
                self.assertEqual(path,'/v5/order/create');self.assertTrue(post)
                self.assertTrue(p['reduceOnly']);self.assertTrue(p['closeOnTrigger'])
                self.assertEqual(p['triggerDirection'],dir);self.assertEqual(p['triggerBy'],'LastPrice')
                self.assertEqual(p['orderType'],'Market');self.assertNotIn('slippageTolerance',p)
        self.assertEqual(DEMO_URL,'https://api-demo.bybit.com')
    def test_amend_trigger_not_cancel_and_not_price(self):
        api=Bybit('demo','test')
        with patch.object(api,'call',return_value={}) as call:
            api.amend_stop('ABCUSDT','abc','10','10.06')
            path,p,post=call.call_args.args
            self.assertEqual(path,'/v5/order/amend');self.assertEqual(p['triggerPrice'],'10.06')
            self.assertNotIn('price',p);self.assertTrue(post)
    def test_fallback_only_reduce_order(self):
        api=Bybit('demo','test')
        with patch.object(api,'call',return_value={}) as call:
            api.market_exit('ABCUSDT','Sell','10','abc')
            path,p,post=call.call_args.args
            self.assertTrue(p['reduceOnly']);self.assertTrue(p['closeOnTrigger'])
            self.assertNotIn('triggerPrice',p);self.assertNotIn('slippageTolerance',p)
    def test_net_floor_with_rounding_and_funding(self):
        for side,cash in [('Buy','-200.18'),('Sell','199.82')]:
            for floor in (D('.30'),D('.50')):
                with self.subTest(side=side,floor=floor):
                    st=protection_price('20',side,cash,'.00055','.0001',floor)
                    fill=st*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP)
                    self.assertGreaterEqual(exit_net('20',side,cash,fill,'.00055'),floor)
    def test_requires_dynamic_cushion_after_averaging(self):
        cash='-200.15'
        # .40 net at a $200 position isn't quite enough once hypothetical exit
        # slippage consumes ~$0.10 and a $0.02 activation cushion is required.
        p=(D('.40')-D(cash))/(D('20')*(1-D('.00055')))
        self.assertEqual(eligible_lock('20','Buy',cash,'.00055','.0001',p,p+D('.001'),p),0)
        p=(D('.45')-D(cash))/(D('20')*(1-D('.00055')))
        self.assertEqual(eligible_lock('20','Buy',cash,'.00055','.0001',p,p+D('.001'),p),D('.30'))

    def test_loss_floor_net_after_assumed_slippage(self):
        from strategy import LOSS_FLOOR,LOSS_BUDGET,PREVIOUS_LOSS_FLOOR,NEW_LOSS_FLOOR
        self.assertEqual(LOSS_FLOOR,D('-39'));self.assertEqual(LOSS_BUDGET,D('-40'));self.assertEqual(PREVIOUS_LOSS_FLOOR,D('-8'));self.assertEqual(NEW_LOSS_FLOOR,D('-50'))
        for qty,cash in [('10','-100.055'),('20','-200.18')]:
            for side in ('Buy','Sell'):
                c=D(cash) if side=='Buy' else -D(cash)-D('.20')
                for floor in (LOSS_FLOOR,PREVIOUS_LOSS_FLOOR,NEW_LOSS_FLOOR):
                    p=protection_price(qty,side,c,'.00055','.0001',floor)
                    fill=p*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP)
                    self.assertGreaterEqual(exit_net(qty,side,c,fill,'.00055'),floor)
