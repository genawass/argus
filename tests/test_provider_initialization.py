"""Provider loading should remain retryable when an import fails."""
import builtins
import unittest
from unittest import mock

from tam import providers


class ProviderInitializationTest(unittest.TestCase):
    def test_failed_builtin_import_can_be_retried(self):
        real_import = builtins.__import__
        attempts = []

        def flaky_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == '' and 'builtin' in fromlist:
                attempts.append(1)
                if len(attempts) == 1:
                    raise ImportError('temporary import failure')
            return real_import(name, globals, locals, fromlist, level)

        with mock.patch.object(providers, '_builtins_loaded', False), \
             mock.patch('builtins.__import__', side_effect=flaky_import):
            with self.assertRaises(ImportError):
                providers._ensure_builtins()
            self.assertFalse(providers._builtins_loaded)
            providers._ensure_builtins()
            self.assertTrue(providers._builtins_loaded)
            self.assertEqual(len(attempts), 2)
