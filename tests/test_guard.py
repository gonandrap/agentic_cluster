"""A test that forgets the fakes must fail, not reach the real `claude` or GitHub"""

import subprocess

import pytest


@pytest.mark.parametrize("binary", ["claude", "gh"])
def test_real_binaries_are_blocked_without_a_fixture(binary):
    p = subprocess.run([binary, "--version"], capture_output=True, text=True)
    assert p.returncode == 127 and "blocked in tests" in p.stderr


def test_the_fixture_puts_the_fake_ahead_of_the_guard(fake_claude):
    p = subprocess.run(["claude", "--version"], capture_output=True, text=True)
    assert p.returncode == 0 and "fake" in p.stdout
