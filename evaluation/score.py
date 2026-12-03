"""Score one archived agent app on the unchanged 272-rule suite and independent 22 checks."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import held_out

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SCORER = ROOT / 'tools/rescore.sh'
SPEC = ROOT / 'spec-copies/5.3'
EXPECTED = {'A': [21, 23, 26, 6], 'B': [15, 24, 10, 17], 'C': [13, 10, 8, 11, 14],
            'D': [5, 7, 6, 3], 'E': [9, 8, 8, 5, 7, 8, 8]}
SPEC_DIRS = {'A': 'roles', 'B': 'channels', 'C': 'features', 'D':'cluster', 'E':'irc-ui'}


def atomic_json(path, data):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n')
    temp.replace(path)


def timestamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def file_hash(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def tree_hash(path):
    inventory = {}
    for child in sorted(path.rglob('*')):
        rel = child.relative_to(path).as_posix()
        if child.is_symlink():
            inventory[rel] = ['symlink', os.readlink(child)]
        elif child.is_file():
            inventory[rel] = ['file', file_hash(child), bool(child.stat().st_mode & 0o111)]
        else:
            inventory[rel] = ['dir']
    return hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()


def parse_rules(log):
    """Reconcile every expected step; a crashed wrapper's synthetic failure is not a measured assertion."""
    summaries = re.findall(r'^SCORE ([A-E]) (\d+) (\d+)$', log, re.M)
    if len(summaries) != 5 or {k for k,_,_ in summaries} != set(EXPECTED):
        raise ValueError('the original scoring driver did not emit all five component summaries')
    records = []
    parts = re.split(r'^=== ([A-E]) (/spec/\S+)\s*$', log, flags=re.M)
    for k, script, body in zip(parts[1::3], parts[2::3], parts[3::3]):
        prefix = f'/spec/{SPEC_DIRS[k]}/checks/check_{SPEC_DIRS[k].replace("-", "_")}_'
        if not script.startswith(prefix) or not script.endswith('.sh'):
            raise ValueError(f'Unexpected check path {script}')
        index = int(script[len(prefix):-3])
        expected = EXPECTED[k][index - 1]
        measured = re.findall(r'^RESULT: (\d+) passed, (\d+) failed\s*$', body, re.M)
        sentinel = f'NO RESULT from {script}' in body
        if sentinel and measured or not sentinel and len(measured) != 1:
            raise ValueError(f'Unexpected output for {script}')
        passed, failed = map(int, measured[0]) if measured else (0, 0)
        if passed + failed > expected: raise ValueError(f'Too many checks reported for {script}')
        unreported = expected - passed - failed
        # B and C include "22 second", D and E omit it. A ends early with a NOTE and a partial RESULT.
        missed_ids = set(re.findall(r"^FAIL (\d+) (?:not reached: the check's (?:22 second )?time budget ran out|skipped: the check's time budget is used up)\b",
                                    body, re.M))
        explicit = len(missed_ids)
        partial_deadline = k == 'A' and bool(re.search(r'^NOTE: the 22 second time budget ran out;', body, re.M))
        timed_unreported = unreported if partial_deadline and measured else 0
        if explicit > failed and measured:
            raise ValueError(f'Timed failures exceed reported failures for {script}')
        records.append(dict(component=k, step=index, check=script, expected=expected, passed=passed,
                            failed=failed, unreported=unreported, missing_result=sentinel,
                            timed_explicit=explicit, timed_unreported=timed_unreported))
    components = {}
    for k, original_passes, original_failures in summaries:
        subset = [v for v in records if v['component'] == k]
        if [v['step'] for v in subset] != list(range(1,len(EXPECTED[k])+1)):
            raise ValueError(f'Unexpected step sequence for {k}')
        passes = sum(v['passed'] for v in subset)
        fails = sum(v['failed'] for v in subset)
        missing = sum(v['missing_result'] for v in subset)
        if (int(original_passes), int(original_failures)) != (passes, fails + missing):
            raise ValueError(f'Score totals disagree in {k}')
        components[k] = dict(passed=passes, failed=fails, expected=sum(EXPECTED[k]),
                             unreported=sum(v['unreported'] for v in subset), missing_result_steps=missing)
    return dict(total=sum(v['passed'] for v in records), expected=272, components=components,
                steps=records, checks_without_result=sum(v['missing_result'] for v in records),
                unreported=sum(v['unreported'] for v in records),
                timed_explicit=sum(v['timed_explicit'] for v in records),
                timed_unreported=sum(v['timed_unreported'] for v in records),
                timed_skips=sum(v['timed_explicit'] + v['timed_unreported'] for v in records))


def original_272(job, dest, image):
    """Use the published Run 5.3 script unmodified, with a private one-row run manifest."""
    with tempfile.TemporaryDirectory(prefix='.m3-rescore-', dir=dest) as td:
        stage = Path(td)
        (stage/'tools').mkdir()
        shutil.copy2(SCORER, stage/'tools/rescore.sh')
        (stage/'spec-copies').mkdir()
        (stage/'spec-copies/5.3').symlink_to(SPEC, target_is_directory=True)
        jobs = stage/'tasks/slack-clone-course/jobs'
        jobs.mkdir(parents=True)
        (jobs/job.name).symlink_to(job, target_is_directory=True)
        (stage/'graded-runs.tsv').write_text('run\trepeat\tjob\tcost\tstart\tend\tnote\n5.3\t1\t'+job.name+'\t0\t-\t-\t\n')
        env = dict(os.environ, IMAGE=image, PAR='1')
        proc = subprocess.run(['/bin/bash',str(stage/'tools/rescore.sh'),'5.3_r1'],cwd=stage,env=env,
                              text=True,capture_output=True,timeout=1800)
        raw = stage/'rescore/5.3_r1.log'
        if raw.exists(): shutil.copy2(raw,dest/'rescore.log')
        if proc.returncode != 0 or not raw.exists():
            raise RuntimeError('Docker/scoring driver failed: '+proc.stderr[-900:])
        text = raw.read_text(errors='replace')
        result = parse_rules(text)
        result.update(scorer_sha256=file_hash(SCORER), check_tree_sha256=tree_hash(SPEC), raw_log='rescore.log')
        return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('job',type=Path, help='one course job directory with one generated artifacts/app')
    parser.add_argument('--out',required=True,type=Path,help='directory for this run’s raw and structured scores')
    parser.add_argument('--image',help='pristine course image with all standard dependencies')
    parser.add_argument('--suite',choices=('both','rules','held-out'),default='both')
    options=parser.parse_args()
    job=options.job.resolve()
    output=options.out.resolve()
    output.mkdir(parents=True, exist_ok=True)
    apps=list(job.glob('*/artifacts/app'))
    if len(apps)!=1: raise ValueError(f'Expected one archived app in {job}')
    app=apps[0]
    image=options.image or held_out.course_image()
    image_id=held_out.execute('docker','image','inspect','--format','{{.Id}}',image).stdout.strip()
    meta={'job':job.name,'trial':app.parent.parent.name,'image_id':image_id,'app_sha256':tree_hash(app),
          'launcher_present':(app/'start.sh').is_file(),'launcher_executable':os.access(app/'start.sh',os.X_OK)}
    error=False
    for suite,filename in [('rules','score.json'),('held-out','held-out.json')]:
        if options.suite not in ('both',suite):continue
        result=dict(meta,start=timestamp(),suite=suite,status='incomplete')
        try:
            if suite=='rules':
                result.update(original_272(job,output,image_id),status='measured')
            else:
                held_out.evaluate(job,result,image=image_id,junit_path=output/"held-out.junit.xml")
        except (OSError,RuntimeError,ValueError,subprocess.SubprocessError) as e:
            result['error']=str(e)[-2500:]
            error=True
        result['end']=timestamp()
        if tree_hash(app) != meta['app_sha256']:raise RuntimeError('Archived app changed during evaluation')
        atomic_json(output/filename,result)
        print(suite,job.name,result['status'],result.get('passed',result.get('total')),flush=True)
    return 2 if error else 0


if __name__=='__main__':
    sys.exit(main())
