"""Measure a verified workflow window using JSONL receipts and macOS sleep intervals."""

import argparse
import hashlib
import json
import os
import re
import subprocess
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ACTIVE_BUDGET_SECONDS = 90 * 60
SHANGHAI = ZoneInfo("Asia/Shanghai")
SLEEP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4})\s+Sleep\s+.*?\s(\d+) secs\s*$")


def instant(stamp):
    value = datetime.fromisoformat(stamp)
    if value.tzinfo is None:
        raise ValueError("timestamps must include a UTC offset")
    return value.astimezone(SHANGHAI)


def measure(start, end, workflows, sleep, failures):
    """Partition once even if a request, sleep and multiple calls overlap."""
    changes = [(start, None, 0), (end, None, 0)]
    for kind, intervals in (("process", workflows), ("sleep", sleep), ("network", failures)):
        for left, right in intervals:
            left, right = max(start, left), min(end, right)
            if left < right:
                changes.extend(((left, kind, 1), (right, kind, -1)))
    # Apply simultaneous boundaries without assigning any elapsed time to them.
    active, seconds = Counter(), Counter()
    previous = start
    for at, kind, change in sorted(changes, key=lambda row: row[0]):
        if at > previous:
            part = ("sleep" if active["sleep"] else "no_workflow" if not active["process"]
                    else "abnormal_network" if active["network"] else "active")
            seconds[part] += (at - previous).total_seconds()
            previous = at
        if kind:
            active[kind] += change
    return {key: round(seconds[key], 6) for key in ("active", "sleep", "no_workflow", "abnormal_network")}


def delivery_window(target, evening, outcome):
    """Require the same target, four revisions, all seals and a native delivery observation."""
    if (not evening or not outcome or evening.get("session") != outcome.get("session")
            or not evening.get("session") or evening["session"] >= target
            or outcome.get("complete") is not True or outcome.get("misses") != 0):
        raise ValueError("four-account delivery evidence is incomplete for " + target)
    versions = outcome.get("delivery_versions")
    if (not isinstance(versions, list) or len(versions) != 4
            or not all(isinstance(row, list) and len(row) == 3 and isinstance(row[0], str)
                       and row[0] and all(type(n) is int and n >= 0 for n in row[1:]) for row in versions)
            or len({row[0] for row in versions}) != 4):
        raise ValueError("four account revisions are required for " + target)
    def required(row, field):
        if not isinstance(row, dict) or not isinstance(row.get(field), str):
            raise ValueError("missing " + field + " for " + target)
        return instant(row[field])
    start = required(evening, "due_at")
    end = required(outcome, "delivered_at")
    frozen = required(outcome, "all_frozen_at")
    green = required(outcome, "first_green_at")
    if (start.date().isoformat() != evening["session"] or not start <= frozen <= end
            or not start <= green <= end):
        raise ValueError("inconsistent delivery timestamps for " + target)
    verified = False
    for capture in evening.get("deliveries", {}).values():
        seal_field = "sealed_at"
        if isinstance(capture, dict) and not capture.get(seal_field) and capture.get("seal_confirmed_at"):
            seal_field = "seal_confirmed_at"
        sealed = required(capture, seal_field)
        if sealed > end:
            raise ValueError("a capture was sealed after the delivery observation for " + target)
        if capture.get("versions") == versions and capture.get("verified_at"):
            verified |= sealed <= required(capture, "verified_at") <= end
    if not verified:
        raise ValueError("missing verified recovery point at the delivered revisions for " + target)
    return start, end


def receipts(root, start, end, boot_bounds=()):
    runs, failed, counts = [], [], Counter()
    # launchd file dates follow the invocation start, including cross-midnight calls.
    date = start.date() - timedelta(days=1)
    while date <= end.date():
        directory = root / "logs/runtime" / date.isoformat()
        paths = set(directory.glob("*.jsonl"))
        names = {path.name for path in paths}
        archive = root / "data/backups/runtime" / date.isoformat()
        for manifest in archive.glob("*.manifest.json"):
            boundaries = json.loads(manifest.read_bytes())["manifest"]["boundaries"]
            if any(Path(row["path"]).name not in names for row in boundaries):
                raise ValueError(f"raw invocation receipts incomplete for {date}; consult {manifest.name}")
        for path in sorted(paths):
            with path.open() as stream:
                head = stream.readline()
                if not head.endswith("\n"):
                    raise ValueError(f"incomplete telemetry in {path.name}")
                first = json.loads(head)
                began = instant(first["recorded_at"])
                if first["task"] != "workflow" or began > end:
                    continue
                bad = (first.get("event") != "START" or first.get("sequence") != 1
                       or first.get("invocation_id") != path.stem
                       or began.date().isoformat() != path.parent.name)
                last, latest = first, began
                for line in stream:
                    row = json.loads(line)
                    at = instant(row["recorded_at"])
                    if (row["sequence"] != last["sequence"] + 1 or at < latest
                            or row.get("invocation_id") != path.stem or row.get("task") != "workflow"
                            or row["event"] == "START" or last["event"] == "END"
                            or not line.endswith("\n") or row.get("dropped_events", 0)):
                        bad = True
                    last, latest = row, at
                    if row.get("kind") != "data_request":
                        continue
                    if row.get("status") not in ("FAILED", "PAUSED") or row.get("error_code") not in ("NETWORK", "SOURCE_COOLDOWN"):
                        continue
                    left, right = instant(row["started_at"]), instant(row["recorded_at"])
                    if left < began or right < left:
                        raise ValueError(f"request clock reversed in {path.name}")
                    if right >= start and left <= end:
                        failed.append((left, right))
                        counts[row["status"] + "/" + row["error_code"]] += 1
                finish = instant(last["recorded_at"])
                if finish < start and last["event"] == "END":
                    continue
                if last["event"] != "END" and finish < end:
                    if any(began<earliest and finish<=latest<=start for earliest,latest in boot_bounds):
                        # The last known event predates an OS shutdown or boot
                        # that had already occurred before the measured window.
                        continue
                    raise ValueError(f"incomplete process window in {path.name}")
                if bad or last.get("dropped_events", 0):
                    raise ValueError(f"incomplete telemetry in {path.name}")
                runs.append((began, finish))
        date += timedelta(days=1)
    if not runs:
        raise ValueError("no workflow receipts in window")
    return runs, failed, counts


def _timing_original(root, path, checksum=None):
    from china_stock_sim.ledger.backup_links import owned_regular

    source = owned_regular(root, path)
    if not source.is_file():
        raise ValueError('TIMING_ORIGINAL_UNAVAILABLE')
    with source.open('rb') as stream:
        raw = stream.read(32_769)
    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) > 32_768 or (checksum is not None and digest != checksum):
        raise ValueError('TIMING_ORIGINAL_UNAVAILABLE')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('TIMING_ORIGINAL_UNAVAILABLE')
    return value, digest


def _unfinished_across_deadline(root, task, identity, registered, deadline, now):
    """Only hash-linked observations of the same unfinished archive can establish lateness."""
    key = 'backup-finish:' + identity
    if not task or task.get('key') != key or not 1 <= task.get('history_count', 0) <= 64:
        return None
    reference = task.get('history_ref')
    before = after = None
    latest = None
    observed_pending = False
    for _ in range(task['history_count']):
        digest = reference['sha256']
        path = 'data/state/workflow/history/' + digest + '.json'
        if not re.fullmatch(r'[0-9a-f]{64}', digest) or reference['path'] != path:
            return None
        node, _ = _timing_original(root, path, digest)
        if node.get('kind') != 'task_history' or node.get('key') != key:
            return None
        record = node['record']
        at = instant(record['recorded_at'])
        if latest is not None and at > latest:
            return None
        latest, reference = at, node['previous']
        result = record['result']
        if not isinstance(result, dict):
            return None
        if at > now:
            continue
        if record['state'] == 'COMPLETE' and (observed_pending or at <= deadline):
            return None
        if (record['state'] != 'WAITING' or result.get('state') != 'WAITING'
                or result.get('backup_id') != identity or result.get('reason') != 'BACKUP_ARCHIVE_IN_PROGRESS'):
            continue
        observed_pending = True
        witness = {'at': at.isoformat(), 'sha256': digest}
        if at > deadline:
            after = witness
        elif at >= registered and before is None:
            before = witness
    if reference is None and before and after:
        return {'before_deadline': before, 'after_deadline': after}
    return None


def late_capture(settings, day, target, evening, deadline, now):
    from china_stock_sim.application.workflow_delivery_evidence import _capture_id
    from china_stock_sim.common.strategy_four_runtime import options
    from china_stock_sim.market.calendar import TradingCalendar
    from china_stock_sim.market.readiness_calendar import read_calendar
    from china_stock_sim.scheduler.state import WorkflowJournal

    captures = evening.get('deliveries') or {}
    if not isinstance(captures, dict) or not captures or len(captures) > 16 or deadline >= now:
        return None
    cal = read_calendar(settings.root, start=day, end=target, knowledge_cutoff=now.isoformat())
    sessions = TradingCalendar(cal.data).between(day, target) if cal.ready else None
    if not sessions or not sessions.ready or sessions.data != [day, target]:
        return None
    due = instant(evening['due_at'])
    if due.date().isoformat() != day:
        return None
    fourth = options(settings)
    names = {a.id for a in settings.accounts} | ({fourth[0]} if fourth else set())
    tasks = WorkflowJournal(settings).read_current()['tasks']
    for identity, row in captures.items():
        try:
            versions = row['versions']
            if (len(names) != 4 or len(versions) != 4 or {v[0] for v in versions} != names
                    or any(len(v) != 3 or any(type(n) is not int or n < 0 for n in v[1:]) for v in versions)
                    or identity != _capture_id(day, versions)):
                continue
            path = 'data/backups/ledger/' + identity + '/capture.json'
            capture, digest = _timing_original(settings.root, path)
            registered = instant(row['captured_at'])
            if (capture.get('backup_id') != identity or capture.get('versions') != versions
                    or not due <= instant(capture['created_at']) <= registered <= deadline):
                continue
            proof = _unfinished_across_deadline(settings.root, tasks.get('backup-finish:' + identity),
                                                identity, registered, deadline, now)
            if proof:
                return {'backup_id': identity, 'capture_sha256': digest,
                        'registered_at': registered.isoformat(), **proof}
        except (KeyError, OSError, TypeError, ValueError, IndexError):
            continue
    return None


def _archived_closure(day, target, evening, saved, now):
    """Use a prior target's last proven financial close when the live accounts have moved on."""
    from china_stock_sim.common.policies import policy_digest
    from china_stock_sim.scheduler.state import capture_generation

    if target >= now.astimezone(SHANGHAI).date().isoformat() or saved.get('session') != day:
        return None
    proof = saved.get('delivery_evidence') or {}
    run = proof.get('run_receipt') or {}
    final_id = proof.get('verified_capture_id')
    if (not final_id or proof.get('complete') is not True or proof.get('coverage_complete') is not True
            or proof.get('run_outcome') != 'COMPLETE' or proof.get('pending_count') != 0
            or proof.get('generation') != saved.get('delivery_generation')):
        return None
    versions = saved.get('delivery_versions')
    item = evening.get('deliveries', {}).get(final_id) or {}
    receipt = item.get('verification_receipt') or {}
    selected = proof.get('verified_capture_receipt') or {}
    if (evening.get('last_necessary_run') != run or not versions or item.get('versions') != versions
            or set(evening.get('expected_captures', {})) != set(evening.get('deliveries', {}))
            or run.get('capture_generation') != capture_generation(evening, final_id)
            or run.get('verified_capture_id') != final_id or selected.get('backup_id') != final_id
            or selected.get('state') != 'READY' or not selected.get('checked_at')
            or any(not re.fullmatch(r'[0-9a-f]{64}', str(selected.get(k)))
                   for k in ('manifest_sha256', 'verification_rules_digest'))
            or any(receipt.get(k) != v for k, v in selected.items())
            or not proof.get('physical_guard') or proof.get('physical_attestation') != policy_digest(
                [proof['physical_guard'], proof.get('generation'), proof.get('ready_after')])):
        return None
    return {**proof, 'delivery_versions': versions}


def wall_result(settings, target, evening, outcome, reference=None, now=None):
    """Wall time from the predeclared target start to proven delivery and the owning process END."""
    from china_stock_sim.application.workflow_delivery_evidence import (
        delivery_evidence,
        necessary_run_end,
    )
    from china_stock_sim.common.strategy_four_runtime import options
    now=now or datetime.now(SHANGHAI)
    day=(evening or {}).get('session')
    past_cutoff=now>=instant(target+'T09:00:00+08:00')
    result={'measurement_scope':'target_wall_clock','target_session':target,'reference':reference or 'scheduled',
            'budget_seconds':ACTIVE_BUDGET_SECONDS,'state':'UNVERIFIED','within_time_budget':None}
    if not day or day>=target:
        return {**result,'reason':'TARGET_EVIDENCE_UNAVAILABLE'}
    try:
        if reference not in {'18:10','19:00'} and not evening.get('due_at'):
            missed=past_cutoff and (outcome or {}).get('misses',0)>0
            return {**result,'state':'MISSED_PLANS' if missed else 'UNVERIFIED',
                    'within_time_budget':False if missed else None,'reason':'SCHEDULE_START_UNVERIFIED'}
        start=(instant(day+'T'+reference+':00+08:00') if reference in {'18:10','19:00'} else instant(evening['due_at']))
        if start.date().isoformat()!=day:
            raise ValueError('START_ON_DIFFERENT_DATE')
        result.update(start=start.isoformat(),deadline=(start+timedelta(seconds=ACTIVE_BUDGET_SECONDS)).isoformat())
        saved=outcome or {}
        from china_stock_sim.scheduler.delivery_clock import candidates, choose

        rows, reports = candidates(settings.root, saved, day)
        if reports:
            evidence = delivery_evidence(settings, day, target, now, clock_reports=reports)
        else:
            evidence = delivery_evidence(settings, day, target, now)
        earlier_unverified = False
        if not evidence.get('complete'):
            archived = _archived_closure(day, target, evening, saved, now)
            if archived:
                evidence = archived
                rows = {}
                # A past target may retain a proven last END but lack its earlier
                # economic-report comparison. Later maintenance is only an upper bound.
                earlier_unverified = any(
                    prior.get('delivery_generation') != evidence['generation']
                    and prior.get('delivery_versions') == evidence['delivery_versions']
                    and instant(prior['delivered_at']) < instant(saved['delivered_at'])
                    for prior in (saved.get('first_financial_delivery'), saved.get('historical_delivery'))
                    if isinstance(prior, dict) and prior.get('delivered_at')
                )
        if not evidence.get('complete'):
            late=any(start+timedelta(seconds=ACTIVE_BUDGET_SECONDS)<instant(at)<=now for at in
                     (saved.get('all_frozen_at'),saved.get('delivered_at')) if at)
            missed=past_cutoff and saved.get('misses',0)>0
            if not missed:
                try:
                    proof = late_capture(settings, day, target, evening, instant(result['deadline']), now)
                except (KeyError, OSError, TypeError, ValueError, RuntimeError):
                    proof = None
                if proof:
                    return {**result,'state':'KNOWN_LATE','within_time_budget':False,
                            'reason':'REQUIRED_CAPTURE_UNSEALED_AFTER_DEADLINE','capture_evidence':proof}
            known_late=late or missed
            return {**result,'reason':evidence.get('reason'),'pending_count':evidence.get('pending_count'),
                    'state':'MISSED_PLANS' if missed else 'KNOWN_LATE' if known_late else 'UNVERIFIED',
                    'within_time_budget':False if known_late else None}
        fourth=options(settings)
        first, _ = choose(settings, rows, evidence, day, target, now, fourth[0] if fourth else None)
        if first:
            saved = {**first, 'session': day}
            evidence = {**first['delivery_evidence'], 'delivery_versions': first['delivery_versions']}
        obs = saved.get('native_observation') or {}
        versions=evidence['delivery_versions']
        expected={a.id for a in settings.accounts} | ({fourth[0]} if fourth else set())
        from china_stock_sim.scheduler.status import _completion_witness
        physical=_completion_witness(settings,evidence['generation'],versions,day,target,now,
                                     instant(evidence['ready_after']),fourth[0] if fourth else None)
        if not physical or any(physical.get(k)!=obs.get(k) for k in ('process_instance','pid','sampled_at','observed_at')):
            raise ValueError('NATIVE_ORIGINAL_UNAVAILABLE')
        observed=instant(obs['observed_at'])
        sampled=instant(obs['sampled_at'])
        if (saved.get('session')!=day or saved.get('delivery_generation')!=evidence['generation']
                or saved.get('delivery_versions')!=versions or {r[0] for r in versions}!=expected
                or saved.get('delivered_at') is None or instant(saved['delivered_at'])!=observed
                or obs.get('target_session')!=target or obs.get('session')!=day
                or obs.get('delivery_generation')!=evidence['generation']
                or obs.get('delivery_versions')!=versions
                or (obs.get('result_state') or obs.get('state'))!='READY'
                or not obs.get('process_instance') or type(obs.get('pid')) is not int
                or not instant(evidence['ready_after'])<=sampled<=observed<instant(obs['expires_at'])
                or not instant(day+'T18:10:00+08:00')<=observed<instant(target+'T09:00:00+08:00')
                or observed>now):
            raise ValueError('NATIVE_EVIDENCE_UNAVAILABLE')
        owner=evidence['run_receipt']
        if owner.get('session')!=day or owner.get('target_session')!=target:
            raise ValueError('RUN_OWNERSHIP_MISMATCH')
        ended=instant(necessary_run_end(settings.root,owner,evidence=evidence))
        if ended>now:
            raise ValueError('END_IN_FUTURE')
        end=max(observed,ended)
        difference=end-start
        microseconds=(difference.days*86400+difference.seconds)*1_000_000+difference.microseconds
        passed=microseconds<=ACTIVE_BUDGET_SECONDS*1_000_000
        if earlier_unverified:
            return {**result, 'reason': 'HISTORICAL_FIRST_ENDPOINT_UNVERIFIED',
                    'last_verified_through': end.isoformat(), 'last_verified_native': observed.isoformat(),
                    'last_verified_process_end': ended.isoformat(), 'wall_upper_seconds': max(0, microseconds)/1_000_000,
                    'wall_lower_seconds': 0, 'within_time_budget': True if passed else None}
        return {**result,'state':'COMPLETE','through':end.isoformat(),'delivered_at':observed.isoformat(),
                'process_end':ended.isoformat(),'early':microseconds<0,
                'wall_seconds':max(0,microseconds)/1_000_000,'within_time_budget':passed}
    except (ValueError,KeyError,TypeError,RuntimeError,OSError):
        return {**result,'reason':'WALL_ENDPOINT_UNVERIFIED'}


def wall_series(settings, first, last, evenings, outcomes, reference, now):
    """Count the requested calendar targets even when no invocation was recorded."""
    from china_stock_sim.common.strategy_four_runtime import options
    from china_stock_sim.ledger.monitoring import read_runtime_facts
    from china_stock_sim.market.calendar import TradingCalendar
    from china_stock_sim.market.readiness_calendar import read_calendar

    if last<first or (last-first).days>365:
        raise ValueError('target range must span 1..366 calendar days')
    view=read_calendar(settings.root,start=(first-timedelta(days=31)).isoformat(),end=last.isoformat(),
                       knowledge_cutoff=now.isoformat())
    calendar=TradingCalendar(view.data)
    selected=calendar.between(first.isoformat(),last.isoformat())
    if not selected.ready:
        return {'state':'CALENDAR_INCOMPLETE','expected_targets':None,'calendar_issues':selected.issues}
    fourth=options(settings)
    ids={a.id for a in settings.accounts} | ({fourth[0]} if fourth else set())
    targets=[]
    for target in selected.data:
        prev=calendar.previous_session(target)
        if not prev.ready:
            return {'state':'CALENDAR_INCOMPLETE','expected_targets':None,'unresolved_target':target}
        day=prev.data
        facts=read_runtime_facts(settings,[day,target])
        starts={r['account_id']:r.get('simulation_start_session') for r in facts.get('accounts',[])}
        known=facts.get('state')=='READY' and len(ids)==4 and set(starts)==ids
        if known and any(not s or s>target for s in starts.values()):
            continue
        evening=evenings.get(target) or {'session':day}
        row=wall_result(settings,target,evening,outcomes.get(target),reference,now) if evening['session']==day else {
            'target_session':target,'state':'UNVERIFIED','reason':'TARGET_MISMATCH','within_time_budget':None}
        clock=reference if reference in {'18:10','19:00'} else settings.raw['schedule']['daily_start']
        due=instant(evening.get('due_at') or day+'T'+clock+':00+08:00')
        if reference in {'18:10','19:00'}:
            due=instant(day+'T'+reference+':00+08:00')
        row.update(eligibility_verified=known,scheduled_day=day,scheduled_start=due.isoformat(), observation_due=due+timedelta(seconds=ACTIVE_BUDGET_SECONDS)<=now)
        if not known:
            row.update(state='ELIGIBILITY_UNVERIFIED',within_time_budget=None)
        targets.append(row)
    due=[r for r in targets if r['observation_due']]
    return {'state':'MEASURED','reference':reference,'expected_targets':len(due),
            'completed':sum(r['state']=='COMPLETE' for r in due),
            'within_90_minutes':sum(r['within_time_budget'] is True for r in due),
            'known_missed_or_late':sum(r['within_time_budget'] is False for r in due),
            'unverified':sum(r['within_time_budget'] is None for r in due),
            'not_due':len(targets)-len(due),'targets':targets}


def read_sleep(log):
    stamps = re.findall(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4})\s",log,re.M)
    if not stamps:
        raise ValueError('no dated sleep-log evidence')
    sleep=[]
    for line in log.splitlines():
        if match:=SLEEP.match(line):
            at=instant(match[1])
            sleep.append((at,at+timedelta(seconds=int(match[2]))))
    return instant(stamps[0]),instant(stamps[-1]),sleep


def boot_boundaries(text):
    bounds=[]
    for line in text.splitlines():
        matched=re.fullmatch(r'(?:shutdown|reboot) time\s+([A-Z][a-z]{2} [A-Z][a-z]{2}\s+\d{1,2} \d{4} \d{2}:\d{2})',line)
        if matched:
            start=datetime.strptime(matched[1],'%a %b %d %Y %H:%M').replace(tzinfo=SHANGHAI)
            bounds.append((start,start+timedelta(minutes=1)))
    return bounds


def daily_diagnostics(root,first,last,coverage,now,boot_bounds=()):
    from china_stock_sim.runtime.net_time_history import replay_net
    if last<first or (last-first).days>365:
        raise ValueError('diagnostic range must span 1..366 days')
    records=[]
    day=first
    while day<=last:
        for label,left,right in [('calendar_day','00:00','00:00'),('09_to_09','09:00','09:00'),
                                 ('19_to_09','19:00','09:00'),('18_10_to_09','18:10','09:00')]:
            start=instant(day.isoformat()+'T'+left+':00+08:00')
            end=instant((day+timedelta(days=1)).isoformat()+'T'+right+':00+08:00')
            item={'window':label,'start':start.isoformat(),'through':end.isoformat()}
            try:
                if end>now:
                    item['state']='NOT_DUE'
                elif not coverage or coverage[0]>start or coverage[1]<end:
                    item['state']='SLEEP_COVERAGE_MISSING'
                else:
                    runs,failed,counts=receipts(root,start,end,boot_bounds)
                    secs=measure(start,end,runs,coverage[2],failed)
                    item.update(state='OBSERVED',processes=len(runs),network_events=dict(counts),seconds=secs,
                                conservative_active_seconds=round(secs['active']+secs['abnormal_network'],6))
            except (OSError,ValueError,KeyError,TypeError) as exc:
                item.update(state='UNVERIFIED',reason=str(exc))
            if end<=now:
                item['net_runtime']=replay_net(root,start,end,now=now,sleep_coverage=coverage,boot_bounds=boot_bounds)
                item['legacy_seconds_scope']='process diagnostics under the earlier failure-only rule'
            records.append(item)
        day += timedelta(days=1)
    return {"measurement_scope": "diagnostic_windows", "records": records}


def _power_history(path, boot_path):
    try:
        log = (
            path.read_text()
            if path
            else subprocess.check_output(
                ["/usr/bin/pmset", "-g", "log"],
                text=True,
                env={**os.environ, "TZ": "Asia/Shanghai", "LC_ALL": "C"},
            )
        )
        coverage = read_sleep(log)
    except (OSError, ValueError, subprocess.SubprocessError):
        coverage = None
    try:
        boot = (
            boot_path.read_text()
            if boot_path
            else subprocess.check_output(
                ["/usr/bin/last", "-y", "reboot"],
                text=True,
                env={**os.environ, "TZ": "Asia/Shanghai", "LC_ALL": "C"},
            )
        )
        boots = boot_boundaries(boot)
    except (OSError, ValueError, subprocess.SubprocessError):
        boots = ()
    return coverage, boots


def target_net(settings, target, wall, now, power, *, day=None):
    from china_stock_sim.runtime.net_time_history import replay_net

    anchor = wall.get("start") or wall.get("scheduled_start")
    if not anchor:
        return {
            "measurement_scope": "workflow_net_runtime",
            "target_session": target,
            "state": "UNAVAILABLE",
            "within_time_budget": None,
            "budget_seconds": ACTIVE_BUDGET_SECONDS,
            "lower_seconds": None,
            "upper_seconds": None,
            "net_seconds": None,
            "reason": "TARGET_START_UNVERIFIED",
            "wall_reference": wall,
        }
    start = instant(anchor)
    delivered = wall.get("state") == "COMPLETE" and bool(wall.get("through"))
    upper_only = wall.get("reason") == "HISTORICAL_FIRST_ENDPOINT_UNVERIFIED"
    end = instant(wall["through"]) if delivered else now
    if upper_only:
        end = instant(wall["last_verified_through"])
    elif not delivered:
        # Past due targets without a verified delivery retain an explicit on-time
        # planning horizon. Their late delivery duration is still unknown.
        end = min(end, instant(target + "T09:00:00+08:00"))
    end = max(start, end)
    row = replay_net(
        settings.root,
        start,
        end,
        now=now,
        delivered=delivered,
        sleep_coverage=power[0],
        boot_bounds=power[1],
        target=target,
    )
    row.update(
        target_session=target,
        session=day or start.date().isoformat(),
        window_complete=delivered,
        wall_reference=wall,
        observation_end="VERIFIED_DELIVERY_AND_END" if delivered else "AS_OF_OR_PLAN_CUTOFF",
    )
    if upper_only:
        upper = row.get("upper_seconds")
        within = upper is not None and row["state"] != "UNAVAILABLE" and upper <= ACTIVE_BUDGET_SECONDS
        row.update(last_close_lower_seconds=row.get("lower_seconds"),
                   state="BOUNDED" if upper is not None and row["state"] != "UNAVAILABLE" else "UNAVAILABLE",
                   lower_seconds=0 if upper is not None else None,
                   net_seconds=None, delivery_complete=True, within_time_budget=True if within else None,
                   goal_state="DELIVERED_WITHIN_NET_BUDGET" if within else "DELIVERED_NET_EVIDENCE_INSUFFICIENT",
                   reason=wall["reason"], observation_end="UPPER_BOUND_FROM_LAST_VERIFIED_CLOSE")
    if wall.get("state") == "MISSED_PLANS":
        row["goal_state"] = "REQUIRED_PLAN_MISSED"
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    window = parser.add_mutually_exclusive_group(required=True)
    window.add_argument(
        "--target-session", type=date.fromisoformat, help="completed four-account target date"
    )
    window.add_argument(
        "--diagnostic-days", nargs=2, type=date.fromisoformat, metavar=("FIRST", "LAST")
    )
    window.add_argument(
        "--target-range", nargs=2, type=date.fromisoformat, metavar=("FIRST", "LAST")
    )
    window.add_argument("--start", type=instant, help="explicit diagnostic window start")
    parser.add_argument("--through", type=instant, help="explicit diagnostic window end")
    parser.add_argument(
        "--boot-log", type=Path, help="output of LC_ALL=C TZ=Asia/Shanghai last -y reboot"
    )
    parser.add_argument(
        "--sleep-log", type=Path, help="saved pmset -g log output covering the window"
    )
    parser.add_argument(
        "--wall-clock",
        action="store_true",
        help="wall-clock reference only; the acceptance metric is local net runtime",
    )
    parser.add_argument(
        "--as-of",
        type=instant,
        help="historical cutoff for the target observation (timezone required)",
    )
    parser.add_argument("--reference", choices=("scheduled", "18:10", "19:00"), default="scheduled")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    if args.wall_clock and not (args.target_session or args.target_range):
        parser.error("--wall-clock requires --target-session")
    root = args.root.resolve()
    if args.diagnostic_days:
        coverage, boots = _power_history(args.sleep_log, args.boot_log)
        print(
            json.dumps(
                daily_diagnostics(
                    root,
                    *args.diagnostic_days,
                    coverage,
                    args.as_of or datetime.now(SHANGHAI),
                    boots,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.target_session or args.target_range:
        if args.through is not None:
            parser.error("through applies only to an explicit window")
        from china_stock_sim.config import load_settings
        from china_stock_sim.scheduler.evening_history import read_outcomes
        from china_stock_sim.scheduler.state import WorkflowJournal

        target = args.target_session.isoformat() if args.target_session else None
        evenings = WorkflowJournal(load_settings(root)).read_current().get("evenings", {})
        outcomes = read_outcomes(root / "reports/dashboard-snapshots/evening-outcomes.json")
        now = args.as_of or datetime.now(SHANGHAI)
        if now > datetime.now(SHANGHAI):
            parser.error("as-of cannot be in the future")
        settings = load_settings(root)
        if args.target_range:
            series = wall_series(
                settings, *args.target_range, evenings, outcomes, args.reference, now
            )
            if args.wall_clock:
                series["acceptance_scope"] = "wall_reference_only"
                print(json.dumps(series, ensure_ascii=False, indent=2))
                return
            if "targets" not in series:
                print(
                    json.dumps(
                        {**series, "measurement_scope": "workflow_net_runtime"},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return
            power = _power_history(args.sleep_log, args.boot_log)
            targets = []
            for wall in series["targets"]:
                item = target_net(settings, wall["target_session"], wall, now, power)
                eligible = wall["eligibility_verified"]
                started = instant(wall["scheduled_start"]) <= now
                item.update(observation_due=started, eligible=eligible)
                if not eligible:
                    item["within_time_budget"] = None
                targets.append(item)
            due = [r for r in targets if r["observation_due"]]
            print(
                json.dumps(
                    {
                        "measurement_scope": "workflow_net_runtime",
                        "expected_targets": len(due),
                        "fully_delivered": sum(r.get("delivery_complete") is True for r in due),
                        "required_plan_missed": sum(
                            r.get("goal_state") == "REQUIRED_PLAN_MISSED" for r in due
                        ),
                        "within_90_minutes": sum(r["within_time_budget"] is True for r in due),
                        "over_budget": sum(r["within_time_budget"] is False for r in due),
                        "net_budget_unresolved": sum(r["within_time_budget"] is None for r in due),
                        "pending_or_unverified": sum(
                            r["within_time_budget"] is None
                            and r.get("goal_state") != "REQUIRED_PLAN_MISSED"
                            for r in due
                        ),
                        "not_due": len(targets) - len(due),
                        "targets": targets,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        wall = wall_result(
            settings,
            target,
            evenings.get(target),
            outcomes.get(target),
            reference=args.reference,
            now=now,
        )
        if args.wall_clock:
            print(
                json.dumps(
                    {**wall, "acceptance_scope": "wall_reference_only"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        if not wall.get("start"):
            single = wall_series(
                settings,
                args.target_session,
                args.target_session,
                evenings,
                outcomes,
                args.reference,
                now,
            )
            if single.get("targets"):
                wall = single["targets"][0]
        power = _power_history(args.sleep_log, args.boot_log)
        print(
            json.dumps(target_net(settings, target, wall, now, power), ensure_ascii=False, indent=2)
        )
        return
    if args.through is None or args.through <= args.start:
        parser.error("through must follow the explicit diagnostic start")
    from china_stock_sim.runtime.net_time_history import replay_net

    power = _power_history(args.sleep_log, args.boot_log)
    result = replay_net(
        root,
        args.start,
        args.through,
        now=datetime.now(SHANGHAI),
        sleep_coverage=power[0],
        boot_bounds=power[1],
    )
    # An explicit arbitrary time segment cannot certify complete delivery.
    result["measurement_scope"] = "explicit_workflow_net_window"
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
