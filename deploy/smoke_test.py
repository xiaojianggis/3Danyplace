"""Run on the server; exercises a small real USGS job via the running API."""
import json
import time
import urllib.request
from http.cookies import SimpleCookie

BASE = 'http://127.0.0.1:8081/3Danything/'
response = urllib.request.urlopen(BASE, timeout=30)
cookie = SimpleCookie(response.headers['Set-Cookie'])
value = cookie['lidar_session'].value


def api(path, body=None, method=None, headers=None):
    request = urllib.request.Request(BASE + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={'Cookie': 'lidar_session=' + value,
                 'Content-Type': 'application/json',
                 'Origin': 'https://www.biometeors.com', **(headers or {})},
        method=method)
    return urllib.request.urlopen(request, timeout=120)


def wait_job(job_id, surface=False):
    for _ in range(150):
        job = json.load(api('api/jobs/' + job_id))
        status = (job.get('surface_build') or {}) if surface else job
        # Surface status is also exposed by the job detail endpoint.
        if surface and job.get('meta', {}).get('surfaces', {}).get('dsm'):
            return job
        if status.get('state') in ('error', 'failed', 'cancelled'):
            raise RuntimeError(json.dumps(job))
        if not surface and status.get('state') == 'done':
            return job
        time.sleep(2)
    raise TimeoutError(json.dumps(job))


bbox = [-75.1675, 39.906, -75.1672, 39.9062]
quote = json.load(api('api/quote', {'bbox': bbox, 'detail': 'high'}))
assert quote['ok'] and quote['surveys'], quote
job_id = json.load(api('api/jobs', {'name': 'Deployment verification', 'bbox': bbox,
    'detail': 'high', 'surveys': [quote['surveys'][0]['name']]}))['id']
print('Verification job:', job_id, flush=True)
job = wait_job(job_id)
print('Point download complete', flush=True)
for name in ['points.laz', 'points.copc.laz']:
    with api('files/' + job_id + '/' + name, headers={'Range': 'bytes=0-15'}) as response:
        assert response.status == 206 and response.read().startswith(b'LASF')
json.load(api('api/jobs/' + job_id + '/surface', {'method': 'dsm', 'surface_sample_m': 0.5}))
job = wait_job(job_id, surface=True)
with api('files/' + job_id + '/surface_dsm_grid.tif', headers={'Range': 'bytes=0-15'}) as response:
    assert response.status == 206
    assert response.read()[:4] in (b'II*\x00', b'MM\x00*', b'II+\x00', b'MM\x00+')
print('PASS point-cloud exports, DSM generation, GeoTIFF export and HTTP ranges', flush=True)
