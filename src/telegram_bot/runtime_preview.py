"""TASK-009: integrated, durable local fixture runtime; never a live publisher.

Only an explicitly initialized private standalone fixture can be mutated. The
operator supplies an immutable local content snapshot; the SHA is a declared
label, not proof of a real remote Git checkout. No network/credential/factory
parameter, automatic time, daemon, or live enable switch exists here.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, ExitStack
from datetime import datetime
import fcntl
import hashlib
import os
from pathlib import Path
from uuid import uuid4

from . import content, media_library as local, operations, scheduler, schedule_rules as rules, state
from .service import system_failure_blocked
from .state_store import LocalGitStateStore
from .telegram_client import HttpRequest, HttpResponse, TelegramClient


MANIFEST = 'fixture-pin.json'
STATE_DIR = 'state.git'
CONTROL_DIR = 'control'
ROOT_NAMES = {MANIFEST, STATE_DIR, CONTROL_DIR}
MAX_PIN = 16_384
MAX_VARIANTS = 2000
MODES = frozenset({'confirmed', 'timeout', 'rate_limited', 'auth_invalid', 'target_invalid', 'rejected'})
PIN_FIELDS = {'schema_version','mode','publication_enabled','created_at','cycle_id',
              'genesis_sha','content_commit','catalog_sha256','variants_sha256','profile_sha256'}
# Deliberately synthetic; never supplied by an operator or read from env.
_FIXTURE_TOKEN = '1:offline_fixture_only_not_a_credential'
_FIXTURE_TARGET = -123456


class RuntimePreviewError(RuntimeError):
    """Fixed safe diagnostic; no raw requests, paths or secret material."""


def _fail(message):
    raise RuntimePreviewError(message)


def _freeze(value, limit):
    raw = local._canonical(value)
    if len(raw) > limit:
        _fail('local input exceeds fixture limit')
    return content.parse_json(raw), hashlib.sha256(raw).hexdigest()


def _sha40(value):
    if type(value) is not str or not state.HEX40.fullmatch(value) or value == '0'*40:
        _fail('invalid declared content SHA')
    return value


def _clock(at):
    return operations._clock(at)


def _envelope(status, **fields):
    return {'status':status,'mode':'offline_fixture','publication_enabled':False,
            'real_transport_calls':0,'simulated_transport_calls':0, **fields}


@contextmanager
def _root(fixture_root, repo_root, *, write=False, empty=False):
    """Private disjoint root, no symlink components, fail-closed advisory lock."""
    with ExitStack() as stack:
        source, _ = stack.enter_context(local._open_root(repo_root))
        root, fd = stack.enter_context(local._open_root(fixture_root))
        checkout = Path(__file__).resolve().parents[2]
        if any(root.is_relative_to(p) or p.is_relative_to(root) for p in (source, checkout)):
            _fail('fixture directory must be disjoint from content and code checkout')
        # Do not accidentally place fixture data in another existing worktree.
        if any((p/'.git').exists() or (p/'.git').is_symlink() or all(
                (p/name).exists() for name in ('HEAD','objects','refs','config'))
               for p in (root,*root.parents)):
            _fail('fixture directory must not be within a Git worktree or bare repository')
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            _fail('fixture directory requires owner-only permissions (0700)')
        fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        names = set(os.listdir(fd))
        if names != (set() if empty else ROOT_NAMES):
            _fail('fixture root is uninitialized, incomplete or contains unrelated entries')
        yield root, fd


class _SyntheticTransport:
    """Built-in in-memory transport. Never forwards, stores or logs request bytes."""
    def __init__(self, *, store, guard, scenario, expected):
        self._store, self._guard, self._scenario = store, guard, scenario
        self._expected = expected
        self.calls = 0

    def send(self, request):
        # Enforce assembly order independently of PublisherService. If guard
        # fails after reservation, leave a blocked/unknown state, no mock send.
        if self.calls != 0 or type(request) is not HttpRequest or request.method != 'POST':
            raise RuntimePreviewError('synthetic transport requires a single prepared request')
        prefix = 'https://api.telegram.org/bot' + _FIXTURE_TOKEN + '/'
        if (not request.url.startswith(prefix) or request.url[len(prefix):]
                not in {'sendMessage','sendPhoto','sendVideo'}):
            raise RuntimePreviewError('synthetic transport method not allowed')
        self._guard()
        current = self._store.read().state
        reserved = [s for s in current['plan_slots'] if s['status']=='reserved']
        if len(reserved) != 1 or current['journal'][-1]['action'] != 'reserve_scheduled':
            raise RuntimePreviewError('synthetic transport requires verified reservation')
        expected = {'plain':'sendMessage','card':'sendPhoto','video':'sendVideo'}[reserved[0]['assignment']['variant_type']]
        if (request.url[len(prefix):] != expected or self._expected is None or any(
                reserved[0]['assignment'].get(key)!=value for key,value in self._expected.items()
                if key!='method')):
            raise RuntimePreviewError('synthetic transport payload or offline preflight mismatch')
        self.calls += 1
        if self._scenario == 'timeout':
            raise TimeoutError('synthetic timeout')
        if self._scenario == 'confirmed':
            return HttpResponse(200, local._canonical({'ok':True,'result':{
                'message_id':current['revision'],'chat':{'id':_FIXTURE_TARGET}}}))
        status, description = {'rate_limited':(429,'synthetic limit'), 'auth_invalid':(401,'synthetic unauthorized'),
                               'target_invalid':(400,'chat not found'), 'rejected':(400,'synthetic invalid request')}[self._scenario]
        payload = {'ok':False,'error_code':status,'description':description}
        if status == 429:
            payload['parameters'] = {'retry_after':60}
        return HttpResponse(status, local._canonical(payload))


class RuntimePreview:
    """Pinned fixture runtime with explicitly confirmed local mutation only.

    This is not a security sandbox against direct local edits or malicious
    callers with code execution. Source files must be immutable during each
    run; the scheduler and publisher recheck the selected media/payload bytes.
    No result is evidence of a real Telegram delivery or production permission.
    """
    def __init__(self, fixture_root, *, repo_root, catalog, variants, content_commit, profile):
        try:
            self._root = local._root_path(fixture_root)
            self._source = local._root_path(repo_root)
            self._commit = _sha40(content_commit)
            self._catalog, catalog_hash = _freeze(catalog, operations.MAX_INPUT)
            self._variants, variants_hash = _freeze(variants, operations.MAX_INPUT)
            self._profile, profile_hash = _freeze(profile, MAX_PIN)
            self._hashes = {'catalog_sha256':catalog_hash,'variants_sha256':variants_hash,
                            'profile_sha256':profile_hash}
            # Never keep caller-owned mutable data; validate the pin and safe
            # source path before allowing any operation.
            with _root(self._root,self._source) as (_,fd):
                self._validate_inputs()
                self._read_pin(fd)
        except RuntimePreviewError:
            raise
        except Exception:
            _fail('fixture inputs or identity invalid')

    def __repr__(self):
        return 'RuntimePreview(<offline fixture>)'

    @classmethod
    def initialize(cls, fixture_root, *, repo_root, catalog, variants, content_commit,
                   profile, cycle_id, at, confirm=False):
        """Initialize an empty, existing, owner-only directory; never reset/repair."""
        if confirm is not True:
            _fail('explicit fixture initialization confirmation required')
        try:
            at = _clock(at)
            catalog, catalog_hash = _freeze(catalog,operations.MAX_INPUT)
            variants, variants_hash = _freeze(variants,operations.MAX_INPUT)
            profile, profile_hash = _freeze(profile,MAX_PIN)
            _sha40(content_commit)
            state.initial_state(cycle_id)  # validate ID before touching disk
            rules.validate_new_profile(profile)
            with _root(fixture_root,repo_root,write=True,empty=True) as (root,fd):
                content.validate_catalog(catalog,repo_root)
                if type(variants) is not list or len(variants)>MAX_VARIANTS:
                    _fail('invalid fixture variant inventory size')
                scheduler.validate_variants(variants,catalog)
                store = LocalGitStateStore.initialize(root/STATE_DIR,cycle_id=cycle_id)
                genesis = store.read()
                candidate = state.upgrade_schedule(genesis.state,owner_approved=True,
                                at=operations._ts(at),run_id=str(uuid4()))
                store.compare_and_swap(genesis.sha,candidate)
                os.mkdir(CONTROL_DIR,mode=0o700,dir_fd=fd)
                operations.initialize_control(repo_root,root/CONTROL_DIR,at=at,confirm=True)
                pin = {'schema_version':1,'mode':'offline_fixture','publication_enabled':False,
                       'created_at':operations._ts(at),'cycle_id':cycle_id,'genesis_sha':genesis.sha,
                       'content_commit':content_commit,'catalog_sha256':catalog_hash,
                       'variants_sha256':variants_hash,'profile_sha256':profile_hash}
                local._write_new(fd,MANIFEST,local._canonical(pin)+b'\n')
            return cls(fixture_root,repo_root=repo_root,catalog=catalog,variants=variants,
                       content_commit=content_commit,profile=profile)
        except RuntimePreviewError:
            raise
        except Exception:
            # Never remove a partial fixture or retry; inspect/choose a new
            # empty private fixture explicitly if initialization was interrupted.
            _fail('fixture initialization stopped; no reset or network')

    def _validate_inputs(self):
        rules.validate_new_profile(self._profile)
        content.validate_catalog(self._catalog,self._source)
        if type(self._variants) is not list or len(self._variants)>MAX_VARIANTS:
            _fail('invalid fixture variant inventory size')
        scheduler.validate_variants(self._variants,self._catalog)
        # Validate in-memory pins too, if a caller changed private fields.
        for name,value in (('catalog',self._catalog),('variants',self._variants),('profile',self._profile)):
            if hashlib.sha256(local._canonical(value)).hexdigest()!=self._hashes[name+'_sha256']:
                _fail('fixture input changed')

    def _read_pin(self,fd):
        raw = local._read_at(fd,MANIFEST,MAX_PIN)
        pin = content.parse_json(raw)
        if (type(pin) is not dict or set(pin)!=PIN_FIELDS or raw!=local._canonical(pin)+b'\n'
                or type(pin['schema_version']) is not int or pin['schema_version']!=1
                or pin['mode']!='offline_fixture' or pin['publication_enabled'] is not False
                or pin['content_commit']!=self._commit or any(pin[k]!=v for k,v in self._hashes.items())):
            _fail('fixture pin mismatch; do not replan or overwrite')
        _sha40(pin['genesis_sha'])
        state.initial_state(pin['cycle_id'])
        operations._parse(pin['created_at'])
        return pin

    @contextmanager
    def _open(self,at,*,write=False):
        try:
            at = _clock(at)
            with _root(self._root,self._source,write=write) as (root,fd):
                self._validate_inputs()
                pin = self._read_pin(fd)
                # Reject symlink subdirs and other-owner/world-accessible state.
                for name in (STATE_DIR, CONTROL_DIR):
                    with local._directory(fd,name) as sub:
                        info = os.fstat(sub)
                        if info.st_uid!=os.getuid() or info.st_mode&0o077:
                            _fail('fixture subdirectory has unsafe permissions')
                store = LocalGitStateStore(root/STATE_DIR)
                snapshot = store.read()
                current = snapshot.state
                # Pin the local fixture genesis and verify all today's/previous
                # schedule events against the same immutable input label/profile.
                if store._git('rev-list','--max-parents=0',snapshot.sha).decode('ascii').split()!=[pin['genesis_sha']]:
                    _fail('fixture history not anchored to pinned genesis')
                if (current['schema_version']!=state.SCHEDULE_SCHEMA_VERSION
                        or current['initial_cycle_id']!=pin['cycle_id'] or current['cycle_id']!=pin['cycle_id']
                        or not current['journal'] or current['journal'][0]['action']!='upgrade_schedule'
                        or current['journal'][0]['at']!=pin['created_at']):
                    _fail('fixture state incompatible with pin')
                for e in current['journal']:
                    if e['action']=='schedule_day' and (e['profile']!=self._profile or any(
                            a['content_commit']!=self._commit for a in e['assignments'])):
                        _fail('fixture schedule pin mismatch')
                    if e['action'] in {'new_cycle','plan','reserve','reconcile_confirm','reconcile_reject'} or e['action'].startswith('reconcile_'):
                        _fail('fixture contains a non-runtime history transition')
                control = operations.control_status(self._source,root/CONTROL_DIR,at=at)
                yield store,snapshot,control,at
        except RuntimePreviewError:
            raise
        except Exception:
            _fail('fixture validation or operation stopped; no retry')

    def _summary(self,snapshot,control,at,**fields):
        current = snapshot.state
        blocks=[]
        if control['held']:
            blocks.append('manual_hold')
        if operations._parse(current['journal'][-1]['at'])>at:
            blocks.append('clock_moved_backwards')
        if system_failure_blocked(current):
            blocks.append('configuration_failure')
        if any(s['status'] in {'reserved','unknown'} for s in current['plan_slots']):
            blocks.append('unresolved_attempt')
        counts = rules.confirmed_counts(current,at)
        if any(counts[key]>self._profile[field] for key,field in (
                ('total','daily_limit'),('hour','max_per_hour'),('card','max_branded_cards_per_day'),
                ('video','max_branded_videos_per_day'))):
            blocks.append('quota_anomaly')
        day = rules.local_day(at)
        planned=Counter(s['assignment']['variant_type'] for s in current['plan_slots']
                        if s.get('date')==day and 'assignment' in s)
        return _envelope('blocked' if blocks else 'ready_fixture',
                         day_msk=day, at=operations._ts(at), state_sha=snapshot.sha,
                         state_revision=current['revision'], content_commit=self._commit,
                         blocks=blocks, held=control['held'], counts=counts,
                         planned_counts={k:planned[k] for k in ('plain','card','video')},
                         slot_statuses=dict(Counter(s['status'] for s in current['plan_slots'])), **fields)

    def status(self,*,at):
        with self._open(at) as (_,snapshot,control,at):
            return self._summary(snapshot,control,at)

    def plan_day(self,*,at,seed,run_id,confirm=False):
        """Default read-only preview; confirmed writes only to the fixture state."""
        if type(confirm) is not bool or type(seed) is not int or not 0<=seed<2**63:
            _fail('invalid fixture confirmation or deterministic seed')
        try:
            state._uuid(run_id)
        except Exception:
            _fail('invalid fixture run identity')
        with self._open(at,write=confirm) as (store,snapshot,control,at):
            summary = self._summary(snapshot,control,at,state_changed=False)
            if summary['blocks']:
                return summary
            result = operations.plan_preview(snapshot.state,self._catalog,self._variants,
                        self._source,self._root/CONTROL_DIR,profile=self._profile,
                        content_commit=self._commit,seed=seed,at=at,run_id=run_id)
            if not confirm:
                return dict(summary,status=result['status'],slots=result['slots'],planned_counts=result['counts'])
            # Planning cannot ever use a Telegram client, even a fake one.
            saved = scheduler.Scheduler(store=store,client=None,clock=lambda:at).plan_day(
                        self._catalog,self._variants,self._source,content_commit=self._commit,
                        profile=self._profile,seed=seed,run_id=run_id)
            event=next(e for e in saved.state['journal'] if e['action']=='schedule_day' and e['date']==rules.local_day(at))
            if event['profile']!=self._profile or any(a['content_commit']!=self._commit for a in event['assignments']):
                _fail('saved fixture plan pin mismatch')
            slots=[{k:a[k] for k in ('slot_id','planned_at','post_id','variant_type','variant_id','payload_digest')}
                   for a in event['assignments']]
            changed=saved.sha!=snapshot.sha
            return dict(self._summary(saved,control,at,state_changed=changed),
                        status='planned_fixture' if changed else 'existing_plan',slots=slots)

    def dry_run(self,*,at):
        """Read-only hypothetical tick; heartbeat is explicitly simulated."""
        with self._open(at) as (_,snapshot,control,at):
            summary = self._summary(snapshot,control,at,state_changed=False)
            if summary['blocks']:
                return summary
            heartbeat = operations.heartbeat_fixture(snapshot.state,at=at,result='idle')
            evidence = operations.tick_dry_run(snapshot.state,self._catalog,self._variants,
                        self._source,self._root/CONTROL_DIR,profile=self._profile,heartbeat=heartbeat,
                        content_commit=self._commit,at=at)
            return dict(summary,status=evidence['status'],blocks=evidence['blocks'],
                        warnings=evidence['warnings'],assignment=evidence['assignment'],
                        would_expire=evidence['would_expire'],heartbeat_source='synthetic_fixture')

    def tick(self,*,at,run_id,confirm=False,outcome='confirmed'):
        """One fixture scheduler tick, not production. Default is dry-run."""
        if type(confirm) is not bool or type(outcome) is not str or outcome not in MODES:
            _fail('invalid fixture tick mode')
        try:
            state._uuid(run_id)
        except Exception:
            _fail('invalid fixture run identity')
        if not confirm:
            return self.dry_run(at=at)
        with self._open(at,write=True) as (store,snapshot,control,at):
            summary = self._summary(snapshot,control,at,state_changed=False)
            if summary['blocks']:
                return summary
            def guard():
                if operations.control_status(self._source,self._root/CONTROL_DIR,at=at)['held']:
                    _fail('fixture HOLD blocks synthetic transport')
            try:
                heartbeat=operations.heartbeat_fixture(snapshot.state,at=at,result='idle')
                evidence=operations.tick_dry_run(snapshot.state,self._catalog,self._variants,
                    self._source,self._root/CONTROL_DIR,profile=self._profile,heartbeat=heartbeat,
                    content_commit=self._commit,at=at)
                if evidence['blocks']:
                    return dict(summary,status='blocked',blocks=evidence['blocks'],warnings=evidence['warnings'])
                mock=_SyntheticTransport(store=store,guard=guard,scenario=outcome,
                                         expected=evidence['assignment'])
                client=TelegramClient(token=_FIXTURE_TOKEN,target=_FIXTURE_TARGET,transport=mock)
                result = scheduler.Scheduler(store=store,client=client,clock=lambda:at).tick(
                            self._catalog,self._variants,self._source,content_commit=self._commit,run_id=run_id)
                end = store.read()
                if result.status=='unknown':
                    control=operations.place_hold(self._source,self._root/CONTROL_DIR,at=at,
                                                   reason='unknown_outcome',confirm=True)
                answer=self._summary(end,control,at,state_changed=end.sha!=snapshot.sha)
                status = 'simulated_'+result.status if result.outcome is not None else result.status
                return dict(answer,status=status,simulated_transport_calls=mock.calls,
                            outcome_reason=None if result.outcome is None else result.outcome.reason)
            except Exception:
                try:
                    operations.place_hold(self._source,self._root/CONTROL_DIR,at=at,
                                          reason='unknown_outcome',confirm=True)
                except Exception:
                    pass  # Still fail closed; never infer that hold succeeded.
                _fail('fixture tick stopped; inspect durable state and control; no retry')

    def hold(self,*,at,reason,confirm=False):
        """Sticky fixture hold only; no clear/reset or real kill switch."""
        if confirm is not True:
            _fail('explicit fixture hold confirmation required')
        with self._open(at,write=True) as (_,snapshot,_,at):
            control=operations.place_hold(self._source,self._root/CONTROL_DIR,at=at,
                                           reason=reason,confirm=True)
            return self._summary(snapshot,control,at,state_changed=False)
