import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import accept_hosted
import test_4d as runner


class HostRunnerTests(unittest.TestCase):
    def test_contents_runtime_view_copies_legacy_tool4d_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "webp.4dbase"
            contents = package / "Contents"
            (contents / "Resources/bin/macOS").mkdir(parents=True)
            (contents / "Libraries").mkdir()
            (contents / "webp.4DZ").write_bytes(b"compiled")
            (contents / "Resources/bin/macOS/webp-convert").write_bytes(b"native")
            (contents / "Libraries/lib4d-arm64.dylib").write_bytes(b"library")

            runner._stage_tool4d_runtime(package, "webp")

            self.assertEqual((package / "webp.4DZ").read_bytes(), b"compiled")
            self.assertEqual((package / "Contents/webp.4DZ").read_bytes(), b"compiled")
            self.assertEqual((package / "Resources/bin/macOS/webp-convert").read_bytes(), b"native")
            self.assertEqual((package / "Libraries/lib4d-arm64.dylib").read_bytes(), b"library")

    def test_final_cli_smoke_reads_contents_resources(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            unpacked = root / "webp.4dbase"
            cli = unpacked / "Contents/Resources/bin/macOS/webp-convert"
            cli.parent.mkdir(parents=True)
            cli.write_bytes(b"cli")
            with patch.object(accept_hosted, "config", return_value={"cli": "webp-convert"}), \
                    patch.object(accept_hosted, "regular", side_effect=lambda path: path), \
                    patch.object(accept_hosted.subprocess, "run") as run:
                accept_hosted.run_final_cli_smoke(root, unpacked)
            self.assertEqual(run.call_args.args[0][0], str(cli))
            self.assertEqual(run.call_args.kwargs["check"], True)


if __name__ == "__main__":
    unittest.main()
