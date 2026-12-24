import json
import subprocess
import unittest
from unittest.mock import patch

from core import installed_apps, packaged_apps
from scripts import pc_ctl


class PackagedAppTests(unittest.TestCase):
    def setUp(self):
        self.app = packaged_apps.PackagedApp('Example.App_123456789abcd!Main',
                                             'Example.App_1.0.0.0_x64__123456789abcd')

    @patch('core.packaged_apps.jarvis_proc.run')
    def test_valid_registration_and_data_only_input(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps([
            {'aumid': self.app.aumid, 'package': self.app.package}]).encode())
        with patch.dict('os.environ', {'SystemRoot': 'C:/Windows'}):
            found, checked = packaged_apps.resolve('计算器')
        self.assertTrue(checked)
        self.assertEqual(found, {self.app})
        self.assertEqual(run.call_args.kwargs['input'], '计算器'.encode())
        self.assertNotIn('计算器', ' '.join(run.call_args.args[0]))

    @patch('core.packaged_apps.jarvis_proc.run')
    def test_invalid_registration_fails_closed(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, b'[{"aumid":"bad!path/x","package":"bad"}]')
        with patch.dict('os.environ', {'SystemRoot': 'C:/Windows'}):
            self.assertEqual(packaged_apps.resolve('Example'), (set(), False))

    @patch('core.installed_apps._programs', return_value=[])
    @patch('core.installed_apps._registrations', return_value=[])
    @patch('core.installed_apps.packaged_apps.resolve')
    def test_multiple_packages_are_ambiguous(self, query, registrations, programs):
        query.return_value = ({self.app, packaged_apps.PackagedApp('Other.App_123456789abcd!Main', 'Other.App_1.0_x64__123456789abcd')}, True)
        self.assertEqual(installed_apps.resolve('Example'), (None, 'ambiguous'))

    @patch('scripts.pc_ctl.packaged_apps.activate')
    @patch('scripts.pc_ctl.packaged_apps.running', return_value=None)
    @patch('scripts.pc_ctl.installed_apps.resolve')
    def test_unverified_status_never_activates(self, resolve, running, activate):
        resolve.return_value = (self.app, '')
        self.assertEqual(pc_ctl.app_control('Example', start=True)['reason'], 'unverified')
        activate.assert_not_called()

    @patch('scripts.pc_ctl.packaged_apps.activate')
    @patch('scripts.pc_ctl.packaged_apps.running', side_effect=[False, True])
    @patch('scripts.pc_ctl.installed_apps.resolve')
    def test_activation_requires_verified_running_identity(self, resolve, running, activate):
        resolve.return_value = (self.app, '')
        self.assertTrue(pc_ctl.app_control('Example', start=True)['running'])
        activate.assert_called_once_with(self.app)


if __name__ == '__main__':
    unittest.main()
