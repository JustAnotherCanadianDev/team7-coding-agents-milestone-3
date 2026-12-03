#!/usr/bin/env python3
"""Verify Shreya's two archived apps, original Run 5.3 records and separate replays."""
import argparse
import csv
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
EVAL = HERE.parent
ROOT = EVAL.parent
sys.path.insert(0, str(EVAL))
from score import file_hash, parse_rules, tree_hash
from held_out import record_xml, expected_tests

COMMIT = 'd1b76b23ce8d70de3a6d7be704fc0ee7bb3a9f8a'
IMAGE = 'sha256:83d655844ea08553abafda46bfc88b1c4d735281191166f13ad6a07d75970c74'
ORIGINALS = {
    1: ('2026-12-02__15-03-48', 'final_task__vKV6MVJ', 'acabd3a01397567c17c33e24ade1fd94533738b95ed427bcd9b18e6c4ec20e2b', 'dd9efca955d6d69e9723788f9f68f8f2fe7b3d5e8bf0d86791ef248639408d0e', '5e7a7c245fad23d84b52230fb07de8d97ef9f02d'),
    2: ('2026-12-02__15-34-42', 'final_task__RYJnGF7', '7fd1ec72a5d926e3bb6c2986e424a173c3db5187807ac0d95ea3108e8667f494', 'c51c7b0d0ed624b38f46c5965e34866821cfbfe2a810b841827be19b0a83e4e5', '9535ae2e05f842f171aebedad6da93f091991cf5')
}
SOURCE_FILES = {
    'm3-runs.tsv':'9269ff02ea1c409b72eab8644b8c58f2b29446941b96a15d366e720e0531f431',
    'm3-runs.out':'d86c72fa856b17e3c031b248096318224b79cc5cdfa514738178da3c6b881cf6',
    'spec-copies/m3/m2imp1/agent-config.yaml':'7ef664186f7d32d92b8713c1008e3fd98ac32f9760be43a16b93a41625a18896',
    'tools/rescore_m3.sh':'dc7fd178c7349738d6d643c5eebd5c9f5d0549cce05c4aea2fb286acbaa6d50b',
}
CHECK_FILES = {
    'tools/rescore.sh':'ba97afaefe29d9c420835fbd93dc545f29d6580df8e04e29f1bb17ac298eee15',
    'evaluation/test_contract.py':'b77e505f72631e6dbc86b64e818f69bfa4b17fb800a9560e9b81b77cc8ce0685',
    'evaluation/held_out.py':'e42a96d43275b57e4e6c57e6a3f20a824b06ebfbdc7bc05c1306032d453c0ebb',
    'evaluation/score.py':'71f0517ba4509965acf93c8188d799f403625795b9b725a9c2271c8d2d4060b9',
}
CHECK_TREE = '21e55d82c6b2dc1ecde0b9d7262bc27b1de007a8b80d58ee04029e7a6b9fbba4'
GENERATION_TREE = '9b67f9facf1f8e0ded42ccc07c86de09f8e0cb7bb22509eac625f88f01b7cc07'

def require(ok, message):
    if not ok: raise ValueError(message)

def read(p):return json.loads(p.read_bytes())

def job_dir(job):return ROOT/'tasks/slack-clone-course/jobs'/job

def sources():
    for name,h in {**SOURCE_FILES,**CHECK_FILES}.items():
        require(file_hash(ROOT/name)==h,'Changed file '+name)
    require(tree_hash(ROOT/'spec-copies/5.3')==CHECK_TREE,'Changed 5.3 evaluation tree')
    require(tree_hash(ROOT/'spec-copies/m3/m2imp1/spec')==GENERATION_TREE,'Changed historical generation spec')
    with (ROOT/'m3-runs.tsv').open(newline='') as f:
        table=[r for r in csv.DictReader(f,delimiter='\t') if r['setting']=='m2imp1']
    require(len(table)==2 and [r['repeat'] for r in table]==['1','2'],'Expected two original, counted m2imp1 records')
    original=[]
    for rep,(job,trial,digest,log_hash,gittree) in ORIGINALS.items():
        row=table[rep-1];lp=f'rescore/m3/m2imp1_r{rep}.log'
        path=job_dir(job)/trial/'artifacts/app'
        require(row['job_folder']==job and not row['note'] and path.is_dir() and tree_hash(path)==digest,'Changed original app or provenance '+str(rep))
        require(file_hash(ROOT/lp)==log_hash,'Changed original public rule log '+str(rep))
        hist=parse_rules((ROOT/lp).read_text())
        require(hist['total']==hist['expected']==272 and not hist['unreported'] and not hist['timed_skips'] and len(hist['steps'])==24,'Historical 272/272 claim does not reconcile')
        original.append({'repeat':rep,'job':job,'trial':trial,'setting':'m2imp1','original_cost_usd':float(row['cost_usd']),
            'app_sha256':digest,'git_tree':gittree,'app_path':str(path.relative_to(ROOT)),
            'historical_public_score':hist['total'],'historical_log':lp,'historical_log_sha256':log_hash})
    return original

def measurements(path,source):
    rules,held=(read(path/n) for n in ('score.json','held-out.json'))
    for r in (rules,held):
        require(r['status']=='measured' and r['image_id']==IMAGE and
                (r['job'],r['trial'],r['app_sha256'])==(source['job'],source['trial'],source['app_sha256']),'Mismatched source or evaluator '+str(path))
    raw=parse_rules((path/'rescore.log').read_text())
    require(all(raw[k]==rules[k] for k in raw) and rules['expected']==272 and len(raw['steps'])==24 and
            rules['check_tree_sha256']==CHECK_TREE and rules['scorer_sha256']==CHECK_FILES['tools/rescore.sh'],'Invalid public replay')
    rows=record_xml(path/'held-out.junit.xml',expected_tests())
    components={}
    for r in rows:
        g=components.setdefault(r['component'],{'total':0,'passed':0});g['total']+=1;g['passed']+=(r['status']=='pass')
    require(held['test_contract_sha256']==CHECK_FILES['evaluation/test_contract.py'] and rows==held['checks']
            and len(rows)==held['total']==22 and held['passed']==sum(r['status']=='pass' for r in rows) and
            components==held['components'] and components['M0']['total']==4,'Invalid held-out replay')
    return {'public_272':rules['total'],'held_out_22':held['passed'],'boot_4':components['M0']['passed'],
            'timed_unreached':rules['timed_skips'],'unreported_rules':rules['unreported'],
            'missing_step_results':rules['checks_without_result'],'held_out_failures':[r['name'] for r in rows if r['status']!='pass'],
            'all_nodes_answered_at_start':held['all_nodes_answered_at_start'],
            'replay_started':rules['start'],'replay_finished':held['end']}

def m2c():
    records=[]
    for i in (1,2):
        path=ROOT/'experiments/runs'/f'M2C-{i}'
        r=read(path/'runtime-manifest.json');m=read(path/'metrics.json');rc=read(path/'receipt.json')
        require(r['config_sha256']==SOURCE_FILES['spec-copies/m3/m2imp1/agent-config.yaml'] and
                r['input_manifest_sha256']==CHECK_TREE and 'brian_coach.py' in r['agent_files']
                and r['agent_files']['default.py']=='403b1b5b9d273522f913c80d2a581e51a7dbd4ac46c1011183cb69cd3e0b5893' and
                m['compression_enabled'] is True and m['coach'] and not any(m['coach'].values())
                and m['job']==rc['job'],'M2C disclosure does not match '+path.name)
        records.append({'condition':path.name,'job':m['job'],'compression_enabled':True,'coach_events':0})
    return records

def full():
    inputs=sources();summary=read(HERE/'summary.json')
    require(summary['source_commit']==COMMIT and summary['evaluator_image_id']==IMAGE and summary['historical_only']
            and summary['contemporaneous_m2c']==m2c(),'Comparison scope or provenance changed')
    require(summary['final_calibration_sha256']==file_hash(EVAL/'calibration/quiet-final-summary.json'),'Closing calibration changed')
    measurements_seen=[]
    for s in inputs:
        folder=HERE/('m2imp1-r'+str(s['repeat']));record=read(folder/'verified.json')
        require(record['source']==s and record['measurement']==measurements(folder,s),'Incorrect comparison record')
        expected_files=('score.json','held-out.json','rescore.log','held-out.junit.xml')
        require(record['artifact_sha256']=={k:file_hash(folder/k) for k in expected_files},'Raw output digest mismatch')
        require(summary['verified_sha256'][folder.name]==file_hash(folder/'verified.json'),'Changed verification record')
        measurements_seen.append(record['measurement'])
    require(measurements_seen==summary['replays'] and summary['included_in_new_condition_means'] is False,'Unexpected grouping or summary')
    return list(zip(inputs,measurements_seen))

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--sources-only',action='store_true')
    args=parser.parse_args()
    if args.sources_only:
        for row in sources(): print(row['job'],row['historical_public_score'],'/ 272 historical')
    else:
        for original,now in full():
            print(original['job'],f"historical {original['historical_public_score']}/272, replay {now['public_272']}/272, held-out {now['held_out_22']}/22, boot {now['boot_4']}/4")
