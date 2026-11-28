import os
import threading
import uuid

from flask import request, redirect, url_for

from . import bp
from .helpers import fls_control_script, delayed_restart_panel, delayed_stop_panel

from ...ui.layout import layout
from ...ui.components import page_header_card
from ...utils import h
from ...paths import BASE_DIR
from ... import instance_identity, panel_control


def _managed_control(action):
    identity = instance_identity.current_instance()
    if identity["status"] == "unmanaged":
        return None
    title = "重启面板" if action == "restart" else "停止面板"
    try:
        operation, _ = panel_control.submit_request({
            "request_id": uuid.uuid4().hex, "action": action, "confirm": True,
            "expected_instance_id": identity["instance_id"], "expected_boot_id": identity["boot_id"],
        })
    except panel_control.ControlError as exc:
        body = page_header_card(title, help_html=h(str(exc)),
                                actions_html='<a class="btn btn-gray" href="/">返回仪表盘</a>')
        return layout(title, "about", body), exc.status
    body = page_header_card(
        title,
        help_html=("控制请求已保存，断开连接不代表已完成。<br>请求标识：<code>"
                   + h(operation["request_id"]) + "</code>"),
        actions_html='<a class="btn btn-gray" href="/">返回仪表盘</a>',
    )
    return layout(title, "about", body), 202


def _control_start_failure(title, action, exc):
    body = page_header_card(
        title,
        help_html=(
            '<span style="color:#dc2626;font-weight:800;">'
            f"控制线程启动失败：{h(exc)}。未执行面板操作，请修复运行环境后重试。"
            "</span>"
        ),
        actions_html=(
            f'<form method="post" action="{h(action)}">'
            '<button class="btn btn-primary" type="submit">重试</button></form>'
            '<a class="btn btn-gray" href="/">返回仪表盘</a>'
        ),
    )
    return layout(title, "dashboard", body), 503


@bp.route("/about/restart-panel", methods=["GET", "POST"])
def about_restart_panel():
    if request.method == "GET":
        return redirect(url_for("dashboard.dashboard"))

    managed = _managed_control("restart")
    if managed is not None:
        return managed

    script = fls_control_script()

    if not script.exists():
        body = page_header_card(
            "重启失败",
            help_html=f"""
        <span style="color:#dc2626;font-weight:800;">未找到 FLS 控制脚本：{h(script)}</span><br>
        Windows 请确认存在：<code>{h(BASE_DIR / "fls.bat")}</code> 或 <code>{h(BASE_DIR / "fls.ps1")}</code><br>
        Linux / Termux 请确认存在：<code>{h(BASE_DIR / "fls.sh")}</code><br>
        下一步：补齐控制脚本后返回仪表盘重试。
""",
            actions_html='<a class="btn btn-gray" href="/">返回仪表盘</a>',
        )
        return layout("重启失败", "about", body), 400

    try:
        th = threading.Thread(
            target=delayed_restart_panel,
            daemon=True,
            name="fls-panel-restart",
        )
        th.start()
    except Exception as exc:
        return _control_start_failure("重启失败", "/about/restart-panel", exc)

    body = page_header_card(
        "正在重启面板",
        help_html=f"""
        面板将在 1 秒后执行自重启。<br>
        系统类型：<code>{h(os.name)}</code><br>
        当前面板 PID：<code>{h(os.getpid())}</code><br>
        控制脚本：<code>{h(script)}</code>
""",
        actions_html="""
<a class="btn btn-primary" href="/">返回仪表盘</a>
<a class="btn btn-blue" href="/logfile/fls-manager-daemon.log?back=/">查看面板日志</a>
""",
    ) + """

<script>
setTimeout(function(){
    location.href = "/";
}, 10000);
</script>
"""
    return layout("正在重启面板", "dashboard", body)


@bp.route("/about/stop-panel", methods=["GET", "POST"])
def about_stop_panel():
    if request.method == "GET":
        return redirect(url_for("dashboard.dashboard"))

    managed = _managed_control("stop")
    if managed is not None:
        return managed

    script = fls_control_script()

    if not script.exists():
        body = page_header_card(
            "停止失败",
            help_html=f"""
        <span style="color:#dc2626;font-weight:800;">未找到 FLS 控制脚本：{h(script)}</span><br>
        Windows 请确认存在：<code>{h(BASE_DIR / "fls.bat")}</code> 或 <code>{h(BASE_DIR / "fls.ps1")}</code><br>
        Linux / Termux 请确认存在：<code>{h(BASE_DIR / "fls.sh")}</code><br>
        下一步：补齐控制脚本后返回仪表盘重试。
""",
            actions_html='<a class="btn btn-gray" href="/">返回仪表盘</a>',
        )
        return layout("停止失败", "about", body), 400

    try:
        th = threading.Thread(
            target=delayed_stop_panel,
            daemon=True,
            name="fls-panel-stop",
        )
        th.start()
    except Exception as exc:
        return _control_start_failure("停止失败", "/about/stop-panel", exc)

    body = page_header_card(
        "正在停止面板",
        help_html=f"""
        面板将在 1 秒后停止。<br>
        系统类型：<code>{h(os.name)}</code><br>
        当前面板 PID：<code>{h(os.getpid())}</code><br>
        控制脚本：<code>{h(script)}</code><br>
        停止后需要你手动重新启动面板，或等待系统自启服务拉起。
""",
        actions_html='<a class="btn btn-blue" href="/logfile/fls-manager-daemon.log?back=/">查看面板日志</a>',
    )
    return layout("正在停止面板", "dashboard", body)
