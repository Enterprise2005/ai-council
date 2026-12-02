"""Run one bridge consultation through the application's guarded DSH adapter."""
import json
import sys
import threading
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(APP_ROOT))

from core.adapters import _parse_json_lines, run_dsh
from core.settings import load_settings


def main():
    try:
        request = json.load(sys.stdin)
        result = run_dsh(
            request['prompt'], runtime_directory=APP_ROOT / '.runtime' / 'mcp-dsh',
            timeout_seconds=request['timeoutSeconds'], cancel_event=threading.Event(),
            session_id=request.get('sessionId'),
            reasoning_effort=load_settings()[0].dsh_reasoning_effort,
        )
        turn_end = next((event for event in reversed(_parse_json_lines(result.process.stdout))
                         if event.get('type') == 'status' and event.get('phase') == 'turn_end'), {})
        print(json.dumps({'answer': result.text, 'sessionId': result.session_id,
                          'reason': turn_end.get('reason'), 'usage': result.usage,
                          'model': result.model}, ensure_ascii=False), flush=True)
        return 0
    except Exception as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False), flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
