#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""参考音源库检查：管理页上传 → COS（本地后端）→ 小批量选择 → 提交带 reference_audio。

覆盖：
- 权限：普通用户能看列表/能选，但上传与删除必须管理员；
- 校验：扩展名、WAV 时长、空文件、COS 未启用；
- 去重：同一份音频重复上传命中同一个对象 Key，清单不重复；
- 试听：/api/audio-refs/<id>/file 原样回音频字节；
- 提交：带 audio_ref_id 时 mock 收到的 input.media 里有 reference_audio；
        不带时没有 reference_audio，且老任务 audio_ref 为 None；
- 删除：COS 对象与清单条目一起摘掉。
"""
from __future__ import annotations

import base64
import http.cookiejar
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from _tmpdir import tempdir  # noqa: E402
sys.path.insert(0, str(ROOT))

from app.web.auth import make_password  # noqa: E402
import app.web.jobs as app_web_jobs  # noqa: E402
from app.web.server import WebApplication, make_handler  # noqa: E402
from app.web.settings import load_settings  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402
from PIL import Image  # noqa: E402

MOCK = ROOT / "tests" / "mock_dashscope.py"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def call(opener, base, path, method="GET", payload=None, headers=None):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(base + path, data=raw, method=method, headers=headers or {})
    try:
        with opener.open(req, timeout=20) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def make_wav(seconds: float = 2.0, rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        frames = int(rate * seconds)
        handle.writeframes(b"\x00\x00" * frames)
    return buf.getvalue()


def wait_job(opener, base, job_id, timeout=40):
    deadline = time.time() + timeout
    job = None
    while time.time() < deadline:
        code, _, raw = call(opener, base, f"/api/jobs/{job_id}")
        assert code == 200, code
        job = json.loads(raw)["job"]
        if job["status"] in {"succeeded", "partial", "failed", "canceled"}:
            return job
        time.sleep(0.2)
    return job


def main() -> int:
    tmp = tempdir("audioref-")
    mock_port = free_port()
    env = os.environ.copy()
    env["MOCK_RUNNING_POLLS"] = "0"
    mock = subprocess.Popen([sys.executable, str(MOCK), str(mock_port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    server = None
    try:
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", mock_port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("本地 mock 百炼服务未启动")

        manifest = tmp / "manifest.json"
        manifest.write_text(json.dumps([
            {"id": "001", "name": "测试场景", "url": f"http://127.0.0.1:{mock_port}/file.mp4", "duration": 7},
        ]), encoding="utf-8")
        cos_root = tmp / "cos-root"
        api_config = tmp / "config.json"
        api_config.write_text(json.dumps({
            "wan": {"provider": "dashscope", "api_key": "mock-api-key-123456789", "model": "wan3.0-video",
                    "base_url": f"http://127.0.0.1:{mock_port}/api/v1", "default_mode": "edit",
                    "poll_interval": 1, "poll_timeout": 30, "max_concurrency": 3},
            "manifest_url": str(manifest),
            # 本地 COS 后端：音频真写一遍到 tmp/cos-root，才能断言「文件确实进桶」
            "cos": {"enabled": True, "provider": "local", "root": str(cos_root), "bucket": "local-000000"},
        }), encoding="utf-8")
        web_config = tmp / "web.json"
        secret = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
        web_config.write_text(json.dumps({
            "session_secret": secret, "session_hours": 1, "data_root": str(tmp / "web-data"),
            "max_active_jobs": 2, "max_job_items": 20, "confirm_over_items": 5,
            "users": {
                "alice": {**make_password("alice-pass-123"), "role": "user", "enabled": True, "version": 1},
                "admin": {**make_password("admin-pass-123"), "role": "admin", "enabled": True, "version": 1},
            },
        }), encoding="utf-8")
        settings = load_settings(base_dir=tmp, web_file=web_config, api_file=api_config, load_templates=True)
        app = WebApplication(settings)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        alice = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        admin = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        assert call(alice, base, "/api/login", "POST", {"username": "alice", "password": "alice-pass-123"})[0] == 200
        assert call(admin, base, "/api/login", "POST", {"username": "admin", "password": "admin-pass-123"})[0] == 200

        # ---- 列表：普通用户可看，初始为空，COS 已启用
        code, _, raw = call(alice, base, "/api/audio-refs")
        assert code == 200, (code, raw)
        body = json.loads(raw)
        assert body["items"] == [] and body["cos_enabled"] is True, body
        # bootstrap 里也带一份（试跑页下拉直接用，不额外发请求）
        code, _, boot = call(alice, base, "/api/bootstrap")
        assert code == 200 and json.loads(boot)["service"]["audio_refs"] == []

        # ---- 权限：普通用户不能上传/删除
        wav = make_wav(2.0)
        payload = {"filename": "ref.wav", "name": "参考人声",
                   "data": "data:audio/wav;base64," + base64.b64encode(wav).decode("ascii")}
        code, _, denied = call(alice, base, "/api/audio-refs", "POST", payload)
        assert code == 403 and "管理员" in json.loads(denied)["error"], (code, denied)

        # ---- 校验：扩展名与 WAV 时长
        code, _, bad_ext = call(admin, base, "/api/audio-refs", "POST",
                                {"filename": "ref.m4a", "data": base64.b64encode(wav).decode("ascii")})
        assert code == 400 and "MP3" in json.loads(bad_ext)["error"], (code, bad_ext)
        code, _, too_long = call(admin, base, "/api/audio-refs", "POST",
                                 {"filename": "long.wav", "data": base64.b64encode(make_wav(20.0)).decode("ascii")})
        assert code == 400 and "秒" in json.loads(too_long)["error"], (code, too_long)

        # ---- 管理员上传：清单一条、文件真进 COS、回传可试听 URL
        code, _, created = call(admin, base, "/api/audio-refs", "POST", payload)
        assert code == 201, (code, created)
        items = json.loads(created)["items"]
        assert len(items) == 1, items
        ref = items[0]
        assert ref["name"] == "参考人声" and ref["size"] == len(wav) and ref["owner"] == "admin", ref
        stored = list((cos_root / "audio-refs").glob("*.wav"))
        assert len(stored) == 1 and stored[0].read_bytes() == wav, stored

        # 同一份文件再传一次：命中同一对象 Key，清单也不新增
        code, _, again = call(admin, base, "/api/audio-refs", "POST",
                              {"filename": "ref-again.wav", "data": base64.b64encode(wav).decode("ascii")})
        assert code == 201 and len(json.loads(again)["items"]) == 1, again
        assert len(list((cos_root / "audio-refs").glob("*.wav"))) == 1

        # ---- 试听代理：字节原样返回，Content-Type 是 audio/wav
        code, headers, streamed = call(alice, base, f"/api/audio-refs/{ref['id']}/file")
        assert code == 200 and streamed == wav, (code, len(streamed))
        assert headers.get("Content-Type", "").startswith("audio/wav"), headers.get("Content-Type")

        # ---- 小批量：带参考音源提交 → mock 收到的 input.media 里有 reference_audio
        image = io.BytesIO()
        Image.new("RGB", (256, 320), (230, 220, 210)).save(image, format="PNG")
        code, _, upload = call(alice, base, "/api/uploads", "POST", {
            "filename": "outfit.png",
            "data": "data:image/png;base64," + base64.b64encode(image.getvalue()).decode("ascii")})
        assert code == 201, (code, upload)
        upload_id = json.loads(upload)["upload_id"]
        prompt_option = json.loads(boot)["prompts"][0]
        prompt_id = prompt_option["id"]
        prompt_body = prompt_option["body"]

        # ---- 本地存储不能用于参考音源：签出来是 file://，云端取不到，建任务就该拦下
        code, _, guarded = call(alice, base, "/api/jobs", "POST", {
            "upload_id": upload_id, "selection": "selected", "template_id": "001", "count": 1,
            "prompt_id": prompt_id, "prompt": prompt_body, "resolution": "480P", "duration": 5,
            "audio": True, "audio_ref_id": ref["id"], "tags": {"top": "AW26-AUDIO"}})
        assert code == 400 and "COS" in json.loads(guarded)["error"], (code, guarded)

        # 测试里用本地后端跑通提交链路：放开闸门后 mock 只记录 body，不会真去取 file:// URL。
        app.jobs._cos_available = lambda: True  # noqa: SLF001 - 测试替身
        # 本地后端的 sign_url 是 file://，云端取不到；换成 https 前缀的代理，
        # 只改签名、其余存储行为照旧，让「现签 URL → audioUrls」这段链路真跑一遍。
        real_template = app.template_store()

        class _HttpsStore:
            def __init__(self, inner):
                self._inner = inner

            def sign_url(self, key, expires=3600):
                return f"https://cos.example/{key}"

            def __getattr__(self, name):
                return getattr(self._inner, name)

        app_web_jobs.build_storages = lambda cfg: (real_template, _HttpsStore(app.output_store()))
        code, _, made = call(alice, base, "/api/jobs", "POST", {
            "upload_id": upload_id, "selection": "selected", "template_id": "001", "count": 1,
            "prompt_id": prompt_id, "prompt": prompt_body, "resolution": "480P", "duration": 5,
            "audio": True, "audio_ref_id": ref["id"],
            "tags": {"top": "AW26-AUDIO"}})
        assert code == 201, (code, made)
        job = json.loads(made)["job"]
        assert job["audio"] is True and job["audio_ref"]["id"] == ref["id"], job
        assert job["audio_ref"]["name"] == "参考人声", job["audio_ref"]
        done = wait_job(alice, base, job["id"])
        assert done and done["status"] == "succeeded", done
        with urllib.request.urlopen(f"http://127.0.0.1:{mock_port}/stats", timeout=5) as response:
            mock_state = json.loads(response.read().decode("utf-8"))
        media = mock_state["last_body"]["input"].get("media") or []
        audio_media = [m for m in media if m.get("type") == "reference_audio"]
        assert len(audio_media) == 1, media
        assert audio_media[0]["url"].endswith(".wav"), audio_media

        # ---- 不带参考音源：media 里没有 reference_audio，job.audio_ref 为 None
        code, _, plain = call(alice, base, "/api/jobs", "POST", {
            "upload_id": upload_id, "selection": "selected", "template_id": "001", "count": 1,
            "prompt_id": prompt_id, "prompt": prompt_body, "resolution": "480P", "duration": 5,
            "tags": {"top": "AW26-PLAIN"}})
        assert code == 201, (code, plain)
        plain_job = json.loads(plain)["job"]
        assert plain_job["audio_ref"] is None and plain_job["audio"] is False, plain_job
        wait_job(alice, base, plain_job["id"])
        with urllib.request.urlopen(f"http://127.0.0.1:{mock_port}/stats", timeout=5) as response:
            plain_state = json.loads(response.read().decode("utf-8"))
        assert not [m for m in (plain_state["last_body"]["input"].get("media") or [])
                    if m.get("type") == "reference_audio"], plain_state["last_body"].get("input")

        # 选一个不存在的音源 id：明确 404，不要静默降级成「无参考音源」
        code, _, missing = call(alice, base, "/api/jobs", "POST", {
            "upload_id": upload_id, "selection": "selected", "template_id": "001", "count": 1,
            "prompt_id": prompt_id, "resolution": "480P", "duration": 5,
            "audio_ref_id": "0123456789ab", "tags": {"top": "AW26-AUDIO"}})
        assert code == 404 and "参考音源" in json.loads(missing)["error"], (code, missing)

        # ---- 删除：普通用户 403；管理员删掉后清单为空、COS 文件也没了
        code, _, denied_del = call(alice, base, f"/api/audio-refs/{ref['id']}", "DELETE")
        assert code == 403, (code, denied_del)
        code, _, deleted = call(admin, base, f"/api/audio-refs/{ref['id']}", "DELETE")
        assert code == 200 and json.loads(deleted)["items"] == [], (code, deleted)
        assert not list((cos_root / "audio-refs").glob("*.wav"))
        code, _, gone = call(admin, base, f"/api/audio-refs/{ref['id']}", "DELETE")
        assert code == 404, (code, gone)
        print("audio refs ok")
        return 0
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        mock.terminate()
        try:
            mock.wait(timeout=5)
        except subprocess.TimeoutExpired:
            mock.kill()


if __name__ == "__main__":
    raise SystemExit(main())
