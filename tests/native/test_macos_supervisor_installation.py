"""Installation regressions use temporary fixtures, never administrator mutations."""
from __future__ import annotations
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


@unittest.skipUnless(os.name=='posix','macOS installer uses POSIX identity modules')
class InstallationTests(unittest.TestCase):
    def setUp(self):
        spec=importlib.util.spec_from_file_location('installer',Path(__file__).resolve().parents[2]/'tools/macos_supervisor_install.py')
        self.module=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.module)
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)

    def test_runtime_executable_paths_are_validated_before_cutover(self):
        current=self.root/'current'
        valid={'python':str(current/'runtimes/python/bin/python3'),
               'git':str(current/'runtimes/git/bin/git')}
        self.assertEqual(len(self.module.runtime_executables(valid,current)),2)
        for invalid in ({'python':valid['python']}, {**valid,'git':'/usr/bin/git'},
                        {**valid,'python':'/tmp/untrusted'}):
            with self.assertRaises(RuntimeError):
                self.module.runtime_executables(invalid,current)

    def test_account_collision_requires_trusted_provenance_without_mutation(self):
        project={'account':'_doagain_da','uid':400,'gid':400}
        with patch.object(self.module.pwd,'getpwnam',return_value=Mock()),patch.object(self.module,'run') as run:
            with self.assertRaisesRegex(RuntimeError,'provenance'):
                self.module.create_account(project,self.root/'journal',{'accounts':{}})
            run.assert_not_called()

    def test_partial_account_creation_records_ambiguity_before_effect(self):
        project={'account':'_doagain_da','uid':400,'gid':400};path=self.root/'journal'
        journal={'accounts':{}}
        with patch.object(self.module.pwd,'getpwnam',side_effect=KeyError),patch.object(self.module.pwd,'getpwuid',side_effect=KeyError),patch.object(self.module.grp,'getgrgid',side_effect=KeyError),patch.object(self.module,'run',side_effect=RuntimeError('fixture failure')):
            with self.assertRaises(RuntimeError):self.module.create_account(project,path,journal)
        self.assertEqual(json.loads(path.read_text())['pending_account']['uid'],400)
        self.assertEqual(json.loads(path.read_text())['accounts'],{})

    def test_missing_prior_account_cannot_be_silently_created_again(self):
        project=dict(account='_doagain_da',uid=400,gid=400)
        journal={'accounts':{'_doagain_da':dict(uid=400,gid=400,created=True)}}
        with patch.object(self.module.pwd,'getpwnam',side_effect=KeyError),patch.object(self.module,'run') as run:
            with self.assertRaisesRegex(RuntimeError,'missing'):
                self.module.create_account(project,self.root/'journal',journal)
            run.assert_not_called()
        self.assertFalse((self.root/'journal').exists())

    def test_root_stage_rejects_alias_before_installer_execution(self):
        stage=self.root/'stage';stage.mkdir();outside=self.root/'outside';outside.write_text('fixture')
        (stage/'alias').symlink_to(outside)
        (stage/'manifest.json').write_text(json.dumps({'files':{}}))
        with patch.object(self.module.os,'geteuid',return_value=0):
            with self.assertRaises(RuntimeError):self.module.verify_stage(stage)

    def test_secure_directory_does_not_follow_symlink(self):
        target=self.root/'target';target.mkdir();alias=self.root/'alias';alias.symlink_to(target)
        with patch.object(self.module.os,'chown') as chown:
            with self.assertRaises(RuntimeError):self.module.secure_directory(alias)
            chown.assert_not_called()

    def test_preparation_refuses_dirty_source_before_runtime_or_identity_mutation(self):
        spec=importlib.util.spec_from_file_location('preparer',Path(__file__).resolve().parents[2]/'tools/prepare_macos_supervisor.py')
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with patch.object(module,'git',return_value=' M preserved-file'),patch.object(module,'seal_runtime') as runtime:
            with self.assertRaisesRegex(ValueError,'commit and validate'):
                module.prepare(self.root,self.root,self.root,self.root/'output')
            runtime.assert_not_called();self.assertFalse((self.root/'output').exists())

    @unittest.skipUnless(sys.platform=='darwin','Apple-signed Git packaging is macOS-only')
    def test_failed_git_signature_removes_unverified_copy(self):
        spec=importlib.util.spec_from_file_location('failed_git_preparer',Path(__file__).resolve().parents[2]/'tools/prepare_macos_supervisor.py')
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with patch.object(module.subprocess,'run',side_effect=ValueError('signature rejected')):
            with self.assertRaisesRegex(ValueError,'signature rejected'):
                module.seal_git(self.root)
        self.assertFalse((self.root/'runtimes/git/bin/git').exists())

    @unittest.skipUnless(sys.platform=='darwin','Apple-signed Git packaging is macOS-only')
    def test_sealed_git_runs_without_developer_tool_launcher(self):
        import subprocess
        spec=importlib.util.spec_from_file_location('git_preparer',Path(__file__).resolve().parents[2]/'tools/prepare_macos_supervisor.py')
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        sealed=module.seal_git(self.root)
        binary=self.root/'runtimes/git/bin/git'
        self.assertTrue(sealed.endswith('/current/runtimes/git/bin/git'))
        self.assertTrue(binary.is_file());self.assertFalse(binary.is_symlink())
        version=subprocess.check_output([str(binary),'--version'],env={'PATH':'/nonexistent','HOME':str(self.root)},text=True)
        self.assertTrue(version.startswith('git version'))

    def test_remote_tracking_bundle_materializes_exact_commit(self):
        import subprocess
        git='/usr/bin/git' if Path('/usr/bin/git').exists() else 'git'
        repo=self.root/'source';repo.mkdir()
        def command(*args):
            return subprocess.check_output([git,*args],text=True,stderr=subprocess.DEVNULL).strip()
        command('init',str(repo));(repo/'tracked.txt').write_text('approved snapshot')
        command('-C',str(repo),'add','tracked.txt')
        command('-C',str(repo),'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','snapshot')
        sha=command('-C',str(repo),'rev-parse','HEAD')
        command('-C',str(repo),'update-ref','refs/remotes/origin/main',sha)
        bundle=self.root/'snapshot.bundle';command('-C',str(repo),'bundle','create',str(bundle),'refs/remotes/origin/main')
        key='fixture';target=self.root/'execution'/key/'worktree'
        project={'worktree':str(target),'key':key,'uid':os.getuid(),'gid':os.getgid(),'source_sha':sha,'bundle':'snapshot.bundle'}
        config={'operator_uid':os.getuid(),'operator_gid':os.getgid(),'operator_home':str(self.root)}
        def allowed_directory(path,mode=0o755):path.mkdir(parents=True,exist_ok=True);path.chmod(mode)
        def run(args,**kwargs):
            # Drop only root-required credential setters for an unprivileged fixture.
            kwargs={k:v for k,v in kwargs.items() if k not in {'user','group','extra_groups'}}
            result=subprocess.run(args,capture_output=True,text=True,check=True,**kwargs)
            return result
        with patch.object(self.module,'EXEC',self.root/'execution'),patch.object(self.module,'secure_directory',side_effect=allowed_directory),patch.object(self.module.os,'chown'),patch.object(self.module,'run',side_effect=run):
            self.module.provision_worktree(config,project,self.root)
        self.assertEqual((target/'tracked.txt').read_text(),'approved snapshot')
        self.assertEqual(command('-C',str(target),'rev-parse','HEAD'),sha)

    def _installed(self):
        from do_again.supervisor import authority, macos_execution
        self.root=self.root.resolve()
        self.module.ROOT=self.root
        self.module.PLIST=self.root/'helper.plist'
        state=self.root/'state'
        self.current=self.root/'current'
        self.current.mkdir()
        self.registry=authority.AuthorityRegistry(state/'supervisor.sqlite')
        self.registry.initialize()
        self.ledger=macos_execution.ExecutionLedger(self.registry.path)
        config=dict(source_sha='a'*40,operator_uid=os.getuid(),production_ready=False,
                    authority_path=str(self.registry.path),legacy_authority_path=str(self.registry.path),
                    python=str(self.current/'runtimes/python/bin/python3'),git=str(self.current/'runtimes/git/bin/git'),
                    dependency_artifacts={},projects=[])
        journal=dict(status='installed_maintenance',schema_version=1,source_sha=config['source_sha'],accounts={})
        self.enterContext(patch.object(macos_execution,'EXECUTION_ROOT',self.root/'execution'))
        for uid,name in enumerate(('_doagain_da','_doagain_jp'),401):
            repo=self.root/name
            key=authority.project_identity(repo)
            self.registry.set_intent(repo,'maintenance',goal_revision='approved')
            (state/key).mkdir()
            journal['accounts'][name]=dict(uid=uid,gid=uid,created=True)
            config['projects'].append(dict(repo=str(repo),key=key,uid=uid,gid=uid,account=name,
                worktree=str(macos_execution.EXECUTION_ROOT/key/'worktree'),source_sha='b'*40,
                executables=[config['python']],goal_revision='approved'))
        self.journal=state/'installation.json'
        self.journal.write_text(json.dumps(journal))
        self.module.PLIST.write_bytes(self.module.launch_definition(config))
        (self.current/'config.json').write_text(json.dumps(config))
        self.enterContext(patch.object(macos_execution,'private_root_file'))
        self.inventory=self.enterContext(patch.object(macos_execution,'MacOSProcesses')).return_value
        self.inventory.owned.return_value={}
        self.module.verify_stage=Mock(side_effect=lambda path:json.loads((path/'config.json').read_text()))
        self.module.run=Mock()
        self.module.create_account=Mock()
        self.module.subprocess=Mock()
        self.module.subprocess.run.return_value.returncode=113
        return dict(config,source_sha='c'*40)

    def _blocked(self,config,reason):
        for live in (True,False):
            with self.subTest(live=live), self.assertRaisesRegex(RuntimeError,reason):
                with self.module.preview_cutover(config,self.registry,live):
                    self.fail('unsafe cutover admitted')
        self.module.run.assert_not_called()
        self.module.create_account.assert_not_called()

    def test_preview_cutover_rejects_ambiguous_execution_before_service_effect(self):
        config=self._installed()
        self.ledger.reserve(config['projects'][0]['key'],'request-ambiguous','fingerprint')
        self._blocked(config,'ambiguous')

    def test_preview_cutover_preserves_production_and_additional_project(self):
        config=self._installed()
        self._blocked(dict(config,production_ready=True),'production')
        path=self.current/'config.json'
        old=json.loads(path.read_text())
        old['projects'].append(dict(old['projects'][0],key='third',account='_doagain_third'))
        path.write_text(json.dumps(old))
        self._blocked(config,'changed-scope')

    def test_partial_or_aliased_registration_cannot_be_treated_as_a_fresh_install(self):
        config=self._installed()
        saved=self.journal.rename(self.root/'saved')
        self._blocked(config,'incomplete')
        self.journal.symlink_to(saved)
        self._blocked(config,'aliased')
        self.journal.unlink()
        saved.rename(self.journal)
        self.module.PLIST.write_bytes(b'drift')
        self._blocked(config,'journal differs')

    def test_cutover_preserves_inactive_intents_busy_processes_and_unlisted_registrations(self):
        config=self._installed()
        repo=Path(config['projects'][0]['repo'])
        for intent in ('active','paused','stopped'):
            self.registry.set_intent(repo,intent,goal_revision='approved')
            self._blocked(config,'maintenance')
        self.registry.set_intent(repo,'maintenance',goal_revision='approved')
        self.inventory.owned.return_value={321:()}
        self._blocked(config,'dedicated execution')
        self.registry.set_intent(self.root/'third','maintenance',goal_revision='approved')
        self._blocked(config,'registered project')

    def test_replacing_an_unloaded_maintenance_preview_never_restarts_it(self):
        from do_again.supervisor import authority
        config=self._installed()
        stage=self.root/'stage'
        stage.mkdir()
        (stage/'config.json').write_text(json.dumps(config))
        definition=self.module.PLIST.stat()
        self.module.sys=Mock(platform='darwin',path=[])
        self.module.provision_worktree=Mock()
        self.module.runtime_executables=Mock(return_value=())
        self.module.secure_directory=Mock()
        with (patch.object(self.module.os,'geteuid',return_value=0),patch.object(self.module.os,'umask'),
              patch.object(authority,'AuthorityRegistry',return_value=self.registry)):
            self.module.install(stage)
        self.module.run.assert_not_called()
        self.assertTrue(os.path.samestat(definition,self.module.PLIST.stat()))
        self.assertEqual(json.loads(self.journal.read_text())['source_sha'],config['source_sha'])
        self.assertEqual(len(list(self.root.glob('previous-*'))),1)

    @unittest.skipUnless(sys.platform=='darwin','native relocation requires macOS tools')
    def test_sealed_runtime_does_not_import_host_packages_or_framework(self):
        spec=importlib.util.spec_from_file_location('preparer',Path(__file__).resolve().parents[2]/'tools/prepare_macos_supervisor.py')
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        # CI setup-python commonly uses a non-framework distribution. The
        # production builder rejects it; relocation runs on supported frameworks.
        if not (Path(sys.base_prefix)/'Resources/Python.app/Contents/MacOS/Python').is_file():
            self.skipTest('framework Python is required for installation preparation')
        module.seal_runtime(self.root)
        runtime=self.root/'runtimes/python'
        self.assertFalse(list(runtime.rglob('site-packages')))
        self.assertFalse(list(runtime.rglob('*.pyc')))
        import subprocess
        observed=subprocess.check_output([str(runtime/'bin/python3'),'-I','-S','-B','-c','import sys;print(sys.base_prefix)'],text=True).strip()
        self.assertEqual(Path(observed).resolve(),runtime.resolve())
