from __future__ import annotations

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SERVICE_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = Path(__file__).resolve().parents[3]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))


def _load_resolve_backend_root():
    if "app.main" in sys.modules:
        return sys.modules["app.main"]._resolve_backend_root
    env = {}
    if not os.environ.get("DATABASE_URL"):
        env["DATABASE_URL"] = "postgresql+psycopg://u:p@127.0.0.1:5432/db?sslmode=require"
    with patch.dict(os.environ, env):
        mod = importlib.import_module("app.main")
    return mod._resolve_backend_root


class MainEntrypointTests(unittest.TestCase):
    def test_resolves_monorepo_backend_root(self) -> None:
        resolve_backend_root = _load_resolve_backend_root()
        resolved = resolve_backend_root(SERVICE_ROOT / "app" / "main.py")
        self.assertEqual(resolved, BACKEND_ROOT)

    def test_resolves_simulated_docker_layout(self) -> None:
        resolve_backend_root = _load_resolve_backend_root()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "production").mkdir()
            (root / "worker").mkdir()
            (root / "app").mkdir()
            fake_main = root / "app" / "main.py"
            fake_main.write_text("# stub\n", encoding="utf-8")

            self.assertEqual(resolve_backend_root(fake_main), root)

    def test_shallow_container_path_never_raises_index_error(self) -> None:
        resolve_backend_root = _load_resolve_backend_root()
        resolved = resolve_backend_root(Path("/app/app/main.py"))
        self.assertIsInstance(resolved, Path)
