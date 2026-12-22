#!/usr/bin/env python3
"""通过已授权的 ADB 连接浏览 BOSS 直聘岗位并发送固定沟通文案。

命令用法

  python3 boss_adb.py list [--next]
      读取当前一屏。--next 先滑动一次，再读取新的一屏。
      仅返回职位、薪资、公司和地点均可读取的卡片。
      tags 包含卡片上可读取的经验、学历和技能标签。
  python3 boss_adb.py detail --job-json '单条职位 JSON'
      接收 list 返回的一条 jobs 记录。重新读取当前屏，匹配后按最新坐标打开。
      按需滚动并展开描述。status 表示描述是否读全，取 complete 或 incomplete。
      tags 包含详情页首屏的技能标签。
      already_contacted 表示是否已沟通，独立于描述读取结果。
      无法识别沟通按钮时直接报错。
  python3 boss_adb.py apply --job-json '单条职位 JSON'
      在已打开的岗位详情页使用同一条职位记录，确认详情页和沟通按钮后进入聊天。
      运行前将完整文案复制到手机剪贴板，并确保聊天输入框为空。
      点击沟通前，将职位、薪资、公司和地点记入脚本旁的 boss_apply_attempts.jsonl。
      已记录或已沟通的岗位分别返回 already_attempted 或 already_contacted。
      send_tapped 表示点击发送命令已执行。
  python3 boss_adb.py back --to list
      从岗位详情或聊天返回职位列表，并确认已回到列表。

在脚本旁的 boss_adb.json 配置固定文案和滑动比例。比例从区域顶部算起，
0 为顶部，1 为底部。list_swipe 和 detail_swipe 可以按手机分别调整。
折叠详情按 detail_swipe 滑动一次，再按 detail_more_scan 的底边偏移和步长扫点。

退出码 0 表示已返回操作结果，包含读取和跳过状态。结果以 JSON 写到标准输出。
退出码 1 表示操作失败，错误以 JSON 写到标准错误。参数错误由 argparse 报告。
退出码 2 表示写入尝试记录后操作异常，标准输出返回 needs_review 和停止阶段。
投递一旦记入本地记录，无论中断还是结果不明，后续都跳过该岗位。
各命令共享手机界面和快照文件，请顺序调用。
"""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET


PACKAGE = "com.hpbr.bosszhipin"
RESOURCE = f"{PACKAGE}:id/"
DUMP = "/data/local/tmp/boss_adb_window.xml"
CHAT_BUTTON_LABELS = {"立即沟通", "继续沟通"}
CHAT_INPUT_PLACEHOLDER = "介绍自己回复率更高哦~"
MORE_LABEL = "查看更多"
ATTEMPT_LOG = Path(__file__).resolve().with_name("boss_apply_attempts.jsonl")
CONFIG_PATH = Path(__file__).resolve().with_name("boss_adb.json")
JOB_FIELDS = ("title", "salary", "company", "location")


def load_config():
    """读取脚本旁的用户配置，格式或滑动范围无效时停止。"""
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"无法读取 {CONFIG_PATH.name}。{exc}") from exc
    if not isinstance(config, dict) or set(config) != {
        "message", "list_swipe", "detail_swipe", "detail_more_scan"
    }:
        raise RuntimeError("配置须包含 message、list_swipe、detail_swipe 和 detail_more_scan。")
    if not isinstance(config["message"], str) or not config["message"].strip():
        raise RuntimeError("message 须为非空的沟通文案。")
    scan = config["detail_more_scan"]
    if (
        not isinstance(scan, dict)
        or set(scan) != {"bottom_offset_px", "step_px"}
        or any(type(value) is not int or value < 1 for value in scan.values())
    ):
        raise RuntimeError("detail_more_scan 的 bottom_offset_px 和 step_px 须为正整数。")
    for name in ("list_swipe", "detail_swipe"):
        swipe = config[name]
        if (
            not isinstance(swipe, dict)
            or set(swipe) != {"start_ratio", "end_ratio"}
            or any(type(value) not in (int, float) for value in swipe.values())
            or not 0 <= swipe["end_ratio"] < swipe["start_ratio"] <= 1
        ):
            raise RuntimeError(f"{name} 须满足 0 ≤ end_ratio < start_ratio ≤ 1。")
    return config


def adb(*args):
    result = subprocess.run(
        ["adb", *args], capture_output=True, timeout=20, check=False
    )
    if result.returncode:
        raise RuntimeError("ADB 操作失败，请检查设备连接和授权。")
    return result.stdout


def read_screen():
    """抓取并解析当前界面的 XML 快照。

    每次调用都会覆盖手机上的 DUMP 文件。原始 XML 可能包含姓名和
    聊天内容，调用方只应输出所需字段。
    """
    if b"dumped to:" not in adb("shell", "uiautomator", "dump", DUMP):
        raise RuntimeError("界面读取失败，请确认手机已解锁。")
    return ET.fromstring(adb("shell", "cat", DUMP))


def nodes(root, name):
    return [n for n in root.iter("node") if n.get("resource-id") == RESOURCE + name]


def field(root, name):
    """读取 root 下唯一匹配 name 的非空文本，缺失或不唯一时返回 None。"""
    matches = nodes(root, name)
    if len(matches) == 1:
        return matches[0].get("text", "").removesuffix(" &@ ").strip() or None
    return None


def communication_buttons(root):
    return [
        node for bar in nodes(root, "bottom_action_view")
        for node in nodes(bar, "btn_chat")
    ]


def require_communication_button(root):
    """返回唯一且文案已知的沟通按钮。"""
    buttons = communication_buttons(root)
    if len(buttons) != 1:
        raise RuntimeError("无法唯一定位沟通按钮。")
    button = buttons[0]
    label = button.get("text")
    if label not in CHAT_BUTTON_LABELS:
        raise RuntimeError(f"无法识别沟通按钮文案：{label!r}。")
    return button


def detect_page(root):
    """将界面快照 root 识别为 list、detail、chat 或 unknown。"""
    if root.find("node") is None or root.find("node").get("package") != PACKAGE:
        return "unknown"
    if nodes(root, "chat_functions") and nodes(root, "editText_with_scrollbar"):
        return "chat"
    if nodes(root, "rv_list") and any(
        n.get("text") == "职位" and n.get("selected") == "true"
        for n in nodes(root, "tv_tab_1")
    ):
        return "list"
    if communication_buttons(root):
        return "detail"
    return "unknown"


def require_page(root, expected):
    """确认 root 对应 expected 页面，不匹配时抛出 RuntimeError。"""
    actual = detect_page(root)
    if actual != expected:
        raise RuntimeError(f"页面不匹配，应为 {expected}，当前为 {actual}。")


def bounds(node):
    match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
    if not match:
        raise RuntimeError("无法定位界面控件。")
    left, top, right, bottom = map(int, match.groups())
    if left >= right or top >= bottom:
        raise RuntimeError("界面控件当前不可见。")
    return left, top, right, bottom


def center(node):
    """返回 node 的屏幕中心坐标 [x, y]，边界无效时抛出 RuntimeError。"""
    left, top, right, bottom = bounds(node)
    return [(left + right) // 2, (top + bottom) // 2]


def tap(node):
    adb("shell", "input", "tap", *map(str, center(node)))


def swipe_up(node, *, start_ratio, end_ratio):
    """按相对控件顶部的 start_ratio 和 end_ratio 向上滑动。"""
    left, top, right, bottom = bounds(node)
    height = bottom - top
    x = (left + right) // 2
    start = top + int(height * start_ratio)
    end = top + int(height * end_ratio)
    adb("shell", "input", "swipe", *map(str, (x, start, x, end, 550)))


def read_list():
    """读取当前屏幕的职位卡片，页面不符时抛出 RuntimeError。

    jobs 只包含职位名、薪资、公司名和地点均可读取的卡片。
    坐标只对这次快照有效，滑动或刷新后应重新读取。
    """
    root = read_screen()
    require_page(root, "list")
    jobs = []
    for card in nodes(root, "boss_job_card_view"):
        job = {
            "title": field(card, "tv_position_name"),
            "salary": field(card, "tv_salary_statue"),
            "company": field(card, "tv_company_name"),
            "location": field(card, "tv_distance"),
        }
        if all(job[key] for key in JOB_FIELDS):
            job["tags"] = [
                label
                for requirements in nodes(card, "fl_require_info")
                for node in requirements.iter("node")
                if (label := node.get("text", "").strip())
            ]
            job["tap"] = center(card)
            jobs.append(job)
    return {"page": "list", "jobs": jobs}


def scroll_list(swipe):
    """确认当前位置是列表页，然后滑动一次。"""
    root = read_screen()
    require_page(root, "list")
    lists = nodes(root, "rv_list")
    if len(lists) != 1:
        raise RuntimeError("无法唯一定位职位列表。")
    swipe_up(lists[0], **swipe)


def parse_job(job_json):
    """解析 list 返回的单条完整记录，字段或坐标无效时拒绝操作。"""
    try:
        job = json.loads(job_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError("--job-json 必须是 list 返回的单条职位 JSON。") from exc

    if (
        not isinstance(job, dict)
        or any(
            not isinstance(job.get(key), str) or not job[key].strip()
            for key in JOB_FIELDS
        )
        or not isinstance(job.get("tap"), list)
        or len(job["tap"]) != 2
        or any(type(value) is not int or value < 0 for value in job["tap"])
    ):
        raise RuntimeError("--job-json 必须包含 list 返回的职位字段和坐标。")
    return job


def open_job(selected_job):
    """在最新列表快照中匹配 selected_job，再点击对应卡片。"""
    jobs = read_list()["jobs"]
    matches = [
        candidate for candidate in jobs
        if all(candidate[key] == selected_job[key] for key in JOB_FIELDS)
    ]
    at_original_position = [
        candidate for candidate in matches
        if candidate["tap"] == selected_job["tap"]
    ]
    matches = at_original_position or matches
    if len(matches) != 1:
        raise RuntimeError("当前屏无法唯一匹配职位，请重新读取列表。")
    adb("shell", "input", "tap", *map(str, matches[0]["tap"]))


def detail_snapshot(root):
    """读取详情状态。BOSS 把「查看更多」放在折叠描述的末尾。"""
    require_page(root, "detail")
    description = field(root, "tv_description")
    button = require_communication_button(root)
    return {
        "page": "detail",
        "description": description,
        "has_more": (description or "").endswith(MORE_LABEL),
        "already_contacted": button.get("text") == "继续沟通",
    }


def expand_description(root, result, scan):
    """从右往左扫点，结束后读取一次详情。"""
    left, top, right, bottom = bounds(nodes(root, "tv_description")[0])
    y = bottom - scan["bottom_offset_px"]
    if y < top:
        return dict(result, status="incomplete")
    step = scan["step_px"]
    before = result["description"]
    for end in range(right, left, -step):
        x = (max(left, end - step) + end) // 2
        adb("shell", "input", "tap", str(x), str(y))
    result = detail_snapshot(read_screen())
    after = result["description"] or ""
    if len(after) > len(before) and not result["has_more"]:
        return dict(result, status="complete")
    return dict(result, status="incomplete")


def read_detail(swipe, scan):
    """读取详情。描述折叠时按配置滑动一次，再尝试展开。"""
    root = read_screen()
    result = detail_snapshot(root)
    tags = list(dict.fromkeys(
        label
        for section in nodes(root, "fl_content_above")
        for node in nodes(section, "btn_word")
        if (label := node.get("text", "").strip())
    ))
    if result["description"] and not result["has_more"]:
        return dict(result, tags=tags, status="complete")

    swipe_up(root.find("node"), **swipe)
    root = read_screen()
    updated = detail_snapshot(root)
    if updated["has_more"]:
        updated = expand_description(root, updated, scan)
    elif updated["description"] and not result["has_more"]:
        updated["status"] = "complete"
    else:
        updated["status"] = "incomplete"
    return dict(updated, tags=tags)


def find_send_button(root):
    """在聊天快照 root 中定位发送控件，候选不唯一时返回 None。

    纸飞机没有可用的资源 ID。以表情按钮为参照，只接受同一行右侧
    可点击的图片控件。返回的控件坐标仅对 root 对应的布局有效。
    """
    require_page(root, "chat")
    bars = nodes(root, "chat_functions")
    if len(bars) != 1:
        return None
    bar = bars[0]
    emoji_buttons = nodes(bar, "mEmotionView")
    if len(emoji_buttons) != 1:
        return None
    emoji_x, emoji_y = center(emoji_buttons[0])
    candidates = []
    for node in bar.iter("node"):
        if (
            node.get("package") == PACKAGE
            and node.get("class") == "android.widget.ImageView"
            and node.get("clickable") == "true"
            and node.get("enabled") == "true"
        ):
            x, y = center(node)
            if x > emoji_x and y == emoji_y:
                candidates.append(node)
    return candidates[0] if len(candidates) == 1 else None


def send_chat(root, message):
    """在当前聊天中粘贴固定文案，通过校验后点击发送。

    root 是操作前的界面快照，手机剪贴板需先包含完整的 message。
    粘贴后重新核对页面和文案，且发送按钮必须能唯一定位。
    校验失败会抛出 RuntimeError，已粘贴的内容可能留在输入框。

    """
    require_page(root, "chat")
    inputs = nodes(root, "editText_with_scrollbar")
    if len(inputs) != 1 or inputs[0].get("text", "") not in {
        "", CHAT_INPUT_PLACEHOLDER
    }:
        raise RuntimeError("找不到空的聊天输入框，请检查草稿。")
    tap(inputs[0])
    adb("shell", "input", "keyevent", "KEYCODE_PASTE")
    ready = read_screen()
    require_page(ready, "chat")
    inputs = nodes(ready, "editText_with_scrollbar")
    if len(inputs) != 1 or inputs[0].get("text") != message:
        raise RuntimeError("粘贴结果与指定文本不一致，请检查输入框。")
    send = find_send_button(ready)
    if send is None:
        raise RuntimeError("无法唯一定位发送按钮。")

    tap(send)


def record_apply_attempt(job):
    """在点击沟通前查重并落盘。返回 False 表示该岗位此前已记录。"""
    record = {key: job[key] for key in JOB_FIELDS}
    try:
        with ATTEMPT_LOG.open("a+", encoding="utf-8") as log:
            fcntl.flock(log.fileno(), fcntl.LOCK_EX)
            log.seek(0)
            already_attempted = False
            for line in log:
                entry = json.loads(line)
                if (
                    not line.endswith("\n") or not isinstance(entry, dict)
                    or any(
                        not isinstance(entry.get(key), str) or not entry[key].strip()
                        for key in JOB_FIELDS
                    )
                ):
                    raise ValueError("投递记录格式不完整")
                already_attempted |= all(entry[key] == record[key] for key in JOB_FIELDS)
            if already_attempted:
                return False
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
            log.flush()
            os.fsync(log.fileno())
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"无法核对或写入投递记录，已停止投递。{exc}") from exc
    return True


def apply_job(job, message):
    """从已打开的岗位详情尝试一次沟通，点击发送后结束。

    职位已沟通或已记入尝试记录时跳过。记录写入后，操作失败也保留记录。
    记录写入后发生操作异常时返回 needs_review 和停止阶段。
    """
    root = read_screen()
    require_page(root, "detail")
    button = require_communication_button(root)
    if button.get("text") == "继续沟通":
        return {"page": "detail", "status": "already_contacted"}
    if button.get("enabled") != "true":
        raise RuntimeError("「立即沟通」按钮不可用。")
    if not record_apply_attempt(job):
        return {"page": "detail", "status": "already_attempted"}

    stage = "open_chat"
    try:
        tap(button)
        chat = read_screen()
        stage = "send_message"
        send_chat(chat, message)
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ET.ParseError) as exc:
        return {"status": "needs_review", "stage": stage, "error": str(exc)}
    return {"page": "chat", "status": "send_tapped"}


def back_to_list():
    """从详情或聊天返回列表，最多按三次返回键。"""
    for attempt in range(4):
        page = detect_page(read_screen())
        if page == "list":
            return {"page": "list"}
        if page not in {"chat", "detail"}:
            raise RuntimeError("当前页面无法识别，已停止返回。")
        if attempt == 3:
            break
        adb("shell", "input", "keyevent", "KEYCODE_BACK")
    raise RuntimeError("按了三次返回键，仍未回到职位列表。")


def main():
    """解析命令行参数，输出操作结果并返回进程退出码。"""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="读取当前屏幕的职位")
    listing.add_argument("--next", action="store_true", help="先滑动一次再读取")
    detail = commands.add_parser("detail", help="打开当前屏匹配的职位并读取完整描述")
    apply = commands.add_parser("apply", help="向当前岗位发送固定文案")
    for command in (detail, apply):
        command.add_argument("--job-json", required=True, help="list 返回的单条职位 JSON")
    back = commands.add_parser("back", help="返回并确认职位列表页")
    back.add_argument("--to", choices=("list",), required=True)
    args = parser.parse_args()

    try:
        config = load_config()
        if args.command == "list":
            if args.next:
                scroll_list(config["list_swipe"])
            result = read_list()
        elif args.command == "detail":
            open_job(parse_job(args.job_json))
            result = read_detail(config["detail_swipe"], config["detail_more_scan"])
        elif args.command == "apply":
            result = apply_job(parse_job(args.job_json), config["message"])
        elif args.command == "back":
            result = back_to_list()
        else:
            raise RuntimeError(f"无法处理命令 {args.command!r}。")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if result.get("status") == "needs_review" else 0
    except (OSError, subprocess.TimeoutExpired, ET.ParseError):
        error = "无法读取手机界面，请检查 ADB 连接。"
    except RuntimeError as exc:
        error = str(exc)
    print(json.dumps({"error": error}, ensure_ascii=False), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
