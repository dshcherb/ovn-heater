import unittest
from unittest import mock

from ovn_sandbox import Sandbox


class SandboxTest(unittest.TestCase):
    def test_run_output_returns_captured_stdout(self):
        sandbox = Sandbox.__new__(Sandbox)

        def write_output(**kwargs):
            kwargs['stdout'].write('output')

        sandbox.run = mock.Mock(side_effect=write_output)

        result = sandbox.run_output(
            'command',
            raise_on_error=True,
            timeout=12,
        )

        self.assertEqual(result, 'output')
        sandbox.run.assert_called_once_with(
            cmd='command',
            stdout=mock.ANY,
            raise_on_error=True,
            timeout=12,
        )


if __name__ == '__main__':
    unittest.main()
