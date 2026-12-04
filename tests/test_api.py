"""Flask 接口测试：页面、样例、仿真 API 与错误处理。"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app as flask_app  # noqa: E402


class TestApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        flask_app.app.config.update(TESTING=True)
        cls.client = flask_app.app.test_client()

    def test_index_and_health(self):
        r = self.client.get('/')
        self.assertEqual(r.status_code, 200)
        self.assertIn('交换机相机帧提前转发演练台'.encode('utf-8'), r.data)
        r = self.client.get('/api/health')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()['ok'])

    def test_sample_endpoint(self):
        r = self.client.get('/api/sample')
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertIn('frames', data)
        self.assertGreaterEqual(len(data['frames']), 2)

    def test_simulate_sample(self):
        sample = json.loads((ROOT / 'sample_data.json').read_text(encoding='utf-8'))
        r = self.client.post('/api/simulate', json=sample)
        self.assertEqual(r.status_code, 200, r.data)
        data = r.get_json()
        self.assertIn('saf', data['results'])
        self.assertIn('cut', data['results'])
        self.assertEqual(len(data['results']['cut']['frames']), len(sample['frames']))

    def test_simulate_validation_error(self):
        bad = {
            'rates': {'a': '100', 'b': '100', 'e': '100'},
            'slots': 2,
            'frames': [
                {'port': 'A', 't_ms': '0', 'length': 1500, 'crc': True},
                {'port': 'A', 't_ms': '0.05', 'length': 1500, 'crc': True},
            ],
        }
        r = self.client.post('/api/simulate', json=bad)
        self.assertEqual(r.status_code, 400)
        self.assertIn('重叠', r.get_json()['error'])

    def test_simulate_bad_json(self):
        r = self.client.post('/api/simulate', data='not json',
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)


if __name__ == '__main__':
    unittest.main(verbosity=2)
