"""Run with python -m unittest discover -s tests (requires httpx)."""
import os
import tempfile
import unittest
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

os.environ['LIDAR_PUBLIC_MODE'] = '1'
os.environ['LIDAR_SESSION_SECRET'] = 'tests-only-' + '0' * 40
_test_data = tempfile.TemporaryDirectory()
os.environ['LIDAR_STUDIO_DATA'] = _test_data.name

from fastapi.testclient import TestClient
from backend.website import app
from backend import jobs


class WebsiteTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app, base_url='https://www.biometeors.com')

    def test_html_assets_resolve_under_subpath(self):
        client = self.client
        class Assets(HTMLParser):
            def handle_starttag(parser, tag, attrs):
                attrs = dict(attrs)
                asset = attrs.get('src') or (attrs.get('href') if tag == 'link' else None)
                if asset and not urlsplit(asset).scheme:
                    url = urljoin('/3Danything/', asset)
                    self.assertTrue(url.startswith('/3Danything/'), url)
                    self.assertEqual(client.get(url).status_code, 200, url)
        for path in ['/3Danything/', '/3Danything/viewer']:
            response = client.get(path)
            self.assertEqual(response.status_code, 200)
            Assets().feed(response.text)
        self.assertEqual(client.get('/3Danything', follow_redirects=False).status_code, 308)

    def test_jobs_and_files_are_scoped_to_browser(self):
        self.client.get('/3Danything/')
        owner = self.client.cookies.get('lidar_session').split('.')[0]
        job = jobs.create({'owner': owner, 'bbox': [0, 0, 1, 1]})
        self.assertTrue(any(j['id'] == job for j in self.client.get('/3Danything/api/jobs').json()))
        other = TestClient(app, base_url='https://www.biometeors.com')
        for path in [f'api/jobs/{job}', f'files/{job}/job.json']:
            self.assertEqual(other.get('/3Danything/' + path).status_code, 404)
        self.assertFalse(any(j['id'] == job for j in other.get('/3Danything/api/jobs').json()))

    def test_cross_origin_writes_are_rejected(self):
        response = self.client.post('/3Danything/api/jobs', json={}, headers={'Origin': 'https://untrusted.example'})
        self.assertEqual(response.status_code, 403)

    def test_public_surface_capabilities(self):
        config = self.client.get('/3Danything/api/config').json()
        self.assertEqual(config['surface_methods'], ['dsm'])


if __name__ == '__main__':
    unittest.main()
