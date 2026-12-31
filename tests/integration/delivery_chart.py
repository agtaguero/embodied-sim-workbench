"""Run with Python, PyYAML and the deployment Helm on PATH. No cluster access."""

import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

CHART = Path(__file__).resolve().parents[2] / "deploy/chart"


def render(recreate):
    image = "localhost/test@sha256:" + "a" * 64
    app = {
        "account": "default",
        "secret": "empty",
        "command": ["python", "-V"],
        "revision": "one",
        "mounts": [{"name": "scratch", "mountPath": "/tmp"}],
        "volumes": [{"name": "scratch", "emptyDir": {}}],
    }
    values = {
        "images": {"control": image, "web": image},
        "qualification": "local",
        "runtime": {"test": True},
        "services": {
            "api": dict(app, port=8443, recreate=recreate),
            "scheduler": app,
            "web": dict(app, port=8080),
        },
    }
    with TemporaryDirectory() as directory:
        output = subprocess.check_output(
            [
                "helm",
                "template",
                "test",
                str(CHART),
                "-f",
                "-",
                "--show-only",
                "templates/applications.yaml",
            ],
            input=json.dumps(values).encode(),
            cwd=directory,
            timeout=20,
        )
    return {doc["metadata"]["name"]: doc["spec"] for doc in yaml.safe_load_all(output)}


class ApiTermination(unittest.TestCase):
    def test_only_api_drains_before_term(self):
        for recreate in (False, True):
            with self.subTest(recreate=recreate):
                services = render(recreate)
                self.assertEqual(set(services), {"test-api", "test-scheduler", "test-web"})
                for name, deployment in services.items():
                    pod = deployment["template"]["spec"]
                    (container,) = pod["containers"]
                    self.assertEqual(container["command"], ["python", "-V"])
                    self.assertEqual(
                        deployment.get("strategy"),
                        {"type": "Recreate"}
                        if name == "test-scheduler" or name == "test-api" and recreate
                        else None,
                    )
                    if name != "test-api":
                        self.assertNotIn("lifecycle", container)
                        self.assertNotIn("terminationGracePeriodSeconds", pod)
                        continue
                    self.assertEqual(container["readinessProbe"]["tcpSocket"]["port"], 8443)
                    self.assertEqual(container["lifecycle"], {"preStop": {"sleep": {"seconds": 5}}})
                    self.assertGreaterEqual(pod["terminationGracePeriodSeconds"] - 5, 30)


if __name__ == "__main__":
    unittest.main()
