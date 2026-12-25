import unittest,time
from decimal import Decimal as D
from strategy import *
class Math(unittest.TestCase):
    def test_parse(self):
        x=parse('🟢 CAPUSDT up to 3.43%\n🔴 🔴 DJTUSDT down to -5.49%',100,1)
        self.assertEqual([(i.symbol,i.side,i.circles) for i in x],[('CAPUSDT','Buy',1),('DJTUSDT','Sell',2)])
    def test_mismatch(self):self.assertEqual(parse('🟢 TESTUSDT down to 3.2%',1,1),[])
    def test_no_non_usdt(self):self.assertEqual(parse('🟢 BTCUSD up to 3.2%',1,1),[])
    def test_cooldown(self):
        s=Signal('AUSDT','Buy',1,D('3.2'),1000,1,0)
        self.assertTrue(signal_fresh(s,640,1001))
        self.assertFalse(signal_fresh(s,641,1001))
        self.assertFalse(signal_fresh(s,639,1013))
    def test_two_dot(self):self.assertTrue(signal_fresh(Signal('AUSDT','Buy',2,D('5.1'),1000,1,0),0,1001))
    def test_impulse_ranges(self):
        for n,percent,valid in [(1,'3',True),(1,'5',True),(1,'5.01',False),(2,'4.99',False),(2,'5',True),(2,'7',True),(2,'7.01',False),(3,'7.5',False)]:
            with self.subTest(n=n,percent=percent):self.assertEqual(impulse_valid(Signal('AUSDT','Buy',n,D(percent),1000,1,0)),valid)
    def test_double_cooldown(self):
        sig=Signal('AUSDT','Sell',2,D('6'),1000,1,0)
        self.assertTrue(signal_fresh(sig,640,1001))
        self.assertFalse(signal_fresh(sig,641,1001))
    def test_long_tp(self):
        p=exit_price(D('10'),'Buy',D('-100.055'),D('.0002'),D('.00001'))
        self.assertGreaterEqual(p*D('10')*(1-D('.0002'))-D('100.055'),D('.30'))
        self.assertLess(p*D('10')*(1-D('.0002'))-D('100.055'),D('.301'))
    def test_short_tp(self):
        p=exit_price(D('10'),'Sell',D('99.945'),D('.0002'),D('.00001'))
        self.assertGreaterEqual(D('99.945')-p*D('10')*(1+D('.0002')),D('.30'))
    def test_ledger(self):
        ex=[dict(side='Buy',execQty='10',execPrice='10',execFee='.055'),dict(side='Buy',execQty='10',execPrice='9.8',execFee='.0196')]
        q,c,f,fn=ledger(ex,[dict(funding='-.04')])
        self.assertEqual(q,D('20'));self.assertEqual(c,D('-198.1146'));self.assertEqual(f,D('.0746'));self.assertEqual(fn,D('-.04'))
        p=exit_price(q,'Buy',c,D('.0002'),D('.0001'))
        self.assertGreaterEqual(c+p*q*(1-D('.0002')),D('.3'))
    def test_round(self):
        self.assertEqual(qty_for('100','3','0.1','0.1','5','100'),D('33.3'))
        self.assertEqual(average_price('10','Buy','0.01'),D('9.8'))
        self.assertEqual(average_price('10','Sell','0.01'),D('10.2'))
    def test_min_qty(self):
        with self.assertRaises(ValueError):qty_for('100','500','1','1','5','100')
    def test_unique_link(self):
        self.assertNotEqual(link_id(Signal('AUSDT','Buy',1,D('3'),1,1,1)),link_id(Signal('AUSDT','Buy',1,D('3'),1,1,2)))
if __name__=='__main__':unittest.main()
