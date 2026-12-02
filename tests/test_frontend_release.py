import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from core.web_settings import WebSettings
from main import create_app


class FrontendReleaseTest(unittest.TestCase):
    def test_production_frontend_and_api_share_the_origin(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'index.html').write_text('<main>CloudPivot</main>', encoding='utf-8')
            assets = root / 'assets'
            assets.mkdir()
            (assets / 'index-deadbeef.js').write_text('export {};', encoding='utf-8')

            app = create_app(settings=WebSettings(database_url='', frontend_root=root))
            with TestClient(app) as client:
                for route in ('/', '/invite', '/operations/invitations', '/settings/models'):
                    with self.subTest(route=route):
                        response = client.get(route)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.headers['cache-control'], 'no-cache')
                        self.assertIn('CloudPivot', response.text)

                self.assertEqual(client.get('/assets/index-deadbeef.js').text, 'export {};')
                self.assertEqual(client.get('/assets/missing.js').status_code, 404)
                self.assertEqual(client.get('/api/health').json(), {'status': 'ok'})
                self.assertEqual(client.get('/api/missing').status_code, 404)

    def test_development_configuration_keeps_the_api_only(self):
        app = create_app(settings=WebSettings(database_url='', frontend_root=None))
        with TestClient(app) as client:
            self.assertEqual(client.get('/').status_code, 404)
            self.assertEqual(client.get('/api/health').status_code, 200)
