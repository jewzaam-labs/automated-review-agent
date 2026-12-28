"""register_gateway must be re-runnable: the Secret mount is 0440, so the copies are read-only, and a Job retry reuses the same emptyDir."""
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).parent.parent / "orchestrator" / "register-gateway.sh"


@unittest.skipUnless(shutil.which("bash"), "no bash")
class RegisterGatewayTest(unittest.TestCase):
    def test_second_run_over_read_only_copies_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            src, home, bin_ = root / "src", root / "home", root / "bin"
            for d in (src, home, bin_):
                d.mkdir()
            for f in ("ca.crt", "tls.crt", "tls.key"):
                (src / f).write_text(f, encoding="utf-8")
                (src / f).chmod(0o440)
            fake = bin_ / "openshell"
            fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake.chmod(0o755)
            env = dict(os.environ, PATH=f"{bin_.as_posix()}{os.pathsep}{os.environ['PATH']}", HOME=home.as_posix(), ORCH_MTLS_DIR=src.as_posix())
            env.pop("XDG_CONFIG_HOME", None)
            for run in (1, 2):
                r = subprocess.run(["bash", "-c", f"set -euo pipefail; . '{SCRIPT.as_posix()}'; register_gateway"], env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, f"run {run}: {r.stderr}")


if __name__ == "__main__":
    unittest.main()
