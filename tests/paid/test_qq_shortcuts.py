import copy
import contextlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "song-cover-paid" / "scripts"))
import qq_shortcuts as qq


class Service:
    def __init__(self):
        self.menu = {"menu": {}}
        self.panels = {}
        self.writes = []

    def call(self, method, path, body=None):
        if method == "GET":
            if path.startswith("/v2/panels?"):
                scope = parse_qs(urlsplit(path).query)["scope"][0]
                return {"records": [copy.deepcopy(p) for p in self.panels.values() if p["scope"] == scope],
                        "is_end": True}
            if path == "/v2/menu":
                return copy.deepcopy(self.menu)
            return copy.deepcopy(self.panels[path.rsplit("/", 1)[-1]])
        body = copy.deepcopy(body)
        self.writes.append((method, path, copy.deepcopy(body)))
        if path == "/v2/menu":
            self.menu = {**body, "version": 3}
            return {"version": 3}
        if method == "POST":
            self.panels["new"] = {**body, "panel_id": "new", "version": 1}
            return {"panel_id": "new"}
        pid = path.rsplit("/", 1)[-1]
        self.panels[pid].update(**body, version=3)
        return {"version": 3}


def panel(pid, target, scope="group"):
    return {"panel_id": pid, "scope": scope, "target_type": target, "version": 2,
            "panel": {"remark": "keep", "items": [{"name": "帮助", "type": "command"}]}}


class ShortcutsTests(unittest.TestCase):
    def setUp(self):
        self.qq = Service()

    def test_menu_preserves_order_and_is_idempotent(self):
        old = {"type": "menu", "name": "更多", "sub_menu_items": [{"type": "link", "name": "文档", "link": "https://foo.test"}]}
        self.qq.menu = {"menu": {"items": [old]}, "version": 2}
        self.assertEqual(qq.manage(self.qq.call, "menu", True)["status"], "verified")
        self.assertEqual(self.qq.menu["menu"]["items"], [old, qq.MENU_ITEM])
        self.assertEqual(qq.manage(self.qq.call, "menu", True)["status"], "already-present")
        self.assertEqual(len(self.qq.writes), 1)

    def test_empty_wire_menu(self):
        for raw in ({"menu": None}, {"menu": {}}, {"menu": {"items": []}}):
            self.qq.menu = raw
            self.assertEqual(qq.manage(self.qq.call, "menu", True)["status"], "verified")

    def test_menu_command_already_inside_submenu(self):
        self.qq.menu = {"menu": {"items": [{"name": "更多", "type": "menu", "sub_menu_items": [dict(qq.MENU_ITEM)]}]}}
        self.assertEqual(qq.manage(self.qq.call, "menu", True)["status"], "already-present")
        self.assertFalse(self.qq.writes)

    def test_group_creation_preserves_specific(self):
        self.qq.panels["s"] = panel("s", "specific")
        self.assertEqual(qq.manage(self.qq.call, "group", True)["status"], "verified")
        self.assertEqual(self.qq.panels["s"], panel("s", "specific"))
        self.assertEqual(qq.manage(self.qq.call, "group", True)["status"], "already-present")
        self.assertEqual(len(self.qq.writes), 1)

    def test_group_update_preserves_items_version_remark(self):
        self.qq.panels["g"] = panel("g", "all")
        self.assertEqual(qq.manage(self.qq.call, "group", True)["status"], "verified")
        written = self.qq.writes[0][2]["panel"]
        self.assertEqual(written, {"remark": "keep", "version": 2, "items": [panel("g", "all")["panel"]["items"][0], qq.PANEL_ITEM]})

    def test_c2c_panel_update_preserves_visible_commands_and_other_surfaces(self):
        original = [{"type": "command", "name": name, "desc": name} for name
                    in ("bot-help", "bot-ping", "bot-version", "神秘指令")]
        self.qq.panels["dm"] = panel("dm", "all", "c2c")
        self.qq.panels["dm"]["panel"]["items"] = original
        self.qq.panels["private"] = panel("private", "specific", "c2c")
        self.qq.panels["group"] = panel("group", "all")
        previous_menu = copy.deepcopy(self.qq.menu)
        self.assertEqual(qq.manage(self.qq.call, "c2c", True)["version"], 3)
        self.assertEqual(self.qq.writes, [("PUT", "/v2/panels/dm", {"panel": {
            "items": original + [qq.PANEL_ITEM], "version": 2, "remark": "keep"}})])
        self.assertEqual(qq.manage(self.qq.call, "c2c", True)["status"], "already-present")
        self.assertEqual(len(self.qq.writes), 1)
        self.assertEqual(self.qq.menu, previous_menu)
        self.assertEqual(self.qq.panels["private"], panel("private", "specific", "c2c"))
        self.assertEqual(self.qq.panels["group"], panel("group", "all"))

    def test_refuse_cross_scope_list_or_detail(self):
        for wrong_detail in (False, True):
            self.qq.panels["dm"] = panel("dm", "all", "c2c")
            def confused(method, path, body=None):
                if wrong_detail and path == "/v2/panels/dm":
                    return panel("dm", "all", "group")
                if not wrong_detail and path.startswith("/v2/panels?"):
                    return {"records": [panel("dm", "all", "group")], "is_end": True}
                return self.qq.call(method, path, body)
            with self.assertRaises(qq.Blocked):
                qq.manage(confused, "c2c", True)
        self.assertFalse(self.qq.writes)

    def test_inspect_covers_three_surfaces_without_writing(self):
        out = io.StringIO()
        with patch.object(qq, "connect", return_value=self.qq.call), patch.object(sys, "argv", ["qq_shortcuts.py", "inspect"]), contextlib.redirect_stdout(out):
            self.assertEqual(qq.main(), 0)
        self.assertEqual([r["shortcut"] for r in json.loads(out.getvalue())],
                         ["c2c-panel", "group-panel", "c2c-menu"])
        self.assertFalse(self.qq.writes)

    def test_qq_generated_icon_and_normalized_command_name(self):
        def observed(method, path, body=None):
            result = self.qq.call(method, path, body)
            if method == "POST":
                self.qq.panels["new"]["panel"]["items"][-1]["name"] = "翻唱"
            if method == "PUT":
                self.qq.menu["menu"]["items"][-1]["icon"] = "generated"
            return result

        for kind in ("group", "menu"):
            self.assertEqual(qq.manage(observed, kind, True)["status"], "verified")
            self.assertEqual(qq.manage(observed, kind, True)["status"], "already-present")
        self.assertEqual(len(self.qq.writes), 2)

    def test_reject_multiple_global_and_name_collision(self):
        self.qq.panels = {pid: panel(pid, "all") for pid in ("g1", "g2")}
        with self.assertRaises(qq.Blocked):
            qq.manage(self.qq.call, "group", True)
        self.qq.menu = {"menu": {"items": [{"name": "翻唱", "type": "link", "link": "https://foo.test"}]}}
        with self.assertRaises(qq.Blocked):
            qq.manage(self.qq.call, "menu", True)
        self.assertFalse(self.qq.writes)

    def test_writes_blocked_on_race_unknown_capacity(self):
        reads = 0

        def racing(method, path, body=None):
            nonlocal reads
            reads += 1
            if reads == 2:
                self.qq.menu["version"] = 7
            return self.qq.call(method, path, body)

        with self.assertRaises(qq.Blocked):
            qq.manage(racing, "menu", True)
        for menu in ({"unknown": []}, {"items": [{"name": "x", "type": "future"}]},
                     {"items": [{"name": str(i), "type": "link", "link": "https://foo.test"} for i in range(10)]}):
            self.qq.menu = {"menu": menu}
            with self.assertRaises(qq.Blocked):
                qq.manage(self.qq.call, "menu", True)
        self.assertFalse(self.qq.writes)

    def test_recheck_group_list_immediately_before_create(self):
        reads = 0

        def racing(method, path, body=None):
            nonlocal reads
            reads += 1
            if reads == 2:
                self.qq.panels["other"] = panel("other", "all")
            return self.qq.call(method, path, body)

        with self.assertRaises(qq.Blocked):
            qq.manage(racing, "group", True)
        self.assertFalse(self.qq.writes)

    def test_pagination_and_invalid_response(self):
        pages = iter([{"records": [panel("s", "specific")], "is_end": False, "next_cursor": "k"},
                      {"records": [panel("g", "all")], "is_end": True}])
        self.assertEqual(set(qq.panel_records(lambda *_: next(pages), "group")), {"s", "g"})
        with self.assertRaises(qq.Blocked):
            qq.panel_records(lambda *_: {"records": []}, "group")

    def test_readback_refuses_missing_prior_item_or_failed_write(self):
        self.qq.menu = {"menu": {"items": [{"name": "更多", "type": "link", "link": "https://foo.test"}]}}

        def discarding(method, path, body=None):
            result = self.qq.call(method, path, body)
            if method == "PUT":
                self.qq.menu["menu"]["items"] = [qq.MENU_ITEM]
            return result

        with self.assertRaisesRegex(qq.Blocked, "回读配置"):
            qq.manage(discarding, "menu", True)
        self.assertEqual(len(self.qq.writes), 1)


if __name__ == "__main__":
    unittest.main()
