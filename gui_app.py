"""Desktop GUI launcher for Yuketang 2API (雨课堂 OpenAI API 桥接器).

Provides a zero-CLI, zero-click Windows experience:
  1. Click "一键扫码登录（免点对话页）" -> opens system Edge/Chrome -> scan QR code
  2. Automatically discovers ALL AI-enabled courses & resolves conversation IDs
     into %APPDATA%\\Yuketang2API\\config.json (no need to open AI chat or send a message)
  3. Starts local OpenAI-compatible API server (FastAPI + uvicorn)
  4. Switch between imported course models, copy Base URL / API Key / Model, & test chat
"""

from __future__ import annotations

import os
import queue
import socket
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
from typing import Dict, Optional

import httpx
import uvicorn

from app_config import (
    APP_VERSION,
    CONFIG_PATH,
    build_model_map,
    generate_api_key,
    get_agents_list,
    is_auth_ready,
    load_config,
    save_config,
)
from auto_login import capture_login
from server import (
    app as fastapi_app,
    cleanup_all_temp_sessions,
    get_today_usage,
    set_log_callback,
)


def _is_port_already_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except OSError:
        return False


class YuketangGUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"雨课堂 API 桥接器 v{APP_VERSION}")
        self.root.geometry("720x670")
        self.root.minsize(650, 600)

        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._uvicorn_server: Optional[uvicorn.Server] = None
        self._server_thread: Optional[threading.Thread] = None
        self._login_running = False
        self._server_running = False
        self._model_map: Dict[str, Dict] = {}

        self.cfg = load_config()

        self._setup_style()
        self._build_ui()
        set_log_callback(lambda msg: self._ui_queue.put(("log", msg)))

        self._refresh_endpoint_display()
        self._refresh_auth_display()
        self._poll_queue()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        if is_auth_ready(self.cfg):
            self._append_log("检测到已保存的登录凭证，正在自动启动本地服务...")
            self.root.after(400, self._start_server)
        else:
            self._append_log(
                "欢迎使用！点击上方“一键扫码登录（免点对话页）”，微信扫码后将自动导入全部课程 AI 学伴。"
            )

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        for theme in ("vista", "xpnative", "clam"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 13, "bold"))
        style.configure("Sub.TLabel", font=("Microsoft YaHei UI", 9), foreground="#555555")
        style.configure("StatusOk.TLabel", font=("Microsoft YaHei UI", 9, "bold"), foreground="#1a7f37")
        style.configure("StatusWarn.TLabel", font=("Microsoft YaHei UI", 9, "bold"), foreground="#9a6700")
        style.configure("StatusOff.TLabel", font=("Microsoft YaHei UI", 9, "bold"), foreground="#cf222e")
        style.configure("Primary.TButton", font=("Microsoft YaHei UI", 9, "bold"), padding=(12, 6))

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill=tk.BOTH, expand=True)

        # Header
        hdr = ttk.Frame(outer)
        hdr.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(hdr, text="雨课堂 OpenAI API 桥接器", style="Title.TLabel").pack(side=tk.LEFT)
        ttk.Label(hdr, text=f"v{APP_VERSION} · 免点击桥接 + Agent 工具调用", style="Sub.TLabel").pack(
            side=tk.RIGHT, pady=(4, 0)
        )

        # Section 1: Account / QR Login
        auth_box = ttk.LabelFrame(outer, text=" 1. 账号登录（扫码自动导入全部课程 AI 学伴） ", padding=10)
        auth_box.pack(fill=tk.X, pady=(0, 10))

        top_auth = ttk.Frame(auth_box)
        top_auth.pack(fill=tk.X)

        self.auth_status_var = tk.StringVar(value="未登录")
        self.auth_status_lbl = ttk.Label(
            top_auth, textvariable=self.auth_status_var, style="StatusWarn.TLabel"
        )
        self.auth_status_lbl.pack(side=tk.LEFT)

        self.login_btn = ttk.Button(
            top_auth,
            text="一键扫码登录（免点对话页）",
            style="Primary.TButton",
            command=self._start_qr_login,
        )
        self.login_btn.pack(side=tk.RIGHT)

        self.auth_detail_var = tk.StringVar(value="")
        ttk.Label(
            auth_box, textvariable=self.auth_detail_var, style="Sub.TLabel", wraplength=660
        ).pack(fill=tk.X, pady=(6, 0))

        # Section 2: Local API Server
        srv_box = ttk.LabelFrame(outer, text=" 2. 本地 OpenAI 兼容服务 ", padding=10)
        srv_box.pack(fill=tk.X, pady=(0, 10))

        grid = ttk.Frame(srv_box)
        grid.pack(fill=tk.X)
        grid.columnconfigure(1, weight=1)

        srv_cfg = self.cfg.get("server", {})

        ttk.Label(grid, text="端口:").grid(row=0, column=0, sticky=tk.W, padx=(0, 6), pady=3)
        self.port_var = tk.StringVar(value=str(srv_cfg.get("port", 8000)))
        self.port_entry = ttk.Entry(grid, textvariable=self.port_var, width=10)
        self.port_entry.grid(row=0, column=1, sticky=tk.W, pady=3)

        ttk.Label(grid, text="调用间隔(秒):").grid(row=0, column=2, sticky=tk.E, padx=(10, 6), pady=3)
        self.interval_var = tk.StringVar(value=str(srv_cfg.get("min_interval_sec", 3.0)))
        ttk.Entry(grid, textvariable=self.interval_var, width=8).grid(row=0, column=3, sticky=tk.W, pady=3)

        ttk.Label(grid, text="单日上限:").grid(row=0, column=4, sticky=tk.E, padx=(10, 6), pady=3)
        self.limit_var = tk.StringVar(value=str(srv_cfg.get("daily_limit", 80)))
        ttk.Entry(grid, textvariable=self.limit_var, width=8).grid(row=0, column=5, sticky=tk.W, pady=3)

        ttk.Label(grid, text="API Key:").grid(row=1, column=0, sticky=tk.W, padx=(0, 6), pady=3)
        self.apikey_var = tk.StringVar(value=str(srv_cfg.get("api_key", "sk-ykt-local")))
        ttk.Entry(grid, textvariable=self.apikey_var).grid(row=1, column=1, columnspan=3, sticky=tk.EW, pady=3)
        ttk.Button(grid, text="随机生成", width=8, command=self._regen_key).grid(
            row=1, column=4, padx=(6, 0), pady=3
        )
        ttk.Button(
            grid, text="复制", width=6, command=lambda: self._copy(self.apikey_var.get(), "API Key")
        ).grid(row=1, column=5, padx=(4, 0), pady=3)

        # Copyable Base URL & selectable Model Combobox
        info_frame = ttk.Frame(srv_box)
        info_frame.pack(fill=tk.X, pady=(6, 2))
        info_frame.columnconfigure(1, weight=1)

        ttk.Label(info_frame, text="Base URL:").grid(row=0, column=0, sticky=tk.W, padx=(0, 6), pady=2)
        self.baseurl_var = tk.StringVar(value="")
        ttk.Entry(info_frame, textvariable=self.baseurl_var, state="readonly").grid(
            row=0, column=1, sticky=tk.EW, pady=2
        )
        ttk.Button(
            info_frame,
            text="复制",
            width=6,
            command=lambda: self._copy(self.baseurl_var.get(), "Base URL"),
        ).grid(row=0, column=2, padx=(4, 0), pady=2)

        ttk.Label(info_frame, text="Model 名称:").grid(row=1, column=0, sticky=tk.W, padx=(0, 6), pady=2)
        self.model_var = tk.StringVar(value="")
        self.model_combo = ttk.Combobox(
            info_frame, textvariable=self.model_var, state="readonly", values=[]
        )
        self.model_combo.grid(row=1, column=1, sticky=tk.EW, pady=2)
        self.model_combo.bind("<<ComboboxSelected>>", self._on_model_selected)
        ttk.Button(
            info_frame,
            text="复制",
            width=6,
            command=self._copy_selected_model,
        ).grid(row=1, column=2, padx=(4, 0), pady=2)

        self.course_label_var = tk.StringVar(value="当前课程：未登录")
        ttk.Label(
            srv_box, textvariable=self.course_label_var, style="Sub.TLabel", wraplength=660
        ).pack(fill=tk.X, pady=(2, 4))

        # Controls row
        ctrl = ttk.Frame(srv_box)
        ctrl.pack(fill=tk.X, pady=(6, 0))

        self.srv_status_var = tk.StringVar(value="● 服务未启动")
        self.srv_status_lbl = ttk.Label(
            ctrl, textvariable=self.srv_status_var, style="StatusOff.TLabel"
        )
        self.srv_status_lbl.pack(side=tk.LEFT)

        self.quota_var = tk.StringVar(value="今日已用: 0")
        ttk.Label(ctrl, textvariable=self.quota_var, style="Sub.TLabel").pack(
            side=tk.LEFT, padx=(14, 0)
        )

        self.test_btn = ttk.Button(ctrl, text="测试对话", command=self._test_chat, state=tk.DISABLED)
        self.test_btn.pack(side=tk.RIGHT, padx=(6, 0))

        self.toggle_btn = ttk.Button(ctrl, text="启动服务", command=self._toggle_server)
        self.toggle_btn.pack(side=tk.RIGHT)

        # Section 3: Logs
        log_box = ttk.LabelFrame(outer, text=" 3. 运行日志 ", padding=8)
        log_box.pack(fill=tk.BOTH, expand=True)

        self.log_text = scrolledtext.ScrolledText(
            log_box,
            height=12,
            font=("Consolas", 9),
            wrap=tk.WORD,
            state=tk.DISABLED,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

        footer = ttk.Frame(outer)
        footer.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(footer, text=f"配置文件: {CONFIG_PATH}", style="Sub.TLabel").pack(side=tk.LEFT)
        ttk.Button(footer, text="打开配置目录", command=self._open_data_dir).pack(side=tk.RIGHT)

    def _append_log(self, msg: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, msg + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _copy(self, value: str, label: str) -> None:
        if not value or value.startswith("（"):
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        self._append_log(f"已复制 {label}: {value}")

    def _copy_selected_model(self) -> None:
        selected = self.model_var.get().strip()
        if selected in self._model_map:
            self._copy(selected, "Model 名称")

    def _on_model_selected(self, _event=None) -> None:
        self._update_selected_course_label()
        self._refresh_auth_display()

    def _regen_key(self) -> None:
        self.apikey_var.set(generate_api_key())
        self._save_server_settings()
        self._append_log("已生成新的本地 API Key 并保存。")

    def _open_data_dir(self) -> None:
        try:
            os.startfile(str(CONFIG_PATH.parent))
        except Exception as exc:
            messagebox.showerror("错误", str(exc))

    def _save_server_settings(self) -> bool:
        try:
            port = int(self.port_var.get().strip())
            if not (1 <= port <= 65535):
                raise ValueError("端口必须在 1-65535 之间")
            min_interval = float(self.interval_var.get().strip())
            if min_interval < 0:
                raise ValueError("调用间隔不能为负数")
            daily_limit = int(self.limit_var.get().strip())
            if daily_limit < 0:
                raise ValueError("单日上限不能为负数")
        except ValueError as exc:
            messagebox.showerror("参数错误", str(exc))
            return False

        self.cfg = load_config()
        self.cfg["server"].update(
            {
                "host": "127.0.0.1",
                "port": port,
                "api_key": self.apikey_var.get().strip(),
                "min_interval_sec": min_interval,
                "daily_limit": daily_limit,
            }
        )
        save_config(self.cfg)
        self._refresh_endpoint_display()
        return True

    def _update_selected_course_label(self) -> None:
        agents = get_agents_list(self.cfg)
        selected = self.model_var.get().strip()
        info = self._model_map.get(selected)
        if info:
            mode_text = "深度思考" if info.get("is_thinking") else "快速模式"
            course_name = info.get("course_name") or f"课程-{info.get('classroom_id')}"
            self.course_label_var.set(
                f"当前课程：{course_name}（{mode_text} · 共导入 {len(agents)} 门课 / {len(self._model_map)} 个模型）"
            )
        elif agents:
            self.course_label_var.set(f"当前课程：共导入 {len(agents)} 门课")
        else:
            self.course_label_var.set("当前课程：未登录（登录后自动生成全部课程模型）")

    def _refresh_auth_display(self) -> None:
        self.cfg = load_config()
        auth = self.cfg.get("auth", {})
        agents = get_agents_list(self.cfg)
        if is_auth_ready(self.cfg) and agents:
            self.auth_status_var.set(f"● 已登录雨课堂（已导入 {len(agents)} 门课程 AI 学伴）")
            self.auth_status_lbl.configure(style="StatusOk.TLabel")
            self.login_btn.configure(text="重新扫码同步课程")
            selected_info = self._model_map.get(self.model_var.get().strip()) or agents[0]
            conv = selected_info.get("conversation_id")
            self.auth_detail_var.set(
                f"课程：{selected_info.get('course_name', '-')}  |  "
                f"学校ID: {selected_info.get('university_id') or auth.get('university_id') or '-'}  |  "
                f"课程ID: {selected_info.get('classroom_id')}  |  "
                f"智能体ID: {selected_info.get('agent_id')}  |  "
                f"会话ID: {conv if conv is not None else '调用时自动创建'}  |  "
                f"同步时间: {auth.get('captured_at')}"
            )
        else:
            self.auth_status_var.set("● 尚未登录")
            self.auth_status_lbl.configure(style="StatusWarn.TLabel")
            self.login_btn.configure(text="一键扫码登录（免点对话页）")
            self.auth_detail_var.set(
                "点击右侧按钮弹出浏览器，微信扫码登录雨课堂即可自动导入全部课程 AI 学伴（无需点开 AI 对话页，也无需发消息）。"
            )

    def _refresh_endpoint_display(self) -> None:
        self.cfg = load_config()
        port = self.port_var.get().strip() or "8000"
        self.baseurl_var.set(f"http://127.0.0.1:{port}/v1")

        self._model_map = build_model_map(self.cfg)
        model_names = list(self._model_map.keys())
        current = self.model_var.get().strip()
        self.model_combo["values"] = model_names
        if model_names:
            if current not in self._model_map:
                self.model_var.set(model_names[0])
        else:
            self.model_var.set("（登录后自动生成）")

        self._update_selected_course_label()
        limit = int(self.cfg.get("server", {}).get("daily_limit", 80))
        self.quota_var.set(f"今日已用: {get_today_usage()}/{limit}")

    def _start_qr_login(self) -> None:
        if self._login_running:
            return
        self._login_running = True
        self.login_btn.configure(state=tk.DISABLED, text="等待扫码中...")
        self._append_log("----------------------------------------")
        self._append_log("正在拉起浏览器进行微信扫码登录...")

        def worker() -> None:
            try:
                capture_login(on_status=lambda m: self._ui_queue.put(("log", m)))
                self._ui_queue.put(("login_ok", None))
            except Exception as exc:
                self._ui_queue.put(("login_err", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _toggle_server(self) -> None:
        if self._server_running:
            self._stop_server()
        else:
            self._start_server()

    def _start_server(self) -> None:
        if self._server_running:
            return
        if not self._save_server_settings():
            return
        port = int(self.cfg["server"]["port"])
        if _is_port_already_listening(port):
            msg = (
                f"127.0.0.1:{port} 已被其他程序（如 WSL 旧进程）占用！\n"
                "请先关闭占用程序，或在上方改用其他端口（如 8001）。"
            )
            self._append_log(f"[端口冲突] {msg.replace(chr(10), ' ')}")
            messagebox.showwarning("端口被占用", msg)
            return
        config = uvicorn.Config(
            app=fastapi_app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            log_config=None,
            access_log=False,
        )
        server = uvicorn.Server(config)
        self._uvicorn_server = server
        self._server_running = True
        self.toggle_btn.configure(text="停止服务")
        self.test_btn.configure(state=tk.NORMAL)
        self.port_entry.configure(state=tk.DISABLED)
        self.srv_status_var.set(f"● 服务运行中 (127.0.0.1:{port})")
        self.srv_status_lbl.configure(style="StatusOk.TLabel")
        self._append_log(f"本地 API 服务已启动：http://127.0.0.1:{port}/v1")

        def run_srv() -> None:
            try:
                server.run()
            except Exception as exc:
                self._ui_queue.put(("log", f"[服务异常] {exc}"))
            finally:
                self._ui_queue.put(("server_stopped", None))

        self._server_thread = threading.Thread(target=run_srv, daemon=True)
        self._server_thread.start()

    def _stop_server(self) -> None:
        if self._uvicorn_server:
            self._uvicorn_server.should_exit = True
        threading.Thread(target=cleanup_all_temp_sessions, daemon=True).start()
        self._append_log("正在停止本地 API 服务...")

    def _test_chat(self) -> None:
        if not self._server_running:
            messagebox.showinfo("提示", "请先启动服务。")
            return
        if not is_auth_ready(load_config()):
            messagebox.showinfo("提示", "请先扫码登录雨课堂。")
            return
        self._save_server_settings()
        port = int(self.cfg["server"]["port"])
        api_key = self.cfg["server"]["api_key"]
        selected = self.model_var.get().strip()
        model = selected if selected in self._model_map else (next(iter(self._model_map.keys()), ""))

        self.test_btn.configure(state=tk.DISABLED)
        self._append_log(f"正在使用模型 {model} 发送测试请求：“用一句话打个招呼”...")

        def worker() -> None:
            try:
                headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
                with httpx.Client(trust_env=False, timeout=90.0) as client:
                    resp = client.post(
                        f"http://127.0.0.1:{port}/v1/chat/completions",
                        headers=headers,
                        json={
                            "model": model,
                            "messages": [{"role": "user", "content": "用一句话打个招呼"}],
                            "stream": False,
                        },
                    )
                if resp.status_code != 200:
                    self._ui_queue.put(("log", f"[测试失败] HTTP {resp.status_code}: {resp.text[:240]}"))
                else:
                    data = resp.json()
                    reply = data["choices"][0]["message"].get("content", "")
                    self._ui_queue.put(("log", f"[测试成功] 智能体回复: {reply}"))
            except Exception as exc:
                self._ui_queue.put(("log", f"[测试异常] {exc}"))
            finally:
                self._ui_queue.put(("test_done", None))

        threading.Thread(target=worker, daemon=True).start()

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "log":
                    self._append_log(str(payload))
                    self._refresh_endpoint_display()
                elif kind == "login_ok":
                    self._login_running = False
                    self.login_btn.configure(state=tk.NORMAL, text="重新扫码同步课程")
                    self._refresh_endpoint_display()
                    self._refresh_auth_display()
                    agents = get_agents_list(self.cfg)
                    if not self._server_running:
                        self._start_server()
                    messagebox.showinfo(
                        "登录成功",
                        f"已自动导入 {len(agents)} 门课程的 AI 学伴！\n"
                        "现在可以直接在下拉框选择模型，或将 Base URL、API Key 和 Model 填入第三方客户端使用。",
                    )
                elif kind == "login_err":
                    self._login_running = False
                    self.login_btn.configure(state=tk.NORMAL, text="一键扫码登录（免点对话页）")
                    self._append_log(f"[登录未完成] {payload}")
                    messagebox.showwarning("登录未完成", str(payload))
                elif kind == "server_stopped":
                    self._server_running = False
                    self._uvicorn_server = None
                    self.toggle_btn.configure(text="启动服务")
                    self.test_btn.configure(state=tk.DISABLED)
                    self.port_entry.configure(state=tk.NORMAL)
                    self.srv_status_var.set("● 服务未启动")
                    self.srv_status_lbl.configure(style="StatusOff.TLabel")
                    self._append_log("本地 API 服务已停止。")
                elif kind == "test_done":
                    self.test_btn.configure(state=tk.NORMAL if self._server_running else tk.DISABLED)
                    self._refresh_endpoint_display()
                    self._refresh_auth_display()
        except queue.Empty:
            pass
        self.root.after(150, self._poll_queue)

    def _on_close(self) -> None:
        if self._uvicorn_server:
            self._uvicorn_server.should_exit = True
        t = threading.Thread(target=cleanup_all_temp_sessions, daemon=True)
        t.start()
        t.join(timeout=1.5)
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    YuketangGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
