"""Read-only local shutdown readiness; no business orchestration or observation writes."""

import re
import sys
import traceback
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from china_stock_sim.config import load_settings

COMMANDS = {'shutdown-status', 'shutdown-context'}


def register_commands(commands):
    context = commands.add_parser('shutdown-context', help='按本机配置和交易日历独立校验菜单栏采样范围')
    context.add_argument('--sampled-at', required=True)
    commands.add_parser('shutdown-status', help='只读核对当晚日结和下一交易日冻结计划的关机就绪状态')


def execute(args, root):
    try:
        from .status import build_status

        if getattr(args, 'command', None) == 'shutdown-context':
            from .status import native_context
            return native_context(load_settings(root), args.sampled_at), 0
        result = build_status(load_settings(root))
        diagnostic = result.get('diagnostic', {})
        if diagnostic.get('stack'):
            error = diagnostic.get('exception_type', 'Error')
            if not isinstance(error, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}', error):
                error = 'Error'
            code, name = diagnostic.get('sqlite_extended_code'), diagnostic.get('sqlite_name')
            if type(code) is int and isinstance(name, str) and re.fullmatch(r'SQLITE_[A-Z0-9_]{1,64}', name):
                component = 'market_version' if diagnostic.get('component') == 'market_version' else 'readiness'
                print(f'SQLITE {component} {code & 255} {code} {name}', file=sys.stderr)
            legacy = False
            for frame in diagnostic['stack'][:24]:
                if isinstance(frame, str):
                    if re.fullmatch(r'[A-Za-z0-9_.-]{1,120}\.py:[1-9][0-9]{0,6} in [A-Za-z_][A-Za-z0-9_]{0,79}', frame):
                        print(frame, file=sys.stderr)
                        legacy = True
                    continue
                print(f'  File "{frame["file"]}", line {frame["line"]}, in {frame["function"]}', file=sys.stderr)
            print(f'{error}: SHUTDOWN_STATUS_UNAVAILABLE' if legacy else error, file=sys.stderr)
            return result, 2
        return result, 0
    except Exception as exc:
        # Preserve fault frames without dumping potentially sensitive exception values.
        print(f'{type(exc).__name__}: SHUTDOWN_STATUS_UNAVAILABLE', file=sys.stderr)
        for frame in traceback.extract_tb(exc.__traceback__):
            print(f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}',
                  file=sys.stderr)
        print(type(exc).__name__, file=sys.stderr)
        now = datetime.now(ZoneInfo('Asia/Shanghai'))
        return {'schema_version': 1, 'state': 'UNKNOWN', 'label': '待核查',
                'business_session': None, 'target_session': None,
                'sampled_at': now.isoformat(), 'expires_at': (now + timedelta(seconds=30)).isoformat(),
                'accounts': [], 'reasons': [{'code': 'PROBE_FAILED',
                    'message': '关机条件读取失败，不能确认可关机'}], 'optional_work': []}, 2
