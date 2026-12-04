import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from mtls_client_rotation import (
    RotationError, active_status, initialize, inspect_credential, issue, rotate,
)


@unittest.skipUnless(os.name == 'posix', 'Linux credential permissions and OpenSSL required')
class ClientRotation(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.issuer = Path(folder.name)
        self.root = self.issuer / 'pairs'
        self.root.mkdir(mode=0o700)
        self.ca = self.issuer / 'ca.pem'
        self.key = self.issuer / 'ca.key'
        self.name = 'BGV2 QA listener'
        subprocess.run(
            ['/usr/bin/openssl', 'req', '-x509', '-newkey', 'ec',
             '-pkeyopt', 'ec_paramgen_curve:P-256', '-nodes', '-days', '2',
             '-subj', '/CN=QA mTLS issuer',
             '-addext', 'basicConstraints=critical,CA:TRUE,pathlen:0',
             '-addext', 'keyUsage=critical,keyCertSign,cRLSign',
             '-keyout', str(self.key), '-out', str(self.ca)],
            capture_output=True, check=True, umask=0o077, timeout=15,
        )
        self.serials = {
            label: issue(self.ca, self.key, self.root / label, common_name=self.name,
                         lifetime_seconds=90)
            for label in ('a', 'b')
        }
        initialize(self.root, self.ca, 'a', common_name=self.name)

    def run_rotation(self, version, signal, verify):
        return rotate(self.root, self.ca, version, common_name=self.name,
                      signal=signal, verify=verify, minimum_remaining_seconds=10)

    def test_stable_paths_select_both_files_from_the_current_version(self):
        signals = []
        result = self.run_rotation('b', lambda: signals.append(1),
                                   lambda serial: serial == self.serials['b'])
        self.assertEqual(result['active_serial'], self.serials['b'])
        self.assertEqual(signals, [1])
        for name in ('client.pem', 'client.key'):
            self.assertEqual(os.readlink(self.root / name), f'current/{name}')
            self.assertTrue((self.root / name).samefile(self.root / 'b' / name))

    def test_mismatched_pair_rejected_before_signal(self):
        (self.root / 'b' / 'client.key').write_bytes((self.root / 'a' / 'client.key').read_bytes())
        with self.assertRaisesRegex(RotationError, 'CLIENT_CERTIFICATE_KEY_MISMATCH'):
            self.run_rotation('b', lambda: self.fail('must not signal'),
                              lambda _: self.fail('must not probe'))
        self.assertEqual(os.readlink(self.root / 'current'), 'a')

    def test_post_activation_failure_reloads_and_attests_previous_version(self):
        selections = []
        observed = []

        def verify(serial):
            observed.append(serial)
            return serial == self.serials['a']

        with self.assertRaisesRegex(RotationError, 'CLIENT_ROTATION_FAILED_PREVIOUS_RESTORED'):
            self.run_rotation('b', lambda: selections.append(os.readlink(self.root / 'current')), verify)
        self.assertEqual(selections, ['b', 'a'])
        self.assertEqual(observed, [self.serials['b'], self.serials['a']])

    def test_unverified_return_reports_unverified_with_previous_pointer(self):
        with self.assertRaisesRegex(RotationError, 'CLIENT_ROTATION_AND_ROLLBACK_UNVERIFIED'):
            self.run_rotation('b', lambda: None, lambda _: False)
        self.assertEqual(os.readlink(self.root / 'current'), 'a')

    def test_expiry_monitor_reports_renewal_due_and_normal_state(self):
        due = active_status(self.root, self.ca, self.name, 100)
        valid = active_status(self.root, self.ca, self.name, 20)
        self.assertEqual((due['status'], valid['status']), ('RENEWAL_DUE', 'VALID'))
        self.assertEqual(valid['serial'], self.serials['a'])
        self.assertIn('issuer_not_after', valid)

    def test_subject_mismatch_rejected(self):
        with self.assertRaisesRegex(RotationError, 'CLIENT_SUBJECT_MISMATCH'):
            inspect_credential(self.root, self.ca, 'b', common_name='Other listener')
