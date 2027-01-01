import unittest,tempfile,time,copy
from state import Store
from engine import Engine
from test_engine import Fake
class ClearBlacklistTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'demo');self.api=Fake()
        self.e=Engine(self.api,self.store,lambda x:None,hybrid_revision=124,momentum_no_stop=True,one_circle_only=True)
    def tearDown(self):
        self.store.close();self.tmp.cleanup()
    def test_clear_both_persisted_lists_preserves_unrelated_state(self):
        self.e.s['enabled']=False
        self.e.s['closed']=[{'pnl':'1.23'}]
        self.e.s['cooldown']={'AUSDT':time.time()}
        self.e.s['blacklist']={'BUSDT':time.time()+21600,'DUSDT':time.time()-5}
        self.e.s['permanent_blacklist']=['AUSDT','CUSDT']
        self.e.s['await_blacklist']='add'
        self.e.save()
        before=copy.deepcopy(self.e.s)
        msg=self.e.command('/clear_blacklist')
        self.assertIn('Постоянных записей удалено: 2',msg)
        self.assertIn('Временных записей удалено: 2',msg)
        self.assertFalse(self.e.is_blacklisted('AUSDT')[0]);self.assertFalse(self.e.is_blacklisted('BUSDT')[0])
        before.update(blacklist={},permanent_blacklist=[],await_blacklist=None)
        self.assertEqual(before,self.e.s)
        self.assertEqual(self.api.created,[])
        self.store.close();self.store=Store(self.tmp.name,'demo')
        self.assertEqual(self.store.data['blacklist'],{});self.assertEqual(self.store.data['permanent_blacklist'],[])
        self.assertFalse(self.store.data['enabled'])
    def test_idempotent_and_manual_add_still_available(self):
        self.e.command('/clear_blacklist');self.e.command('/clear_blacklist')
        self.e.command('🚫 Blacklist');self.e.command('MAGMA')
        self.assertTrue(self.e.is_blacklisted('MAGMAUSDT')[0])
        self.e.command('✅ Unblock');self.e.command('MAGMA')
        self.assertFalse(self.e.is_blacklisted('MAGMAUSDT')[0])
if __name__=='__main__':unittest.main()
