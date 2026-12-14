"""Playwright driver for Flow Omni 1.2 Flash video-to-video edit (source video + reference images)."""
from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
from pathlib import Path

from gflow_cli.api.client import FlowApiClient
from gflow_cli.api.submit_policy import BrowserVisibility
from gflow_cli.api.transports._mc_common import (
    ABORTED_BEFORE_SEND,
    ASPECT_LIGATURE,
    MIGRATED_ROOT_URL,
    NEW_PROJECT_BUTTON,
    PICKER_OPTION,
    SUBMIT_RPCS,
    TOOLBAR_ADD,
    UPLOAD_MENU_ITEM,
    _unique_display_name,
)
from gflow_cli.api.transports.migrated_composer import MigratedComposer, _refresh_credit_quote
from gflow_cli.api.video import Mode, VideoModel
from gflow_cli.config import get_settings
from gflow_cli.errors import CreditCapExceededError, GFlowError, MediaUploadRejectedError, ProfileLockedError, WireFormatError
from gflow_cli.profile_store import resolve_profile

VIDEO_EDIT_SUBMIT_RPCS = ("jIps6", *SUBMIT_RPCS)


def _video_edit_request_check(vid_id: str, img_ids: tuple[str, ...]):
    expected = (vid_id, *img_ids)

    def check(rpcid: str, body: str) -> GFlowError | None:
        if rpcid not in VIDEO_EDIT_SUBMIT_RPCS:
            return None
        if not body:
            return WireFormatError(
                detail=f"migrated host: the {rpcid} submit body could not be read",
                route=f"batchexecute:{rpcid}",
            )
        if "macaron_cookie_edit" not in body and "_r2v_" not in body:
            return WireFormatError(
                detail=f"migrated host: the {rpcid} submit body is missing the video edit model key",
                route=f"batchexecute:{rpcid}",
            )
        missing = [m for m in expected if m not in body]
        if missing:
            return WireFormatError(
                detail=(
                    f"migrated host: the {rpcid} submit body is missing {len(missing)} of "
                    f"{len(expected)} edit asset(s) ({', '.join(missing[:4])})"
                ),
                route=f"batchexecute:{rpcid}",
            )
        return None

    return check


def classify_video_edit_exception(exc: BaseException, *, entered_submit: bool, stage: str = "prepare") -> dict:
    detail = str(exc)
    charged = getattr(exc, "charged", None)
    hint = getattr(exc, "remediation_hint", None) or ""
    pre_send = (
        not entered_submit
        or charged == "no"
        or ABORTED_BEFORE_SEND in hint
        or "stayed disabled" in detail
        or "is missing after the prompt was typed" in detail
        or "submit button could not be found" in detail
    )
    # A download or poll may itself be free even when generation was billed.
    if stage in ("wait_terminal", "download"):
        pre_send = False
    diagnostic = {"stage": stage, "type": type(exc).__name__}
    if pre_send:
        if isinstance(exc, CreditCapExceededError):
            code = "quote_unavailable" if exc.quoted is None else "credit_cap_exceeded"
        elif isinstance(exc, ProfileLockedError):
            code = "profile_locked"
        elif isinstance(exc, MediaUploadRejectedError) or "upload-terms" in detail.lower():
            code = "media_upload_rejected"
        elif "PUBLIC_ERROR_UNUSUAL_ACTIVITY" in detail:
            code = "unusual_activity"
        elif not isinstance(exc, GFlowError):
            code = "edit_adapter_error"
        else:
            code = "rejected"
        return {
            "status": "failed",
            "error": {
                "code": code,
                "diagnostic": diagnostic,
                "charged": "no",
                "accepted": False,
            },
        }
    return {
        "status": "failed",
        "error": {
            "code": "submission_unknown",
            "diagnostic": diagnostic,
            "charged": "maybe",
            "accepted": None,
        },
    }


async def _ensure_project_id(page) -> str:
    await page.goto(MIGRATED_ROOT_URL, wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(3000)
    link = page.locator('a[href*="/project/"]').first
    if await link.count():
        await link.click()
    else:
        await page.locator(NEW_PROJECT_BUTTON).first.click()
    await page.wait_for_url("**/project/**", timeout=20000)
    return page.url.split("/project/")[1].split("?")[0].split("/")[0]


def _strip_audio_for_flow_upload(video_path: Path) -> bytes:
    """Strip any audio stream before uploading a source video for macaron_cookie_edit.

    Google Flow's video edit rejects source clips carrying a speech/audio track with
    status=4 PUBLIC_ERROR_SPEECH_EDIT / SPEECH_EDIT_BLOCKED. Copying the video stream
    with ``-an`` preserves every video frame byte-for-byte while avoiding the speech block.
    """
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "silent.mp4"
        res = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video_path), "-c:v", "copy", "-an", str(out)],
            capture_output=True,
            check=False,
        )
        if res.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            return out.read_bytes()
    return video_path.read_bytes()


async def _upload_video(page, video_path: Path) -> tuple[str, str]:
    display_name = _unique_display_name(video_path)
    stem = Path(display_name).stem
    loop = asyncio.get_running_loop()
    vid_id_fut: asyncio.Future[str] = loop.create_future()

    async def on_resp(response):
        if "/flow/upload/video/" not in response.url or response.status != 200 or vid_id_fut.done():
            return
        try:
            text = await response.text()
            if text.strip().startswith("{"):
                data = json.loads(text)
                mid = data.get("mediaId")
                if isinstance(mid, str) and mid:
                    vid_id_fut.set_result(mid)
        except Exception:
            pass

    page.on("response", on_resp)
    try:
        await page.locator(TOOLBAR_ADD).first.click(timeout=5000)
        async with page.expect_file_chooser(timeout=8000) as fc_info:
            await page.locator(UPLOAD_MENU_ITEM).first.click(timeout=5000)
        chooser = await fc_info.value
        raw = await asyncio.to_thread(_strip_audio_for_flow_upload, video_path)
        await chooser.set_files({"name": display_name, "mimeType": "video/mp4", "buffer": raw})
        await page.wait_for_timeout(1500)
        # Accept one-time video rights dialog if Flow displays it on a fresh profile.
        dlg = page.locator('[role="dialog"]')
        if await dlg.count():
            for label in ("我同意，不再显示", "I agree, don't show again", "我同意", "I agree"):
                btn = dlg.get_by_role("button", name=label)
                if await btn.count():
                    await btn.first.click(timeout=4000)
                    break
        media_id = await asyncio.wait_for(vid_id_fut, timeout=120.0)
        return media_id, stem
    finally:
        page.remove_listener("response", on_resp)


async def _attach_video_chip(page, composer: MigratedComposer, query_stem: str) -> None:
    for _ in range(24):
        await composer.clear_composer(page)
        await page.keyboard.type("@" + query_stem, delay=40)
        await page.wait_for_timeout(2000)
        opts = await page.locator(PICKER_OPTION).all_inner_texts()
        if opts and "正在上传" not in opts[0] and "Uploading" not in opts[0]:
            await page.keyboard.press("Enter")
            await page.wait_for_timeout(1500)
            box_text = await page.locator("flow-prompt-box").first.inner_text()
            if "videocam" in box_text:
                return
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(2500)
    raise RuntimeError("video_reference_attach_timeout")


async def generate_video_edit(
    *,
    prompt: str,
    video_path: Path,
    reference_images: list[Path],
    aspect: str,
    duration: int | None,
    output_dir: Path,
    max_credits: int | None = None,
    on_started=None,
) -> dict:
    settings = get_settings()
    profile_dir = settings.profile_subdir(resolve_profile(None))
    aspect_keys = list(ASPECT_LIGATURE)
    selected_aspect = aspect_keys[1] if aspect == "9:16" and len(aspect_keys) > 1 else aspect_keys[0]

    class _EditReq:
        mode = Mode.R2V
        model = VideoModel.OMNI_1_2_FLASH
        count = 1
        resolution = None
        start_image = None
        end_image = None
        reference_images = ()
        reference_entities = ()

    req = _EditReq()
    req.aspect = selected_aspect
    req.duration = duration
    req.max_credits = max_credits

    stage = "project"
    entered_submit = False
    try:
        async with FlowApiClient(profile_dir=profile_dir, visibility=BrowserVisibility.HEADLESS) as client:
            page = client._page
            proj_id = await _ensure_project_id(page)
            composer = MigratedComposer()
            await composer.ensure_editor(page, proj_id)
            stage = "settings"
            quoted = await composer.apply_video_settings(page, req)

            stage = "video_upload"
            vid_id, vid_stem = await _upload_video(page, video_path)
            img_ids: list[str] = []
            img_names: list[str] = []
            stage = "image_upload"
            for img_path in reference_images:
                iid, iname = await composer._upload_via_toolbar(page, proj_id, img_path)
                img_ids.append(iid)
                img_names.append(iname)

            stage = "attach"
            await _attach_video_chip(page, composer, vid_stem)
            for idx, iname in enumerate(img_names, start=1):
                await composer._mention_by_name(page, iname, expect_chips=idx)
            await composer.send_prompt(page, prompt, append=True)

            stage = "quote_check"
            await _refresh_credit_quote(page, max_credits, quoted)
            stage = "submit"
            entered_submit = True

            def note_started(started):
                nonlocal stage
                stage = "wait_terminal"
                if on_started is not None:
                    on_started(started)

            record = await composer.submit_and_observe(
                page,
                poll_timeout_s=480.0,
                on_started=note_started,
                project_id=proj_id,
                submit_rpcs=VIDEO_EDIT_SUBMIT_RPCS,
                # The uploaded source has its own workflow. Only the new
                # reference images can identify an edit after a lost reply.
                adopt_ids=tuple(img_ids),
                request_check=_video_edit_request_check(vid_id, tuple(img_ids)),
            )
            if not record.is_done:
                return {
                    "status": "failed",
                    "error": {
                        "code": "generation_failed",
                        "diagnostic": {"stage": "wait_terminal", "type": "GenerationFailed"},
                        "charged": "maybe",
                        "accepted": None,
                    },
                }

            stage = "download"

            async def _save(media_id: str, data: bytes) -> Path:
                dest = output_dir / f"{media_id}.mp4"
                await asyncio.to_thread(dest.write_bytes, data)
                return dest

            try:
                output_dir.mkdir(parents=True, exist_ok=True)
                saved = await composer.download(page, record, _save)
            except Exception:
                # The generation is already complete. Let the gateway collect by media ID.
                saved = None
            actual = getattr(record, "credits_used", None)
            return {
                "credits_used": actual if type(actual) is int and 0 <= actual <= 2**31 - 1 else None,
                "status": "ok",
                "project_id": proj_id,
                "flow_media_id": record.media_id,
                "files": [str(saved)] if saved else [],
            }
    except Exception as exc:
        return classify_video_edit_exception(exc, entered_submit=entered_submit, stage=stage)
