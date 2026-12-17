import unittest

from higgsfield_gateway.models import Generation


class KlingPreviewTest(unittest.TestCase):
    def test_cost_and_create_share_model_frames_and_draft(self):
        frame = dict(content_base64="YQ==", sha256="a" * 64, format="png")
        for resolution in ("1080p", "480p"):
            for count, mode in enumerate(("text_to_video", "image_to_video", "first_last_frame_to_video")):
                with self.subTest(resolution=resolution, mode=mode):
                    request = Generation(model="kling_4_5_preview", prompt="turn", duration_seconds=45,
                                         mode=mode, resolution=resolution, aspect_ratio="9:16",
                                         source=frame if count else None, end_source=frame if count == 2 else None)
                    paths = dict(source_path="a.png" if count else None, end_source_path="b.png" if count == 2 else None)
                    expected = ["kling_4_5_preview", "--prompt", "turn", "--duration", "45",
                                "--resolution", resolution, "--aspect_ratio", "9:16"]
                    if resolution == "480p":
                        expected.extend(["--draft", "true"])
                    if count:
                        expected.extend(["--start-image", "a.png"])
                    if count == 2:
                        expected.extend(["--end-image", "b.png"])
                    for operation in ("cost", "create"):
                        self.assertEqual(request.arguments(operation, **paths), ["generate", operation, *expected])

    def test_rejects_invalid_kling_requests(self):
        valid = dict(model="kling_4_5_preview", prompt="turn", duration_seconds=3, resolution="1080p")
        Generation(**valid)
        for change in (dict(duration_seconds=2), dict(duration_seconds=46), dict(resolution="720p"),
                       dict(mode="image_to_video"), dict(mode="first_last_frame_to_video"),
                       dict(aspect_ratio="auto"), dict(mode="reference_to_video", references=[dict(
                           project_id="0"*8+"-0000-0000-0000-"+"0"*12, sha256="a"*64,
                           size=1, kind="video", format="mp4")])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Generation(**{**valid, **change})
