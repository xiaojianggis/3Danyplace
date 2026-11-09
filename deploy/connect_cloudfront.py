"""Add only /3Danything routes to the existing distribution; preserve other routes."""
import copy
import json
from pathlib import Path
import boto3

DISTRIBUTION = 'E3AGIRZEM95HDQ'
ORIGIN = 'biometeors-3danything'
VPC_ORIGIN = 'vo_7qTNXht2K5CEMNYdAIzphr'
client = boto3.client('cloudfront')
assert client.get_vpc_origin(Id=VPC_ORIGIN)['VpcOrigin']['Status'] == 'Deployed'
result = client.get_distribution_config(Id=DISTRIBUTION)
config = result['DistributionConfig']
before = copy.deepcopy(config)
origins = config['Origins']['Items']
if not any(o['Id'] == ORIGIN for o in origins):
    origin = copy.deepcopy(next(o for o in origins if o['Id'] == 'biometeors-analytics-pilot'))
    origin['Id'] = ORIGIN
    origin['VpcOriginConfig']['VpcOriginId'] = VPC_ORIGIN
    origins.append(origin)
    config['Origins']['Quantity'] = len(origins)
behaviors = config['CacheBehaviors']['Items']
template = next(b for b in behaviors if b['PathPattern'] == '/biometeors-analytics/*')
for path in ['/3Danything', '/3Danything/*']:
    if not any(b['PathPattern'] == path for b in behaviors):
        behavior = copy.deepcopy(template)
        behavior['PathPattern'] = path
        behavior['TargetOriginId'] = ORIGIN
        behaviors.insert(0, behavior)
config['CacheBehaviors']['Quantity'] = len(behaviors)
assert config['DefaultCacheBehavior'] == before['DefaultCacheBehavior']
for old in before['CacheBehaviors']['Items']:
    assert old in behaviors
if config == before:
    print('Tool routes already configured')
else:
    Path('/private/tmp/3danything-cloudfront-pre-update.json').write_text(json.dumps(result, default=str))
    result = client.update_distribution(Id=DISTRIBUTION, IfMatch=result['ETag'], DistributionConfig=config)
    print('Distribution:', result['Distribution']['Id'], result['Distribution']['Status'])
