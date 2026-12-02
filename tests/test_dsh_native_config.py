"""Exercise installed DSH composition without booting or calling a model."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.adapters import discover_dsh, run_dsh
from core.process_runner import ProcessResult, run_process


class NativeDshConfigTests(unittest.TestCase):
    def test_effort_overlay_preserves_selection_in_native_composer(self):
        executable, cli = discover_dsh()
        if executable is None or cli is None:
            self.skipTest('DSH Desktop is not installed')
        helper = Path(__file__).resolve().parents[1]/'core/dsh_model_config.mjs'
        policy = helper.parents[1]/'dsh-text-only.patch.yml'
        with tempfile.TemporaryDirectory() as directory:
            runtime=Path(directory)
            def compose(overlays):
                result=run_process([str(executable),str(helper),str(cli),*map(str,overlays)],
                    cwd=runtime,timeout_seconds=30,cancel_event=threading.Event(),
                    environment={'ELECTRON_RUN_AS_NODE':'1','DSH_TELEMETRY_DISABLED':'1'})
                self.assertEqual(result.exit_code,0,result.stderr)
                return json.loads(result.stdout)
            before=compose([policy])
            def execute(args,**kwargs):
                if '--json' not in args:
                    return run_process(args,**kwargs)
                overlays=[args[i+1] for i,arg in enumerate(args) if arg=='--patch']
                after=compose(overlays)
                self.assertEqual(after['provider'],before['provider'])
                self.assertEqual(after['model'],before['model'])
                self.assertEqual(after['reasoningEffort'],'high')
                return ProcessResult(args,0,json.dumps({'type':'final','text':'ok'}),'',.1)
            with patch('core.adapters.run_process',side_effect=execute):
                result=run_dsh('offline test',runtime_directory=runtime,timeout_seconds=30,
                    cancel_event=threading.Event(),reasoning_effort='high')
            self.assertEqual(result.text,'ok')
