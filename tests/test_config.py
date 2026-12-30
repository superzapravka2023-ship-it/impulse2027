import os,unittest
from unittest.mock import patch
from app import Config
class ConfigTests(unittest.TestCase):
    def values(self):
        return dict(BYBIT_API_KEY='demo-k',BYBIT_API_SECRET='demo-s',TELEGRAM_BOT_TOKEN='dummy',
            TELEGRAM_ADMIN_ID='22',TG_API_ID='123',TG_API_HASH='dummy',TG_STRING_SESSION='dummy',
            DATA_DIR='/data',BYBIT_MODE='DEMO',RAILWAY_PROJECT_ID='p',RAILWAY_VOLUME_MOUNT_PATH='/data')
    def test_config_ok(self):
        with patch.dict(os.environ,self.values(),clear=True):self.assertEqual(Config().admin,22)
    def test_mainnet_blocked(self):
        with patch.dict(os.environ,{**self.values(),'BYBIT_MODE':'MAINNET'},clear=True):
            with self.assertRaisesRegex(RuntimeError,'DEMO'):Config()
    def test_volume_required(self):
        v=self.values();del v['RAILWAY_VOLUME_MOUNT_PATH']
        with patch.dict(os.environ,v,clear=True):
            with self.assertRaisesRegex(RuntimeError,'Volume'):Config()
    def test_telegram_reader_credentials_no_longer_required(self):
        v=self.values()
        for key in ('TG_STRING_SESSION','TG_API_ID','TG_API_HASH'):v.pop(key)
        with patch.dict(os.environ,v,clear=True):self.assertEqual(Config().admin,22)
