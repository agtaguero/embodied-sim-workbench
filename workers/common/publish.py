"""Upload one sealed attempt batch. Only the API receives the projected token."""

import time
import urllib.error
import urllib.request

from contracts.api import Manifest
from workers.common.session import event, request


def publish(root, batch, upload):
    api = f"/v1/projects/{batch.binding.project_id}"
    manifest = Manifest.from_batch(batch)
    version = manifest.version(upload).model_dump()
    if request(f"{api}/batches/{upload}", "PUT", batch.canonical_bytes()) != version:
        raise ValueError("reservation mismatch")
    for index, member in enumerate(manifest.members):
        grant = request(f"{api}/uploads/{upload}/members/{index}", "POST")
        with member.verify(root).open("rb") as body:
            req = urllib.request.Request(
                grant["url"], data=body, method="PUT", headers={"Content-Length": str(member.size)}
            )
            with urllib.request.urlopen(req, timeout=60) as response:
                if response.status != 200:
                    raise RuntimeError("staging failed")
    for attempt in range(3):
        try:
            if request(f"{api}/uploads/{upload}/commit", "POST") != version:
                raise ValueError("commit mismatch")
            event(
                "committed",
                version=version["version_id"],
                sha256=version["sha256"],
                members=len(manifest.members),
            )
            return
        except urllib.error.HTTPError as exc:
            if exc.code != 503 or attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 2:
                raise
        time.sleep(1)
