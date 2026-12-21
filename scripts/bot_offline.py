#!/usr/bin/env python3
"""TASK-007 DEV-only CLI. No live command, no Telegram credentials or API."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from uuid import uuid4

sys.dont_write_bytecode=True
sys.path.insert(0,str(Path(__file__).absolute().parents[1]/'src'))
from telegram_bot import media_library as local, operations as ops, schedule_rules as rules


def main(argv=None):
    parser=argparse.ArgumentParser(description='Offline operations and monitoring; cannot publish.')
    sub=parser.add_subparsers(dest='command',required=True)
    for name in ('init-control','hold','validate','status','preview','plan','tick','backup','verify-backup'):
        p=sub.add_parser(name);p.add_argument('--repo-root',required=True,type=Path)
        if name in ('init-control','hold','status','plan','tick'):
            p.add_argument('--control-root',required=True,type=Path)
        if name in ('init-control','hold','status','plan','tick','backup'):
            p.add_argument('--at',help='Explicit UTC ISO timestamp ending in Z, default UTC now')
        if name in ('validate','status','plan','tick','backup'):
            p.add_argument('--state-file',required=True,type=Path,help='Explicit local immutable state copy, never legacy state')
        if name in ('status','plan','tick'):
            p.add_argument('--profile',type=Path,help='Default offline fixture profile is not live configuration')
        if name in ('status','tick'):
            p.add_argument('--heartbeat',type=Path,help='Explicit local heartbeat evidence, no automatic heartbeat generated')
        if name in ('plan','tick'):
            p.add_argument('--variants',type=Path,help='Explicit reviewed metadata; default no variants')
            p.add_argument('--content-commit',required=True)
        if name=='plan':p.add_argument('--seed',required=True,type=int)
        if name=='preview':p.add_argument('--id',required=True)
        if name=='tick':p.add_argument('--dry-run',required=True,action='store_true')
        if name=='init-control':p.add_argument('--confirm-offline',required=True,action='store_true')
        if name=='hold':
            p.add_argument('--reason',choices=sorted(ops.HOLD_REASONS),required=True)
            p.add_argument('--confirm-local-hold',required=True,action='store_true')
        if name=='backup':
            p.add_argument('--backup-root',required=True,type=Path)
            p.add_argument('--content-commit',required=True)
            p.add_argument('--confirm-private-backup',required=True,action='store_true')
        if name=='verify-backup':p.add_argument('--bundle',required=True,type=Path)
    a=parser.parse_args(argv);root=a.repo_root
    try:
        at=ops._parse(a.at) if getattr(a,'at',None) else datetime.now(timezone.utc)
        if a.command=='init-control':out=ops.initialize_control(root,a.control_root,at=at,confirm=a.confirm_offline)
        elif a.command=='hold':out=ops.place_hold(root,a.control_root,at=at,reason=a.reason,confirm=a.confirm_local_hold)
        elif a.command=='verify-backup':out=ops.verify_backup(local.read_local_json(a.bundle,ops.MAX_BACKUP),root)
        else:
            current=ops.read_state_file(a.state_file) if hasattr(a,'state_file') else None
            catalog=local.read_local_json(root/'content/posts.json',ops.MAX_INPUT) if a.command!='status' else None
            if hasattr(a,'profile'):
                profile=local.read_local_json(a.profile,ops.MAX_INPUT) if a.profile else rules.profile_defaults()
            if hasattr(a,'heartbeat'):
                heartbeat=local.read_local_json(a.heartbeat,ops.MAX_CONTROL) if a.heartbeat else None
            if hasattr(a,'variants'):
                variants=local.read_local_json(a.variants,ops.MAX_INPUT) if a.variants else []
            if a.command=='validate':out=ops.validate_snapshot(current,catalog,root)
            elif a.command=='status':out=ops.monitor(current,profile,heartbeat,root,a.control_root,at=at)
            elif a.command=='preview':out=ops.preview_post(catalog,root,post_id=a.id)
            elif a.command=='plan':out=ops.plan_preview(current,catalog,variants,root,a.control_root,
                       profile=profile,content_commit=a.content_commit,at=at,seed=a.seed,run_id=str(uuid4()))
            elif a.command=='tick':out=ops.tick_dry_run(current,catalog,variants,root,a.control_root,
                       profile=profile,heartbeat=heartbeat,content_commit=a.content_commit,at=at)
            elif a.command=='backup':out=ops.create_backup(current,catalog,root,a.backup_root,
                       content_commit=a.content_commit,at=at,confirm=a.confirm_private_backup)
            else:raise ops.OperationError('unsupported local operation')
        print(json.dumps(out,ensure_ascii=False,sort_keys=True))
        return 2 if out.get('status')=='blocked' else 0
    except Exception:
        # Never echo arbitrary exception messages, input JSON or local paths.
        print('offline operation stopped; verify local inputs and state, no transport',file=sys.stderr)
        return 1


if __name__=='__main__':
    raise SystemExit(main())
