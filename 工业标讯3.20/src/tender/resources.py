"""统一读取静态资源，兼容源码目录与单文件 .pyz 运行模式。"""
import sys
import zipfile
from pathlib import Path

def app_home() -> Path:
    """返回程序所在目录（用于存放本地 SQLite 数据目录）。"""
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    argv0 = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else Path.cwd()
    if argv0.suffix == '.pyz' or (argv0.is_file() and zipfile.is_zipfile(argv0)):
        return argv0.parent
    return Path(__file__).resolve().parent.parent

def read_resource(rel_path: str) -> bytes:
    """从源码目录或 .pyz 归档中读取内置资源文件。"""
    pkg_root = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent))
    direct = pkg_root / rel_path
    if direct.is_file():
        return direct.read_bytes()
    # Inside zipapp (.pyz)
    archive_path = pkg_root
    while archive_path != archive_path.parent:
        if archive_path.is_file() and zipfile.is_zipfile(archive_path):
            with zipfile.ZipFile(archive_path, 'r') as zf:
                return zf.read(rel_path.replace('\\', '/'))
        archive_path = archive_path.parent
    raise FileNotFoundError(f'内置资源不存在: {rel_path}')

def read_resource_text(rel_path: str) -> str:
    return read_resource(rel_path).decode('utf-8')
