#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""iCloudx 下载工具 —— icloudpd 的简易图形启动器。

界面只用 tkinter/ttk 原生通用控件，不依赖任何自绘外观，跨平台显示系统默认样式。

1. 填写 iCloud 账号、密码、选区、保存目录、自定义参数
2. 使用 .app（或 exe）同级目录下对应系统的 icloudpd 可执行文件（不打包，方便独立换版本）
3. 默认参数来自配置文件（界面不显示，可在「调试查看」里看）
4. 构建完整命令并运行，实时显示且自动保存日志
5. 运行中出现双重认证提示时，在界面上输入验证码回传给子进程
6. 配置文件导入/导出；配置按用户名标识保存副本
"""

import json
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

IS_FROZEN = bool(getattr(sys, "frozen", False))

if IS_FROZEN:
    exe_path = Path(sys.executable).resolve()
    BUNDLE_DIR = exe_path.parent
    if sys.platform == "darwin":
        # sys.executable = iCloudx.app/Contents/MacOS/iCloudx
        # 主程序不打包进 .app，只从 .app 的上一级目录（同级）读取
        APP_DIR = BUNDLE_DIR.parent.parent.parent
    else:
        # Windows: 配置/日志/外置主程序都放在 exe 所在目录
        APP_DIR = BUNDLE_DIR
else:
    BUNDLE_DIR = Path(__file__).resolve().parent
    APP_DIR = BUNDLE_DIR

CONFIG_PATH = APP_DIR / "iCloudx-config.json"
LOG_DIR = APP_DIR / "iCloudx-logs"
DEFAULT_ARGS = "--live-photo-mov-filename-policy original --log-level info --no-progress-bar"
SUCCESS_MARKER = "All photos and videos have been downloaded"

BIN_NAME = "iCloudpd-Win.exe" if os.name == "nt" else "iCloudpd-Mac"
DEFAULT_CONFIG = {
    "domain": "cn",
    "username": "",
    "default_args": DEFAULT_ARGS,
    "custom_args": "",
    "directory": "",
    "binary_path": "",
    "remember_password": False,
    "password": "",
}

# 子进程要输入 2FA 时打印的提示，匹配这些字样就打开输入区
TWO_FA_HINTS = (
    "two-factor authentication code",
    "two factor authentication code",
    "verification code",
    "device index",
    "双重认证代码",
    "验证码",
)


# ---------- 与界面无关的核心逻辑（可单独测试） ----------

def default_binary_path():
    """主程序始终放在 .app（或脚本）同级目录，便于随时替换版本。"""
    return str(APP_DIR / BIN_NAME)


def parse_args(text):
    """把参数输入框的字符串拆成参数列表，兼容 Windows 的引号写法。"""
    text = (text or "").strip()
    if not text:
        return []
    if os.name == "nt":
        parts = shlex.split(text, posix=False)
        cleaned = []
        for part in parts:
            if len(part) >= 2 and part[0] == part[-1] and part[0] in ("'", '"'):
                part = part[1:-1]
            cleaned.append(part)
        return cleaned
    return shlex.split(text)


def build_command(binary, domain, username, password, directory, default_args, custom_args):
    """按约定顺序构建完整运行指令。"""
    cmd = [binary, "--domain", domain]
    cmd += parse_args(default_args)
    cmd += ["--username", username, "--password", password, "--directory", directory]
    cmd += parse_args(custom_args)
    return cmd


def format_command(cmd, mask_password=True):
    """生成可读的命令行文本；密码默认打码，避免泄露到日志。"""
    shown = []
    i = 0
    while i < len(cmd):
        part = cmd[i]
        if mask_password and part == "--password" and i + 1 < len(cmd):
            shown += ["--password", "********"]
            i += 2
            continue
        shown.append(part)
        i += 1
    if os.name == "nt":
        return subprocess.list2cmdline(shown)
    return shlex.join(shown)


def valid_username(value):
    """邮箱，或带国际区号的手机号（如 +8613800138000）。"""
    text = (value or "").strip()
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text) or
                re.fullmatch(r"\+\d{7,15}", text))


def username_key(value):
    """把用户名转成可作文件名的标识。"""
    key = re.sub(r"[^A-Za-z0-9_.@+-]", "_", (value or "").strip())
    return (key or "icloudx")[:60]


def looks_like_2fa_prompt(text):
    low = (text or "").lower()
    return any(hint in low for hint in TWO_FA_HINTS)


def load_config(path=CONFIG_PATH):
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            cfg.update({key: value for key, value in data.items() if key in DEFAULT_CONFIG})
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg, path=CONFIG_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(cfg, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


class Runner(threading.Thread):
    """后台运行 icloudpd：实时读输出、自动保存日志、支持回传 2FA 输入。"""

    def __init__(self, cmd, log_path, message_queue):
        super().__init__(daemon=True)
        self.cmd = cmd
        self.log_path = log_path
        self.messages = message_queue
        self.process = None
        self._lock = threading.Lock()
        self._prompted = False
        self.succeeded = False

    def send_input(self, text):
        """把界面输入的验证码送进子进程的标准输入。"""
        with self._lock:
            proc = self.process
            if proc and proc.poll() is None and proc.stdin:
                try:
                    proc.stdin.write(text.rstrip("\r\n") + "\n")
                    proc.stdin.flush()
                    return True
                except (OSError, ValueError):
                    pass
        return False

    def stop(self):
        with self._lock:
            if self.process and self.process.poll() is None:
                try:
                    self.process.terminate()
                except OSError:
                    pass

    def _emit(self, log_file, line):
        if not line:
            return
        stamp = datetime.now().strftime("%H:%M:%S")
        log_file.write(f"[{stamp}] {line}\n")
        log_file.flush()
        self.messages.put(("log", line))
        if not self.succeeded and SUCCESS_MARKER.lower() in line.lower():
            self.succeeded = True
            self.messages.put(("success", True))

    def run(self):
        buffer = ""
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            with open(self.log_path, "a", encoding="utf-8") as log_file:
                log_file.write(f"\n===== 运行于 {datetime.now():%Y-%m-%d %H:%M:%S} =====\n")
                log_file.write(f"命令: {format_command(self.cmd)}\n")
                log_file.flush()
                with self._lock:
                    self.process = subprocess.Popen(
                        self.cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                        env=env,
                        creationflags=creationflags,
                    )
                assert self.process.stdout is not None
                # input() 的提示不带换行，readline() 会卡住直到进程退出，
                # 所以逐字符读：既能在提示出现时立刻通知界面，也不漏日志。
                while True:
                    char = self.process.stdout.read(1)
                    if char == "":
                        break
                    buffer += char
                    if char in "\r\n":
                        self._emit(log_file, buffer.rstrip("\r\n"))
                        buffer = ""
                        self._prompted = False   # 换行后允许下一次输入提示
                    elif not self._prompted and looks_like_2fa_prompt(buffer):
                        # 提示不带换行，先通知界面；buffer 留到换行时整行写日志
                        self._prompted = True
                        self.messages.put(("prompt2fa", "请输入双重认证验证码，或输入 a 发送短信验证码"))
                if buffer.strip():
                    self._emit(log_file, buffer.rstrip("\r\n"))
                return_code = self.process.wait()
                log_file.write(f"进程退出，返回码: {return_code}\n")
                log_file.flush()
            self.messages.put(("done", return_code))
        except Exception as exc:  # 启动失败也要反馈到界面
            self.messages.put(("error", str(exc)))
            self.messages.put(("done", -1))


# ---------- 图形界面：只用 ttk 原生通用控件 ----------

class ICloudxApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("iCloudx 下载工具")
        self.geometry("820x350")
        self.minsize(760, 320)

        self.messages = queue.Queue()
        self.runner = None
        self.current_log = None
        self.current_success = False
        self.user_stopped = False
        self.password_visible = False
        self.default_args = DEFAULT_ARGS   # 默认参数只从配置文件读，不在界面显示

        self.var_user = tk.StringVar()
        self.var_domain = tk.StringVar(value="cn")
        self.var_password = tk.StringVar()
        self.var_directory = tk.StringVar(value=str(APP_DIR))   # 默认当前目录
        self.var_binary = tk.StringVar(value=default_binary_path())
        self.var_custom_args = tk.StringVar()
        self.var_remember = tk.BooleanVar(value=False)
        self.var_2fa = tk.StringVar()
        self.var_status = tk.StringVar(value="就绪")

        self._build_ui()
        self._load_into_ui(load_config())
        self.after(120, self._poll_messages)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ----- 界面搭建 -----

    def _group(self, parent, text, row):
        box = ttk.LabelFrame(parent, text=text, padding=6)
        box.grid(row=row, column=0, sticky="ew", pady=(0, 6))
        return box

    def _build_ui(self):
        main = ttk.Frame(self, padding=(10, 8))
        main.pack(fill=tk.BOTH, expand=True)
        main.columnconfigure(0, weight=1)

        # 账号与选区
        account = self._group(main, "账号与选区", 0)
        for col in (1, 5):
            account.columnconfigure(col, weight=1)
        ttk.Label(account, text="用户名").grid(row=0, column=0, sticky="w", padx=(0, 4))
        ttk.Entry(account, textvariable=self.var_user, width=20).grid(row=0, column=1, sticky="ew", padx=(0, 10))
        ttk.Label(account, text="选区").grid(row=0, column=2, sticky="w", padx=(0, 4))
        self.combo_domain = ttk.Combobox(account, textvariable=self.var_domain,
                                         values=["cn", "com"], state="readonly", width=6)
        self.combo_domain.grid(row=0, column=3, padx=(0, 10))
        ttk.Label(account, text="密码").grid(row=0, column=4, sticky="w", padx=(0, 4))
        self.entry_password = ttk.Entry(account, textvariable=self.var_password, show="•", width=16)
        self.entry_password.grid(row=0, column=5, sticky="ew", padx=(0, 6))
        self.btn_password = ttk.Button(account, text="显示", command=self._toggle_password, width=5)
        self.btn_password.grid(row=0, column=6, padx=(0, 8))
        ttk.Checkbutton(account, text="记住密码", variable=self.var_remember).grid(row=0, column=7, sticky="w")

        # 路径
        paths = self._group(main, "路径", 1)
        paths.columnconfigure(1, weight=1)
        ttk.Label(paths, text="保存目录").grid(row=0, column=0, sticky="w", padx=(0, 4), pady=3)
        ttk.Entry(paths, textvariable=self.var_directory, width=40).grid(row=0, column=1, sticky="ew", padx=(0, 6), pady=3)
        ttk.Button(paths, text="浏览…", command=self._choose_directory, width=8).grid(row=0, column=2, pady=3)
        ttk.Label(paths, text="主程序").grid(row=1, column=0, sticky="w", padx=(0, 4), pady=3)
        ttk.Entry(paths, textvariable=self.var_binary, width=40).grid(row=1, column=1, sticky="ew", padx=(0, 6), pady=3)
        ttk.Button(paths, text="更改…", command=self._choose_binary, width=8).grid(row=1, column=2, pady=3)
        ttk.Button(paths, text="自动检测", command=self._reset_binary, width=10).grid(row=1, column=3, padx=(6, 0), pady=3)

        # 自定义参数
        params = self._group(main, "自定义参数（默认参数来自配置文件）", 2)
        params.columnconfigure(0, weight=1)
        ttk.Entry(params, textvariable=self.var_custom_args, width=40).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.btn_debug = ttk.Button(params, text="调试查看", command=self._show_debug, width=10)
        self.btn_debug.grid(row=0, column=1)

        # 操作
        actions = self._group(main, "操作", 3)
        specs = (
            ("开始运行", self._on_run),
            ("停止", self._on_stop),
            ("打开保存目录", self._open_save_dir),
            ("保存配置", self._save_config),
            ("导入配置", self._import_config),
            ("导出配置", self._export_config),
            ("日志目录", self._open_log_dir),
            ("清空日志", self._clear_log),
        )
        for i, (label, command) in enumerate(specs):
            button = ttk.Button(actions, text=label, command=command)
            button.grid(row=0, column=i, padx=(0, 5), sticky="w")
            if label == "开始运行":
                self.btn_run = button
            elif label == "停止":
                self.btn_stop = button
                self.btn_stop.configure(state="disabled")

        # 双重认证：只在需要输入时出现
        prompt_frame = ttk.LabelFrame(main, text="双重认证", padding=6)
        prompt_frame.grid(row=4, column=0, sticky="ew", pady=(0, 6))
        prompt_frame.columnconfigure(1, weight=1)
        ttk.Label(prompt_frame, text="验证码").grid(row=0, column=0, sticky="w", padx=(0, 4))
        self.entry_2fa = ttk.Entry(prompt_frame, textvariable=self.var_2fa, width=24)
        self.entry_2fa.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        self.entry_2fa.bind("<Return>", lambda _: self._send_2fa())
        ttk.Button(prompt_frame, text="发送", command=lambda: self._send_2fa(), width=6).grid(row=0, column=2, padx=(0, 5))
        ttk.Button(prompt_frame, text="发短信 (a)", command=lambda: self._send_2fa("a"), width=12).grid(row=0, column=3)
        prompt_frame.grid_remove()
        self.prompt_frame = prompt_frame

        # 实时日志：运行时才出现
        log_frame = ttk.LabelFrame(main, text="运行日志", padding=6)
        log_frame.grid(row=5, column=0, sticky="nsew")
        main.rowconfigure(5, weight=1)
        self.log_text = scrolledtext.ScrolledText(log_frame, height=12, wrap=tk.WORD)
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.log_text.configure(state="disabled")
        log_frame.grid_remove()
        self.log_frame = log_frame

        # 状态栏
        status = ttk.Frame(main)
        status.grid(row=6, column=0, sticky="ew", pady=(4, 0))
        ttk.Label(status, textvariable=self.var_status).pack(side=tk.LEFT)
        ttk.Label(status, text=str(CONFIG_PATH)).pack(side=tk.RIGHT)

    # ----- 配置 -----

    def _load_into_ui(self, cfg):
        self.var_user.set(cfg.get("username", ""))
        self.var_domain.set(cfg.get("domain", "cn"))
        self.var_password.set(cfg.get("password", ""))
        self.var_remember.set(bool(cfg.get("remember_password", False)))
        self.var_directory.set(cfg.get("directory") or str(APP_DIR))
        self.var_binary.set(cfg.get("binary_path") or default_binary_path())
        self.default_args = cfg.get("default_args", DEFAULT_ARGS)
        self.var_custom_args.set(cfg.get("custom_args", ""))

    def _collect_config(self):
        return {
            "domain": self.var_domain.get().strip().split()[-1],
            "username": self.var_user.get().strip(),
            "default_args": self.default_args,
            "custom_args": self.var_custom_args.get().strip(),
            "directory": self.var_directory.get().strip(),
            "binary_path": self.var_binary.get().strip() if self.var_binary.get().strip() != default_binary_path() else "",
            "remember_password": bool(self.var_remember.get()),
            "password": self.var_password.get() if self.var_remember.get() else "",
        }

    def _save_config(self, notify=True):
        try:
            cfg = self._collect_config()
            save_config(cfg)
            save_config(cfg, CONFIG_PATH.parent / f"iCloudx-{username_key(cfg['username'])}.json")
            if notify:
                self.var_status.set(f"配置已保存：{CONFIG_PATH}")
        except OSError as exc:
            messagebox.showerror("保存失败", str(exc))

    def _import_config(self):
        path = filedialog.askopenfilename(title="导入配置文件", filetypes=[("JSON", "*.json"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError("配置文件内容不是对象")
        except (OSError, ValueError) as exc:
            messagebox.showerror("导入失败", str(exc))
            return
        self._load_into_ui(load_config(Path(path)))
        self.var_status.set(f"已导入配置：{path}")

    def _export_config(self):
        initial = f"iCloudx-{username_key(self.var_user.get())}.json"
        path = filedialog.asksaveasfilename(title="导出配置文件", initialfile=initial,
                                            defaultextension=".json",
                                            filetypes=[("JSON", "*.json"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            save_config(self._collect_config(), Path(path))
            self.var_status.set(f"已导出配置：{path}")
        except OSError as exc:
            messagebox.showerror("导出失败", str(exc))

    # ----- 辅助操作 -----

    def _toggle_password(self):
        self.password_visible = not self.password_visible
        self.entry_password.configure(show="" if self.password_visible else "•")
        self.btn_password.configure(text="隐藏" if self.password_visible else "显示")

    def _show_debug(self):
        window = tk.Toplevel(self)
        window.title("调试查看")
        window.geometry("760x320")
        text = scrolledtext.ScrolledText(window, wrap=tk.WORD)
        text.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        info = (
            f"默认参数（来自配置文件）：\n{self.default_args}\n\n"
            f"完整命令（密码已隐藏）：\n{format_command(self._preview_command())}\n\n"
            f"配置文件：{CONFIG_PATH}\n日志目录：{LOG_DIR}\n"
        )
        text.insert(tk.END, info)
        text.configure(state="disabled")
        ttk.Button(window, text="关闭", command=window.destroy, width=10).pack(pady=(0, 10))

    def _open_path(self, path):
        target = str(path)
        if os.name == "nt":
            os.startfile(target)  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])

    def _open_save_dir(self):
        path = self.var_directory.get().strip()
        if not path or not Path(path).is_dir():
            messagebox.showwarning("目录不可用", f"保存目录不存在或为空：\n{path or '（空）'}")
            return
        self._open_path(path)

    def _open_log_dir(self):
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self._open_path(LOG_DIR)

    # ----- 目录与命令 -----

    def _choose_directory(self):
        path = filedialog.askdirectory(title="选择 iCloud 照片保存目录")
        if path:
            self.var_directory.set(path)

    def _choose_binary(self):
        path = filedialog.askopenfilename(title="选择 icloudpd 主程序")
        if path:
            self.var_binary.set(path)

    def _reset_binary(self):
        self.var_binary.set(default_binary_path())

    def _preview_command(self):
        cfg = self._collect_config()
        return build_command(cfg["binary_path"] or default_binary_path(), cfg["domain"],
                             cfg["username"], cfg["password"] or "<密码>", cfg["directory"] or "<目录>",
                             cfg["default_args"], cfg["custom_args"])

    def _build_current_command(self):
        cfg = self._collect_config()
        return build_command(cfg["binary_path"] or default_binary_path(), cfg["domain"],
                             cfg["username"], cfg["password"], cfg["directory"],
                             cfg["default_args"], cfg["custom_args"])

    # ----- 运行与日志 -----

    def _append_log(self, text):
        self.log_text.configure(state="normal")
        at_bottom = self.log_text.yview()[1] > 0.95
        self.log_text.insert(tk.END, text + "\n")
        if at_bottom:
            self.log_text.see(tk.END)
        self.log_text.configure(state="disabled")

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state="disabled")

    def _on_run(self):
        cfg = self._collect_config()
        if not valid_username(cfg["username"]):
            messagebox.showwarning(
                "用户名格式不对",
                "用户名须为邮箱地址，或带区号的手机号。\n例如：name@example.com 或 +8613800138000",
            )
            return
        if not cfg["password"]:
            messagebox.showwarning("缺少信息", "请填写 iCloud 密码")
            return
        if not cfg["directory"]:
            messagebox.showwarning("缺少信息", "请选择保存目录")
            return
        binary = cfg["binary_path"] or default_binary_path()
        if not binary.strip():
            messagebox.showwarning("缺少信息", "请设置主程序路径")
            return
        if not Path(binary).is_file():
            messagebox.showerror(
                "找不到主程序",
                f"找不到可执行文件：\n{binary}\n"
                f"请把 {BIN_NAME} 放在「iCloudx 下载工具」同级目录，或点「更改…」手动选择。",
            )
            return

        cmd = self._build_current_command()
        self.current_log = LOG_DIR / f"icloudx-{datetime.now():%Y%m%d-%H%M%S}.log"
        self.current_success = False
        self.user_stopped = False
        self._clear_log()
        self.log_frame.grid()                  # 运行时才显示日志区
        self.prompt_frame.grid_remove()
        self.geometry("820x620")
        self._append_log(f"> {format_command(cmd)}")
        self._append_log(f"> 日志文件：{self.current_log}")
        self._save_config(notify=False)       # 每次运行顺便更新默认配置
        self.var_status.set(f"运行中… 日志：{self.current_log}")
        self.btn_run.configure(state="disabled")
        self.btn_stop.configure(state="normal")

        self.runner = Runner(cmd, self.current_log, self.messages)
        self.runner.start()

    def _on_stop(self):
        if self.runner:
            self.user_stopped = True
            self.runner.stop()
            self._append_log("> 已发送停止信号，等待进程退出…")
            self.var_status.set("正在停止…")

    def _send_2fa(self, preset=None):
        value = preset if preset is not None else self.var_2fa.get().strip()
        if not value:
            return
        if not self.runner or not self.runner.send_input(value):
            messagebox.showwarning("无法发送", "进程已结束或不在等待输入")
            return
        self.var_2fa.set("")
        self.prompt_frame.grid_remove()
        self.var_status.set("已发送验证码，等待 icloudpd 继续…")

    def _poll_messages(self):
        retry = False
        try:
            for _ in range(300):
                kind, payload = self.messages.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "success":
                    self.current_success = True
                elif kind == "prompt2fa":
                    self.prompt_frame.grid()
                    self.var_2fa.set("")
                    self.var_status.set("等待双重认证输入…")
                    self.after(50, self.entry_2fa.focus_set)
                elif kind == "error":
                    self._append_log(f"[启动失败] {payload}")
                elif kind == "done":
                    self.prompt_frame.grid_remove()
                    self.btn_run.configure(state="normal")
                    self.btn_stop.configure(state="disabled")
                    self.var_status.set(f"运行结束，返回码：{payload}；日志：{self.current_log}")
                    self._append_log(f"> 进程退出，返回码：{payload}")
                    self.runner = None
                    if not self.user_stopped:
                        if self.current_success:
                            messagebox.showinfo("下载完成", "全部照片和视频已下载完毕。")
                        else:
                            retry = messagebox.askyesno(
                                "运行未完成",
                                f"进程退出码 {payload}，未检测到「{SUCCESS_MARKER}」。\n是否重试？",
                            )
        except queue.Empty:
            pass
        if retry:
            self.after(100, self._on_run)
        self.after(120, self._poll_messages)

    def _on_close(self):
        if self.runner and self.runner.is_alive():
            if not messagebox.askokcancel("仍在运行", "icloudpd 还在运行，确定要停止并退出吗？"):
                return
            self.runner.stop()
        self.destroy()


def main():
    ICloudxApp().mainloop()


if __name__ == "__main__":
    main()
