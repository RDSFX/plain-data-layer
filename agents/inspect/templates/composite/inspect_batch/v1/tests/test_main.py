import unittest, tempfile
from plain_data_layer.runner import run
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package
from main import inspect_batch


class TestInspectBatch(unittest.TestCase):
    def test_inspect(self):
        with FixtureMockServer() as srv, tempfile.TemporaryDirectory() as tmp:
            pkg = f"{tmp}/pkg"
            build_demo_jobs_package(pkg, base_url=srv.base_url)
            r = run(pkg, {"base_url_override": srv.base_url, "reset_mock_server": True}, f"{tmp}/out")
            q = inspect_batch(pkg, r["batch_dir"])
            self.assertEqual(q["exit_code"], 0)
