"""Single-operator timing experiment inside an isolated LIBERO Pod. No run credentials."""

import json
import queue
import threading
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import perf_counter

from workers.common.device import admit

LOCAL = ("127.0.0.1", 8878)
commands = queue.Queue(maxsize=1)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, content, kind, seq=None):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(content)))
        if seq is not None:
            self.send_header("X-Step", str(seq))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        if self.path != "/" or not self.headers["Host"].startswith("127.0.0.1:"):
            return self.send_error(404)
        self.reply(Path(__file__).with_suffix(".html").read_bytes(), "text/html")

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "-1"))
        if self.headers.get("X-Probe") != "1" or not 0 < size <= 4096:
            return self.send_error(403)
        content = self.rfile.read(size)
        if self.path == "/report":
            report = json.loads(content)
            self.reply(b"ok", "text/plain")
            print("REPORT", json.dumps(report), flush=True)
            if "error" in report or report["route"] == "relay":
                commands.put(None)
            return
        if self.path == "/relay":
            if not hasattr(self, "upstream"):
                self.upstream = HTTPConnection(*LOCAL, timeout=10)
            self.upstream.request("POST", "/direct", body=content, headers={"X-Probe": "1"})
            response = self.upstream.getresponse()
            return self.reply(response.read(), "image/jpeg", response.getheader("X-Step"))
        if self.path != "/direct":
            return self.send_error(404)
        result = queue.Queue()
        seq = int(content)
        commands.put((seq, result), timeout=5)
        self.reply(result.get(timeout=10), "image/jpeg", seq)


def main():
    admit(True)
    import cv2
    import numpy as np
    from libero.libero import benchmark
    from libero.libero.envs import OffScreenRenderEnv
    from OpenGL import GL

    cv2.setNumThreads(1)
    suite = benchmark.get_benchmark_dict()["libero_spatial"](task_order_index=0)
    env = OffScreenRenderEnv(
        bddl_file_name=suite.get_task_bddl_file_path(0),
        camera_names=["agentview"],
        camera_heights=720,
        camera_widths=1280,
        control_freq=20,
        horizon=7000,
    )
    try:
        env.seed(7)
        initial = suite.get_task_init_states(0)[0]

        def reset():
            env.reset()
            env.set_init_state(initial)
            for _ in range(10):
                env.step([0, 0, 0, 0, 0, 0, -1])

        reset()
        assert b"NVIDIA" in GL.glGetString(GL.GL_RENDERER)
        with ThreadingHTTPServer(LOCAL, Handler) as http:
            threading.Thread(target=http.serve_forever, daemon=True).start()
            print("PREVIEW READY", flush=True)
            n = 0
            while True:
                command = commands.get(timeout=90)
                if command is None:
                    break
                i, output = command
                if i == 0:
                    reset()
                    n = 0
                    sums = np.zeros(3)
                if n != i or i >= 6000:
                    raise ValueError("invalid sequence")
                start = perf_counter()
                obs, _, success, _ = env.step([0.05 if i % 40 < 20 else -0.05, 0, 0, 0, 0, 0, -1])
                end = perf_counter()
                image = obs["agentview_image"]
                assert image.shape == (720, 1280, 3) and not success
                ok, encoded = cv2.imencode(
                    ".jpg", image[::-1, ::-1, ::-1], [cv2.IMWRITE_JPEG_QUALITY, 85]
                )
                assert ok
                sums += [end - start, perf_counter() - end, len(encoded)]
                output.put(encoded.tobytes())
                n += 1
                if n % 1000 == 0:
                    print("PREVIEW", n, (sums / n).tolist(), flush=True)
    finally:
        env.close()


if __name__ == "__main__":
    main()
