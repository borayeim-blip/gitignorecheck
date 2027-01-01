import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from gitignorecheck.cli import GitCheckError, bounded_git, check, get_repo, git_environment, parse_output, render, validate_paths


class ValidationTests(unittest.TestCase):
    def test_valid_and_normalized(self):
        self.assertEqual(validate_paths(['./dir/a.log','-dash','with space','dir/','unicode-ខ្មែរ']),['dir/a.log','-dash','with space','dir/','unicode-ខ្មែរ'])

    def test_invalid_paths(self):
        for path in ('','/absolute','C:/absolute','../secret','dir/../secret','a//b','a//','./.','a/./b','\\server\\share','a\x00b','a\nb','a\tb'):
            with self.subTest(path=path):
                with self.assertRaises(GitCheckError):
                    validate_paths([path])

    def test_input_limits(self):
        for paths in ([], ['a']*1001, ['a'*4097], ['a'*4096]*1000):
            with self.assertRaises(GitCheckError):
                validate_paths(paths)

    def test_git_overrides_removed(self):
        with patch.dict(os.environ,{'GIT_DIR':'wrong','GIT_INDEX_FILE':'wrong','GIT_CONFIG_COUNT':'3','GIT_LITERAL_PATHSPECS':'1','GIT_TRACE':'1'}):
            env=git_environment()
        for name in ('GIT_DIR','GIT_INDEX_FILE','GIT_CONFIG_COUNT','GIT_LITERAL_PATHSPECS','GIT_TRACE'):
            self.assertNotIn(name,env)
        self.assertEqual(env['GIT_OPTIONAL_LOCKS'],'0')
        self.assertEqual(env['GIT_TERMINAL_PROMPT'],'0')

    def test_command_timeout_kills_process(self):
        fake = Mock()
        fake.stdin = io.BytesIO()
        fake.stdout = io.BytesIO()
        fake.stderr = io.BytesIO()
        fake.wait.side_effect = [subprocess.TimeoutExpired("git", 10), -9]
        with patch("gitignorecheck.cli.subprocess.Popen", return_value=fake) as launch:
            with self.assertRaisesRegex(GitCheckError, "timed out"):
                bounded_git("git", Path.cwd(), ["check-ignore"])
            self.assertFalse(launch.call_args.kwargs["shell"])
            fake.kill.assert_called_once()

    def test_protocol_rejects_wrong_path_and_shape(self):
        root=Path.cwd()
        for raw in (b'',b'\0\0\0wrong\0',b'a\0not-number\0x\0./a\0',b'a\0\0x\0./a\0'):
            with self.assertRaises(GitCheckError):
                parse_output(raw,['a'],root)

    def test_protocol_negation_and_escaped_bang(self):
        raw=b'.gitignore\x001\0!keep\0./keep\0.gitignore\x002\0\\!literal\0./!literal\0'
        results=parse_output(raw,['keep','!literal'],Path.cwd())
        self.assertFalse(results[0]['ignored'])
        self.assertTrue(results[1]['ignored'])


@unittest.skipUnless(shutil.which('git'), 'Git required')
class GitIntegration(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.base=Path(self.temp.name).resolve()
        self.repo=self.base/'fixture with spaces'
        self.repo.mkdir()
        self.executable=shutil.which('git')
        self.git('init','-q')
        self.git('config','user.name','Test User')
        self.git('config','user.email','synthetic@example.invalid')
        self.global_rule=self.base/'global-excludes.txt'
        self.global_rule.write_text('*.global\n',encoding='utf-8')
        self.git('config','core.excludesFile',str(self.global_rule))
        (self.repo/'.gitignore').write_text('build/\n*.log\n!keep.log\n\\!literal\n',encoding='utf-8')
        (self.repo/'.git'/'info'/'exclude').write_text('*.local\n',encoding='utf-8')
        (self.repo/'docs').mkdir()
        (self.repo/'docs'/'.gitignore').write_text('draft.md\n',encoding='utf-8')
        (self.repo/'tracked.log').write_text('synthetic',encoding='utf-8')
        self.git('add','-f','tracked.log')

    def tearDown(self):
        self.temp.cleanup()

    def git(self,*args):
        return subprocess.run([self.executable,'-C',str(self.repo),*args],env=git_environment(),capture_output=True,check=True,timeout=10)

    def result(self,*paths,no_index=False):
        return check(self.executable,self.repo,paths,no_index=no_index)

    def test_positive_negated_and_unmatched(self):
        r=self.result('build/app.js','one.log','keep.log','README.md','!literal')
        self.assertEqual((r['ignored'],r['not_ignored']),(3,2))
        self.assertEqual([p['decision'] for p in r['paths']],['ignored_rule','ignored_rule','negated_rule','no_rule_reported','ignored_rule'])
        self.assertEqual(r['paths'][0]['rule'],{'source':'.gitignore','line':1,'pattern':'build/'})

    def test_nested_info_global_sources(self):
        r=self.result('docs/draft.md','test.local','test.global')
        self.assertEqual(r['ignored'],3)
        self.assertEqual(r['paths'][0]['rule']['source'],'docs/.gitignore')
        self.assertEqual(r['paths'][1]['rule']['source'],'.git/info/exclude')
        self.assertEqual(r['paths'][2]['rule']['source'],'[external excludes file]')
        self.assertNotIn(str(self.base),render(r,'json'))

    def test_tracked_path_and_no_index(self):
        normal=self.result('tracked.log')['paths'][0]
        forced=self.result('tracked.log',no_index=True)['paths'][0]
        self.assertFalse(normal['ignored'])
        self.assertEqual(normal['decision'],'no_rule_reported')
        self.assertTrue(forced['ignored'])

    def test_literal_filename_and_duplicate(self):
        paths=['file with space.log','-dash.log','é.log','-dash.log']
        r=self.result(*paths)
        self.assertEqual([p['path'] for p in r['paths']],paths)
        self.assertEqual(r['ignored'],4)

    @unittest.skipIf(os.name=='nt','Colon/wildcard file names unsupported on Windows')
    def test_pathspec_magic_is_not_interpreted(self):
        paths=[':(exclude)one.log','a*.log','?[x].log']
        r=self.result(*paths)
        self.assertEqual([p['path'] for p in r['paths']],paths)
        self.assertEqual(r['ignored'],3)

    def test_worktree_discovery_from_nested_directory(self):
        self.assertEqual(get_repo(self.executable,str(self.repo/'docs')),self.repo)

    def test_non_repo(self):
        with self.assertRaises(GitCheckError):
            get_repo(self.executable,str(self.base))

    def test_repository_metadata_unchanged(self):
        paths=[self.repo/'.git'/'config',self.repo/'.git'/'index',self.repo/'.gitignore',self.repo/'.git'/'info'/'exclude']
        before=[hashlib.sha256(p.read_bytes()).digest() for p in paths]
        self.result('tracked.log','one.log','docs/draft.md')
        self.result('tracked.log',no_index=True)
        after=[hashlib.sha256(p.read_bytes()).digest() for p in paths]
        self.assertEqual(before,after)
        self.assertFalse((self.repo/'.git'/'index.lock').exists())

    def test_output_bound(self):
        with patch('gitignorecheck.cli.MAX_STDOUT',1):
            with self.assertRaises(GitCheckError):
                bounded_git(self.executable,self.repo,['rev-parse','--show-toplevel'])

    def test_symlink_path_refused_by_git(self):
        target=self.base/'outside'
        target.mkdir()
        link=self.repo/'linked'
        try:
            link.symlink_to(target,target_is_directory=True)
        except (OSError,NotImplementedError):
            self.skipTest('Symlink permission unavailable')
        with self.assertRaises(GitCheckError):
            self.result('linked/private.log')

    def invoke(self,*args,env=None):
        return subprocess.run([sys.executable,'-m','gitignorecheck',*map(str,args)],cwd=self.repo,env=env,capture_output=True,text=True,timeout=30)

    def test_cli_version_and_status(self):
        self.assertEqual(self.invoke('--version').stdout.strip(),'0.1.0')
        good=self.invoke('keep.log')
        self.assertEqual(good.returncode,0,good.stderr)
        bad=self.invoke('--format','json','one.log','README.md')
        self.assertEqual(bad.returncode,1,bad.stderr)
        self.assertEqual(json.loads(bad.stdout)['ignored'],1)
        invalid=self.invoke('../secret')
        self.assertEqual(invalid.returncode,2)
        self.assertEqual(invalid.stdout,'')

    def test_cli_hyphen_path(self):
        result=self.invoke('--','-dash.log')
        self.assertEqual(result.returncode,1,result.stderr)
        self.assertIn('"-dash.log"',result.stdout)

    def test_cli_environment_override_ignored(self):
        env=os.environ.copy()
        env.update({'GIT_DIR':str(self.base/'bad'),'GIT_LITERAL_PATHSPECS':'1'})
        r=self.invoke('a.log',env=env)
        self.assertEqual(r.returncode,1,r.stderr)


if __name__=='__main__':
    unittest.main()
