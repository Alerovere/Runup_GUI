"""Exercise the actual acquisition shell blocks offline, including partial files."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import BytesIO, StringIO
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = (ROOT/'.github/workflows/local-forecast.yml').read_text()


def step(identifier):
    for block in WORKFLOW.split('      - name:'):
        if f'        id: {identifier}\n' in block:
            header, script = block.split('        run: |\n', 1)
            lines = []
            for line in script.splitlines():
                if line and not line.startswith('          '): break
                lines.append(line[10:])
            return header, '\n'.join(lines)
    raise AssertionError('Step assente: '+identifier)


STUB = r'''import json,os,sys
from pathlib import Path
args=sys.argv[1:]
if '-c' in args:os.execv(sys.executable,[sys.executable,*args])
provider=args[args.index('--provider')+1]
out=Path(args[args.index('--output')+1]);log=Path(os.environ['CALL_LOG'])
history=[json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
attempt=sum(r['provider']==provider for r in history)+1
with log.open('a') as f:f.write(json.dumps(dict(provider=provider,args=args))+'\n')
out.mkdir(exist_ok=True)
if provider=='meteocean':
 (out/'surge-native.csv').write_text('partial meteorological surge')
 if attempt<=int(os.environ.get('FAIL_METEOCEAN','0')):sys.exit(int(os.environ.get('FAILURE_CODE','1')))
elif os.environ.get('FAIL_COPERNICUS')=='true':
 (out/'incomplete.csv').write_text('partial Copernicus data');sys.exit(int(os.environ.get('FAILURE_CODE','1')))
(out/'forecast.json').write_text(json.dumps(dict(mode=provider)))
(out/'calculations.csv').write_text('data_mode\n'+provider+'\n')
'''


class WorkflowFallbackTests(unittest.TestCase):
    def run_acquisition(self, folder, primary='meteocean', failures=0, cop_failure=False, failure_code=1):
        root = Path(folder)
        (root/'_site').mkdir()
        (root/'runner').mkdir()
        binaries = root/'bin'; binaries.mkdir()
        (binaries/'python').write_text('#!'+sys.executable+'\n'+STUB)
        # Ignore the GNU timeout wrapper in offline fixtures; run its command.
        (binaries/'timeout').write_text('#!/bin/sh\nshift\nshift\nexec "$@"\n')
        (binaries/'sleep').write_text('#!/bin/sh\nexit 0\n')
        for path in binaries.iterdir(): path.chmod(0o755)
        env = dict(os.environ, PATH=str(binaries)+os.pathsep+os.environ.get('PATH',''),
                   FORECAST_PROVIDER=primary, RUNNER_TEMP=str(root/'runner'),
                   GITHUB_STEP_SUMMARY=str(root/'summary'), CALL_LOG=str(root/'calls'),
                   FAIL_METEOCEAN=str(failures), FAIL_COPERNICUS=str(cop_failure).lower(), FAILURE_CODE=str(failure_code))
        def execute(identifier):
            return subprocess.run(['/bin/bash','-e','-c',step(identifier)[1]], cwd=root,
                                  env=env, capture_output=True, text=True, timeout=10)
        first = execute('primary_forecast')
        result = execute('copernicus_fallback') if first.returncode and primary=='meteocean' else first
        calls = [json.loads(line) for line in (root/'calls').read_text().splitlines()]
        return root, result, calls

    def test_primary_success_does_not_download_copernicus(self):
        with tempfile.TemporaryDirectory() as folder:
            root, result, calls = self.run_acquisition(folder)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([r['provider'] for r in calls], ['meteocean'])
            self.assertEqual(json.loads((root/'_site/data/forecast.json').read_text())['mode'], 'meteocean')

    def test_transient_primary_failure_recovers_before_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            _, result, calls = self.run_acquisition(folder, failures=1)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([r['provider'] for r in calls], ['meteocean']*2)

    def test_fallback_replaces_the_whole_bulletin_without_partial_surge_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root, result, calls = self.run_acquisition(folder, failures=3)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([r['provider'] for r in calls], ['meteocean']*3+['copernicus'])
            self.assertIn('--fallback-from', calls[-1]['args'])
            published = root/'_site/data'
            self.assertEqual(json.loads((published/'forecast.json').read_text())['mode'], 'copernicus')
            self.assertFalse((published/'surge-native.csv').exists())
            self.assertIn('copernicus', (published/'calculations.csv').read_text())
            self.assertEqual(len(list((root/'runner').iterdir())), 3)

    def test_both_providers_failing_leave_nothing_to_deploy(self):
        with tempfile.TemporaryDirectory() as folder:
            root, result, calls = self.run_acquisition(folder, failures=3, cop_failure=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual([r['provider'] for r in calls], ['meteocean']*3+['copernicus']*2)
            self.assertFalse((root/'_site/data').exists())

    def test_timeouts_are_reported_explicitly_and_never_publish_partial_data(self):
        for code in (124,137):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as folder:
                root, result, calls = self.run_acquisition(folder, failures=3, cop_failure=True, failure_code=code)
                self.assertNotEqual(result.returncode,0)
                self.assertEqual(len(calls),5)
                self.assertIn('interrotto per timeout dopo 600 secondi',result.stdout)
                self.assertIn(f'codice {code}',result.stdout)
                self.assertFalse((root/'_site/data').exists())

    def test_real_errors_remain_distinct_from_timeouts(self):
        with tempfile.TemporaryDirectory() as folder:
            _, result, _ = self.run_acquisition(folder, failures=3,cop_failure=True)
            self.assertIn('fallito (codice 1)',result.stdout)
            self.assertNotIn('interrotto per timeout',result.stdout)

    def test_explicit_copernicus_failure_does_not_switch_back_to_meteocean(self):
        with tempfile.TemporaryDirectory() as folder:
            root, result, calls = self.run_acquisition(folder, primary='copernicus', cop_failure=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual([r['provider'] for r in calls], ['copernicus']*3)
            self.assertFalse((root/'_site/data').exists())

    def test_workflow_uses_failure_outcome_not_continue_on_error_conclusion(self):
        primary, script = step('primary_forecast')
        fallback, fallback_script = step('copernicus_fallback')
        self.assertIn("continue-on-error: ${{ env.FORECAST_PROVIDER == 'meteocean' }}", primary)
        self.assertIn("inputs.mode != 'demo'", primary)
        self.assertIn("!cancelled() && steps.primary_forecast.outcome == 'failure'", fallback)
        self.assertIn("env.FORECAST_PROVIDER == 'meteocean'", fallback)
        self.assertNotIn('.conclusion', fallback)
        self.assertIn('timeout --kill-after=15s 600s', script)
        self.assertIn('timeout --kill-after=15s 600s', fallback_script)
        self.assertLess(WORKFLOW.index('run: test -s _site/data/forecast.json'),
                        WORKFLOW.index('uses: actions/upload-pages-artifact'))
        self.assertIn("cron: '40 6 * * *'", WORKFLOW)


class FallbackIdentityTests(unittest.TestCase):
    def cli(self):
        spec = importlib.util.spec_from_file_location('forecast_update_cli', ROOT/'scripts/update_forecasts.py')
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        return module

    def test_cli_records_fallback_without_changing_model_results(self):
        cli = self.cli()
        bulletin = dict(mode='copernicus', generated_at='2026-12-09T06:45:00Z',
                        locations={'site':{'hourly':[{'twl_mean_m':1.23}]}})
        expected = deepcopy(bulletin); csvs = {'site.csv':'data_mode,twl_m\ncopernicus,1.23\n'}
        with patch.object(cli, 'build_bulletin', return_value=(bulletin,csvs)), patch.object(cli, 'write_bulletin') as write, \
             patch('sys.argv',['update','--provider','copernicus','--fallback-from','meteocean']), redirect_stdout(StringIO()):
            cli.main()
        actual = write.call_args.args[0]
        self.assertEqual(actual['provider_fallback']['from_provider'], 'meteocean')
        self.assertEqual(actual['provider_fallback']['to_provider'], 'copernicus')
        self.assertEqual({k:v for k,v in actual.items() if k!='provider_fallback'}, expected)
        self.assertEqual(write.call_args.args[1], csvs)

    def test_cli_rejects_demo_or_meteocean_marked_as_copernicus_fallback(self):
        cli = self.cli()
        for args in [['--demo','--provider','copernicus'],['--provider','meteocean']]:
            with self.subTest(args=args), patch.object(cli,'build_bulletin') as build, \
                 patch('sys.argv',['update',*args,'--fallback-from','meteocean']), redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit): cli.main()
                build.assert_not_called()

    def test_png_carries_actual_provider_and_fallback_in_visible_copy_and_metadata(self):
        from test_infographic import fixture
        from forecast_service import infographic as g
        bulletin, unit = fixture(); bulletin.update(mode='copernicus', provider_fallback=dict(from_provider='meteocean',to_provider='copernicus'))
        visible = []; original = g.Canvas.text
        def record(canvas, text, *a, **kw):
            visible.append(text); return original(canvas,text,*a,**kw)
        with tempfile.TemporaryDirectory() as folder, patch.object(g.Canvas,'text',record):
            raw, _ = g.render_card(bulletin, bulletin['locations']['borghetto'], unit, folder, slug='borghetto', unit_id='uno')
        with Image.open(BytesIO(raw)) as image: meta = json.loads(image.info['Onde-a-riva'])
        self.assertEqual(meta['data_provider'],'copernicus')
        self.assertEqual(meta['provider_fallback'],bulletin['provider_fallback'])
        self.assertIn('Dati: Copernicus Marine',visible)
        self.assertIn('Fonte alternativa: Copernicus',visible)
        self.assertNotIn('Dati: MeteOcean – UniGE (onde e surge) · NOAA (marea)',visible)

    def test_telegram_fallback_has_the_right_source_and_fits_the_caption_limit(self):
        from test_telegram_daily import fixture, NOW
        from forecast_service.telegram_daily import prepare_deliveries, WARNING
        with tempfile.TemporaryDirectory() as folder:
            bulletin, _ = fixture(folder)
            bulletin.update(mode='copernicus',provider_fallback=dict(from_provider='meteocean',to_provider='copernicus'))
            deliveries = prepare_deliveries(bulletin,folder,now=NOW)
        for delivery in deliveries:
            self.assertIn('Dati: Copernicus Marine (fonte alternativa a MeteOcean).',delivery['caption'])
            self.assertIn(WARNING,delivery['caption'])
            self.assertLessEqual(len(delivery['caption']),1024)
            self.assertNotIn('Dati: MeteOcean + marea NOAA.',delivery['caption'])
