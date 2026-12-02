"""自定义 Agent 设置草稿编辑器；持久化由父级设置窗口负责。"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import queue
import tempfile
import threading
import uuid


def _is_codex_launcher(value):
    return Path(value.strip()).name.lower() in {
        'codex', 'codex.cmd', 'codex-sol', 'codex-sol.cmd', 'codex-astra', 'codex-astra.cmd'}


def _collect_agent(values: dict, agent_id: str | None = None) -> dict:
    from .custom_agents import validate_agent

    try:
        config = {
            "id": agent_id or uuid.uuid4().hex,
            "name": values["name"].strip(),
            "enabled": bool(values["enabled"]),
            "kind": values["kind"],
            "model": values["model"].strip(),
            "timeout_seconds": int(values["timeout_seconds"]),
            "max_output_chars": int(values["max_output_chars"]),
            "max_output_tokens": int(values["max_output_tokens"]),
        }
        if config['kind'] == 'cli' and _is_codex_launcher(values.get('executable', '')):
            if values.get('args', '').strip() not in ('', '[]'):
                raise ValueError('Codex 会自动生成参数，请清空启动参数')
            config['kind'] = 'codex'
        if config["kind"] == "codex":
            config.update(executable=values["executable"].strip(), args=[], env={})
        elif config["kind"] == "cli":
            config.update(executable=values["executable"].strip(),
                          args=(json.loads(values["args"]) if values["args"].lstrip().startswith("[") else values["args"].splitlines()),
                          env=json.loads(values["env"] or "{}"))
        else:
            config.update(protocol=values["protocol"], base_url=values["base_url"].strip(),
                          api_key_env=values["api_key_env"].strip())
    except (ValueError, TypeError, KeyError):
        raise ValueError("请检查数字字段；CLI 参数请每行填写一个，环境引用须为 JSON 对象。") from None
    validate_agent(config)
    return config


def _change_agents(agents: list[dict], action: str, *, agent_id: str | None = None,
                   config: dict | None = None) -> str | None:
    if action == "save":
        if config is None:
            raise ValueError("缺少 Agent 配置")
        for index, item in enumerate(agents):
            if item["id"] == config["id"]:
                agents[index] = deepcopy(config)
                break
        else:
            agents.append(deepcopy(config))
        return config["id"]
    for index, item in enumerate(agents):
        if item["id"] != agent_id:
            continue
        if action == "delete":
            del agents[index]
            return None
        if action == "toggle":
            item["enabled"] = not item["enabled"]
            return item["id"]
        if action == "copy":
            copied = deepcopy(item)
            copied.update(id=uuid.uuid4().hex, name=item["name"] + " 副本")
            agents.append(copied)
            return copied["id"]
        break
    raise ValueError("请先选择有效的 Agent 配置")


def manage_agents(app, parent, agents: list[dict], on_change):
    """编辑 agents 草稿，每次应用变更调用 on_change()；返回 Toplevel。"""
    return _AgentManager(app, parent, agents, on_change).dialog


class _AgentManager:
    def __init__(self, app, parent, agents, on_change):
        self.app, self.parent, self.agents, self.on_change = app, parent, agents, on_change
        tk, ttk = app.tk, app.ttk
        self.dialog = tk.Toplevel(parent)
        self.dialog.title("自定义 Agent")
        app._prepare_toplevel(self.dialog, width_ratio=.78, height_ratio=.9,
                              max_size=(1100, 880), min_size=(800, 650))
        self.dialog.transient(parent)
        self.dialog.grab_set()
        self.selected_id = None
        self.closed = False
        self.test_cancel = None
        self.poll_id = None
        self.results = queue.Queue()
        self.dialog.protocol("WM_DELETE_WINDOW", self.close)
        self.dialog.bind("<Destroy>", self._destroyed, add="+")

        body = ttk.Frame(self.dialog, padding=12)
        body.pack(fill="both", expand=True)
        sidebar = ttk.Frame(body)
        sidebar.pack(side="left", fill="y", padx=(0, 14))
        self.tree = ttk.Treeview(sidebar, columns=("state",), show="tree headings", selectmode="browse")
        self.tree.heading("#0", text="Agent")
        self.tree.heading("state", text="状态")
        self.tree.column("#0", width=170, minwidth=100)
        self.tree.column("state", width=60, minwidth=45)
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._selected)
        actions = ttk.Frame(sidebar)
        actions.pack(fill="x", pady=8)
        for label, callback in (("新增", lambda: self.load({})), ("复制", lambda: self.change("copy")),
                                ("删除", lambda: self.change("delete")), ("启停", lambda: self.change("toggle"))):
            ttk.Button(actions, text=label, width=3, style="Compact.TButton", command=callback).pack(side="left", padx=2)

        editor = ttk.Frame(body)
        editor.pack(side="left", fill="both", expand=True)
        canvas = tk.Canvas(editor, highlightthickness=0)
        scrollbar = ttk.Scrollbar(editor, orient="vertical", command=canvas.yview)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        canvas.configure(yscrollcommand=scrollbar.set)
        self.form = ttk.Frame(canvas, padding=6)
        content = canvas.create_window((0, 0), window=self.form, anchor="nw")
        self.form.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        def resize_form(event):
            canvas.itemconfigure(content, width=event.width)
            for widget in self.form.winfo_children():
                if widget.winfo_class() == 'TLabel' and int(widget.grid_info().get('columnspan', 1)) == 2:
                    widget.configure(wraplength=max(1, event.width - 12))
        canvas.bind("<Configure>", resize_form)
        self.form.columnconfigure(1, weight=1)
        self.variables = {key: tk.StringVar() for key in
                          ("name", "kind", "protocol", "model", "timeout_seconds", "max_output_chars",
                           "max_output_tokens", "executable", "base_url", "api_key_env")}
        self.variables["enabled"] = tk.BooleanVar()
        self.kind_widgets = {"cli": [], "api": [], "codex": []}
        self.advanced_widgets = []
        self.api_key = tk.StringVar()
        self.advanced = tk.BooleanVar(value=False)
        rows = [("名称", "name", None), ("接入类型", "kind", ("api", "cli")),
                ("模型 ID（手填）", "model", None), ("超时（秒）", "timeout_seconds", None),
                ("输出字符上限", "max_output_chars", None), ("API 输出 token 上限", "max_output_tokens", None),
                ("API 协议", "protocol", ("chat_completions", "responses", "anthropic")),
                ("Base URL", "base_url", None), ("密钥环境变量（可选）", "api_key_env", None),
                ("启动器 / 可执行文件", "executable", None)]
        for row, (label, key, options) in enumerate(rows):
            title = ttk.Label(self.form, text=label)
            title.grid(row=row, column=0, sticky="w", pady=6, padx=(0, 10))
            widget = (ttk.Combobox(self.form, textvariable=self.variables[key], values=options, state="readonly")
                      if options else ttk.Entry(self.form, textvariable=self.variables[key]))
            widget.grid(row=row, column=1, sticky="ew", pady=6)
            if key in ("timeout_seconds", "max_output_chars", "max_output_tokens", "api_key_env"):
                self.advanced_widgets.extend((title, widget))
            if key in ("protocol", "base_url", "api_key_env", "max_output_tokens"):
                self.kind_widgets["api"].extend((title, widget))
            elif key == "executable":
                self.kind_widgets["cli"].extend((title, widget))
                self.kind_widgets["codex"].extend((title, widget))
        key_label = ttk.Label(self.form, text="API 密钥（粘贴即可）")
        key_label.grid(row=15, column=0, sticky="w", pady=6)
        key_entry = ttk.Entry(self.form, textvariable=self.api_key, show="*")
        key_entry.grid(row=15, column=1, sticky="ew", pady=6)
        self.kind_widgets["api"].extend((key_label, key_entry))
        ttk.Label(self.form, text="密钥由 Windows 加密保存在本机；编辑时留空保留原密钥。",
                  wraplength=480).grid(row=16, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(self.form, text="高级设置（超时、输出限制、环境变量）",
                        variable=self.advanced, command=self._show_kind).grid(row=17, column=0, columnspan=2, sticky="w", pady=8)
        self.texts = {}
        for row, (key, label, height) in enumerate((("args", "启动参数（每行一个）", 4),
                                                   ("env", "环境引用 JSON 对象", 3)), start=len(rows)):
            title = ttk.Label(self.form, text=label)
            title.grid(row=row, column=0, sticky="nw", pady=6, padx=(0, 10))
            widget = tk.Text(self.form, height=height, width=35, wrap="word", undo=True)
            widget.grid(row=row, column=1, sticky="ew", pady=6)
            self.texts[key] = widget
            if key == "env":
                self.advanced_widgets.extend((title, widget))
            self.kind_widgets["cli"].extend((title, widget))
        ttk.Checkbutton(self.form, text="启用此 Agent", variable=self.variables["enabled"]).grid(
            row=12, column=0, columnspan=2, sticky="w", pady=6)
        ttk.Label(self.form, text="本地 CLI：填写启动器或程序路径。codex-sol / codex-astra 自动识别，无需参数。\nCLI：选择程序，启动参数每行填写一个；{model} 会替换为模型名。\n"
                  '环境引用例：{"API_TOKEN":"MY_API_TOKEN"}；仅填变量名，不要粘贴密钥。\n'
                  "通用 CLI 仅可用于初案；API 可用于文本讨论与评审。",
                  wraplength=500).grid(row=13, column=0, columnspan=2, sticky="w", pady=8)
        self.variables["kind"].trace_add("write", lambda *_: self._show_kind())
        self.variables["executable"].trace_add("write", lambda *_: self._show_kind())

        footer = ttk.Frame(self.dialog, padding=12)
        footer.pack(fill="x")
        self.status = tk.StringVar(value="填写名称、地址、模型和密钥，然后测试连接并保存。")
        ttk.Label(footer, textvariable=self.status, wraplength=900).pack(anchor="w", pady=(0, 10))
        ttk.Button(footer, text="保存 Agent", width=-1, style="Compact.TButton", command=self.save).pack(side="left")
        ttk.Button(footer, text="检查填写", width=-1, style="Compact.TButton", command=self.check).pack(side="left", padx=6)
        self.test_button = ttk.Button(footer, text="测试连接…", width=-1, style="Compact.TButton", command=self.test)
        self.test_button.pack(side="left")
        self.cancel_button = ttk.Button(footer, text="取消测试", width=-1, style="Compact.TButton", command=self.cancel_test, state="disabled")
        self.cancel_button.pack(side="left", padx=6)
        ttk.Button(footer, text="关闭", width=-1, style="Compact.TButton", command=self.close).pack(side="right")
        self.refresh()
        self.load(agents[0] if agents else {})

    def _show_kind(self):
        selected_kind = self.variables['kind'].get()
        if selected_kind == 'cli' and _is_codex_launcher(self.variables['executable'].get()):
            selected_kind = 'codex'
        for widget in self.advanced_widgets:
            widget.grid()
        for kind, widgets in self.kind_widgets.items():
            for widget in widgets:
                if widget in self.kind_widgets.get(selected_kind, []):
                    widget.grid()
                else:
                    widget.grid_remove()

        if not self.advanced.get():
            for widget in self.advanced_widgets:
                widget.grid_remove()

    def refresh(self, selected_id=None):
        self.tree.delete(*self.tree.get_children())
        for agent in self.agents:
            self.tree.insert("", "end", iid=agent["id"], text=agent["name"],
                             values=("启用" if agent["enabled"] else "停用",))
        if selected_id and self.tree.exists(selected_id):
            self.tree.selection_set(selected_id)

    def _selected(self, _event=None):
        selected = self.tree.selection()
        if selected:
            agent = next((a for a in self.agents if a["id"] == selected[0]), None)
            if agent:
                self.load(agent)

    def load(self, agent):
        self.selected_id = agent.get("id")
        self.api_key.set("")
        defaults = dict(name="新 Agent", enabled=True, kind="api", protocol="chat_completions", model="",
                        timeout_seconds=120, max_output_chars=40000, max_output_tokens=4096,
                        executable="", base_url="", api_key_env="")
        for key, variable in self.variables.items():
            variable.set("cli" if key == "kind" and agent.get(key) == "codex" else agent.get(key, defaults[key]))
        for key, text in self.texts.items():
            text.delete("1.0", "end")
            text.insert("1.0", "\n".join(agent.get(key, [])) if key == "args" else json.dumps(agent.get(key, {}), ensure_ascii=False))
        self._show_kind()

    def collect(self):
        values = {key: variable.get() for key, variable in self.variables.items()}
        values.update({key: text.get("1.0", "end-1c") for key, text in self.texts.items()})
        config = _collect_agent(values, self.selected_id)
        if config["kind"] == "api" and self.api_key.get().strip():
            from .agent_credentials import PREFIX, save_key
            # Publish the new reference with settings; never overwrite an active key first.
            reference = PREFIX + uuid.uuid4().hex
            save_key(reference, self.api_key.get().strip())
            config["api_key_env"] = reference
            self.selected_id = config["id"]
            self.variables["api_key_env"].set(reference)
            self.api_key.set("")
        return config

    def _error(self, error):
        # 校验错误只描述字段要求，不包含输入原文或真实调用异常。
        self.app.messagebox.showerror("配置无效", str(error), parent=self.dialog)

    def check(self):
        try:
            self.collect()
        except (ValueError, OSError) as error:
            self._error(error)
            return
        self.status.set("填写检查通过；点击测试连接可验证服务。")

    def save(self):
        try:
            config = self.collect()
        except (ValueError, OSError) as error:
            self._error(error)
            return
        previous = deepcopy(self.agents)
        selected = _change_agents(self.agents, "save", config=config)
        try:
            self.on_change()
        except (ValueError, OSError, RuntimeError) as error:
            self.agents[:] = previous
            self._error(error)
            return
        self.refresh(selected)
        self.selected_id = selected
        self.status.set("Agent 已保存并生效；现在可关闭窗口。")

    def change(self, action):
        if not self.selected_id:
            return
        if action == "delete" and not self.app.messagebox.askyesno(
                "删除 Agent", "删除此配置？历史记录仍保留，引用此配置的角色将恢复默认。", parent=self.dialog):
            return
        previous = deepcopy(self.agents)
        try:
            selected = _change_agents(self.agents, action, agent_id=self.selected_id)
            self.on_change()
        except (ValueError, OSError, RuntimeError) as error:
            self.agents[:] = previous
            self._error(error)
            return
        self.refresh(selected)
        self.load(next((a for a in self.agents if a["id"] == selected), {}))
        self.status.set("Agent 已保存并生效；现在可关闭窗口。")

    def test(self):
        from .custom_agents import run_custom_agent, validate_agent

        if self.test_cancel is not None:
            return
        try:
            config = self.collect()
            validate_agent(config, execution=True)
        except (ValueError, OSError) as error:
            self._error(error)
            return
        if not self.app.messagebox.askyesno("确认真实调用", "将发送一条简短测试提示词，API 可能产生费用；CLI 会运行您配置的程序，没有只读沙箱，可能修改文件或联网。继续吗？", parent=self.dialog):
            return
        project = Path(self.app.project_var.get().strip() or Path.cwd())
        cancel = self.test_cancel = threading.Event()
        self._tested_config = deepcopy(config)
        self.test_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.status.set("正在真实调用；可以取消。")

        def worker():
            try:
                with tempfile.TemporaryDirectory(prefix="ai-council-agent-test-") as directory:
                    result = run_custom_agent(config, "请仅回复 OK。",
                        project=project if project.is_dir() else Path(directory),
                        timeout_seconds=config["timeout_seconds"], cancel_event=cancel)
                message = f"真实调用成功，收到 {len(result.text)} 个字符。"
            except Exception as error:
                message = connection_error_message(error)
            self.results.put("测试已取消。" if cancel.is_set() else message)

        try:
            threading.Thread(target=worker, name="agent-connection-test", daemon=True).start()
        except RuntimeError:
            self.test_cancel = None
            self._tested_config = None
            self.test_button.configure(state="normal")
            self.cancel_button.configure(state="disabled")
            self.status.set("连接测试线程未能启动，未发起调用；请稍后重试。")
            return
        self.poll_id = self.dialog.after(100, self._poll_test)

    def _poll_test(self):
        self.poll_id = None
        if self.closed:
            return
        try:
            message = self.results.get_nowait()
        except queue.Empty:
            self.poll_id = self.dialog.after(100, self._poll_test)
            return
        cancelled = self.test_cancel is not None and self.test_cancel.is_set()
        if cancelled:
            message = "测试已取消。"
        tested = getattr(self, '_tested_config', None)
        if tested is not None and not cancelled:
            try:
                values = {key: variable.get() for key, variable in self.variables.items()}
                values.update({key: text.get('1.0', 'end-1c') for key, text in self.texts.items()})
                current = _collect_agent(values, self.selected_id or tested['id'])
                changed = current != tested or bool(self.api_key.get().strip())
            except ValueError:
                changed = True
            if changed:
                message = '配置已改变；以下仅为测试开始时的结果，不代表当前配置：' + message
        self._tested_config = None
        self.test_cancel = None
        self.status.set(message)
        self.test_button.configure(state="normal")
        self.cancel_button.configure(state="disabled")

    def cancel_test(self):
        if self.test_cancel is not None:
            self.test_cancel.set()
            self.status.set("正在取消并清理测试…")

    def _destroyed(self, event):
        if event.widget is self.dialog:
            self._cleanup()

    def _cleanup(self):
        self.closed = True
        if self.test_cancel is not None:
            self.test_cancel.set()
        if self.poll_id is not None:
            try:
                self.dialog.after_cancel(self.poll_id)
            except self.app.tk.TclError:
                pass
            self.poll_id = None

    def close(self):
        self._cleanup()
        self.dialog.destroy()
        if self.parent.winfo_exists() and self.parent is not self.app.root:
            self.parent.grab_set()


def connection_error_message(error):
    """Return only fixed diagnostics: never echo a service body or credentials."""
    import re
    result = getattr(error, 'result', None)
    if result is not None and result.cancelled:
        return '测试已取消。'
    code = 'timeout' if result is not None and result.timed_out else getattr(error, 'diagnostic_code', None)
    from .custom_agents import API_DIAGNOSTICS
    messages = API_DIAGNOSTICS
    if code in messages:
        return '连接测试失败：' + messages[code]
    detail = str(error).lower()
    match = re.search(r"http (\d{3})\b", detail)
    status = int(match[1]) if match else None
    if status in (401, 403):
        reason = "认证失败；请检查密钥及访问权限。"
    elif status == 429:
        reason = "服务限流；请稍后重试并检查配额。"
    elif status in (404, 405):
        reason = "地址、协议或模型不可用；请核对服务端点与模型权限。"
    elif status in (400, 422):
        reason = "请求被拒绝；请核对协议、模型及参数。"
    elif status:
        reason = "服务返回错误；请检查服务可用性。"
    elif any(word in detail for word in ("timed out", "timeout", "超时")):
        reason = "请求超时；未获得完整结果。"
    elif any(word in detail for word in ("截断", "incomplete", "max_output_chars", "未完成")):
        reason = "输出未完成；请检查输出限制及协议响应。"
    elif any(word in detail for word in ("urlerror", "connection", "网络", "ssl", "dns")):
        reason = "网络连接失败；请检查网络、代理和证书。"
    elif any(word in detail for word in ("json", "协议", "url", "地址")):
        reason = "地址或协议响应错误；请核对端点与协议。"
    else:
        reason = "调用失败；请检查程序路径及服务配置。"
    return "连接测试失败：" + reason
