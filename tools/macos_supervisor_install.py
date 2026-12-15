"""Root-stage installer. Called only after a sealed bundle is authenticated."""
from __future__ import annotations
import argparse
from contextlib import closing, contextmanager, ExitStack
import sqlite3
import grp
import hashlib
import json
import os
import plistlib
import pwd
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

ROOT=Path('/Library/Application Support/DoAgainSupervisor')
EXEC=Path('/private/var/do-again-execution')
LABEL='io.github.tran-steven.do-again.supervisor'
PLIST=Path('/Library/LaunchDaemons')/(LABEL+'.plist')


def run(args, **kwargs):
    result=subprocess.run(args, capture_output=True, text=True, timeout=120, **kwargs)
    if result.returncode:
        raise RuntimeError(f'{Path(args[0]).name} failed ({result.returncode}); installation remains in maintenance')
    return result


def atomic(path, data):
    temporary=path.with_name(path.name+'.pending')
    with temporary.open('w') as stream:
        json.dump(data,stream,sort_keys=True);stream.flush();os.fsync(stream.fileno())
    temporary.chmod(0o600);os.replace(temporary,path)


def secure_directory(path, mode=0o755):
    for p in (path,*path.parents):
        if p.is_symlink():raise RuntimeError('symlinked installation directory')
        if p.exists() and (p.stat().st_uid!=0 or p.stat().st_mode&0o022):
            raise RuntimeError('installation directory is not root protected')
    path.mkdir(parents=True,exist_ok=True,mode=mode)
    os.chown(path,0,0);os.chmod(path,mode)


def verify_stage(stage):
    manifest=json.loads((stage/'manifest.json').read_text())
    for path in (stage, *stage.rglob('*')):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise RuntimeError('stage contains an alias or special file')
        if path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
            raise RuntimeError('stage is not immutable root-owned state')
    actual={str(p.relative_to(stage)) for p in stage.rglob('*') if p.is_file()}
    if actual!=set(manifest['files'])|{'manifest.json','MANIFEST.sha256'}:
        raise RuntimeError('unexpected stage files')
    for name,digest in manifest['files'].items():
        p=stage/name
        if Path(name).is_absolute() or '..' in Path(name).parts or p.is_symlink():
            raise RuntimeError('invalid staged path')
        if p.stat().st_uid!=0 or p.stat().st_mode&0o022 or p.stat().st_nlink!=1:
            raise RuntimeError('stage is mutable or aliased')
        if hashlib.sha256(p.read_bytes()).hexdigest()!=digest:
            raise RuntimeError('staged artifact hash mismatch')
    return manifest


def create_account(project, journal_path, journal):
    name,uid,gid=project['account'],project['uid'],project['gid']
    try: existing=pwd.getpwnam(name)
    except KeyError:existing=None
    if existing:
        known=journal.get('accounts',{}).get(name)
        if known!={'uid':uid,'gid':gid,'created':True}:
            raise RuntimeError('existing execution account lacks installation provenance')
        if (existing.pw_uid,existing.pw_gid,existing.pw_dir,existing.pw_shell)!=(uid,gid,'/var/empty','/usr/bin/false'):
            raise RuntimeError('existing execution account configuration drift')
        if grp.getgrgid(gid).gr_name!=name:raise RuntimeError('execution group drift')
        return
    if name in journal.get('accounts',{}):
        raise RuntimeError('registered execution identity is missing; reconciliation required')
    try:pwd.getpwuid(uid)
    except KeyError:pass
    else:raise RuntimeError('execution UID was allocated after preparation')
    try:grp.getgrgid(gid)
    except KeyError:pass
    else:raise RuntimeError('execution GID was allocated after preparation')
    journal['pending_account']={'name':name,'uid':uid,'gid':gid}
    atomic(journal_path,journal)
    group='/Groups/'+name
    user='/Users/'+name
    for args in ([group], [group,'PrimaryGroupID',str(gid)], [user],
                 [user,'UniqueID',str(uid)], [user,'PrimaryGroupID',str(gid)],
                 [user,'UserShell','/usr/bin/false'], [user,'NFSHomeDirectory','/var/empty'],
                 [user,'Password','*'], [user,'IsHidden','1'], [user,'RealName','Do Again isolated execution']):
        run(['/usr/bin/dscl','.','-create',*args])
    entry=pwd.getpwnam(name)
    if (entry.pw_uid,entry.pw_gid,entry.pw_shell)!=(uid,gid,'/usr/bin/false'):
        raise RuntimeError('new execution identity did not verify')
    journal.setdefault('accounts',{})[name]={'uid':uid,'gid':gid,'created':True}
    journal.pop('pending_account',None);atomic(journal_path,journal)


def provision_worktree(config, project, current):
    target=Path(project['worktree'])
    key=project['key']
    if target!=EXEC/key/'worktree':raise RuntimeError('invalid allocated worktree')
    secure_directory(EXEC)
    secure_directory(target.parent)
    for name in ('requests','probes'):secure_directory(target.parent/name,0o711)
    partial = target.exists()
    if partial:
        if target.is_symlink():raise RuntimeError('existing worktree is aliased')
        if target.stat().st_uid==project['uid']:
            metadata=target/'.git';head=metadata/'HEAD'
            if (metadata.is_symlink() or metadata.stat().st_uid!=config['operator_uid'] or
                    head.is_symlink() or head.stat().st_nlink!=1 or
                    head.read_text().strip()!=project['source_sha']):
                raise RuntimeError('existing workspace snapshot drift; reconciliation required')
            return  # Preserve an already provisioned engineering tree.
        if (target.stat().st_uid!=config['operator_uid'] or
                {p.name for p in target.iterdir()}!={'.git'} or
                (target/'.git').is_symlink() or (target/'.git').stat().st_uid!=config['operator_uid']):
            raise RuntimeError('partial workspace has edits or unknown ownership; reconciliation required')
    else:
        target.mkdir(mode=0o700)
        os.chown(target,config['operator_uid'],config['operator_gid'])
    env={'PATH':'/usr/bin:/bin','HOME':config['operator_home'],
         'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null','GIT_TERMINAL_PROMPT':'0'}
    options={'user':config['operator_uid'],'group':config['operator_gid'],'extra_groups':[], 'env':env}
    git=['/usr/bin/git','-c','core.hooksPath=/dev/null','-c','core.fsmonitor=false',
         '-c','protocol.file.allow=always','-c','submodule.recurse=false']
    bundle=current/project['bundle']
    if not partial:
        run([*git,'clone','--no-hardlinks','--no-checkout',str(bundle),str(target)],**options)
    # Bundles may advertise remote-tracking refs outside clone's heads refspec.
    # Import the exact approved object before materializing the snapshot.
    run([*git,'-C',str(target),'fetch','--no-tags',str(bundle),project['source_sha']],**options)
    run([*git,'-C',str(target),'checkout','--detach',project['source_sha']],**options)
    observed=run([*git,'-C',str(target),'rev-parse','HEAD'],**options).stdout.strip()
    if observed!=project['source_sha']:raise RuntimeError('workspace source identity mismatch')
    # Source files are writable only by their execution identity. Git metadata
    # remains operator-owned and is separately denied by the native profile.
    for directory,dirs,files in os.walk(target,followlinks=False):
        if Path(directory)==target:dirs[:]=[name for name in dirs if name!='.git']
        for path in [Path(directory),*(Path(directory)/name for name in files)]:
            os.chown(path,project['uid'],project['gid'],follow_symlinks=False)
    target.chmod(0o750)


def launch_definition(config):
    current=ROOT/'current'
    return plistlib.dumps({'Label':LABEL,'ProgramArguments':[config['python'],'-I','-S','-B',str(current/'bootstrap.py')],
                           'UserName':'root','RunAtLoad':True,'KeepAlive':{'SuccessfulExit':False},
                           'WorkingDirectory':str(current),'EnvironmentVariables':{'PATH':'/usr/bin:/bin'},
                           'StandardOutPath':str(ROOT/'state/helper.out.log'),
                           'StandardErrorPath':str(ROOT/'state/helper.err.log')})


def installed_preview(config, registry, live):
    from do_again.core.schema import canonical_json, read_json
    from do_again.supervisor.macos_execution import private_root_file

    current=ROOT/'current'
    state=ROOT/'state'
    journal_path=state/'installation.json'
    if registry.path!=state/'supervisor.sqlite':
        raise RuntimeError('unexpected supervisor authority location')
    if os.path.lexists(state/'installation.json.pending') or os.path.lexists(PLIST.with_suffix('.pending')):
        raise RuntimeError('interrupted installation requires reconciliation')
    paths=(current,journal_path,registry.path,PLIST)
    present=[]
    for path in paths:
        try:path.lstat()
        except FileNotFoundError:continue
        if path.is_symlink():raise RuntimeError('aliased installation evidence')
        present.append(path)
    if not present and not live and not any(state.iterdir()) and not any(ROOT.glob('previous-*')):
        return None
    if len(present)!=len(paths) or not current.is_dir():
        raise RuntimeError('incomplete prior installation requires reconciliation')
    for path in (journal_path,registry.path,PLIST,current/'manifest.json',current/'config.json'):
        private_root_file(path)
    manifest=verify_stage(current)
    if any(p.stat().st_size>2*1024**2 for p in (journal_path,PLIST,current/'config.json')):
        raise RuntimeError('prior installation records exceed their limits')
    old=read_json(current/'config.json')
    journal=read_json(journal_path)
    expected=dict(old,source_sha=config['source_sha'],dependency_artifacts=config.get('dependency_artifacts',{}))
    if (old.get('production_ready') is not False or config.get('production_ready') is not False
            or canonical_json(expected)!=canonical_json(config)):
        raise RuntimeError('production or changed-scope helper upgrade requires guarded rollout')
    accounts={p['account']:dict(uid=p['uid'],gid=p['gid'],created=True) for p in old['projects']}
    if (PLIST.read_bytes()!=launch_definition(old) or journal.get('status')!='installed_maintenance'
            or 'pending_account' in journal or type(journal.get('schema_version')) is not int
            or journal['schema_version']!=1 or journal.get('source_sha')!=manifest['source_sha']
            or old['source_sha']!=manifest['source_sha'] or canonical_json(journal.get('accounts'))!=canonical_json(accounts)):
        raise RuntimeError('installation identity or journal differs; reconciliation required')
    return journal


@contextmanager
def preview_cutover(config, registry, live):
    """Upgrade only this sealed, maintenance-only helper under admission fences.

    Legacy project daemons, browsers, and service definitions are outside this
    cutover. Production helpers require the later guarded rollout procedure.
    """
    journal=installed_preview(config,registry,live)
    with ExitStack() as fences:
        if journal is not None:
            import fcntl
            from do_again.supervisor.macos_execution import MacOSProcesses, private_root_file
            for project in sorted(config['projects'],key=lambda p:p['key']):
                path=ROOT/'state'/project['key']/'admission.lock'
                if path.is_symlink() or path.parent.is_symlink():raise RuntimeError('aliased admission fence')
                if path.exists():private_root_file(path)
                file=fences.enter_context(path.open('a'))
                fcntl.flock(file,fcntl.LOCK_EX|fcntl.LOCK_NB)
                if not os.path.samestat(path.lstat(),os.fstat(file.fileno())):
                    raise RuntimeError('admission fence changed')
            # Recheck immediately before the service effect, while spawn and
            # operator-intent transitions are excluded by the same fences.
            for project in config['projects']:
                status=registry.status(Path(project['repo']))
                if status['intent']!='maintenance' or status['goal_revision']!=project['goal_revision']:
                    raise RuntimeError('maintenance authority changed; cutover deferred')
            with closing(sqlite3.connect(registry.path.as_uri()+'?mode=ro',uri=True)) as db:
                if db.execute("SELECT 1 FROM execution WHERE state='started' LIMIT 1").fetchone():
                    raise RuntimeError('ambiguous execution blocks cutover')
                if {row[0] for row in db.execute('SELECT identity FROM projects')}!={p['key'] for p in config['projects']}:
                    raise RuntimeError('registered project scope differs; cutover deferred')
            inventory=MacOSProcesses()
            if any(inventory.owned(p['uid']) for p in config['projects']):
                raise RuntimeError('dedicated execution still active; cutover deferred')
            for project in config['projects']:create_account(project,ROOT/'state/installation.json',journal)
            if live:run(['/bin/launchctl','bootout','system/'+LABEL])
        stopped=subprocess.run(['/bin/launchctl','print','system/'+LABEL],capture_output=True)
        if stopped.returncode!=113:raise RuntimeError('helper stop is uncertain; cutover deferred')
        yield journal


def runtime_executables(config, current):
    expected={'python':current/'runtimes/python/bin/python3',
              'git':current/'runtimes/git/bin/git'}
    if any(config.get(key)!=str(path) for key,path in expected.items()):
        raise RuntimeError('invalid sealed runtime executable path')
    return tuple(expected.values())


def install(stage):
    if sys.platform!='darwin' or os.geteuid()!=0:raise RuntimeError('administrator authentication required')
    os.umask(0o077)
    if stage.resolve(strict=True)!=stage:raise RuntimeError('installation stage must be canonical')
    manifest=verify_stage(stage)
    sys.path.insert(0,str(stage/'package'))
    from do_again.core.schema import read_json
    from do_again.supervisor.authority import AuthorityRegistry
    from do_again.supervisor.macos_execution import project_routes
    config=read_json(stage/'config.json')
    if config['source_sha']!=manifest['source_sha']:raise RuntimeError('configuration source mismatch')
    if (len(config['projects'])!=2 or len({p['uid'] for p in config['projects']})!=2
            or {p['account'] for p in config['projects']}!={'_doagain_da','_doagain_jp'}
            or any('chat_assignment' in p for p in config['projects'])):
        raise RuntimeError('two independently scoped execution identities required')
    project_routes(config)
    secure_directory(ROOT)
    secure_directory(ROOT/'state',0o700)
    journal_path=ROOT/'state/installation.json'
    # No installer rewrites operator intent, live journals, browser bindings,
    # receipts, configurations, primary checkouts, or excluded project files.
    authority=Path(config['legacy_authority_path'])
    if authority.is_symlink() or authority.stat().st_uid!=config['operator_uid'] or authority.stat().st_mode&0o077:
        raise RuntimeError('operator authority journal is not privately owned')
    current=ROOT/'current'
    live=subprocess.run(['/bin/launchctl','print','system/'+LABEL],capture_output=True)
    if live.returncode not in (0,113):raise RuntimeError('cannot establish supervisor service quiescence')
    registry=AuthorityRegistry(Path(config['authority_path']),owner_uid=0)
    legacy=AuthorityRegistry(authority,owner_uid=config['operator_uid'])
    for project in config['projects']:
        status=legacy.status(Path(project['repo']))
        if status['intent']!='maintenance' or status['goal_revision']!=project['goal_revision']:
            raise RuntimeError('operator admission changed after preparation')
    if config.get('production_ready') is not False:
        raise RuntimeError('initial installation must remain in maintenance')
    runtimes=runtime_executables(config,current)
    with preview_cutover(config,registry,live.returncode==0) as journal:
        fresh=journal is None
        if fresh:
            journal={'schema_version':1,'accounts':{}}
            for project in config['projects']:create_account(project,journal_path,journal)
        else:
            # Retain earlier immutable package. Effect journals always remain newer.
            previous=ROOT/('previous-'+uuid.uuid4().hex)
            os.rename(current,previous)
        os.rename(stage,current)
        for runtime in runtimes:runtime.chmod(0o755)
        if fresh:
            if os.path.lexists(registry.path):raise RuntimeError('authority appeared during installation')
            registry.initialize()
            for project in config['projects']:
                registry.set_intent(Path(project['repo']),'maintenance',goal_revision=project['goal_revision'])
        else:
            for project in config['projects']:
                if registry.status(Path(project['repo']))['intent']!='maintenance':
                    raise RuntimeError('existing authority admits work; upgrade deferred')
        for project in config['projects']:provision_worktree(config,project,current)
        if fresh:
            temporary=PLIST.with_suffix('.pending')
            with temporary.open('xb') as stream:stream.write(launch_definition(config))
            temporary.chmod(0o644)
            os.chown(temporary,0,0);os.replace(temporary,PLIST)
        if fresh or live.returncode==0:
            run(['/bin/launchctl','bootstrap','system',str(PLIST)])
        journal['source_sha']=config['source_sha'];journal['status']='installed_maintenance'
        atomic(journal_path,journal)
        print('SUPERVISOR_INSTALLED_MAINTENANCE' if fresh or live.returncode==0 else 'SUPERVISOR_UPDATED_UNLOADED')


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--stage',type=Path,required=True)
    args=parser.parse_args();install(args.stage.absolute())
