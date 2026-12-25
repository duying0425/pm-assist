"""改动项目文件的最后一步：往 NAS 上写。只有 file_changes.py 调用。

读和写走两个挂载：所有读取（workspace.py）只用原路径上的只读挂载；这里只用 WRITE_ROOT 下的可写挂载，
部署时给哪个项目目录单独挂上，哪个项目才写得了。没挂、挂成只读、或挂的不是同一个目录，一律拒绝。

写入的保证：
* 从可写根目录起逐级打开目录（O_NOFOLLOW），中途换成链接也走不出去；
* 新内容先完整写进同目录的临时文件并落盘，再一次性换上，读的人看不到写了一半的文件；
* 换上之前再核对一次原文件的版本，新建不覆盖已有文件；
* 删除是移到项目目录下的 RECYCLE（隐藏目录，机器人查不到、吸收也不读），从不真删。
核对版本到换上之间仍有极短的间隙：NAS 上别的程序恰好在这一瞬间保存时会被盖掉，改前内容在改动记录里有备份。
"""
from __future__ import annotations

import os
import stat
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath

import workspace
from workspace import WorkspaceError

WRITE_ROOT = Path("/workspace-write")       # 可写挂载：/workspace-write/<NAS 原路径>
RECYCLE = ".pm-assist-recycle"
_TEMP = ".pm-assist-{tag}.tmp"


def _refuse(reason):
    return WorkspaceError(f"这个项目的目录没有开放写入：{reason}。", code="not_writable",
                          hint="需要管理员在部署里给这个项目目录加可写挂载；只读功能不受影响。")


def writable_root(directory) -> Path:
    """项目目录在可写挂载里的位置。"""
    if os.name != "posix" or os.open not in os.supports_dir_fd:
        raise _refuse("写入只在 Linux 服务器上可用")
    if not directory:
        raise _refuse("项目还没有绑定目录")
    root, source = WRITE_ROOT / directory.lstrip("/"), workspace.NAS_FILESYSTEM / directory.lstrip("/")
    options = None
    try:
        for mount, found in workspace.mounts():
            if Path(mount).is_relative_to(WRITE_ROOT) and root.is_relative_to(mount):
                options = found                                  # 后挂的盖住先挂的
        if options is None:
            raise _refuse("没有可写挂载")
        if "rw" not in options:
            raise _refuse("挂载是只读的")
        if not os.path.samestat(os.stat(root), os.stat(source)):
            raise _refuse("可写挂载和读取的不是同一个目录")
        if not os.access(root, os.W_OK | os.X_OK):
            raise _refuse("服务账号没有写权限")
    except OSError as exc:
        raise _refuse("可写挂载无法访问") from exc
    return root


@contextmanager
def _parent(root, relative, *, create=False):
    """`relative` 的上级目录的描述符和文件名；create 时补建缺的目录。"""
    *folders, name = PurePosixPath(relative).parts
    fd = workspace.open_directory(root)
    try:
        for folder in folders:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(folder, dir_fd=fd)
            below = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = below
        yield fd, name
    finally:
        os.close(fd)


@contextmanager
def _readable(message):
    """系统错误换成说得清的原因；拒绝（WorkspaceError）原样抛。"""
    try:
        yield
    except FileExistsError as exc:
        raise conflict("同名文件已经存在") from exc
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise WorkspaceError(f"{message}：文件或目录不存在。", code="not_found") from exc
    except PermissionError as exc:
        raise WorkspaceError(f"{message}：服务账号没有写权限。", code="no_permission") from exc
    except OSError as exc:
        raise WorkspaceError(f"{message}：{exc.strerror or type(exc).__name__}。", code="unavailable") from exc


def conflict(reason):
    return WorkspaceError(f"{reason}，没有写入。", code="conflict", hint="重新读取文件，基于最新内容再改。")


def stat_version(info) -> str:
    """不读内容的版本（删除任意大小、任意格式的文件时用）。"""
    return f"{info.st_ino:x}-{info.st_size:x}-{info.st_mtime_ns:x}"


def _regular(name, fd):
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise WorkspaceError("只能改动普通文件，目录和链接不行。", code="not_a_file")
    return info


def _content_version(name, fd):
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        return workspace.content_version(workspace.read_descriptor(handle))
    finally:
        os.close(handle)


def _keep_attributes(name, fd, target):
    """换上的新文件沿用原文件的权限和扩展属性（群晖的 ACL 也在里面，能带多少带多少）。"""
    source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        with suppress(OSError):
            os.fchmod(target, stat.S_IMODE(os.fstat(source).st_mode) & 0o777)
        with suppress(OSError):
            for key in os.listxattr(source):
                with suppress(OSError):
                    os.setxattr(target, key, os.getxattr(source, key))
    finally:
        os.close(source)


def put(root, relative, data, *, base, tag):
    """写入整份内容。base 是原文件的 content_version；空串表示新建，已有同名文件就拒绝。"""
    temp = _TEMP.format(tag=tag)
    with _readable("写入失败"), _parent(root, relative, create=not base) as (fd, name):
        if base:
            _regular(name, fd)
        handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=fd)
        try:
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(handle, view):]
                if base:
                    _keep_attributes(name, fd, handle)
                os.fsync(handle)
            finally:
                os.close(handle)
            if base:
                if _content_version(name, fd) != base:
                    raise conflict("文件在这期间被改过")
                os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
            else:
                os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=fd)
        os.fsync(fd)


def move(root, source, target, *, base):
    """把一个文件移到同一项目目录下的另一处；base 是原文件的 stat_version，目标已存在就拒绝。"""
    with _readable("移动失败"), _parent(root, source) as (from_fd, name):
        info = _regular(name, from_fd)
        if base and stat_version(info) != base:
            raise conflict("文件在这期间被改过")
        with _parent(root, target, create=True) as (to_fd, new_name):
            with suppress(FileNotFoundError):
                os.stat(new_name, dir_fd=to_fd, follow_symlinks=False)
                raise conflict("同名文件已经存在")
            os.rename(name, new_name, src_dir_fd=from_fd, dst_dir_fd=to_fd)
            os.fsync(to_fd)
        os.fsync(from_fd)


def discard_temp(directory, relative, tag):
    """服务在写入中间断掉时，清掉留在目录里的临时文件。"""
    with suppress(OSError, WorkspaceError):
        with _parent(writable_root(directory), relative) as (fd, _):
            os.unlink(_TEMP.format(tag=tag), dir_fd=fd)
