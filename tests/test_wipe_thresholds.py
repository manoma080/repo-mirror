import json
import os
import tempfile
import unittest
from unittest.mock import patch

from repo_mirror import cli, config_named, forgejo_git, forgejo_sync, git_sync
from repo_mirror.wipe_detection import (CONFIG_KEY, DEFAULT_COMMIT_LOSS_PERCENT, DEFAULT_FILE_LOSS_PERCENT,
                                        WipeDetection, WipeThresholds)

URL = 'https://github.com/mirror-owner/mirror-fixture-org-d-fixture-repo'


class ThresholdValueTests(unittest.TestCase):
    def test_defaults_are_three_quarters(self):
        thresholds = WipeThresholds()
        self.assertEqual((thresholds.file_loss_percent, thresholds.commit_loss_percent), (75, 75))
        self.assertEqual((DEFAULT_FILE_LOSS_PERCENT, DEFAULT_COMMIT_LOSS_PERCENT), (75, 75))

    def test_wipe_requires_both_axes(self):
        self.assertFalse(WipeDetection(4, 3, 4, 0).is_wipe)   # files gone, commits kept
        self.assertFalse(WipeDetection(4, 0, 4, 3).is_wipe)   # commits gone, files kept
        self.assertTrue(WipeDetection(4, 3, 4, 3).is_wipe)
        self.assertFalse(WipeDetection(0, 0, 0, 0).is_wipe)

    def test_configured_threshold_lowers_the_bar(self):
        counts = WipeDetection(4, 1, 4, 1)          # 25% of files and commits lost
        self.assertFalse(counts.is_wipe)
        self.assertTrue(WipeDetection(4, 1, 4, 1, WipeThresholds(20, 20)).is_wipe)

    def test_configured_threshold_raises_the_bar(self):
        counts = WipeDetection(4, 3, 4, 3)
        self.assertTrue(counts.is_wipe)
        self.assertFalse(WipeDetection(4, 3, 4, 3, WipeThresholds(90, 90)).is_wipe)

    def test_from_config_defaults_when_block_is_absent_or_empty(self):
        self.assertEqual(WipeThresholds.from_config(None), WipeThresholds())
        self.assertEqual(WipeThresholds.from_config({}), WipeThresholds())

    def test_from_config_merges_partial_blocks(self):
        self.assertEqual(WipeThresholds.from_config({'file_loss_percent': 40}),
                         WipeThresholds(40, DEFAULT_COMMIT_LOSS_PERCENT))
        self.assertEqual(WipeThresholds.from_config({'commit_loss_percent': 10}),
                         WipeThresholds(DEFAULT_FILE_LOSS_PERCENT, 10))

    def test_from_config_rejects_bad_blocks(self):
        for config in ([], 'x', 75, {'nope': 50}, {'file_loss_percent': True},
                       {'commit_loss_percent': 0}, {'file_loss_percent': 101},
                       {'file_loss_percent': 50.0}, {'file_loss_percent': '50'}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                WipeThresholds.from_config(config)


class ConfigSurfaceTests(unittest.TestCase):
    def named_config(self, block):
        return {
            'destinations': {'github': {'account_type': 'personal'}},
            'repositories': [{'source': {'url': URL}, 'mirrors': {'github': {'name': 'dest'}}}],
            CONFIG_KEY: block,
        }

    def test_github_runner_accepts_and_keeps_the_block(self):
        document = self.named_config({'file_loss_percent': 60})
        normalized = config_named.normalize_config(document)
        self.assertEqual(normalized[CONFIG_KEY], {'file_loss_percent': 60})
        self.assertEqual(len(normalized['repositories']), 1)

    def test_github_runner_rejects_out_of_range_values(self):
        for block in ({'file_loss_percent': 0}, {'commit_loss_percent': 101}, {'other': 5}, []):
            with self.subTest(block=block), self.assertRaises(ValueError):
                config_named.normalize_config(self.named_config(block))

    def forgejo_config(self, block):
        return {
            'authentications': {'forgejo-labadmin': {'type': 'forgejo-token', 'token': {'from_env': 'FORGEJO_TOKEN'}}},
            'destinations': {'forgejo-labadmin': {'type': 'forgejo', 'url': 'http://127.0.0.1:3300',
                                              'owner': 'labadmin', 'auth': 'forgejo-labadmin'}},
            'repositories': [{'source': {'url': URL}, 'mirrors': {'forgejo-labadmin': {'name': 'dest'}}}],
            CONFIG_KEY: block,
        }

    def test_forgejo_scheduler_accepts_the_block(self):
        document = self.forgejo_config({'file_loss_percent': 60, 'commit_loss_percent': 55})
        entries = forgejo_sync.normalize_named(document)
        self.assertEqual([entry['destination_name'] for entry in entries], ['dest'])

    def test_forgejo_scheduler_rejects_out_of_range_values(self):
        for block in ({'file_loss_percent': 0}, {'unknown': 5}, 'x'):
            with self.subTest(block=block), self.assertRaises(ValueError):
                forgejo_sync.normalize_named(self.forgejo_config(block))


class WiringTests(unittest.TestCase):
    def test_github_git_mirrorer_forwards_the_thresholds(self):
        thresholds = WipeThresholds(50, 40)
        safety = {'source_default': 'main', 'dest_default': 'main',
                  'archive_factory': lambda: None, 'switch_default': lambda ref: None,
                  'wipe_thresholds': thresholds}
        with patch('repo_mirror.git_sync.synchronize_snapshots', return_value=True) as sync:
            git_sync.mirror_git('https://github.com/a/b', 'https://github.com/c/d.git', 'token', safety=safety)
        self.assertIs(sync.call_args.args[-1], thresholds)

    def test_forgejo_worker_forwards_the_thresholds(self):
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
                json.dump({'destinations': {'github': {'account_type': 'personal'}},
                           'repositories': [{'source': {'url': URL}, 'mirrors': {'github': {'name': 'dest'}}}],
                           CONFIG_KEY: {'file_loss_percent': 60, 'commit_loss_percent': 55}}, stream)
            source_api = patch('repo_mirror.forgejo_sync.SourceAPI', autospec=True)
            github = source_api.start()
            self.addCleanup(source_api.stop)
            release = {'id': 1, 'tag_name': 'v1', 'name': 'Version 1', 'body': 'notes',
                       'draft': False, 'prerelease': False, 'assets': []}
            github.return_value.pages.return_value = [dict(release)]
            github.return_value.request.return_value = dict(release)
            argv = ['--config', config, '--source', URL, '--token-file', token_file, '--owner', 'local',
                    '--use-github-token', '--timestamp-secret-file', secret, '--journal-dir', directory]
            with patch('repo_mirror.forgejo_sync.ForgejoDestination.begin_initialization', return_value=False), \
                    patch('repo_mirror.forgejo_sync.LocalForgejoAPI'), \
                    patch('repo_mirror.forgejo_sync.sync_refs', return_value=0) as refs, \
                    patch('repo_mirror.forgejo_sync.snapshot_refs', return_value=(None, {}, {})), \
                    patch('repo_mirror.forgejo_sync.ForgejoDestinationAdapter'), \
                    patch('repo_mirror.forgejo_sync.mirror_releases'), \
                    patch.dict(os.environ, {'GITHUB_TOKEN': 'test'}):
                self.assertEqual(forgejo_sync.main(argv), 0)
        self.assertEqual(refs.call_args.kwargs['wipe_thresholds'], WipeThresholds(60, 55))

    def test_github_runner_passes_the_configured_thresholds_to_each_repository(self):
        document = {'destinations': {'github': {'account_type': 'personal'}},
                    'repositories': [{'source': {'url': URL}, 'mirrors': {'github': {'name': 'dest'}}}],
                    CONFIG_KEY: {'commit_loss_percent': 45}}
        self.assertEqual(wipe_thresholds_of(document), WipeThresholds(75, 45))


def wipe_thresholds_of(document):
    """Mirror what cli.main computes, without starting a real batch."""
    normalized = config_named.normalize_config(document)
    block = normalized.get(CONFIG_KEY)
    return WipeThresholds.from_config(block) if block is not None else None


class CliConstantTests(unittest.TestCase):
    def test_cli_reads_the_same_config_key(self):
        self.assertEqual(cli.WIPE_DETECTION_KEY, CONFIG_KEY)
        self.assertIs(cli.WipeThresholds, WipeThresholds)


class ForgejoSignatureTests(unittest.TestCase):
    def test_worker_accepts_the_thresholds_keyword(self):
        import inspect
        parameters = inspect.signature(forgejo_git.sync_refs).parameters
        self.assertIs(parameters['wipe_thresholds'].default, None)


if __name__ == '__main__':
    unittest.main()
