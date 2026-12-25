"""TASK-007: offline operations, diagnostics and local fail-closed hold.

No TelegramClient, transport, remote Git, scheduler activation or daemon. The
caller supplies a validated local state copy, profile and approved snapshot.
Dry-run never updates state. The hold applies only to this DEV interface.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import os
from pathlib import Path
from uuid import UUID, uuid5

from . import content, media_library as local, scheduler, schedule_rules as rules, state
from .service import system_failure_blocked
from .telegram_client import prepare_publication


MAX_STATE = 20_000_000
MAX_INPUT = 10_000_000
MAX_CONTROL = 16_384
HEARTBEAT_MAX_AGE_SECONDS = 900  # proposed DEV diagnostic, not production policy
CONFIRMATION_GAP_SECONDS = 5400
CONTROL_NAME = 'offline-control.json'
HOLD_NAME = 'hold.json'
CONTROL_FIELDS = {'schema_version','mode','created_at'}
HOLD_FIELDS = {'schema_version','reason','created_at','control_sha256'}
HEARTBEAT_FIELDS = {'schema_version','observed_at','state_revision','state_sha256','result'}
HOLD_REASONS = frozenset({'operator_stop','unknown_outcome','quota_anomaly','security_incident','stale_heartbeat'})
HEARTBEAT_RESULTS = frozenset({'idle','confirmed','deferred','expired','would_send','blocked','unknown','error'})
SLOT_STATUSES = ('planned','reserved','confirmed','rejected','unknown','expired','quarantined')


class OperationError(ValueError):
    """Fixed safe diagnostic; no raw request, paths, secrets or exception strings."""


def _fail(message):
    raise OperationError(message)


def _clock(value):
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        _fail('explicit UTC clock required')
    return value.astimezone(timezone.utc)


def _ts(value):
    return _clock(value).isoformat().replace('+00:00','Z')


def _parse(value):
    try:
        return local._parse_utc(value)
    except Exception:
        _fail('invalid UTC timestamp')


def _shape(value, fields):
    if type(value) is not dict or set(value) != fields:
        _fail('invalid local operation document')


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _hex(value, pattern):
    if not isinstance(value, str) or not pattern.fullmatch(value) or set(value)=={'0'}:
        _fail('invalid pinned hash')
    return value


def _state_bytes(current):
    try:
        raw = state.encode_state(current)
        if len(raw) > MAX_STATE:
            _fail('state snapshot too large; archive policy required')
        return raw
    except OperationError:
        raise
    except Exception:
        _fail('invalid or inconsistent state snapshot')


def _catalog_hash(catalog, repo_root):
    try:
        content.validate_catalog(catalog, repo_root)
        raw = local._canonical(catalog)
        if len(raw)>MAX_INPUT:
            _fail('catalog snapshot too large')
        return _sha(raw)
    except OperationError:
        raise
    except Exception:
        _fail('invalid local content snapshot')


def read_state_file(path):
    """Explicit local v1/v2 immutable copy only; a legacy state is not accepted."""
    try:
        value = local.read_local_json(path, MAX_STATE)
        _state_bytes(value)
        return value
    except OperationError:
        raise
    except Exception:
        _fail('state copy unreadable or invalid')


@contextmanager
def _control_root(repo_root, control_root, *, write=False):
    """Owner-only existing disjoint directory, advisory lock, no lock file."""
    try:
        with ExitStack() as stack:
            repo, _ = stack.enter_context(local._open_root(repo_root))
            ctl, fd = stack.enter_context(local._open_root(control_root))
            if ctl.is_relative_to(repo) or repo.is_relative_to(ctl):
                _fail('control directory must be separate from repository')
            if os.fstat(fd).st_mode & 0o077:
                _fail('control directory requires owner-only permissions (0700)')
            fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            yield fd
    except OperationError:
        raise
    except Exception:
        _fail('control directory busy, missing or unsafe')


def _read_control(fd, at):
    names = set(os.listdir(fd))
    if CONTROL_NAME not in names or not names <= {CONTROL_NAME,HOLD_NAME}:
        _fail('control uninitialized or unexpected files; stop')
    control = content.parse_json(local._read_at(fd, CONTROL_NAME, MAX_CONTROL))
    _shape(control, CONTROL_FIELDS)
    created = _parse(control['created_at'])
    if type(control['schema_version']) is not int or control['schema_version']!=1 or control['mode']!='offline' or created>at:
        _fail('invalid offline control identity or clock')
    hold = None
    if HOLD_NAME in names:
        hold = content.parse_json(local._read_at(fd, HOLD_NAME, MAX_CONTROL))
        _shape(hold,HOLD_FIELDS)
        if (type(hold['schema_version']) is not int or hold['schema_version']!=1
                or hold['reason'] not in HOLD_REASONS or not created<=_parse(hold['created_at'])<=at
                or hold['control_sha256'] != _sha(local._canonical(control))):
            _fail('invalid local hold; stop')
    return control,hold


def control_status(repo_root, control_root, *, at):
    at=_clock(at)
    with _control_root(repo_root, control_root) as fd:
        control,hold=_read_control(fd,at)
        return {'mode':'offline','held':hold is not None,'reason':None if hold is None else hold['reason'],
                'initialized_at':control['created_at']}


def initialize_control(repo_root, control_root, *, at, confirm=False):
    """Only an empty private directory; no overwrite, clear or production gate."""
    at=_clock(at)
    if confirm is not True:
        _fail('explicit offline initialization confirmation required')
    with _control_root(repo_root,control_root,write=True) as fd:
        if os.listdir(fd):
            _fail('control already exists or nonempty; no reset')
        control={'schema_version':1,'mode':'offline','created_at':_ts(at)}
        local._write_new(fd,CONTROL_NAME,local._canonical(control)+b'\n')
        _read_control(fd,at)
    return control_status(repo_root,control_root,at=at)


def place_hold(repo_root, control_root, *, at, reason, confirm=False):
    """Sticky local DEV hold. Repeated hold returns the original, never clears it."""
    at=_clock(at)
    if confirm is not True or type(reason) is not str or reason not in HOLD_REASONS:
        _fail('explicit valid local hold required')
    with _control_root(repo_root,control_root,write=True) as fd:
        control,hold=_read_control(fd,at)
        if hold is None:
            hold={'schema_version':1,'reason':reason,'created_at':_ts(at),
                  'control_sha256':_sha(local._canonical(control))}
            local._write_new(fd,HOLD_NAME,local._canonical(hold)+b'\n')
            _read_control(fd,at)
    return control_status(repo_root,control_root,at=at)


def _profile(current, profile, at):
    try:
        rules.validate_profile(profile)
    except Exception:
        _fail('invalid offline profile; live profile forbidden')
    # The persisted day's profile, if present, remains authoritative.
    event=next((e for e in current['journal'] if e['action']=='schedule_day' and e['date']==rules.local_day(at)),None)
    mismatch = event is not None and event['profile'] != profile
    return (event['profile'] if event is not None else profile),event,mismatch


def heartbeat_fixture(current, *, at, result):
    """Pure format helper for explicit local evidence; not an actual live heartbeat."""
    at=_clock(at)
    if type(result) is not str or result not in HEARTBEAT_RESULTS:
        _fail('invalid heartbeat outcome')
    raw=_state_bytes(current)
    if current['journal'] and _parse(current['journal'][-1]['at'])>at:
        _fail('heartbeat clock moved backwards')
    return {'schema_version':1,'observed_at':_ts(at),'state_revision':current['revision'],
            'state_sha256':_sha(raw),'result':result}


def _heartbeat(heartbeat,current,raw,at):
    if heartbeat is None:
        return 'missing',None
    try:
        _shape(heartbeat, HEARTBEAT_FIELDS)
        observed=_parse(heartbeat['observed_at'])
        if (type(heartbeat['schema_version']) is not int or heartbeat['schema_version']!=1
                or type(heartbeat['state_revision']) is not int or heartbeat['state_revision']<0
                or heartbeat['result'] not in HEARTBEAT_RESULTS or observed>at):
            return 'invalid',None
        _hex(heartbeat['state_sha256'],state.HEX64)
        if heartbeat['state_revision']!=current['revision'] or heartbeat['state_sha256']!=_sha(raw):
            return 'snapshot_mismatch',None
        if current['journal'] and observed < _parse(current['journal'][-1]['at']):
            return 'snapshot_mismatch',None
        age=int((at-observed).total_seconds())
        if heartbeat['result'] in {'blocked','unknown','error'}:
            return 'error',age
        if age>HEARTBEAT_MAX_AGE_SECONDS:
            return 'stale',age
        return 'fresh',age
    except Exception:
        return 'invalid',None


def monitor(current, profile, heartbeat, repo_root, control_root, *, at):
    """Read-only summary. A stale/missing heartbeat is evidence absence, not outage proof."""
    at=_clock(at); raw=_state_bytes(current)
    profile,event,mismatch=_profile(current,profile,at)
    guard=control_status(repo_root,control_root,at=at)
    active=rules.allowed(profile,at)
    date=rules.local_day(at)
    blocks=[]; warnings=[]
    if guard['held']: blocks.append('manual_hold')
    if current['schema_version']!=state.SCHEDULE_SCHEMA_VERSION: blocks.append('state_upgrade_required')
    if current['journal'] and _parse(current['journal'][-1]['at'])>at: blocks.append('clock_moved_backwards')
    if mismatch: blocks.append('profile_mismatch')
    if system_failure_blocked(current): blocks.append('configuration_failure')
    statuses=Counter(s['status'] for s in current['plan_slots'])
    if statuses['reserved'] or statuses['unknown']: blocks.append('unresolved_attempt')
    hb,age=_heartbeat(heartbeat,current,raw,at)
    if hb!='fresh':
        # For this offline readiness gate, absence/failure is a block even in
        # quiet hours. It is not proof of an outage or an external monitor.
        blocks.append('heartbeat_'+hb)
    if any(e['action']=='reject' and e['reason']=='rate_limited' and
           at<_parse(e['retry_after']) for e in current['journal']):
        warnings.append('rate_limit_wait')
    slots=[s for s in current['plan_slots'] if s.get('date')==date and 'assignment' in s]
    actual=rules.confirmed_counts(current,at)
    limits={'total':profile['daily_limit'],'card':profile['max_branded_cards_per_day'],
            'video':profile['max_branded_videos_per_day'],'hour':profile['max_per_hour']}
    if any(actual[k]>limits[k] for k in limits): blocks.append('quota_anomaly')
    if any(actual[k]>=limits[k] for k in limits if limits[k]>0): warnings.append('quota_reached')
    if statuses['quarantined']: warnings.append('quarantine_present')
    overdue=[s for s in slots if s['status'] in {'planned','rejected'} and
             _parse(s['planned_at'])+timedelta(seconds=s['profile']['max_lateness_seconds'])<at]
    if overdue: warnings.append('overdue_slots')
    if event is None and active: warnings.append('day_plan_missing')
    # Assess lack of receipts only when today's persisted plan actually has
    # overdue *unconfirmed* work in the currently contiguous allowed window.
    # No alert simply because an overnight quiet period elapsed.
    local_at=at.astimezone(rules.MSK)
    window_start=local_at.replace(minute=0,second=0,microsecond=0)
    while window_start.hour>0 and window_start.hour-1 in profile['allowed_hours']:
        window_start-=timedelta(hours=1)
    window_start=window_start.astimezone(timezone.utc)
    old_due=[_parse(s['planned_at']) for s in overdue if _parse(s['planned_at'])>=window_start]
    last=current['last_confirmed_at']
    if active and old_due:
        anchor=max(min(old_due), _parse(last)) if last is not None else min(old_due)
        if at-anchor>=timedelta(seconds=CONFIRMATION_GAP_SECONDS):
            blocks.append('confirmation_gap')
    return {'mode':'offline','publication_enabled':False,'status':'blocked' if blocks else ('warning' if warnings else 'ok'),
            'day_msk':date,'at':_ts(at),'active_window':active,'state_revision':current['revision'],
            'state_sha256':_sha(raw),'last_confirmed_at':last,'heartbeat':{'status':hb,'age_seconds':age},
            'control':guard,'slot_counts':{k:statuses[k] for k in SLOT_STATUSES},'today_planned':len(slots),
            'today_overdue':len(overdue),'counts':actual,'remaining':{k:max(0,limits[k]-actual[k]) for k in limits},
            'blocks':blocks,'warnings':warnings}


def plan_preview(current,catalog,variants,repo_root,control_root,*,profile,content_commit,seed,at,run_id):
    """Calculate an offline daily plan without mutating state or store."""
    at=_clock(at); raw=_state_bytes(current); _catalog_hash(catalog,repo_root)
    _hex(content_commit,state.HEX40)
    effective,event,mismatch=_profile(current,profile,at)
    guard=control_status(repo_root,control_root,at=at)
    if guard['held'] or mismatch or system_failure_blocked(current) or any(s['status'] in {'reserved','unknown'} for s in current['plan_slots']):
        _fail('planning blocked by local guard or unresolved state')
    if current['journal'] and _parse(current['journal'][-1]['at'])>at:
        _fail('planning clock moved backwards')
    try:
        candidate=current if event is not None else scheduler.build_day_plan(current,catalog,variants,repo_root,
                content_commit=content_commit,profile=effective,seed=seed,at=at,run_id=run_id)
        result=next(e for e in candidate['journal'] if e['action']=='schedule_day' and e['date']==rules.local_day(at))
        if any(a['content_commit']!=content_commit for a in result['assignments']):
            _fail('plan pins another content commit; no replanning')
        kinds=Counter(a['variant_type'] for a in result['assignments'])
        return {'status':'existing_plan' if event is not None else 'plan_preview','publication_enabled':False,
                'day_msk':result['date'],'input_state_sha256':_sha(raw),'content_commit':content_commit,
                'slots':[{k:a[k] for k in ('slot_id','planned_at','post_id','variant_type','variant_id','payload_digest')}
                         for a in result['assignments']], 'counts':{k:kinds[k] for k in ('plain','card','video')}}
    except OperationError:
        raise
    except Exception:
        _fail('plan preview stopped; no state change')


def tick_dry_run(current,catalog,variants,repo_root,control_root,*,profile,heartbeat,content_commit,at):
    """Simulate one tick decision; no state persistence, client, token or API call."""
    at=_clock(at)
    summary=monitor(current,profile,heartbeat,repo_root,control_root,at=at)
    result={'status':'blocked' if summary['blocks'] else 'idle','publication_enabled':False,'transport_calls':0,
            'state_changed':False,'input_state_sha256':summary['state_sha256'],'at':summary['at'],
            'day_msk':summary['day_msk'],'blocks':summary['blocks'],'warnings':summary['warnings'],
            'would_expire':0,'assignment':None}
    if summary['blocks']:
        return result
    _hex(content_commit,state.HEX40)
    _catalog_hash(catalog,repo_root)
    try:
        pending=[s for s in current['plan_slots'] if s['cycle_id']==current['cycle_id'] and
                 s['status'] in {'planned','rejected'} and 'assignment' in s and _parse(s['planned_at'])<=at]
        timely=[s for s in pending if s['date']==rules.local_day(at) and at<=_parse(s['planned_at'])+
                timedelta(seconds=s['profile']['max_lateness_seconds'])]
        newest=max(timely,key=lambda s:s['planned_at']) if timely else None
        result['would_expire']=len(pending)-(1 if newest else 0)
        if newest is None:return result
        if newest['status']=='rejected':
            previous=newest['attempts'][-1]
            if previous['reason'] not in state.RETRYABLE or len(newest['attempts'])>=state.MAX_ATTEMPTS:
                result['would_expire']+=1
                return result
            if previous['retry_after'] is None or at<_parse(previous['retry_after']):
                result['status']='deferred';return result
        try:
            rules.reservation_allowed(current,newest,at)
        except rules.ScheduleError:
            result['status']='deferred';return result
        effective=scheduler._verify_assignment(newest,catalog,variants,repo_root,content_commit)
        a=newest['assignment']
        prepared=prepare_publication(effective,repo_root,post_id=a['post_id'],cta_planned=a['cta_planned'],
                                     footer_mode=rules.footer_policy(newest['profile']),
                                     short_footer=rules.short_footer_policy(newest['profile']))
        if prepared.payload_digest!=a['payload_digest'] or prepared.media_sha256!=a['media_sha256']:
            _fail('dry-run pinned payload mismatch')
        # Validate a hypothetical reservation against the authoritative state
        # machine, but discard it. No CAS or mocked/real transport is invoked.
        namespace=UUID(a['slot_id']); attempt=str(uuid5(namespace,'TASK-007/dry-run/'+str(current['revision'])))
        run=str(uuid5(namespace,'TASK-007/dry-run'))
        state.reserve_scheduled(current,slot_id=a['slot_id'],attempt_id=attempt,assignment=a,at=_ts(at),run_id=run)
        result['status']='would_send'
        result['assignment']={k:a[k] for k in ('slot_id','post_id','variant_type','variant_id','content_commit','payload_digest','media_sha256')}
        result['assignment']['method']=prepared.method
        return result
    except OperationError:
        raise
    except Exception:
        _fail('dry-run stopped; no state change or transport')


def validate_snapshot(current,catalog,repo_root):
    """Pinned hashes for local inspection, not proof of a remote checkout."""
    state_hash=_sha(_state_bytes(current));catalog_hash=_catalog_hash(catalog,repo_root)
    return {'status':'valid','publication_enabled':False,'posts':len(catalog['posts']),
            'state_revision':current['revision'],'state_sha256':state_hash,'catalog_sha256':catalog_hash}


def preview_post(catalog,repo_root,*,post_id,cta_planned=False):
    """Read-only payload metadata; intentionally omit text, bytes, token and target."""
    _catalog_hash(catalog,repo_root)
    try:
        prepared=prepare_publication(catalog,repo_root,post_id=post_id,cta_planned=cta_planned)
        return {'status':'preview','publication_enabled':False,'post_id':post_id,'method':prepared.method,
                'payload_digest':prepared.payload_digest,'media_sha256':prepared.media_sha256,
                'utf16_units':content.utf16_units(prepared.text)}
    except Exception:
        _fail('post preview stopped')


BACKUP_FIELDS={'schema_version','created_at','content_commit','state_sha256','catalog_sha256',
               'state','catalog','bundle_sha256'}
MAX_BACKUP=MAX_STATE+MAX_INPUT+100_000


def verify_backup(bundle,repo_root):
    """Revalidate an isolated backup copy, never restore/publish or change any ref."""
    _shape(bundle,BACKUP_FIELDS)
    if type(bundle['schema_version']) is not int or bundle['schema_version']!=1:
        _fail('unsupported backup schema')
    _parse(bundle['created_at']);_hex(bundle['content_commit'],state.HEX40)
    if bundle['state_sha256']!=_sha(_state_bytes(bundle['state'])) or bundle['catalog_sha256']!=_catalog_hash(bundle['catalog'],repo_root):
        _fail('backup state or catalog digest mismatch')
    if bundle['bundle_sha256']!=_sha(local._canonical({k:v for k,v in bundle.items() if k!='bundle_sha256'})):
        _fail('backup bundle digest mismatch')
    return {'status':'backup_verified','publication_enabled':False,'restored':False,
            'state_revision':bundle['state']['revision'],'state_sha256':bundle['state_sha256'],
            'catalog_sha256':bundle['catalog_sha256'],'content_commit':bundle['content_commit']}


def create_backup(current,catalog,repo_root,backup_root,*,content_commit,at,confirm=False):
    """Owner-only local JSON state/catalog snapshot; binary assets not included."""
    at=_clock(at)
    if confirm is not True:
        _fail('explicit private backup confirmation required')
    _hex(content_commit,state.HEX40)
    state_raw=_state_bytes(current);catalog_hash=_catalog_hash(catalog,repo_root)
    if current['journal'] and _parse(current['journal'][-1]['at'])>at:
        _fail('backup clock moved backwards')
    try:
        bundle={'schema_version':1,'created_at':_ts(at),'content_commit':content_commit,
                'state_sha256':_sha(state_raw),'catalog_sha256':catalog_hash,
                'state':state.decode_state(state_raw),'catalog':content.parse_json(local._canonical(catalog))}
        bundle['bundle_sha256']=_sha(local._canonical(bundle))
        raw=local._canonical(bundle)+b'\n'
        if len(raw)>MAX_BACKUP:
            _fail('backup snapshot too large')
        name='snapshot-'+at.strftime('%Y%m%dT%H%M%S%fZ')+'-'+bundle['bundle_sha256'][:12]+'.json'
        with _control_root(repo_root,backup_root,write=True) as fd:
            # Refuse a control directory as backup destination. Reusing the
            # helper solely for safe owner-only disjoint directory + flock.
            if any(not entry.startswith('snapshot-') or not entry.endswith('.json') for entry in os.listdir(fd)):
                _fail('backup directory contains unrelated entries')
            local._write_new(fd,name,raw)
            saved=content.parse_json(local._read_at(fd,name,MAX_BACKUP))
            if local._canonical(saved)!=local._canonical(bundle):
                _fail('backup readback mismatch')
            result=verify_backup(saved,repo_root)
        return dict(result,status='backup_created',filename=name)
    except OperationError:
        raise
    except Exception:
        _fail('private backup stopped; no restore or state change')
