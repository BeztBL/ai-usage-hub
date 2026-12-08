"""Cross-platform compatibility helpers for macOS, Linux, and Windows (Python 3.9+)."""

from contextlib import contextmanager
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None

try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None

try:
    from compression import zstd as _stdlib_zstd
except ImportError:
    _stdlib_zstd = None

try:
    import zstandard as _zstandard
except ImportError:
    _zstandard = None

try:
    import tomllib as _tomllib
except ImportError:
    try:
        import tomli as _tomllib
    except ImportError:
        _tomllib = None


def default_data_dir(environ=None, home=None, platform=None):
    """Return platform-native application data directory for AI Usage Hub."""
    env = os.environ if environ is None else environ
    if env.get("AI_USAGE_HUB_DATA_DIR"):
        return os.path.expanduser(env["AI_USAGE_HUB_DATA_DIR"])
    plat = sys.platform if platform is None else platform
    home_dir = str(home or env.get("USERPROFILE" if plat.startswith("win") else "HOME") or Path.home())
    if plat == "darwin":
        import posixpath
        return posixpath.join(home_dir, "Library", "Application Support", "AIUsageHub")
    if plat.startswith("win"):
        import ntpath
        local_app = env.get("LOCALAPPDATA") or ntpath.join(home_dir, "AppData", "Local")
        return ntpath.join(local_app, "AIUsageHub")
    import posixpath
    xdg_data = env.get("XDG_DATA_HOME") or posixpath.join(home_dir, ".local", "share")
    return posixpath.join(xdg_data, "AIUsageHub")


@contextmanager
def file_lock(path, wait=True):
    """Acquire an exclusive advisory lock across POSIX (fcntl) and Windows (msvcrt)."""
    lock_path = Path(path)
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    open_mode = "a+b" if _fcntl is not None else ("r+b" if lock_path.exists() else "w+b")
    with open(lock_path, open_mode) as stream:
        if _fcntl is not None:
            flags = _fcntl.LOCK_EX | (0 if wait else _fcntl.LOCK_NB)
            _fcntl.flock(stream.fileno(), flags)
            try:
                yield
            finally:
                try:
                    _fcntl.flock(stream.fileno(), _fcntl.LOCK_UN)
                except OSError:
                    pass
        elif _msvcrt is not None:
            fd = stream.fileno()
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            mode = _msvcrt.LK_LOCK if wait else _msvcrt.LK_NBLCK
            try:
                _msvcrt.locking(fd, mode, 1)
            except OSError as exc:
                raise BlockingIOError(str(exc)) from exc
            try:
                yield
            finally:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            yield


def atomic_write_text(path, content, mode=0o600):
    """Atomically write UTF-8 text to disk across POSIX and Windows."""
    target = Path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, delete=False) as fh:
            staged = Path(fh.name)
            fh.write(content)
        try:
            os.chmod(staged, mode)
        except OSError:
            pass
        os.replace(staged, target)
    finally:
        if staged is not None and staged.exists():
            try:
                staged.unlink()
            except OSError:
                pass


@contextmanager
def open_zstd_text(path):
    """Open a .zst compressed UTF-8 text stream on Python 3.9–3.14."""
    if _stdlib_zstd is not None:
        with _stdlib_zstd.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            yield fh
        return
    if _zstandard is not None:
        with open(path, "rb") as raw:
            dctx = _zstandard.ZstdDecompressor()
            with dctx.stream_reader(raw) as reader:
                yield io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
        return
    zstd_bin = shutil.which("zstd")
    if zstd_bin:
        proc = subprocess.Popen([zstd_bin, "-d", "-c", "--", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            assert proc.stdout is not None
            yield io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace")
        finally:
            proc.stdout.close()
            proc.wait()
        return
    node_bin = shutil.which("node")
    if node_bin:
        script = "const fs=require('fs'),z=require('zlib');if(!z.zstdDecompressSync)process.exit(2);process.stdout.write(z.zstdDecompressSync(fs.readFileSync(process.argv[1])));"
        res = subprocess.run([node_bin, "-e", script, str(path)], capture_output=True, check=False)
        if res.returncode == 0:
            yield io.StringIO(res.stdout.decode("utf-8", errors="replace"))
            return
    raise RuntimeError(f"Cannot decompress {path}: install Python 3.14+, 'zstandard', or 'zstd' CLI.")


def loads_toml(text):
    """Parse basic TOML configuration on Python 3.9+ without third-party dependencies."""
    if _tomllib is not None:
        return _tomllib.loads(text)
    root = {}
    current = root
    for raw_line in text.splitlines():
        line = re.sub(r"\s+#.*$", "", raw_line).strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            sec = line.strip("[]").strip()
            current = root
            for part in [p.strip().strip('"').strip("'") for p in sec.split(".") if p.strip()]:
                current = current.setdefault(part, {})
            continue
        if "=" in line:
            k, _, v = line.partition("=")
            key = k.strip().strip('"').strip("'")
            val = v.strip()
            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                current[key] = val[1:-1]
            elif val.lower() in ("true", "false"):
                current[key] = val.lower() == "true"
            elif re.fullmatch(r"-?\d+", val):
                current[key] = int(val)
            else:
                current[key] = val
    return root


def mask_email(email):
    """Redact email address for UI display (e.g. 'b***@gmail.com')."""
    if not isinstance(email, str) or "@" not in email:
        return ""
    local, _, domain = email.strip().partition("@")
    if not local or not domain:
        return ""
    prefix = local[0] if len(local) <= 2 else local[:2]
    return f"{prefix}***@{domain}"
