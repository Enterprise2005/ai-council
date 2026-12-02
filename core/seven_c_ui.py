"""Independent C panel. Opening it performs no write, process start or model call."""
import json
import tkinter as tk
from tkinter import ttk, messagebox
import webbrowser

from .agent_config_history import load_history, restore_version
from .workspace_services import PreviewServices, workspace_paths


def open_panel(app, parent, run_directory=None):
    return _Panel(app, parent, run_directory).window


class _Panel:
    def __init__(self, app, parent, run_directory):
        self.app, self.run_directory = app, run_directory
        self.window = tk.Toplevel(parent)
        self.window.title('配置版本与运行服务')
        self.window.geometry('880x680')
        self.window.minsize(620, 440)
        if not hasattr(app, '_seven_c_services'):
            app._seven_c_services = PreviewServices()
        self.services = app._seven_c_services
        self._services_closed = False
        self.window.bind('<Destroy>', self._destroyed, add='+')
        notebook = ttk.Notebook(self.window)
        notebook.pack(fill='both', expand=True, padx=10, pady=10)
        config = ttk.Frame(notebook, padding=8)
        runtime = ttk.Frame(notebook, padding=8)
        notebook.add(config, text='配置历史与恢复')
        notebook.add(runtime, text='工作目录与预览')
        ttk.Label(config, text='仅恢复 Agent 的允许字段，不恢复全局设置；涉及成员停用。已删除成员需重新创建。\n'
                  '名称、模型、URL、参数、环境与凭据不入历史，保留当前值；最近 100 次修改。', wraplength=580).pack(anchor='w')
        self.history = tk.Listbox(config, exportselection=False, height=8)
        self.history.pack(fill='both', expand=True, pady=8)
        scroll = ttk.Scrollbar(config, orient='horizontal', command=self.history.xview)
        scroll.pack(fill='x')
        self.history.configure(xscrollcommand=scroll.set)
        self.history.bind('<<ListboxSelect>>', self.show_version)
        self.detail = tk.Text(config, height=10, wrap='word', state='disabled')
        self.detail.pack(fill='both', expand=True)
        row = ttk.Frame(config)
        row.pack(fill='x', pady=8)
        ttk.Button(row, text='刷新', command=self.refresh).pack(side='left')
        ttk.Button(row, text='恢复修改前', command=lambda: self.restore('before')).pack(side='left', padx=8)
        ttk.Button(row, text='恢复修改后', command=lambda: self.restore('after')).pack(side='left')
        ttk.Label(runtime, text='需明确确认后启动内置静态服务，仅 127.0.0.1。不会运行项目脚本或安装依赖。\n'
                  '关闭本面板将停止本窗口管理的全部服务；历史 PID 不可接管。', wraplength=580).pack(anchor='w')
        self.paths = tk.Listbox(runtime, exportselection=False, height=5)
        self.paths.pack(fill='both', expand=True, pady=8)
        scroll = ttk.Scrollbar(runtime, orient='horizontal', command=self.paths.xview)
        scroll.pack(fill='x')
        self.paths.configure(xscrollcommand=scroll.set)
        row = ttk.Frame(runtime)
        row.pack(fill='x')
        ttk.Label(row, text='端口').pack(side='left')
        self.port = tk.StringVar(value='8765')
        ttk.Entry(row, textvariable=self.port, width=8).pack(side='left', padx=8)
        self.start_button = ttk.Button(row, text='确认目录并启动静态预览', command=self.start)
        self.start_button.pack(side='left')
        self.service_list = tk.Listbox(runtime, exportselection=False, height=5)
        self.service_list.pack(fill='both', expand=True, pady=8)
        row = ttk.Frame(runtime)
        row.pack(fill='x')
        for label, command in [('刷新状态', self.refresh_services), ('打开地址', self.open_url),
                               ('查看日志', self.show_log), ('停止所选服务', self.stop)]:
            ttk.Button(row, text=label, command=command).pack(side='left', padx=3)
        self.status = tk.StringVar()
        ttk.Label(self.window, textvariable=self.status, wraplength=820).pack(fill='x', padx=12, pady=6)
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.refresh()

    def error(self, error):
        self.status.set('操作失败；未执行模型调用。')
        messagebox.showerror('配置与运行服务', str(error), parent=self.window)

    def refresh(self):
        try:
            self.records = load_history()
            self.revision = self.app.settings_revision
            self.history.delete(0, 'end')
            for record in self.records:
                self.history.insert('end', f"{record['time']}  {record['source']}  {', '.join(record['changed_fields'])}")
            self.path_records = workspace_paths(self.run_directory)
            self.paths.delete(0, 'end')
            for record in self.path_records:
                self.paths.insert('end', record['label'] + '：' + record['path'])
            self.start_button.state(['!disabled'] if self.run_directory is not None else ['disabled'])
            self.status.set('未选择运行：仅可管理配置。' if self.run_directory is None else '选择目录后可显式启动预览。')
            if not self.records:
                self.status.set(self.status.get() + ' 配置历史未记录。')
            self.refresh_services()
        except (ValueError, OSError, TypeError) as error:
            self.error(error)

    def show_version(self, _event=None):
        selected = self.history.curselection()
        if selected:
            self.detail.configure(state='normal')
            self.detail.delete('1.0', 'end')
            self.detail.insert('end', json.dumps(self.records[selected[0]], ensure_ascii=False, indent=2))
            self.detail.configure(state='disabled')

    def restore(self, side):
        selected = self.history.curselection()
        if not selected:
            return
        if 'agents' not in self.records[selected[0]]['changed_fields']:
            self.error(ValueError('本条没有可恢复的 Agent 安全字段；全局及敏感字段仅展示变更名称'))
            return
        if self.app._is_running():
            self.error(ValueError('任务运行中不能恢复配置'))
            return
        if not messagebox.askyesno('确认恢复', '恢复安全字段并停用涉及的成员；保留当前凭据及敏感配置。\n'
                                  '已有批准将失效，不自动测试连接或执行任务。继续？', parent=self.window):
            return
        try:
            settings, revision = restore_version(selected[0], expected_revision=self.revision, side=side)
            self.app.settings, self.app.settings_revision = settings, revision
            self.app.pending_proposal = None
            self.app.automatic_window.refresh_members()
            self.app._update_start_state()
            self.refresh()
            self.status.set('恢复已保存；成员保持停用，需人工核对模型与连接配置。')
        except (ValueError, OSError, RuntimeError) as error:
            self.error(error)

    def refresh_services(self):
        try:
            self.service_records = self.services.list()
            self.service_list.delete(0, 'end')
            for record in self.service_records:
                status = {'running': '运行中', 'stopped': '已停止', 'unconfirmed': '历史服务，身份未确认'}[record['status']]
                self.service_list.insert('end', f"{status}  {record['url']}  {record['directory']}")
        except (ValueError, OSError, KeyError) as error:
            self.error(error)

    def start(self):
        selected = self.paths.curselection()
        if not selected or self.run_directory is None:
            return
        record = self.path_records[selected[0]]
        try:
            if not record['preview']:
                raise ValueError('证据与备份不能作为预览目录；请选择项目或隔离副本')
            port = int(self.port.get())
            if not messagebox.askyesno('确认本机预览范围',
                    f"目录：{record['path']}\n命令：当前 Python 的内置只读静态 HTTP 服务\n"
                    f"监听：127.0.0.1:{port}\n本机其他程序可读取目录中的普通文件；请确认其中无敏感文件。\n"
                    '不执行项目代码、不安装依赖、不发布。关闭面板停止服务。继续？', parent=self.window):
                return
            self.services.start(record['path'], port=port, confirmed=True)
            self.refresh_services()
        except (ValueError, OSError, RuntimeError, TimeoutError) as error:
            self.error(error)

    def selected_service(self):
        selected = self.service_list.curselection()
        return self.service_records[selected[0]] if selected else None

    def open_url(self):
        record = self.selected_service()
        if record and record['status'] == 'running':
            webbrowser.open(record['url'])

    def show_log(self):
        record = self.selected_service()
        if record:
            messagebox.showinfo('预览日志（不记录请求路径）', '\n'.join(record['log']), parent=self.window)

    def stop(self):
        record = self.selected_service()
        if record:
            try:
                self.services.stop(record['id'])
                self.refresh_services()
            except (ValueError, OSError, RuntimeError) as error:
                self.error(error)

    def _close_services(self):
        if not self._services_closed:
            self.services.close()
            self._services_closed = True

    def _destroyed(self, event):
        if event.widget is self.window:
            try:
                self._close_services()
            except (ValueError, OSError, RuntimeError):
                if hasattr(self.app, 'status_var'):
                    self.app.status_var.set('预览服务清理失败，请重新打开配置与运行服务面板停止服务。')

    def close(self):
        try:
            self._close_services()
        except (ValueError, OSError, RuntimeError) as error:
            self.error(error)
            return
        self.window.destroy()
