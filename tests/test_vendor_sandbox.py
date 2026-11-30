import unittest
from cortados_router.provider import vendor_sandbox as s


class ProfileTests(unittest.TestCase):
    def test_profile(self):
        p = s.build_profile(s.SandboxSpec("/bin/echo"), workdir="/tmp/turn", home="/Users/test")
        self.assertIn('(deny network*)', p)
        self.assertIn('(literal "/bin/echo")', p)
        self.assertNotIn('localhost', p)

    def test_paths(self):
        for path in ("relative", "/tmp/../bad", '/bad"', "/bad\\", "/bad\n", "/bad(", "/bad)"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                s.build_profile(s.SandboxSpec(path), workdir="/tmp/turn", home="/Users/test")
