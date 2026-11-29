"""Shared backend fixtures for migration component tests."""
from core.models import IndexRecord

class LocalClient:
    def __init__(self, root):
        self.root = root
        self.timeout = 5
        self.api_base = "http://test"
        self.session = self

    def put(self, url, *, params, data, timeout):
        from types import SimpleNamespace
        value = data if isinstance(data, bytes) else data.read()
        self._path(params["path"]).write_bytes(value)
        return SimpleNamespace(raise_for_status=lambda: None, close=lambda: None)

    def _path(self, path):
        return self.root / path.lstrip("/")

    path = _path

    def mounts(self):
        return [{"path": "/local"}]

    def stat(self, path):
        value = self._path(path).stat()
        mode = value.st_mode & 0o777
        if self._path(path).is_dir():
            mode |= 0x80000000
        return {"isDir": self._path(path).is_dir(), "size": value.st_size, "mode": mode,
                "meta": {"Name": "localfs", "Type": "local",
                         "Content": {"local_path": str(self._path(path)),
                                     "file_identity": f"{value.st_dev}:{value.st_ino}"}}}

    def ls(self, path):
        return [{"name": p.name, "isDir": p.is_dir(), "isLink": p.is_symlink()}
                for p in self._path(path).iterdir()]

    def read(self, path, offset=0, size=-1):
        with self._path(path).open("rb") as f:
            f.seek(offset)
            return f.read(size)

    def write(self, path, data, max_retries=1):
        self._path(path).write_bytes(data)

    def mkdir(self, path, mode="755"):
        self._path(path).mkdir(mode=int(mode, 8))

    def chmod(self, path, mode):
        self._path(path).chmod(mode)

    def rm(self, path, recursive=False):
        import shutil
        shutil.rmtree(self._path(path))



def record():
    return IndexRecord(id="original", uri="ctx://a/users/u/memories/preferences/x", level=0,
                       text="original", filters={"account_id": "a", "owner_space": "user:u"},
                       metadata={"_embedding": [1., 0., 0.], "embedding_model": "test", "embedding_dimension": 3})
