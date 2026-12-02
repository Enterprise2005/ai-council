"""Human inbox and immutable artifact feedback; whitelist entry for all three panels."""
from __future__ import annotations

import importlib
import json
from pathlib import Path

from . import artifact_revisions as revisions
from . import decision_inbox as inbox

PANELS = {'a': ('core.seven_a_ui', '验收与恢复'),
          'b': ('core.seven_b_ui', '待办与产物'),
          'c': ('core.seven_c_ui', '配置与运行服务')}
KIND_LABELS = {'approval': '待批准', 'failure': '失败待处理',
               'needs_information': '待补资料', 'conflict': '冲突待决策'}


def open_enhancement(app, letter, run_directory=None, parent=None):
    if letter not in PANELS:
        raise ValueError('未知增强面板')
    module_name, title = PANELS[letter]
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as error:
        if error.name != module_name:
            raise
        app.messagebox.showinfo(title, '该模块尚未完成：' + title, parent=parent or app.root)
        return None
    if run_directory is None:
        from tkinter import filedialog
        selected = filedialog.askdirectory(parent=parent or app.root,
            title='选择此面板关联的运行目录（取消则不关联运行）')
        run_directory = Path(selected) if selected else None
    panel = module.open_panel(app, parent or app.root, run_directory=run_directory)
    if letter != 'b':
        _adapt_panel(app, panel)
    return panel


def _adapt_panel(app, panel):
    import tkinter as tk
    if not isinstance(panel, tk.Toplevel):
        return
    app._prepare_toplevel(panel, width_ratio=.8, height_ratio=.85,
                          max_size=(1200, 1000), min_size=(760, 600))
    labels = []
    def style(parent):
        for widget in parent.winfo_children():
            kind = widget.winfo_class()
            if kind == 'Text':
                app._style_text_widget(widget)
                widget.configure(height=3)
            elif kind in {'Treeview', 'Listbox'}:
                widget.configure(height=3)
                if kind == 'Listbox':
                    theme = app.ttk.Style()
                    widget.configure(background=theme.lookup('TFrame', 'background'),
                                     foreground=theme.lookup('TLabel', 'foreground'), relief='flat')
            elif kind == 'TLabel':
                labels.append(widget)
            style(widget)
    style(panel)
    def resize(event):
        if event.widget == panel:
            for label in labels:
                label.configure(wraplength=max(300, event.width-40))
    panel.bind('<Configure>', resize, add='+')


class FeedbackWindow:
    def __init__(self, app, parent, run_directory=None):
        self.app = app
        self.directory = Path(run_directory).resolve() if run_directory is not None else None
        self.items = []
        tk, ttk = app.tk, app.ttk
        self.dialog = tk.Toplevel(parent)
        self.dialog.title('待办与产物')
        self.dialog.transient(parent)
        app._prepare_toplevel(self.dialog, width_ratio=.8, height_ratio=.85,
                              max_size=(1200, 900), min_size=(760, 600))
        outer = ttk.Frame(self.dialog, padding=10)
        outer.pack(fill='both', expand=True)
        self.status = tk.StringVar(value='选择运行后刷新；处理待办不授予批准，反馈不自动调用模型。')
        self.path_label = ttk.Label(outer, text='关联运行：' + (str(self.directory) if self.directory else '未选择'), wraplength=700)
        self.path_label.pack(fill='x')
        row = ttk.Frame(outer); row.pack(fill='x', pady=5)
        self._button(row, '选择运行…', self.choose_run)
        self._button(row, '刷新待办与版本', self.refresh)
        self._button(row, '验收与恢复…', lambda: open_enhancement(app, 'a', self.directory, self.dialog))
        self._button(row, '配置与运行服务…', lambda: open_enhancement(app, 'c', self.directory, self.dialog))
        ttk.Label(outer, textvariable=self.status, wraplength=700).pack(fill='x', pady=4)
        notebook = ttk.Notebook(outer); notebook.pack(fill='both', expand=True)
        todo_page, self.todo_canvas = self._scroll_page(notebook, '人工待办')
        version_page, self.version_canvas = self._scroll_page(notebook, '文字产物版本与评论')
        self.inbox_tree = self._tree(todo_page, [('kind', '事项'), ('task', '任务'), ('status', '处理状态')], 7)
        self.inbox_tree.bind('<<TreeviewSelect>>', lambda _: self.guard(self.select_item))
        row = ttk.Frame(todo_page); row.pack(fill='x', pady=4)
        self._button(row, '回原流程审阅批准…', self.approve)
        self._button(row, '记录处理结果…', self.resolve)
        row = ttk.Frame(todo_page); row.pack(fill='x', pady=2)
        self._button(row, '登记待补资料…', lambda: self.register('needs_information'))
        self._button(row, '登记冲突…', lambda: self.register('conflict'))
        from tkinter.scrolledtext import ScrolledText
        self.details = ScrolledText(todo_page, wrap='word', height=10, state='disabled')
        self.details.pack(fill='both', expand=True); app._style_text_widget(self.details)
        row = ttk.Frame(version_page); row.pack(fill='x')
        self.artifact = tk.StringVar(value=revisions.ARTIFACTS[-2])
        ttk.Combobox(row, textvariable=self.artifact, values=revisions.ARTIFACTS, state='readonly', width=30).pack(side='left', fill='x', expand=True)
        self._button(row, '保存文字产物副本', self.capture)
        self.version_tree = self._tree(version_page, [('hash', '版本 ID（双击看来源及哈希）'), ('basis', '来源／修订依据')], 3)
        self.version_tree.bind('<<TreeviewSelect>>', lambda _: self.guard(self.select_version))
        self.version_tree.bind('<Double-1>', lambda _: self.guard(self.show_version))
        ttk.Label(version_page, text='以下为反馈副本编辑区，保存时创建新版本；不会写回原证据或代码。').pack(fill='x')
        self.editor = ScrolledText(version_page, wrap='word', height=6)
        self.editor.pack(fill='both', expand=True); app._style_text_widget(self.editor)
        row = ttk.Frame(version_page); row.pack(fill='x', pady=3)
        self._button(row, '保存修订为新版本…', self.revise)
        self._button(row, '评论选中版本…', self.comment)
        row = ttk.Frame(version_page); row.pack(fill='x', pady=2)
        self._button(row, '记录评论处理依据…', self.resolve_feedback)
        self._button(row, '反馈转任务草稿…', self.draft)
        self.comment_tree = self._tree(version_page, [('anchor', '段落／整文'), ('text', '评论'), ('status', '状态')], 4)
        self.comment_tree.bind('<Double-1>', lambda _: self.guard(self.show_comment))
        ttk.Button(outer, text='关闭', command=self.dialog.destroy).pack(anchor='e', pady=4)
        self.dialog.bind('<Configure>', self.resize)
        # Opening is read-only; the user explicitly refreshes to collect current events.

    def _scroll_page(self, notebook, title):
        tk, ttk = self.app.tk, self.app.ttk
        host = ttk.Frame(notebook)
        notebook.add(host, text=title)
        canvas = tk.Canvas(host, highlightthickness=0,
                           background=ttk.Style().lookup('TFrame', 'background') or '#20232b')
        scroll = ttk.Scrollbar(host, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y'); canvas.pack(side='left', fill='both', expand=True)
        page = ttk.Frame(canvas, padding=5)
        item = canvas.create_window((0, 0), window=page, anchor='nw')
        page.bind('<Configure>', lambda _: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda event: canvas.itemconfigure(item, width=event.width))
        def focus(event):
            widget = event.widget
            if str(widget).startswith(str(page) + '.') and page.winfo_reqheight() > canvas.winfo_height():
                top = widget.winfo_rooty() - page.winfo_rooty()
                canvas.yview_moveto(max(0, top - 40) / page.winfo_reqheight())
        self.dialog.bind('<FocusIn>', focus, add='+')
        def wheel(event):
            if str(event.widget).startswith(str(page)) and event.widget.winfo_class() not in {'Text', 'Treeview'}:
                canvas.yview_scroll(-int(event.delta / 120), 'units')
                return 'break'
        self.dialog.bind('<MouseWheel>', wheel, add='+')
        return page, canvas

    def resize(self, event):
        if event.widget == self.dialog:
            self.path_label.configure(wraplength=max(300, event.width - 40))

    def _button(self, parent, text, command):
        self.app.ttk.Button(parent, text=text, command=lambda: self.guard(command),
                            style='Compact.TButton').pack(side='left', padx=2)

    def _tree(self, parent, columns, height):
        frame = self.app.ttk.Frame(parent); frame.pack(fill='x', pady=4)
        tree = self.app.ttk.Treeview(frame, columns=[c[0] for c in columns], show='headings', height=height)
        for key, label in columns:
            tree.heading(key, text=label); tree.column(key, width=180, minwidth=65)
        scroll = self.app.ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side='left', fill='x', expand=True); scroll.pack(side='right', fill='y')
        return tree

    def guard(self, operation):
        try:
            return operation()
        except (OSError, ValueError, TypeError, KeyError, ImportError, RecursionError) as error:
            # No exception body: filenames and imported records may contain credentials.
            self.status.set('操作失败／未验证（' + type(error).__name__ + '）；请检查记录、上下文与权限。')
            return None

    def require_run(self):
        if self.directory is None:
            raise ValueError('请先选择运行')
        return self.directory

    def choose_run(self):
        from tkinter import filedialog
        path = filedialog.askdirectory(parent=self.dialog, title='明确选择关联的运行目录')
        if not path:
            return
        self.directory = inbox.run_root(path)
        self.path_label.configure(text='关联运行：' + str(self.directory))
        self.items = []
        for tree in (self.inbox_tree, self.version_tree, self.comment_tree):
            tree.delete(*tree.get_children())
        self.editor.delete('1.0', 'end')
        self.show_details('已切换运行，请刷新。')
        self.refresh()

    def refresh(self):
        root = self.require_run()
        self.items = inbox.sync_inbox(root)
        self.inbox_tree.delete(*self.inbox_tree.get_children())
        for item in self.items:
            self.inbox_tree.insert('', 'end', iid=item['id'], values=(KIND_LABELS[item['kind']], item['task_id'],
                                   '已处理（非批准）' if item['status'] == 'resolved' else '待处理'))
        self.version_tree.delete(*self.version_tree.get_children())
        self.comment_tree.delete(*self.comment_tree.get_children())
        self.editor.delete('1.0', 'end')
        for version in revisions.list_versions(root):
            self.version_tree.insert('', 'end', iid=version['id'], values=(version['id'], version['basis']))
        self.status.set('已刷新：' + str(len(self.items)) + ' 条待办（含已处理历史）；静态来源不授予执行权限。')

    def selected(self, tree):
        selection = tree.selection()
        if not selection:
            raise ValueError('请先选择记录')
        return selection[0]

    def show_details(self, value):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        text = inbox.clean_text(text, 500000)
        self.details.configure(state='normal'); self.details.delete('1.0', 'end')
        self.details.insert('1.0', text); self.details.configure(state='disabled')

    def select_item(self):
        identifier = self.selected(self.inbox_tree)
        self.show_details(next(i for i in self.items if i['id'] == identifier))

    def ask(self, title, prompt):
        from tkinter import simpledialog
        return simpledialog.askstring(title, prompt, parent=self.dialog)

    def approve(self):
        inbox.open_original_approval(self.app, self.require_run(), self.selected(self.inbox_tree))

    def resolve(self):
        identifier = self.selected(self.inbox_tree)
        basis = self.ask('记录处理结果（不授予批准）', '处理依据；补资料改变任务必须重新规划：')
        if basis:
            inbox.resolve_item(self.require_run(), identifier, basis); self.refresh()

    def register(self, kind):
        root = self.require_run()
        task = self.ask(KIND_LABELS[kind], '关联任务 ID（整次运行填 run）：')
        if task is None:
            return
        reason = self.ask(KIND_LABELS[kind], '原因与所需决策（改变需求需重新规划）：')
        if reason:
            inbox.add_item(root, kind, task, reason, '人工登记', 'manifest.json'); self.refresh()

    def capture(self):
        version = revisions.capture_artifact(self.require_run(), self.artifact.get())
        self.refresh(); self.version_tree.selection_set(version['id']); self.select_version()

    def select_version(self):
        identifier = self.selected(self.version_tree)
        text = revisions.version_text(self.require_run(), identifier)
        self.editor.delete('1.0', 'end'); self.editor.insert('1.0', text)
        self.comment_tree.delete(*self.comment_tree.get_children())
        for comment in revisions.comments_for(self.directory, identifier):
            self.comment_tree.insert('', 'end', iid=comment['id'], values=(comment['anchor'], comment['text'],
                                     '已处理' if comment['status'] == 'resolved' else '未处理'))

    def show_version(self):
        identifier = self.selected(self.version_tree)
        version = next(v for v in revisions.list_versions(self.require_run()) if v['id'] == identifier)
        revisions.version_text(self.directory, identifier)
        self.preview('版本来源、父版本与内容哈希', json.dumps(version, ensure_ascii=False, indent=2))

    def revise(self):
        identifier = self.selected(self.version_tree)
        basis = self.ask('修订副本', '修订依据（原始证据不变）：')
        if basis:
            version = revisions.revise_artifact(self.require_run(), identifier, self.editor.get('1.0', 'end-1c'), basis)
            self.refresh(); self.version_tree.selection_set(version['id']); self.select_version()

    def comment(self):
        identifier = self.selected(self.version_tree)
        anchor = self.ask('版本评论', '锚点：whole 表示整文；或从 1 开始的段落序号（空行分段）：')
        if anchor is None:
            return
        text = self.ask('版本评论', '评论内容（绑定当前选中版本，不绑定编辑区草稿）：')
        if text:
            revisions.add_comment(self.require_run(), identifier, anchor, text); self.select_version()

    def show_comment(self):
        identifier = self.selected(self.comment_tree)
        comments = revisions.comments_for(self.require_run(), self.selected(self.version_tree))
        comment = next(c for c in comments if c['id'] == identifier)
        self.preview('评论与处理依据（绑定原版本）', json.dumps(comment, ensure_ascii=False, indent=2))

    def resolve_feedback(self):
        identifier = self.selected(self.comment_tree)
        basis = self.ask('处理评论', '处理依据（保留历史）：')
        if basis:
            revisions.resolve_comment(self.require_run(), identifier, basis); self.select_version()

    def draft(self):
        identifier = self.selected(self.comment_tree)
        if not self.app.messagebox.askyesno('确认生成后续任务草稿',
            '只生成草稿，不执行、不修改当前需求。请复制到新任务重新规划，文件修改仍需正常审批。', parent=self.dialog):
            return
        draft = revisions.feedback_task(self.require_run(), identifier, confirmed=True)
        self.preview('后续任务草稿（请人工复制至新任务）', json.dumps(draft, ensure_ascii=False, indent=2))

    def preview(self, title, content):
        content = inbox.clean_text(content, 500000)
        dialog = self.app.tk.Toplevel(self.dialog); dialog.title(title)
        self.app._prepare_toplevel(dialog, width_ratio=.7, height_ratio=.7,
                                  max_size=(1000, 800), min_size=(600, 400))
        from tkinter.scrolledtext import ScrolledText
        text = ScrolledText(dialog, width=70, height=18, wrap='word')
        text.pack(fill='both', expand=True); self.app._style_text_widget(text)
        text.insert('1.0', content)
        text.configure(state='disabled')


def open_panel(app, parent, run_directory=None):
    return FeedbackWindow(app, parent, run_directory)
