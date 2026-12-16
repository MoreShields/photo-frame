import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import unittest

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

logging.disable(logging.CRITICAL)

FIXTURE_CATALOG = os.path.join(APP_DIR, "fixtures", "catalog.json")
PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c4944415408d763f8cfc000000301010018dd8db00000000049454e44ae426082")


def photo(pid, taken, w=600, h=900, city=None, country=None, state=None, file=None):
    return {"id": pid, "file": file or "img/%s.png" % pid, "width": w, "height": h,
            "takenAt": taken, "city": city, "country": country, "state": state}


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="photoframe-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write_catalog(self, albums, photos, missing=()):
        """Write a catalog plus 1px images (except ids in `missing`)."""
        root = os.path.join(self.tmp, "catalog")
        os.makedirs(os.path.join(root, "img"), exist_ok=True)
        for p in photos:
            if p["id"] not in missing:
                with open(os.path.join(root, p["file"]), "wb") as fh:
                    fh.write(PNG_1PX)
        path = os.path.join(root, "catalog.json")
        with open(path, "w") as fh:
            json.dump({"albums": albums, "photos": photos}, fh)
        return path

    def state_dir(self, name="state"):
        return os.path.join(self.tmp, name)


def start_server(test, app):
    from server import FrameServer
    server = FrameServer(("127.0.0.1", 0), app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def stop():
        server.shutdown()
        server.server_close()
    test.addCleanup(stop)
    return server.server_address[1]
