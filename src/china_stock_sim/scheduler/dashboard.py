"""Publish the status homepage without entering the financial workflow."""

import fcntl
import hashlib
import json
import subprocess
import tomllib

from china_stock_sim.common.fees import aware_time
from china_stock_sim.config import local_path
from china_stock_sim.market.storage import atomic_text
from china_stock_sim.reporting.run_home import render_home

from .evening_history import save_outcome


def _owned(settings, relative):
    path = settings.root / relative
    for candidate in (path, *path.parents):
        if candidate == settings.root:
            break
        if candidate.is_symlink():
            raise ValueError('首页发布路径不接受符号链接')
    return local_path(settings.root, relative)


def _open(home):
    try:
        return subprocess.run(['/usr/bin/open', str(home)], capture_output=True,
                              timeout=10, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def dashboard_settings(settings):
    path = _owned(settings, 'configs/dashboard.toml')
    with path.open('rb') as stream:
        raw = tomllib.load(stream)
    expected = {'schema_version', 'enabled', 'refresh_minutes',
                'browser_refresh_seconds', 'stale_after_seconds'}
    if set(raw) != expected or type(raw['enabled']) is not bool:
        raise ValueError('首页配置字段或启用类型无效')
    for key, value in {'schema_version': 1, 'refresh_minutes': 2,
                       'browser_refresh_seconds': 60, 'stale_after_seconds': 1800}.items():
        if type(raw[key]) is not int or raw[key] != value:
            raise ValueError('首页配置须符合现行刷新日程: ' + key)
    return raw


def refresh_dashboard(settings, *, open_page=False, builder=None):
    from china_stock_sim.scheduler.status import build_status

    config = dashboard_settings(settings)
    if not config['enabled']:
        return {'state': 'DISABLED', 'reason': 'DASHBOARD_DISABLED'}
    home = _owned(settings, 'reports/index.html')
    lock = _owned(settings, 'data/state/dashboard-refresh.lock')
    lock.parent.mkdir(parents=True, exist_ok=True)
    history_unavailable = False
    with lock.open('a') as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'state': 'BUSY', 'reason': 'DASHBOARD_REFRESH_IN_PROGRESS'}
        try:
            value = (builder or build_status)(settings)
            sampled = aware_time(value['sampled_at'])
            if home.is_file():
                import re
                match = re.search(r'<script type="application/json" id="run-home-data">(.*?)</script>',
                                  home.read_text(), re.DOTALL)
                if match and aware_time(json.loads(match[1])['status']['sampled_at']) > sampled:
                    return {'state': 'SKIPPED', 'reason': 'OLDER_SAMPLE', 'home': str(home)}
            value = dict(value)
            value['publication_id'] = hashlib.sha256(json.dumps(value, sort_keys=True,
                ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
            payload = json.dumps(value, ensure_ascii=False, indent=2) + '\n'
            html = render_home(value)
            output = _owned(settings, 'reports/dashboard-snapshots/' + value['publication_id'] + '.json')
            # HTML is the single commit point. Its matching JSON is immutable and
            # already complete before this generation can become visible.
            atomic_text(output, payload)
            atomic_text(home, html)
            evening = value.get('evening') or {}
            missed = sum(bool(r.get('missed_at')) for r in evening.get('accounts', []))
            if evening.get('delivery_evidence'):
                evidence = evening['delivery_evidence']
                context = {k: evidence.get(k) for k in ('complete', 'coverage_complete', 'generation',
                    'ready_after', 'pending_count', 'delivery_versions', 'physical_guard', 'physical_attestation',
                    'verified_capture_id', 'verified_capture_receipt', 'clock_comparison', 'reason', 'shutdown_dependency_digest', 'publication_sha256')}
                context.update(session=evening.get('session'), target_session=evening.get('target'),
                               sampled_at=value['sampled_at'], net_timing=evening.get('net_timing'))
                last_run = evidence.get('run_receipt') or {}
                context.update(necessary_end_at=evening.get('necessary_end_at'), necessary_end_guard=evening.get('necessary_end_guard'),
                               run_capture_generation=last_run.get('capture_generation'),
                               necessary_run_id=last_run.get('run_id'), missing=evidence.get('missing', []),
                               backup_counts=evening.get('backup_counts'), last_delivered_at=evening.get('first_financial_end') or evening.get('previously_delivered_at'))
                first_delivery = evening.get('first_financial_delivery') or {}
                if (evening.get('completion_end') and evidence.get('publication_sha256')
                        and first_delivery.get('delivery_generation') == evidence.get('generation')):
                    from .delivery_clock import remember_current_report

                    try:
                        remember_current_report(settings, evidence)
                    except (OSError, ValueError):
                        history_unavailable = True
                try:
                    atomic_text(_owned(settings, 'reports/dashboard-snapshots/native-delivery-context.json'),
                                json.dumps(context, ensure_ascii=False, separators=(',', ':')))
                except (OSError, ValueError):
                    history_unavailable = True
            if evening.get('all_frozen_at') or missed:
                history_file = _owned(settings, 'reports/dashboard-snapshots/evening-outcomes.json')
                target = evening['target']
                row = {'session': evening.get('session'), 'first_green_at': evening.get('first_green_at'),
                       'delivery_versions': evening.get('delivery_versions'), 'misses': missed,
                       'delivery_generation': evening.get('delivery_generation'),
                       'native_observation': evening.get('native_observation'),
                       'first_financial_delivery': evening.get('first_financial_delivery'),
                       'delivery_evidence': {k: (evening.get('delivery_evidence') or {}).get(k) for k in
                           ('complete', 'coverage_complete', 'generation', 'ready_after', 'run_outcome', 'pending_count',
                            'run_receipt', 'physical_guard', 'physical_attestation', 'verified_capture_id',
                            'verified_capture_receipt')},
                       'minutes': evening.get('elapsed_minutes'), 'delivery_minutes': evening.get('delivery_minutes'),
                       'complete': bool(evening.get('all_frozen_at')), 'all_frozen_at': evening.get('all_frozen_at'),
                       'delivered_at': evening.get('delivered_at')}
                try:
                    save_outcome(history_file, target, row)
                except (ValueError, OSError, RecursionError):
                    history_unavailable = True
        except Exception:
            if open_page and home.is_file():
                return {'state': 'REFRESH_FAILED', 'reason': 'LAST_COMPLETE_PAGE_RETAINED',
                        'opened': _open(home), 'home': str(home)}
            raise
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    result = {'state': 'DASHBOARD_PUBLISHED', 'sampled_at': value.get('sampled_at'),
              'home': str(home), 'status': str(output), 'bytes': home.stat().st_size,
              'business_writes': False, 'network_requests': False}
    if history_unavailable:
        result['history_issue'] = 'EVENING_OUTCOMES_UNAVAILABLE'
    if open_page:
        result['opened'] = _open(home)
    return result
