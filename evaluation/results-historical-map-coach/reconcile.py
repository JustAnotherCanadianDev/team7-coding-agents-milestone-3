"""Verify the saved per-build independent scores against all 22 JUnit cases."""
from pathlib import Path
import hashlib
import json
from xml.etree import ElementTree as ET

HERE=Path(__file__).resolve().parent
IMAGE='sha256:83d655844ea08553abafda46bfc88b1c4d735281191166f13ad6a07d75970c74'
CONTRACT='b77e505f72631e6dbc86b64e818f69bfa4b17fb800a9560e9b81b77cc8ce0685'
HASHES=('fe60c5598e79f308e5336a10c2dd7b56715de52e42f16d30c660099468ed2acd','6fbead02e05cbe4d08953870503dd56058e1a15635e870d99070189d0d50afae')

def main():
    summary=json.loads((HERE/'summary.json').read_text())
    assert summary['image_id']==IMAGE and summary['test_contract_sha256']==CONTRACT
    assert len(summary['runs'])==2
    if (HERE.parent/'test_contract.py').exists():
        assert hashlib.sha256((HERE.parent/'test_contract.py').read_bytes()).hexdigest()==CONTRACT
    for i,(row,digest) in enumerate(zip(summary['runs'], HASHES),start=1):
        build=HERE/f'build-{i}'
        record=json.loads((build/'held-out.json').read_text())
        assert record['status']=='measured' and record['total']==22
        assert record['job']==row['job'] and record['trial']==row['trial']
        assert record['test_contract_sha256']==CONTRACT and record['image_id']==IMAGE
        assert record['app_sha256']==row['app_sha256']==digest
        xml=ET.parse(build/'held-out.junit.xml').findall('.//testcase')
        statuses={}
        for case in xml:
            name=case.get('name')
            assert name and name not in statuses
            statuses[name]=next((state for tag,state in [('failure','fail'),('error','error'),('skipped','skipped')] if case.find(tag) is not None),'pass')
        assert len(statuses)==22 and statuses=={x['name']:x['status'] for x in record['checks']}
        passed=sum(v=='pass' for v in statuses.values())
        assert row['independent_passed']==record['passed']==passed
        assert row['public_passed']==(252,272)[i-1] and row['independent_total']==22
        print(f"Build {i}: {passed}/22, {record['components']['M0']['passed']}/4 startup.")
if __name__=='__main__':
    main()
