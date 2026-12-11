"""WebUI 配置接口路径安全性与默认绑定配置测试。"""
from __future__ import annotations

import os
import queue
import tempfile
import unittest

from unit_tests.support import DMRTestCase


class TestWebApiConfigSecurity(DMRTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.config_dir = os.path.join(self.root, "configs")
        os.makedirs(self.config_dir, exist_ok=True)

        # 外部敏感文件（模拟工作目录外/同级目录文件）
        self.outside_file = os.path.join(self.root, "outside.yml")
        with open(self.outside_file, "w", encoding="utf-8") as f:
            f.write("secret: true\n")

        # 受保护配置文件
        for protected in ("global.yml", "example-task.yml"):
            with open(os.path.join(self.config_dir, protected), "w", encoding="utf-8") as f:
                f.write(f"protected: {protected}\n")

        # 普通任务配置文件
        with open(os.path.join(self.config_dir, "DMR-demo.yml"), "w", encoding="utf-8") as f:
            f.write("common_event_args:\n  auto_render: 0\n")

    def _make_client(self, force_login=False):
        from DMR.WebService.webapi import WebApi

        api = WebApi(
            (queue.Queue(), queue.Queue()),
            force_login=force_login,
            config_dir=self.config_dir,
        )
        app = api.create_app()
        app.config["TESTING"] = True
        return api, app.test_client()

    def test_default_host_is_loopback(self):
        from DMR.Config import Config
        from DMR.WebService.webapi import WebApi

        api = WebApi((queue.Queue(), queue.Queue()))
        self.assertEqual(api.host, "127.0.0.1")

        cfg = Config("configs/global.yml")
        self.assertEqual(cfg.get_config("webservice_kernel_args")["host"], "127.0.0.1")

    def test_blocks_path_traversal_on_create_edit_delete(self):
        api, client = self._make_client(force_login=False)

        for bad_name in ("../outside.yml", "..\\outside.yml", "sub/foo.yml", "C:evil.yml", "."):
            _, _, err = api._resolve_config_path(bad_name)
            self.assertIsNotNone(err, f"{bad_name!r} 应被拒绝")

        # 创建/保存企图穿越目录
        resp = client.post(
            "/config/create",
            data={
                "action": "save",
                "new_filename": "../escaped",
                "content": "hacked: true\n",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(os.path.exists(os.path.join(self.root, "escaped.yml")))

        # 删除与读取企图穿越目录（路由拦截 404 或视图校验拦截重定向 302 均有效）
        for bad_slug in ("..%2Foutside.yml", "..%5Coutside.yml", "C:outside.yml"):
            resp = client.post(f"/config/delete/{bad_slug}", follow_redirects=False)
            self.assertIn(resp.status_code, (302, 404))
            self.assertTrue(os.path.exists(self.outside_file))

            resp = client.get(f"/config/edit/{bad_slug}", follow_redirects=False)
            self.assertIn(resp.status_code, (302, 404))

    def test_blocks_protected_configs(self):
        _, client = self._make_client(force_login=False)

        for protected in ("global.yml", "Global.yml", "example-task.yml"):
            resp = client.get(f"/config/edit/{protected}", follow_redirects=False)
            self.assertEqual(resp.status_code, 302)

            resp = client.post(
                "/config/create",
                data={"action": "save", "new_filename": protected, "content": "x: 1\n"},
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 302)

            resp = client.post(f"/config/delete/{protected}", follow_redirects=False)
            self.assertEqual(resp.status_code, 302)

        with open(os.path.join(self.config_dir, "global.yml"), "r", encoding="utf-8") as f:
            self.assertIn("protected: global.yml", f.read())
        self.assertTrue(os.path.exists(os.path.join(self.config_dir, "example-task.yml")))

    def test_valid_config_crud_works(self):
        _, client = self._make_client(force_login=False)

        # 读取
        resp = client.get("/config/edit/DMR-demo.yml")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("auto_render", resp.get_data(as_text=True))

        # 新建保存
        resp = client.post(
            "/config/create",
            data={
                "action": "save",
                "new_filename": "DMR-new",
                "content": "common_event_args:\n  auto_render: 1\n",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        new_path = os.path.join(self.config_dir, "DMR-new.yml")
        self.assertTrue(os.path.exists(new_path))

        # 删除
        resp = client.post("/config/delete/DMR-new.yml", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(os.path.exists(new_path))

    def test_webservice_stop_does_not_raise_before_start(self):
        from DMR.WebService import WebService

        svc = WebService((queue.Queue(), queue.Queue()), web_api=True)
        svc.stop()


if __name__ == "__main__":
    unittest.main()
