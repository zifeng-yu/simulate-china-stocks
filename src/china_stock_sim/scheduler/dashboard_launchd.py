"""An independent homepage publisher, with no business commands."""

import hashlib
import os
import plistlib
import subprocess

from china_stock_sim.config import local_path
from china_stock_sim.scheduler import launchd
from china_stock_sim.scheduler.calendar_schedule import calendar_entries
from china_stock_sim.scheduler.dashboard import dashboard_settings
from china_stock_sim.scheduler.entrypoints import launcher_path, validate_launcher


def job_label(settings):
    suffix = hashlib.sha256(str(settings.root.resolve()).encode()).hexdigest()[:16]
    return 'local.china-stock-sim.dashboard.' + suffix


def render(settings):
    config = dashboard_settings(settings)
    root = settings.root.resolve()
    plist = {'Label': job_label(settings), 'ProgramArguments': [str(launcher_path(root, 'homepage')),
        '-m', 'china_stock_sim', '--root', str(root), 'dashboard-refresh', '--scheduled'],
        'WorkingDirectory': str(root), 'RunAtLoad': True,
        'StartCalendarInterval': calendar_entries(config['refresh_minutes']),
        'EnvironmentVariables': {'TZ': 'Asia/Shanghai', 'PYTHONUNBUFFERED': '1'},
        'ProcessType': 'Background', 'ThrottleInterval': 60,
        'StandardOutPath': str(local_path(root, 'logs/dashboard-refresh.stdout.log')),
        'StandardErrorPath': str(local_path(root, 'logs/dashboard-refresh.stderr.log'))}
    data = plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=True)
    return {'state': 'RENDERED', 'label': plist['Label'], 'enabled': config['enabled'],
            'plist': plist, 'content': data.decode(), 'sha256': hashlib.sha256(data).hexdigest()}


def status(settings, *, agent_directory=None, test_mode=False, runner=subprocess.run):
    return launchd._job_status(settings, 'homepage', render(settings), agent_directory=agent_directory,
                               test_mode=test_mode, runner=runner)


def install(settings, *, agent_directory=None, test_mode=False, runner=subprocess.run):
    expected = render(settings)
    if not expected['enabled']:
        raise ValueError('请先显式启用首页刷新配置')
    validate_launcher(settings.root, 'homepage')
    python = settings.root / '.venv/bin/python'
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError('本项目虚拟环境Python不可执行')
    current = status(settings, agent_directory=agent_directory, test_mode=test_mode, runner=runner)
    if not current['supported'] or current['query_error']:
        return current
    path = launchd._directory(settings, agent_directory, test_mode) / (expected['label'] + '.plist')
    if path.is_symlink() or current['installed'] and not current['file_matches']:
        raise ValueError('已有首页调度文件与当前配置不符，不覆盖未知任务')
    if current['loaded'] and not current['file_matches']:
        raise ValueError('同名首页任务无匹配安装文件')
    target = f'gui/{os.getuid()}/{expected["label"]}'
    enable = launchd._command(['enable', target], runner)
    if enable.returncode:
        raise RuntimeError('DASHBOARD_ENABLE_FAILED')
    if current['loaded']:
        return {**status(settings, agent_directory=agent_directory, test_mode=test_mode,
                         runner=runner), 'state': 'ALREADY_INSTALLED'}
    local_path(settings.root, 'logs').mkdir(parents=True, exist_ok=True)
    created = not current['installed']
    if created:
        launchd._atomic(path, expected['content'].encode())
    reply = launchd._command(['bootstrap', f'gui/{os.getuid()}', str(path)], runner)
    if reply.returncode:
        if created:
            path.unlink(missing_ok=True)
        return {**current, 'state': 'INSTALL_FAILED', 'reason': 'DASHBOARD_BOOTSTRAP_FAILED'}
    return status(settings, agent_directory=agent_directory, test_mode=test_mode, runner=runner)


def uninstall(settings, *, agent_directory=None, test_mode=False, runner=subprocess.run):
    current = status(settings, agent_directory=agent_directory, test_mode=test_mode, runner=runner)
    if not current['supported'] or current['query_error']:
        return current
    path = launchd._directory(settings, agent_directory, test_mode) / (current['label'] + '.plist')
    if path.is_symlink() or current['installed'] and not current['file_matches']:
        raise ValueError('首页调度文件不匹配，不删除未知文件')
    if current['loaded']:
        reply = launchd._command(['bootout', f'gui/{os.getuid()}/{current["label"]}'], runner)
        if reply.returncode:
            return {**current, 'state': 'UNINSTALL_FAILED'}
    path.unlink(missing_ok=True)
    return {**status(settings, agent_directory=agent_directory, test_mode=test_mode,
                     runner=runner), 'state': 'UNINSTALLED'}
