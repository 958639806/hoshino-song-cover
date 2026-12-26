"""Inspect or append the QQ /翻唱 shortcuts. Uses only the Python standard library."""
import argparse
import copy
import json
from pathlib import Path
import re
import sys
from urllib import error, parse, request


COMMAND = "/翻唱"
PANEL_ITEM = {"type": "command", "name": COMMAND, "desc": "选择歌曲并翻唱"}
MENU_ITEM = {"type": "send_message", "name": "翻唱", "send_message": COMMAND}
SHORTCUTS = {"c2c": "c2c-panel", "group": "group-panel", "menu": "c2c-menu"}
TARGETS = {
    **{"apply-" + name: kind for kind, name in SHORTCUTS.items()},
    "apply-group": "group", "apply-menu": "menu",
}
API = "https://api.bot.qq.com"
AUTH = "https://bots.qq.com/app/getAppAccessToken"


class Blocked(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Blocked(message)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http(method, url, body=None, token=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = "QQBot " + token
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = request.Request(url, data=data, method=method, headers=headers)
    try:
        with request.build_opener(NoRedirect()).open(req, timeout=20) as response:
            result = json.load(response)
    except error.HTTPError as exc:
        try:
            code = json.loads(exc.read(16384)).get("code")
        except (ValueError, AttributeError):
            code = None
        raise Blocked(f"QQ 返回 HTTP {exc.code}，错误码 {code if type(code) is int else '无'}。") from None
    except (OSError, ValueError) as exc:
        raise Blocked(f"未取得有效 QQ 响应（{type(exc).__name__}）。") from None
    require(isinstance(result, dict), "QQ 响应不是 JSON 对象。")
    if "code" in result:
        code = result["code"]
        require(type(code) is int and code == 0, f"QQ 业务错误码 {code if type(code) is int else '未知'}。")
    return result


def connect():
    root = Path.home() / ".openclaw"
    config = json.loads((root / "openclaw.json").read_text(encoding="utf-8-sig"))["channels"]["qqbot"]
    env = {}
    for line in (root / ".env").read_text(encoding="utf-8-sig").splitlines():
        match = re.fullmatch(r"\s*(?:export\s+)?([A-Za-z_]\w*)\s*=\s*(.*?)\s*", line)
        if match:
            value = match[2]
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            env[match[1]] = value

    def credential(field):
        value = config.get(field)
        require(isinstance(value, str), f"QQ 配置缺少 {field}。")
        ref = re.fullmatch(r"\$\{([A-Za-z_]\w*)\}", value)
        if ref:
            value = env.get(ref[1])
        require(isinstance(value, str) and value and not re.search(r"\s|\$\{", value),
                f"QQ 配置 {field} 无法解析。")
        return value

    result = http("POST", AUTH, {"appId": credential("appId"), "clientSecret": credential("clientSecret")})
    token = result.get("access_token")
    require(isinstance(token, str) and token and not re.search(r"\s", token), "QQ 授权响应缺少有效令牌。")
    return lambda method, path, body=None: http(method, API + path, body, token)


def panel_records(call, scope):
    require(scope in ("c2c", "group"), "不支持的指令面板作用域。")
    records = {}
    seen = set()
    cursor = ""
    while True:
        query = {"scope": scope}
        if cursor:
            query["cursor"] = cursor
        page = call("GET", "/v2/panels?" + parse.urlencode(query))
        require(isinstance(page.get("records"), list) and type(page.get("is_end")) is bool,
                "指令面板列表的 records/is_end 格式未知。")
        for row in page["records"]:
            require(isinstance(row, dict) and row.get("scope") == scope
                    and row.get("target_type") in ("all", "specific"), "指令面板记录的作用域不符。")
            pid = row.get("panel_id")
            require(isinstance(pid, str) and pid and pid not in records, "指令面板 ID 缺失或重复。")
            records[pid] = row
        if page["is_end"]:
            return records
        cursor = page.get("next_cursor")
        require(isinstance(cursor, str) and cursor and cursor not in seen, "指令面板分页游标无效。")
        seen.add(cursor)


def panel_path(pid):
    return "/v2/panels/" + parse.quote(pid, safe="")


def panel_detail(call, scope, pid):
    detail = call("GET", panel_path(pid))
    require(detail.get("panel_id") == pid and detail.get("scope") == scope
            and detail.get("target_type") == "all" and isinstance(detail.get("panel"), dict),
            "指令面板详情与全局目标不一致。")
    return detail


def snapshot(call, kind):
    if kind == "menu":
        raw = call("GET", "/v2/menu")
        require("menu" in raw or type(raw.get("version")) is int, "单聊菜单响应格式未知。")
        menu = raw.get("menu")
        require(menu is None or isinstance(menu, dict), "单聊菜单格式未知。")
        return {"raw": raw, "config": menu or {}}
    rows = panel_records(call, kind)
    ids = [pid for pid, row in rows.items() if row["target_type"] == "all"]
    require(len(ids) <= 1, f"{kind} 作用域有多个全局面板，无法自动选择。")
    if not ids:
        return {"rows": rows, "config": {}}
    detail = panel_detail(call, kind, ids[0])
    return {"rows": rows, "raw": detail, "id": ids[0], "config": detail["panel"]}


def check_keys(obj, allowed, message):
    require(isinstance(obj, dict) and not (obj.keys() - allowed), message)


def plan(state, kind):
    menu = kind == "menu"
    config = state["config"]
    check_keys(config, {"items"} if menu else {"items", "remark", "version"}, "配置包含未知字段，无法安全覆盖。")
    items = config.get("items", [])
    require(isinstance(items, list), "现有 items 不是列表。")
    candidates = []

    def scan(item, child=False):
        if menu:
            check_keys(item, {"type", "name", "send_message", "link", "switch", "sub_menu_items", "icon"},
                       "现有菜单项含未知字段。")
            allowed = ("send_message", "link") if child else ("send_message", "link", "switch", "menu")
            require(item.get("type") in allowed, "现有菜单项类型未知。")
            matching = item["type"] == "send_message" and item.get("send_message") == COMMAND
            if item["type"] == "menu":
                children = item.get("sub_menu_items", [])
                require(isinstance(children, list) and len(children) <= 5, "现有子菜单结构未知。")
                for entry in children:
                    scan(entry, True)
        else:
            check_keys(item, {"type", "name", "desc", "link", "only_admin"}, "现有指令面板项含未知字段。")
            require(item.get("type") in ("command", "link"), "现有指令面板项类型未知。")
            # QQ strips the leading slash when storing a panel command name.
            matching = item["type"] == "command" and item.get("name") in (COMMAND, COMMAND[1:]) and not item.get("only_admin")
        require(isinstance(item.get("name"), str), "现有项目缺少名称。")
        if matching:
            candidates.append(item)
        elif item["name"] in (COMMAND, "翻唱"):
            raise Blocked("同名项目指向不同操作或限制管理员，未覆盖。")

    for item in items:
        scan(item)
    require(len(candidates) <= 1, "已有多个相同指令，未覆盖。")
    if candidates:
        return None
    if not menu and "id" not in state:
        require(len(state["rows"]) < 20, "指令面板数量已达上限。")
    require(len(items) < (10 if menu else 20), "现有项目已达到 QQ 容量上限。")
    updated = {**copy.deepcopy(config), "items": copy.deepcopy(items) + [dict(MENU_ITEM if menu else PANEL_ITEM)]}
    if not menu and "id" in state and "version" not in updated and "version" in state["raw"]:
        updated["version"] = state["raw"]["version"]
    return updated


def preserves(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and preserves(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(map(preserves, expected, actual))
    return type(expected) is type(actual) and expected == actual


def manage(call, kind, apply=False):
    previous = snapshot(call, kind)
    updated = plan(previous, kind)
    report = {"shortcut": SHORTCUTS[kind],
              "itemsBefore": len(previous["config"].get("items", []))}
    version = previous.get("raw", {}).get("version", previous["config"].get("version"))
    if version is not None:
        report["version"] = version
    if kind != "menu":
        report["specificPanels"] = sum(row["target_type"] == "specific" for row in previous["rows"].values())
        report["globalPanel"] = "id" in previous
    if updated is None or not apply:
        return {**report, "status": "already-present" if updated is None else "can-append"}
    require(previous == snapshot(call, kind), "写入前配置已变化，未覆盖。")
    create = kind != "menu" and "id" not in previous
    try:
        if create:
            receipt = call("POST", "/v2/panels", {"scope": kind, "target_type": "all", "panel": updated})
            pid = receipt.get("panel_id")
            require(isinstance(pid, str) and pid, "创建响应缺少面板 ID。")
        else:
            path = "/v2/menu" if kind == "menu" else panel_path(previous["id"])
            receipt = call("PUT", path, {"menu" if kind == "menu" else "panel": updated})
            require(type(receipt.get("version")) is int, "修改响应缺少版本号。")
        after = snapshot(call, kind)
        if kind != "menu":
            require(after.get("id") == (pid if create else previous["id"]), "回读的面板 ID 不一致。")
        expected = {k: v for k, v in updated.items() if k != "version"}
        if kind != "menu" and after["config"].get("items"):
            saved = after["config"]["items"][-1]
            if isinstance(saved, dict) and saved.get("name") == COMMAND[1:]:
                expected["items"] = [*expected["items"][:-1], {**expected["items"][-1], "name": COMMAND[1:]}]
        require(preserves(expected, after["config"]), "回读配置与预期不符。")
        observed_version = after["raw"].get("version", after["config"].get("version"))
        if not create and observed_version is not None:
            require(receipt["version"] == observed_version, "回读版本与修改响应不一致。")
        require(plan(after, kind) is None, "回读找不到预期快捷指令。")
    except Blocked as exc:
        raise Blocked(f"写请求已尝试，需重新 inspect 确认结果。{exc}") from None
    return {**report, "status": "verified", "version": observed_version or receipt.get("version")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", *TARGETS))
    action = parser.parse_args().action
    try:
        call = connect()
        kinds = SHORTCUTS if action == "inspect" else (TARGETS[action],)
        reports = []
        for kind in kinds:
            try:
                reports.append(manage(call, kind, action != "inspect"))
            except Blocked as exc:
                reports.append({"shortcut": SHORTCUTS[kind], "status": "blocked", "reason": str(exc)})
        print(json.dumps(reports, ensure_ascii=False))
        return int(any(report["status"] == "blocked" for report in reports))
    except (Blocked, OSError, ValueError, KeyError, TypeError) as exc:
        reason = str(exc) if isinstance(exc, Blocked) else f"配置或凭据不可读取（{type(exc).__name__}）。"
        print(json.dumps({"status": "blocked", "reason": reason}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
