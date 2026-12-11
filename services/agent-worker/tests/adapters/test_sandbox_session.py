import asyncio
import io
import tarfile

import pytest

from adapters.sandbox.session import LIMIT, SandboxSession, command


def test_default_sandbox_output_limit_matches_10mib():
    assert LIMIT == 10 * 1024 * 1024


def test_command_enforces_custom_output_limit_while_reading():
    async def run():
        with pytest.raises(ValueError, match="工具输出超限"):
            await command(
                "python3",
                "-c",
                "import sys, time; sys.stdout.buffer.write(b'x' * 65536); sys.stdout.flush(); time.sleep(30)",
                max_output_bytes=32,
            )

    asyncio.run(run())


def test_command_truncates_output_gracefully_when_truncate_on_limit_enabled():
    async def run():
        rc, out = await command(
            "python3",
            "-c",
            "import sys; sys.stdout.buffer.write('中文测试'.encode('utf-8') * 10); sys.stdout.flush()",
            max_output_bytes=10,
            truncate_on_limit=True,
        )
        assert rc == 0
        text = out.decode("utf-8")
        assert text.startswith("中文测")
        assert "\ufffd" not in text
        assert "沙箱单次输出已超过 10 字节上限" in text
        assert "120 字节" in text

    asyncio.run(run())


def test_snapshot_workspace_uses_configured_archive_limit(monkeypatch):
    session = SandboxSession("local", [], max_workspace_archive_bytes=4 * 1024 * 1024)
    observed = {}

    archive = _tar_with_file(2 * 1024 * 1024 + 1)

    async def fake_run(*args, **kwargs):
        observed["args"] = args
        observed["kwargs"] = kwargs
        return 0, archive

    monkeypatch.setattr(session, "run", fake_run)

    async def run():
        assert await session.snapshot_workspace() == archive

    asyncio.run(run())
    assert observed["kwargs"]["max_output_bytes"] == 4 * 1024 * 1024


def test_restore_workspace_accepts_archive_above_default_limit(monkeypatch):
    archive = _tar_with_file(2 * 1024 * 1024 + 1)
    session = SandboxSession("local", [], max_workspace_archive_bytes=4 * 1024 * 1024)
    restored = {}

    async def fake_run(*args, **kwargs):
        restored["args"] = args
        return 0, b""

    monkeypatch.setattr(session, "run", fake_run)

    asyncio.run(session.restore_workspace(archive))
    assert restored["args"][0] == "python3"


def test_workspace_validation_uses_configured_archive_limit():
    with pytest.raises(ValueError, match="工作目录快照超限"):
        SandboxSession._validate_workspace(b"x" * 9, max_bytes=8)


def _tar_with_file(size):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        payload = b"x" * size
        entry = tarfile.TarInfo("result.bin")
        entry.size = len(payload)
        bundle.addfile(entry, io.BytesIO(payload))
    return buffer.getvalue()


def _empty_tar():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w"):
        pass
    return buffer.getvalue()
