"""Read-only evidence workbench; execution stays in the original bound controller."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

SCOPE = '仅验证任务包结构、交接文件存在和已保存报告哈希/绑定一致；不代表代码功能通过。测试命令仅展示，请人工运行。'


def _fingerprint(root, package):
    paths = {'manifest.json'}
    for task in package['tasks']:
        paths.add(f"task-{task['id']}.md")
        for evidence in task['evidence']:
            paths.add(evidence['evidence_path'])
            paths.add(str(Path(evidence['evidence_path']).with_name('record.json')))
    digest = hashlib.sha256()
    for name in sorted(paths):
        digest.update(name.encode('utf-8'))
        digest.update(hashlib.sha256((root/name).read_bytes()).digest())
    return digest.hexdigest()


def verify_package(path):
    from .handoff_packages import load_package, _package_root
    root = _package_root(path)
    package = load_package(root)
    return dict(digest=_fingerprint(root, package), verified_at=datetime.now().astimezone().isoformat(), scope=SCOPE)


def package_summary(path, verification=None):
    from .handoff_packages import load_package, _safe_text, _package_root
    root = _package_root(path)
    package = load_package(root)
    fingerprint = _fingerprint(root, package)
    valid = verification is not None and verification.get('digest') == fingerprint
    result = dict(package, verification_scope=SCOPE, verification=verification, unresolved=[])
    statuses = {'completed': '自报完成', 'failed': '失败', 'skipped': '跳过', 'stale': '过期'}
    for task in result['tasks']:
        task['self_status'] = statuses.get(task['self_reported_status'], '未知') if task['evidence'] else '未执行'
        task['local_status'] = ('本地证据验证通过' if valid else '过期' if verification else '未验证') if task['evidence'] else '未验证'
        # Reports remain untrusted text, including any commands and claims of success.
        task['reports'] = [_safe_text((root/e['evidence_path']).read_text(encoding='utf-8-sig')) for e in task['evidence']]
        if task['self_status'] != '自报完成' or task['local_status'] != '本地证据验证通过':
            result['unresolved'].append(dict(task_id=task['id'], self_status=task['self_status'], local_status=task['local_status']))
    result['limitations'] = [*result.get('limitations', []), SCOPE, '报告中的问题和完成声明均为自报，请阅读原文；未知机密无法保证识别。']
    return result


def export_summary(summary, target):
    from .handoff_packages import _safe_text
    from .execution_state import _atomic_write_text
    text = '# 任务与验收证据\n\n'+SCOPE+'\n\n```json\n'+json.dumps(summary, ensure_ascii=False, indent=2)+'\n```\n'
    # Reuse the same credential checks as package exports; no credential store reads.
    _atomic_write_text(Path(target), _safe_text(text))


def retry_in_original_context(app, run_directory):
    controller = getattr(app, 'automatic_window', None)
    if (controller is None or controller.text_directory is None
            or Path(controller.text_directory).resolve() != Path(run_directory).resolve()
            or controller._text_context != controller.context()):
        raise ValueError('此记录不属于当前主页面上下文；请回到原会话、项目、成员及配置，不从导入目录重放')
    controller.start(True)


class WorkbenchWindow:
    def __init__(self, app):
        self.app = app
        self.package_path = self.run_path = self.summary = self.verification = None
        tk, ttk = app.tk, app.ttk
        self.dialog = tk.Toplevel(app.root)
        self.dialog.title('任务与验收')
        self.dialog.transient(app.root)
        app._prepare_toplevel(self.dialog, width_ratio=.8, height_ratio=.85,
                              max_size=(1200, 900), min_size=(760, 600))
        outer = ttk.Frame(self.dialog, padding=10); outer.pack(fill='both', expand=True)
        toolbar = ttk.Frame(outer); toolbar.pack(fill='x')
        for label, command in [('编辑／导出任务包', self.edit_package), ('打开任务包', self.open_package),
                               ('导入选中任务结果', self.import_result)]:
            ttk.Button(toolbar, text=label, command=lambda f=command: self.guard(f), style='Compact.TButton').pack(side='left', padx=2)
        row = ttk.Frame(outer); row.pack(fill='x', pady=4)
        for label, command in [('验证本地证据', self.verify), ('查看运行／失败说明', self.inspect),
                               ('对比两次运行', self.compare), ('导出脱敏报告', self.export)]:
            ttk.Button(row, text=label, command=lambda f=command: self.guard(f), style='Compact.TButton').pack(side='left', padx=2)
        self.status = tk.StringVar(value=SCOPE)
        ttk.Label(outer, textvariable=self.status, wraplength=900).pack(fill='x', pady=5)
        table = ttk.Frame(outer); table.pack(fill='x')
        self.tree = ttk.Treeview(table, columns=('self', 'local'), show='tree headings', height=5)
        for column, title, width in [('#0', '任务／负责文件', 300), ('self', '自报状态', 100), ('local', '本地证据（非功能验收）', 220)]:
            self.tree.heading(column, text=title); self.tree.column(column, width=width, minwidth=70)
        scroll = ttk.Scrollbar(table, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side='left', fill='x', expand=True); scroll.pack(side='right', fill='y')
        self.tree.bind('<<TreeviewSelect>>', lambda _: self.guard(self.show_task))
        from tkinter.scrolledtext import ScrolledText
        self.output = ScrolledText(outer, wrap='word', height=14, state='disabled')
        self.output.pack(fill='both', expand=True, pady=6)
        app._style_text_widget(self.output)
        bottom = ttk.Frame(outer); bottom.pack(side='bottom', fill='x', before=self.output)
        self.retry_button = ttk.Button(bottom, text='回原主页面受控重试…', command=lambda: self.guard(self.retry), state='disabled')
        self.retry_button.pack(side='left')
        enhancements = ttk.Frame(outer); enhancements.pack(fill='x', before=bottom, pady=3)
        for letter, title in [('b', '待办与产物…'), ('a', '验收与恢复…'), ('c', '配置与运行服务…')]:
            ttk.Button(enhancements, text=title, style='Compact.TButton',
                       command=lambda key=letter: self.guard(lambda: self.open_enhancement(key))).pack(side='left', padx=2)
        ttk.Button(bottom, text='关闭', command=self.dialog.destroy).pack(side='right')
        self.dialog.bind('<Configure>', lambda e: self.status_label_wrap(e))

    def status_label_wrap(self, event):
        if event.widget == self.dialog:
            for widget in self.dialog.winfo_children()[0].winfo_children():
                if widget.winfo_class() == 'TLabel': widget.configure(wraplength=max(300, event.width-40))

    def guard(self, operation):
        try: return operation()
        except (OSError, ValueError, TypeError, KeyError, ImportError) as error:
            from .handoff_packages import _safe_text
            text = ('文件操作失败（' + type(error).__name__ + '），请检查权限、占用或文件状态。'
                    if isinstance(error, OSError) else str(error))
            try:
                text = _safe_text(text)
            except ValueError:
                text = '错误详情包含敏感内容，已隐藏。'
            self.verification = None
            for identifier in self.tree.get_children():
                values = self.tree.item(identifier, 'values')
                self.tree.item(identifier, values=(values[0], '失败／未知'))
            self.retry_button.configure(state='disabled')
            self.status.set('失败／未知：'+text)
            self.show('操作失败，未验证通过。\n'+text)
            return None

    def show(self, value):
        from .handoff_packages import _safe_text
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        text = _safe_text(text)
        self.output.configure(state='normal'); self.output.delete('1.0', 'end')
        self.output.insert('1.0', text); self.output.configure(state='disabled')

    def edit_package(self):
        from .handoff_ui import open_handoff_manager
        open_handoff_manager(self.app)

    def choose_directory(self, title):
        from tkinter import filedialog
        return filedialog.askdirectory(parent=self.dialog, title=title)

    def open_package(self, path=None):
        path = path or self.choose_directory('选择任务包目录')
        if not path: return
        self.verification = None
        summary = package_summary(path)
        self.package_path = Path(path)
        self.run_path = None
        self.render_package(summary)

    def render_package(self, summary):
        self.summary = summary
        self.tree.delete(*self.tree.get_children())
        for task in summary['tasks']:
            self.tree.insert('', 'end', iid=task['id'], text=task['title']+' · '+', '.join(task['owned_paths']),
                             values=(task['self_status'], task['local_status']))
        self.retry_button.configure(state='disabled')
        self.status.set(summary['name']+'；'+SCOPE)
        self.show(summary)

    def show_task(self):
        if not self.package_path or not self.tree.selection(): return
        summary = package_summary(self.package_path, self.verification)
        identifier = self.tree.selection()[0]
        if {task['id'] for task in summary['tasks']} != set(self.tree.get_children()):
            raise ValueError('任务包结构已改变，请重新打开任务包后选择任务。')
        for task in summary['tasks']:
            self.tree.item(task['id'], values=(task['self_status'], task['local_status']))
        task = next(task for task in summary['tasks'] if task['id'] == identifier)
        self.show(f"任务：{task['title']} [{task['id']}]\n说明：{task['instructions']}\n"
                  f"负责文件：{', '.join(task['owned_paths'])}\n依赖：{', '.join(task['dependencies']) or '无'}\n"
                  f"验收条件：{task['acceptance']}\n自报：{task['self_status']}；本地证据：{task['local_status']}\n"
                  +SCOPE+'\n\n完成报告及未关闭问题（非可信自报原文）：\n'+'\n\n'.join(task['reports'])
                  +'\n\n证据路径／哈希：\n'+json.dumps(task['evidence'], ensure_ascii=False, indent=2))

    def import_result(self):
        from tkinter import filedialog
        from .handoff_packages import import_task_result
        if not self.package_path or not self.tree.selection(): raise ValueError('先打开任务包并选择任务')
        path = filedialog.askopenfilename(parent=self.dialog, title='选择结果报告', filetypes=[('Markdown', '*.md'), ('文本', '*.txt')])
        if not path: return
        import_task_result(self.package_path, self.tree.selection()[0], path)
        self.verification = None
        self.render_package(package_summary(self.package_path))

    def verify(self):
        if not self.package_path: raise ValueError('先打开任务包')
        verification = verify_package(self.package_path)
        summary = package_summary(self.package_path, verification)
        self.verification = verification
        self.render_package(summary)

    def inspect(self, path=None):
        from .run_inspection import inspect_run
        path = path or self.choose_directory('选择运行记录目录（只读）')
        if not path: return
        report = inspect_run(path)
        self.package_path = self.verification = None
        self.summary = report; self.run_path = Path(path)
        self.tree.delete(*self.tree.get_children())
        self.show(report)
        self.status.set('运行：'+report['status']+'；'+report['recovery']['reason'])
        self.retry_button.configure(state='normal' if report['recovery']['eligible'] else 'disabled')

    def compare(self):
        from .run_inspection import compare_runs
        left = self.choose_directory('选择第一次运行')
        if not left: return
        right = self.choose_directory('选择第二次运行')
        if not right: return
        self.summary = compare_runs(left, right)
        self.package_path = self.run_path = self.verification = None
        self.tree.delete(*self.tree.get_children())
        self.show(self.summary); self.status.set('只读对比；缺失为未知，模型验收与机器证据分列。')
        self.retry_button.configure(state='disabled')

    def retry(self):
        if not self.run_path: raise ValueError('先选择运行记录')
        retry_in_original_context(self.app, self.run_path)

    def open_enhancement(self, letter):
        from .seven_b_ui import open_enhancement
        return open_enhancement(self.app, letter, run_directory=self.run_path, parent=self.dialog)

    def export(self):
        from tkinter import filedialog
        if self.summary is None: raise ValueError('没有可导出的报告')
        if self.package_path and 'tasks' in self.summary and isinstance(self.summary['tasks'], list):
            self.summary = package_summary(self.package_path, self.verification)
        target = filedialog.asksaveasfilename(parent=self.dialog, defaultextension='.md', filetypes=[('Markdown', '*.md')])
        if not target: return
        export_summary(self.summary, target)
        self.status.set('脱敏报告已保存；'+SCOPE)


def open_workbench(app):
    return WorkbenchWindow(app)
