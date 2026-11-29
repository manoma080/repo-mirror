import json
import os
import tempfile
import unittest
from unittest.mock import patch

from repo_mirror import forgejo_sync
from repo_mirror.forgejo_git import delete_destination_refs

URL = 'https://github.com/mirror-owner/mirror-fixture-org-d-fixture-repo'
HEAD = 'refs/heads/main'
TAG = 'refs/tags/v1'
TARGET = 'http://127.0.0.1:3300/api/v1/repos/local/mirror-fixture-org-d-fixture-repo'


class ReleaseOwnedTagTests(unittest.TestCase):
    def test_only_draft_release_tags_are_release_owned(self):
        releases = [
            {'id': 1, 'tag_name': 'v1', 'draft': True},
            {'id': 2, 'tag_name': 'v2', 'draft': False},
            {'id': 3, 'tag_name': None, 'draft': True},
            'not-a-release',
        ]
        self.assertEqual(
            forgejo_sync.release_owned_tags(releases, ['refs/tags/v1', 'refs/tags/v2', 'refs/heads/main']),
            ['refs/tags/v1'],
        )

    def test_no_extra_refs_means_nothing_to_own(self):
        self.assertEqual(forgejo_sync.release_owned_tags([{'tag_name': 'v1', 'draft': True}], []), [])


class CleanupTests(unittest.TestCase):
    def setUp(self):
        source_api = patch('repo_mirror.forgejo_sync.SourceAPI', autospec=True)
        self.github = source_api.start()
        self.addCleanup(source_api.stop)
        self.release = {
            'id': 1, 'tag_name': 'v1', 'name': 'Version 1', 'body': 'notes',
            'draft': False, 'prerelease': False, 'assets': [],
        }
        self.github.return_value.pages.return_value = [dict(self.release)]
        self.github.return_value.request.return_value = dict(self.release)

    def run_main(self, snapshots, destination_releases):
        with tempfile.TemporaryDirectory() as directory:
            secret = os.path.join(directory, 'secret')
            with open(secret, 'w') as stream:
                stream.write('synthetic-recovery-fixture-value-32-bytes')
            os.chmod(secret, 0o600)
            token_file = os.path.join(directory, 'token')
            with open(token_file, 'w') as stream:
                stream.write('local-token')
            os.chmod(token_file, 0o600)
            config = os.path.join(directory, 'config.json')
            with open(config, 'w') as stream:
                json.dump([URL], stream)
            argv = ['--config', config, '--source', URL, '--token-file', token_file,
                    '--owner', 'local', '--use-github-token', '--timestamp-secret-file', secret,
                    '--journal-dir', directory]
            with patch('repo_mirror.forgejo_sync.ForgejoDestination.begin_initialization', return_value=False), \
                    patch('repo_mirror.forgejo_sync.LocalForgejoAPI'), \
                    patch('repo_mirror.forgejo_sync.sync_refs', return_value=0), \
                    patch('repo_mirror.forgejo_sync.snapshot_refs', side_effect=snapshots) as snapshot, \
                    patch('repo_mirror.forgejo_sync.ForgejoDestinationAdapter') as adapter, \
                    patch('repo_mirror.forgejo_sync.mirror_releases'), \
                    patch('repo_mirror.forgejo_sync.delete_destination_refs') as delete, \
                    patch.dict(os.environ, {'GITHUB_TOKEN': 'test'}):
                adapter.return_value.target = TARGET
                adapter.return_value.pages.return_value = destination_releases
                code = forgejo_sync.main(argv)
                return code, snapshot, delete

    def test_stray_release_tag_is_pruned_and_the_run_succeeds(self):
        clean = (None, {HEAD: 'a'}, {HEAD: 'a'})
        stray = (None, {HEAD: 'a'}, {HEAD: 'a', TAG: 'b'})
        snapshots = [clean, stray, clean]
        code, snapshot, delete = self.run_main(snapshots, [{'id': 7, 'tag_name': 'v1', 'draft': True}])
        self.assertEqual(code, 0)
        delete.assert_called_once()
        self.assertEqual(delete.call_args.args[2], [TAG])
        # The reconciliation read must not raise, then verify after pruning.
        self.assertIs(snapshot.call_args_list[1].kwargs['verify_refs'], False)
        self.assertNotIn('verify_refs', snapshot.call_args_list[2].kwargs)

    def test_unexplained_extra_ref_still_fails_the_run(self):
        clean = (None, {HEAD: 'a'}, {HEAD: 'a'})
        stray = (None, {HEAD: 'a'}, {HEAD: 'a', TAG: 'b'})
        code, _, delete = self.run_main([clean, stray], [{'id': 7, 'tag_name': 'v1', 'draft': False}])
        self.assertEqual(code, 1)
        delete.assert_not_called()

    def test_extra_branch_is_not_release_owned(self):
        clean = (None, {HEAD: 'a'}, {HEAD: 'a'})
        stray = (None, {HEAD: 'a'}, {HEAD: 'a', 'refs/heads/extra': 'b'})
        code, _, delete = self.run_main([clean, stray], [{'id': 7, 'tag_name': 'v1', 'draft': True}])
        self.assertEqual(code, 1)
        delete.assert_not_called()


class DeleteRefValidationTests(unittest.TestCase):
    def destination(self, *args, **kwargs):
        class API:
            base_url = 'http://127.0.0.1:3300'
            def token(self):
                return 'token'
        class Destination:
            owner = 'local'
            api = API()
        return Destination()

    def test_rejects_unsafe_refs_before_running_git(self):
        for refs in ([], 'refs/tags/v1', ['HEAD'], ['refs/tags/'], ['refs/tags/v1:v2'],
                     ['refs/tags/v1 space'], 'refs/tags/v1\n'):
            with self.subTest(refs=refs), self.assertRaises(ValueError):
                delete_destination_refs(self.destination(), 'mirror', refs)

    def test_rejects_non_loopback_origins(self):
        class API:
            base_url = 'https://forgejo.example'
            def token(self):
                return 'token'
        class Destination:
            owner = 'local'
            api = API()
        with self.assertRaises(ValueError):
            delete_destination_refs(Destination(), 'mirror', ['refs/tags/v1'])


if __name__ == '__main__':
    unittest.main()
