import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from google_flow_gateway import video_edit as edit
from google_flow_gateway.gflow_client import GFlow
from google_flow_gateway.policy import Error


class EditBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_settings_and_pre_submit_quote(self):
        for cap, quotes, expected in (
            (24, [24, 24], "ok"),
            (24, [25], "credit_cap_exceeded"),
            (24, [None], "quote_unavailable"),
            (0, [1], "credit_cap_exceeded"),
            (24, [24, 25], "credit_cap_exceeded"),
            (None, [], "ok"),
            (24, [24, 24], "submission_unknown"),
        ):
            with self.subTest(cap=cap, quotes=quotes), ExitStack() as stack:
                def mock(obj, name, **kwargs):
                    return stack.enter_context(patch.object(obj, name, **kwargs))

                mock(edit, "get_settings")
                mock(edit, "resolve_profile")
                client = mock(edit, "FlowApiClient", autospec=True)
                client.return_value.__aenter__.return_value._page = MagicMock()
                mock(edit, "_ensure_project_id")
                upload = mock(edit, "_upload_video", return_value=("source", "stem"))
                mock(edit, "_attach_video_chip")
                composer = edit.MigratedComposer
                for name in ("ensure_editor", "_open_pane", "_close_pane", "_select_model",
                             "send_prompt", "_mention_by_name", "download"):
                    mock(composer, name, new_callable=AsyncMock)
                select = mock(composer, "_select")
                duration = mock(composer, "_apply_duration_setting")
                mock(composer, "_upload_via_toolbar", return_value=("image", "reference"))
                submit = mock(composer, "submit_and_observe")
                submit.return_value.is_done = True
                submit.return_value.media_id = "output"
                read = stack.enter_context(patch(
                    "gflow_cli.api.transports._mc_settings_pane.read_credit_label", side_effect=quotes
                ))
                submit.return_value.credits_used = 17 if cap else None
                if cap is None:
                    composer.download.side_effect = TimeoutError("private URL")
                started = Mock()
                if expected == "submission_unknown":
                    async def timeout(page, **kwargs):
                        kwargs["on_started"]("observed")
                        raise TimeoutError("sensitive")
                    submit.side_effect = timeout
                result = await GFlow(None).generate_video_edit(
                    on_started=started,
                    prompt="swap", video_path="silent.mp4", reference_images=["ref.png"],
                    aspect="9:16", duration=8, output_dir=Path.cwd(), max_credits=cap,
                )
                self.assertEqual(result.get("error", {}).get("code", result["status"]), expected, result)
                self.assertEqual(read.await_count, len(quotes))
                self.assertEqual(duration.await_args.args[2].duration, 8)
                self.assertIn("crop_9_16", [c.kwargs.get("lig") for c in select.await_args_list])
                if expected == "submission_unknown":
                    started.assert_called_once_with("observed")
                    submit.assert_awaited_once()
                    self.assertEqual(result["error"]["diagnostic"]["stage"], "wait_terminal")
                    self.assertIsNone(result["error"]["accepted"])
                    self.assertNotIn("sensitive", str(result))
                elif expected == "ok":
                    if cap is None:
                        self.assertEqual((result["flow_media_id"], result["files"]), ("output", []))
                    self.assertEqual(result["credits_used"], 17 if cap else None)
                    self.assertEqual(submit.await_args.kwargs["adopt_ids"], ("image",))
                else:
                    submit.assert_not_awaited()
                    if len(quotes) == 1:
                        upload.assert_not_awaited()

    def test_missing_budget_requires_known_price(self):
        payload = {"model": "omni-1.2-flash", "budget_limit": None}
        self.assertEqual(GFlow(None, {payload["model"]: 24}).quote(payload), 24)
        with self.assertRaises(Error) as ctx:
            GFlow(None).quote(payload)
        self.assertEqual(ctx.exception.code, "cost_unknown")
