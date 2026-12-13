"""Guard against losing the asynchronous image response after a CLI update."""
import json
import unittest
from types import SimpleNamespace
from uuid import uuid4

from gflow_cli.api.transports._mc_submit_observe import status_reply_images


class ImageReceiptTests(unittest.TestCase):
    def test_running_then_completed_image(self):
        request = SimpleNamespace(prompt="River", aspect=SimpleNamespace(value="16:9"))
        ids = [str(uuid4()) for _ in range(3)]

        def read(payload):
            frame = [["wrb.fr", "iFxMud", json.dumps(payload)]]
            return status_reply_images(")]}'\n\n" + json.dumps(frame) + "\n", request)

        self.assertEqual(read([ids]), [])
        images = read([ids, "https://lh3.googleusercontent.com/asb/fixture", [1280, 720]])
        self.assertEqual([image.media_name for image in images], [ids[-1]])
        self.assertEqual(images[0].dimensions, (1280, 720))
