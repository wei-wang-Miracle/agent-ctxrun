"""每次执行独占一个沙箱；所有工具（包括读取候选文件）均在隔离边界内部运行。"""

import asyncio
import os
import posixpath
import re
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

LIMIT = 10 * 1024 * 1024
DEFAULT_MAX_WORKSPACE_ARCHIVE_BYTES = 64 * 1024 * 1024


def _sanitize_input_names(inputs) -> list[tuple[str, bytes]]:
    """
    功能：规范化挂载到沙箱 `/inputs/` 目录的只读文件名并处理重名冲突。
    作用：支持传入纯字节序列（兼容旧测试）或 `(文件名, 字节)` 元组；
          防止 `..` 或 `/` 等路径穿越字符进入沙箱路径，同时保留扩展名便于模型识别文件类型。
    """
    normalized: list[tuple[str, bytes]] = []
    used_names: set[str] = set()
    for index, item in enumerate(inputs):
        if isinstance(item, tuple) and len(item) == 2:
            raw_name, payload = str(item[0]), item[1]
        else:
            raw_name, payload = f"{index}.csv", item
        base = posixpath.basename(raw_name.replace("\\", "/")).strip()
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", base)
        if not safe or safe in {".", ".."}:
            safe = f"input_{index}"
        candidate = safe
        suffix_num = 2
        while candidate in used_names:
            stem, dot, ext = safe.rpartition(".")
            candidate = f"{stem}_{suffix_num}.{ext}" if dot and stem else f"{safe}_{suffix_num}"
            suffix_num += 1
        used_names.add(candidate)
        normalized.append((candidate, payload))
    return normalized


def _trim_trailing_partial_utf8(data: bytes) -> bytes:
    """裁掉字节切片末尾被截断的不完整 UTF-8 多字节序列。"""
    if not data:
        return data
    tail_len = len(data)
    cont = 0
    while cont < 3 and cont < tail_len and 0x80 <= data[tail_len - 1 - cont] <= 0xBF:
        cont += 1
    lead_idx = tail_len - 1 - cont
    if lead_idx < 0:
        return data
    lead = data[lead_idx]
    if 0xC2 <= lead <= 0xDF:
        expected = 2
    elif 0xE0 <= lead <= 0xEF:
        expected = 3
    elif 0xF0 <= lead <= 0xF7:
        expected = 4
    else:
        return data
    if tail_len - lead_idx < expected:
        return data[:lead_idx]
    return data


async def command(*argv, data=b"", timeout=30, authorize=None, max_output_bytes=LIMIT, truncate_on_limit: bool = False):
    """以独立进程组运行基础设施命令，限制时长与合并输出大小。"""
    stopping = False

    async def start():
        """在启动协程内领取授权，随后直接启动进程。"""
        if authorize is not None:
            try:
                async with asyncio.timeout(2):
                    if not await authorize():
                        return None
            except TimeoutError:
                return None
        if stopping:
            return None
        return await asyncio.create_subprocess_exec(
            *argv, stdin=-1, stdout=-1, stderr=-2, start_new_session=True
        )

    spawn = asyncio.create_task(start())
    try:
        proc = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        stopping = True
        proc = await spawn
        if proc is not None:
            await _stop_process_group(proc)
        raise
    if proc is None:
        return None

    async def feed():
        """通过标准输入发送写入内容，避免内容参与 shell 解析。"""
        try:
            proc.stdin.write(data)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.stdin.close()

    async def collect():
        """限制实际读取字节，防止工具输出耗尽服务内存。"""
        output = bytearray()
        total_bytes = 0
        if truncate_on_limit:
            while chunk := await proc.stdout.read(65536):
                total_bytes += len(chunk)
                if len(output) < max_output_bytes:
                    remaining = max_output_bytes - len(output)
                    output.extend(chunk[:remaining])
            if total_bytes > max_output_bytes:
                trimmed = _trim_trailing_partial_utf8(bytes(output))
                notice = (
                    f"\n... [沙箱单次输出已超过 {max_output_bytes} 字节上限，"
                    f"已保留前 {len(trimmed)} 字节并丢弃其余输出（总输出约 {total_bytes} 字节）；"
                    "如需处理完整结果，请将输出重定向写入 /work/ 下的文件，再用 read/grep/bash 分段检索] ..."
                ).encode("utf-8")
                return trimmed + notice
            return bytes(output)
        while chunk := await proc.stdout.read(min(65536, max_output_bytes - len(output) + 1)):
            output.extend(chunk)
            if len(output) > max_output_bytes:
                raise ValueError("工具输出超限")
        return bytes(output)

    io_tasks = [asyncio.create_task(feed()), asyncio.create_task(collect())]
    try:
        async with asyncio.timeout(timeout):
            _, output = await asyncio.gather(*io_tasks)
            return await proc.wait(), output
    except BaseException:
        for task in io_tasks:
            task.cancel()
        await asyncio.gather(*io_tasks, return_exceptions=True)
        await _stop_process_group(proc)
        raise


async def _stop_process_group(proc: asyncio.subprocess.Process) -> None:
    # 即使组长退出，子进程也可能继续持有管道或写入工作目录。
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        await proc.communicate()
        return
    try:
        async with asyncio.timeout(0.2):
            await proc.communicate()
    except TimeoutError:
        pass
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    await proc.communicate()


class SandboxSession:
    """独占的任务隔离上下文，异常和正常退出均释放资源。"""
    def __init__(self, provider, inputs, image="python:3.12-slim", *, skill_files: dict[str, bytes] | None = None, max_workspace_archive_bytes=DEFAULT_MAX_WORKSPACE_ARCHIVE_BYTES):
        """保存已固定的输入字节、可选只读 Skill 文件映射与受信镜像配置。"""
        self.provider, self.image = provider, image
        self.named_inputs = _sanitize_input_names(inputs)
        self.inputs = [payload for _, payload in self.named_inputs]
        self.skill_files = dict(skill_files or {})
        if max_workspace_archive_bytes < 1:
            raise ValueError("工作目录快照上限必须为正数")
        self.max_workspace_archive_bytes = max_workspace_archive_bytes
        self.name = "ctxrun-" + uuid4().hex

    async def __aenter__(self):
        """建立硬隔离环境并验证只读挂载与网络边界。"""
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        source = root / "inputs"
        source.mkdir(mode=0o755)
        for filename, payload in self.named_inputs:
            path = source / filename
            path.write_bytes(payload)
            path.chmod(0o444)
        skills_dir = root / "skills"
        skills_dir.mkdir(mode=0o755)
        for rel_path, payload in self.skill_files.items():
            normalized = posixpath.normpath(rel_path.replace("\\", "/")).lstrip("/")
            if not normalized or normalized.startswith("../") or normalized == "..":
                continue
            target = skills_dir / normalized
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            target.chmod(0o444)
        try:
            if self.provider == "docker":
                rc, _ = await command(
                    "docker",
                    "run",
                    "-d",
                    "--pull=never",
                    "--name",
                    self.name,
                    "--network=none",
                    "--read-only",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--pids-limit=64",
                    "--memory=256m",
                    "--cpus=1",
                    "--user=65534:65534",
                    "--mount",
                    f"type=bind,src={source},dst=/inputs,readonly",
                    "--mount",
                    f"type=bind,src={skills_dir},dst=/skills,readonly",
                    "--tmpfs",
                    "/work:rw,nosuid,nodev,size=32m,mode=1777",
                    "-w",
                    "/work",
                    "--entrypoint",
                    "/bin/sleep",
                    self.image,
                    "infinity",
                )
                if rc:
                    raise RuntimeError("Docker 沙箱无法启动")
                self.prefix = [
                    "docker",
                    "exec",
                    "-i",
                    self.name,
                    "/usr/bin/env",
                    "-i",
                    "PATH=/usr/local/bin:/usr/bin:/bin",
                ]
            elif self.provider == "local":
                if (
                    sys.platform != "linux"
                    or not shutil.which("bwrap")
                    or os.getuid() == 0
                ):
                    raise RuntimeError("Local 需要非 root Linux 用户及 bubblewrap")
                work = root / "work"
                work.mkdir()
                self.prefix = [
                    "bwrap",
                    "--unshare-all",
                    "--die-with-parent",
                    "--new-session",
                    "--clearenv",
                    "--cap-drop",
                    "ALL",
                    "--proc",
                    "/proc",
                    "--dev",
                    "/dev",
                ]
                for folder in ("/usr", "/bin", "/lib", "/lib64"):
                    if Path(folder).exists():
                        self.prefix.extend(["--ro-bind", folder, folder])
                self.prefix.extend(
                    [
                        "--ro-bind",
                        str(source),
                        "/inputs",
                        "--ro-bind",
                        str(skills_dir),
                        "/skills",
                        "--bind",
                        str(work),
                        "/work",
                        "--chdir",
                        "/work",
                        "--setenv",
                        "PATH",
                        "/usr/local/bin:/usr/bin:/bin",
                    ]
                )
            else:
                raise ValueError("未知沙箱提供方")
            probe_first = (
                f"test -r /inputs/{self.named_inputs[0][0]}; "
                if self.named_inputs
                else ""
            )
            rc, output = await self.run(
                "/bin/bash",
                "-ec",
                f"{probe_first}test -d /inputs; ! touch /inputs/.probe || exit 1; test -w /work; test \"$(wc -l < /proc/net/route)\" -eq 1",
            )
            if rc:
                raise RuntimeError(
                    "沙箱隔离预检失败：" + output[:512].decode(errors="replace")
                )
            return self
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def run(self, *args, data=b"", authorize=None, max_output_bytes=LIMIT, truncate_on_limit: bool = False):
        """所有工具和候选读取共享相同隔离入口。"""
        return await command(
            *self.prefix, *args, data=data, authorize=authorize,
            max_output_bytes=max_output_bytes,
            truncate_on_limit=truncate_on_limit,
        )

    async def snapshot_workspace(self) -> bytes:
        code, archive = await self.run(
            "/bin/tar", "-cf", "-", "-C", "/work", ".",
            max_output_bytes=self.max_workspace_archive_bytes,
        )
        if code:
            raise RuntimeError("无法保存沙箱工作目录")
        self._validate_workspace(archive, max_bytes=self.max_workspace_archive_bytes)
        return archive

    async def restore_workspace(self, archive: bytes) -> None:
        self._validate_workspace(archive, max_bytes=self.max_workspace_archive_bytes)
        code, _ = await self.run(
            "python3", "-c",
            "import sys, tarfile\n"
            "with tarfile.open(fileobj=sys.stdin.buffer, mode='r|') as bundle:\n"
            "    bundle.extractall('/work', (item for item in bundle if item.name != '.'), filter='data')\n",
            data=archive,
        )
        if code:
            raise RuntimeError("无法恢复沙箱工作目录")

    @staticmethod
    def _validate_workspace(archive: bytes, max_bytes=LIMIT) -> None:
        import io
        import tarfile

        if len(archive) > max_bytes:
            raise ValueError("工作目录快照超限")
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
            for entry in bundle:
                parts = entry.name.split("/")
                if entry.name.startswith("/") or ".." in parts or not (entry.isfile() or entry.isdir()):
                    raise ValueError("工作目录快照包含不支持的文件类型或路径")

    async def __aexit__(self, *_):
        """先回收执行环境，再清理任务输入和工作目录。"""
        try:
            if self.provider == "docker":
                await command("docker", "rm", "-f", self.name)
        finally:
            self.temp.cleanup()
