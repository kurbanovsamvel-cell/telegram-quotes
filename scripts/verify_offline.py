#!/usr/bin/env python3
"""Explicit local verification runner; never installs, schedules or activates CI."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


def main():
    root=Path(__file__).resolve().parents[1]
    commands=(('catalog',[sys.executable,'-B','-m','telegram_bot.content'],30),
              ('migration_dry_run',[sys.executable,'-B','scripts/migrate_legacy.py','--dry-run'],30),
              ('offline_tests',[sys.executable,'-B','-m','unittest','discover','-s','tests','-q'],240))
    with tempfile.TemporaryDirectory(prefix='telegram-offline-home-') as home:
        env={'PATH':'/usr/bin:/bin','HOME':home,'LC_ALL':'C.UTF-8','TZ':'UTC','PYTHONUTF8':'1',
             'PYTHONPATH':str(root/'src'),'PYTHONDONTWRITEBYTECODE':'1',
             'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':os.devnull,'GIT_TERMINAL_PROMPT':'0',
             'GIT_ALLOW_PROTOCOL':'','GIT_NO_LAZY_FETCH':'1'}
        for name,command,timeout in commands:
            started=time.monotonic()
            try:
                result=subprocess.run(command,cwd=root,env=env,stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout,check=False)
                summary={'check':name,'status':'pass' if result.returncode==0 else 'fail',
                         'seconds':round(time.monotonic()-started,3),'publication_enabled':False}
                if name=='offline_tests':
                    # Structured count only; never dump raw local diagnostics or content.
                    count=re.search(rb'Ran (\d+) tests? in [0-9.]+s',result.stderr)
                    if count:summary['tests']=int(count.group(1))
                    if result.returncode==0 and (count is None or int(count.group(1))==0):summary['status']='fail'
                print(json.dumps(summary,ensure_ascii=False),flush=True)
                if summary['status']!='pass':return 1
            except (OSError,subprocess.SubprocessError):
                print(json.dumps({'check':name,'status':'fail','reason':'local_tool_or_timeout',
                                  'publication_enabled':False}),flush=True)
                return 1
    return 0


if __name__=='__main__':
    raise SystemExit(main())
