"""Check the original scorer's step reconciliation without Docker or model calls."""
import unittest
from pathlib import Path

from score import EXPECTED, SPEC_DIRS, parse_rules


def fixture(missing=None):
    lines=[]
    for component,steps in EXPECTED.items():
        total=0
        missed=0
        folder=SPEC_DIRS[component]
        for index,count in enumerate(steps,1):
            name=f'/spec/{folder}/checks/check_{folder.replace("-","_")}_{index}.sh'
            lines.append(f'=== {component} {name}')
            if (component,index)==missing:
                lines.append(f'NO RESULT from {name}')
                missed+=1
            else:
                lines.append(f'RESULT: {count} passed, 0 failed')
                total+=count
        lines.append(f'SCORE {component} {total} {missed}')
    return '\n'.join(lines)


class ScoreParserTests(unittest.TestCase):
    def test_full_and_missing_step(self):
        self.assertEqual(parse_rules(fixture())['total'],272)
        score=parse_rules(fixture(('A',1)))
        self.assertEqual((score['total'],score['unreported'],score['checks_without_result']),(251,21,1))
        self.assertEqual(score['components']['A']['failed'],0)

    def test_timeout_variants_and_partial_role_result(self):
        log = fixture().replace(
            "RESULT: 21 passed, 0 failed",
            "NOTE: the 22 second time budget ran out; remaining rules were not checked\nRESULT: 16 passed, 1 failed",
            1).replace("SCORE A 76 0", "SCORE A 71 1")
        for comp, count, size, wording in [('B', 15, 66, '22 second '), ('C', 13, 56, '22 second '),
                                           ('D', 5, 21, ''), ('E', 9, 53, '')]:
            check = f"FAIL 1 not reached: the check's {wording}time budget ran out (slow)\n"
            group = SPEC_DIRS[comp]
            header = f"=== {comp} /spec/{group}/checks/check_{group.replace('-', '_')}_1.sh\n"
            log = log.replace(header+f"RESULT: {count} passed, 0 failed",
                              header+check+f"RESULT: {count-1} passed, 1 failed").replace(
                              f"SCORE {comp} {size} 0", f"SCORE {comp} {size-1} 1")
        result = parse_rules(log)
        self.assertEqual((result['total'], result['timed_explicit'], result['timed_unreported'],
                          result['timed_skips'], result['unreported']), (263, 4, 4, 8, 4))

    def test_channel_budget_skip_is_distinct_from_product_timeout_failure(self):
        log = fixture()
        header = "=== B /spec/channels/checks/check_channels_1.sh\n"
        log = log.replace(header+"RESULT: 15 passed, 0 failed", header+
             "FAIL 1 skipped: the check's time budget is used up (earlier rules were slow)\n"
             "FAIL 2 topic update: request timed out\nRESULT: 13 passed, 2 failed").replace(
             "SCORE B 66 0", "SCORE B 64 2")
        result = parse_rules(log)
        self.assertEqual((result['timed_explicit'], result['timed_skips']), (1, 1))

    def test_archived_5_1_role_timeout(self):
        log = (Path(__file__).resolve().parents[1] / 'rescore/5.1_r2.log').read_text()
        result = parse_rules(log)
        role1 = next(v for v in result['steps'] if v['component'] == 'A' and v['step'] == 1)
        self.assertEqual((role1['passed'], role1['failed'], role1['timed_unreported']), (4, 5, 12))
        self.assertEqual(result['timed_skips'], result['timed_explicit'] + result['timed_unreported'])

    def test_inconsistent_log_is_rejected(self):
        for value in (fixture().replace('SCORE A 76 0','SCORE A 77 0'),
                      fixture().replace('/check_roles_2.sh','/check_roles_1.sh'),
                      fixture().replace('SCORE E 53 0','')):
            with self.subTest(value=value[-40:]), self.assertRaises(ValueError):
                parse_rules(value)


if __name__ == '__main__':
    unittest.main()
