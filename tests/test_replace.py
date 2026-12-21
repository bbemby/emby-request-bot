"""替换片源单测：分库查、入库分类、删旧复查、DB 字段。不碰网络/真库。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("EMBY_URL", "https://emby.example.com")
os.environ.setdefault("EMBY_API_KEY", "test-key")

import config as config_mod
import db
import emby_client


def _item(iid, name, path):
    return {"Id": iid, "Name": name, "Path": path,
            "MediaSources": [{"Path": path}]}


class LookupTest(unittest.TestCase):
    def test_lookup_splits_request_and_other(self):
        req = _item("r1", "ABC-123 旧片", "/qiupian/ABC-123/ABC-123.mp4")
        other = _item("o1", "ABC-123 其他库", "/ltx/ABC-123.mp4")

        def fake_fetch(variant, parent_id=""):
            if variant != "ABC-123":
                return []
            return [req] if parent_id else [req, other]

        with mock.patch.object(emby_client, "_fetch_items", fake_fetch):
            out = emby_client.lookup_code("ABC-123")
        self.assertEqual([i["id"] for i in out["request_items"]], ["r1"])
        self.assertEqual([i["id"] for i in out["other_items"]], ["o1"])
        self.assertEqual(out["request_items"][0]["sources"],
                         ["/qiupian/ABC-123/ABC-123.mp4"])

    def test_title_mismatch_not_hit(self):
        def fake_fetch(variant, parent_id=""):
            return [_item("x1", "XYZ-999 无关", "/x.mp4")]
        with mock.patch.object(emby_client, "_fetch_items", fake_fetch):
            out = emby_client.lookup_code("ABC-123")
        self.assertEqual(out, {"request_items": [], "other_items": []})


class ClassifyTest(unittest.TestCase):
    OLD = [{"id": "r1", "name": "ABC-123 旧", "path": "/q/old.mp4",
            "sources": ["/q/old.mp4"]}]

    def test_none_when_only_old(self):
        items = [{"id": "r1", "name": "ABC-123 旧", "path": "/q/old.mp4",
                  "sources": ["/q/old.mp4"]}]
        self.assertEqual(emby_client.classify_replace(items, self.OLD), "none")

    def test_new_item(self):
        items = [{"id": "r1", "name": "ABC-123 旧", "path": "/q/old.mp4",
                  "sources": ["/q/old.mp4"]},
                 {"id": "r2", "name": "ABC-123 新", "path": "/q/new.mp4",
                  "sources": ["/q/new.mp4"]}]
        self.assertEqual(emby_client.classify_replace(items, self.OLD), "new_item")

    def test_merged_new_source_same_item(self):
        items = [{"id": "r1", "name": "ABC-123", "path": "/q/old.mp4",
                  "sources": ["/q/old.mp4", "/q/new-4k.mp4"]}]
        self.assertEqual(emby_client.classify_replace(items, self.OLD), "merged")


class DeleteTest(unittest.TestCase):
    def test_delete_verified_gone(self):
        class Resp:
            status = 204
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n=-1): return b""
        with mock.patch.object(emby_client.urllib.request, "urlopen",
                               return_value=Resp()), \
             mock.patch.object(emby_client, "item_exists", return_value=False):
            ok, err = emby_client.delete_item("r1")
        self.assertTrue(ok, err)

    def test_delete_still_exists_is_failure(self):
        class Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n=-1): return b"{}"
        with mock.patch.object(emby_client.urllib.request, "urlopen",
                               return_value=Resp()), \
             mock.patch.object(emby_client, "item_exists", return_value=True):
            ok, err = emby_client.delete_item("r1")
        self.assertFalse(ok)
        self.assertIn("still exists", err)


class DbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_path = config_mod.config.DB_PATH
        config_mod.config.DB_PATH = os.path.join(self.tmp, "t.db")
        db.init_db()

    def tearDown(self):
        config_mod.config.DB_PATH = self.old_path

    def test_replace_fields_and_delete_pending(self):
        old = json.dumps([{"id": "r1", "name": "ABC-123 旧",
                           "path": "/q/old.mp4", "sources": ["/q/old.mp4"]}])
        rid = db.add_request("ABC-123", "标题", 42, "u", cost=10,
                             replace_old_items=old)
        row = db.get_request(rid)
        self.assertEqual(row["replace_state"], "awaiting_new")
        self.assertEqual(json.loads(row["replace_old_items"])[0]["id"], "r1")
        rid2 = db.add_request("DEF-456", "标题", 42, "u")
        self.assertEqual(db.get_request(rid2)["replace_state"], "")
        db.update_status(rid, "fulfilled")
        db.update_replace_state(rid, "delete_pending")
        pending = db.list_replace_delete_pending()
        self.assertEqual([r["id"] for r in pending], [rid])


class ExtraTest(unittest.TestCase):
    def setUp(self):
        emby_client._neg_cache.clear()

    def tearDown(self):
        emby_client._neg_cache.clear()

    def test_lookup_code_negative_cache(self):
        calls = []

        def fake_find(code, parent_id=""):
            calls.append(parent_id)
            return []

        with mock.patch.object(emby_client, "find_in_library", fake_find):
            out1 = emby_client.lookup_code("ABC-123")
            out2 = emby_client.lookup_code("abc-123")
        self.assertEqual(out1, {"request_items": [], "other_items": []})
        self.assertEqual(out2, {"request_items": [], "other_items": []})
        # 第一次 2 次查询（求片库 + 全库），第二次命中负缓存不再查
        self.assertEqual(len(calls), 2)

    def test_lookup_code_positive_not_cached(self):
        calls = []

        def fake_find(code, parent_id=""):
            calls.append(parent_id)
            return [{"id": "r1", "name": "ABC-123", "path": "/a.mp4", "sources": ["/a.mp4"]}]

        with mock.patch.object(emby_client, "find_in_library", fake_find):
            emby_client.lookup_code("ABC-123")
            emby_client.lookup_code("ABC-123")
        self.assertEqual(len(calls), 4)

    def test_delete_500_includes_reason_and_readonly_detected(self):
        import io
        import urllib.error
        body = json.dumps({"message": "delete file /data/x.mp4: "
                           "remove /data/x.mp4: read-only file system"}).encode()
        err = urllib.error.HTTPError(
            "https://emby.example.com/emby/Items/x", 500, "ise", None,
            io.BytesIO(body))
        with mock.patch.object(emby_client.urllib.request, "urlopen", side_effect=err):
            ok, msg = emby_client.delete_item("x")
        self.assertFalse(ok)
        self.assertIn("HTTP 500", msg)
        self.assertIn("read-only file system", msg)
        self.assertTrue(emby_client.is_readonly_delete_error(msg))
        self.assertFalse(emby_client.is_readonly_delete_error("HTTP 500"))

    def test_delete_404_treated_as_deleted(self):
        import urllib.error
        err = urllib.error.HTTPError("https://emby.example.com/emby/Items/x", 404, "nf", None, None)
        with mock.patch.object(emby_client.urllib.request, "urlopen", side_effect=err):
            ok, msg = emby_client.delete_item("x")
        self.assertTrue(ok)
        self.assertEqual(msg, "")


if __name__ == "__main__":
    unittest.main()


class CleanupPendingTest(unittest.TestCase):
    def test_pending_list_and_conditional_state(self):
        from config import config
        with tempfile.TemporaryDirectory() as td:
            old = config.DB_PATH
            config.DB_PATH = os.path.join(td, "t.db")
            try:
                db.init_db()
                rid = db.add_request(
                    "ABC-123", "", 1, "u", 0,
                    '[{"id":"1","path":"/data/x/ABC-123.mp4"}]')
                self.assertEqual(db.list_replace_cleanup_pending(), [])
                db.update_status(rid, "fulfilled")
                db.update_replace_state(rid, "manual")
                jobs = db.list_replace_cleanup_pending()
                self.assertEqual([j["id"] for j in jobs], [rid])
                self.assertTrue(db.update_replace_state_if(
                    rid, "done", ("manual", "delete_pending")))
                self.assertFalse(db.update_replace_state_if(
                    rid, "manual", ("delete_pending",)))
                self.assertEqual(db.get_request(rid)["replace_state"], "done")
                self.assertEqual(db.list_replace_cleanup_pending(), [])
            finally:
                config.DB_PATH = old
