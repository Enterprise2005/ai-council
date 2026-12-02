"""Standalone manual task-package editor; main-window integration belongs to task 3."""
from copy import deepcopy
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from .handoff_packages import (LIMITATIONS, create_package, import_task_result,
                               load_package, render_task, validate_tasks, _relative, _safe_text)


def open_handoff_manager(app):
    """Return a Toplevel. Only app.root is required; no models or settings are read."""
    return HandoffManager(app).dialog


class HandoffManager:
    def __init__(self, app):
        self.dialog = tk.Toplevel(app.root)
        self.dialog.title('人工交接任务包')
        if hasattr(app, '_prepare_toplevel'):
            app._prepare_toplevel(self.dialog, width_ratio=.8, height_ratio=.9,
                                  max_size=(1120, 900), min_size=(820, 620))
        else:
            self.dialog.geometry('1000x760')
            self.dialog.minsize(820, 620)
        self.tasks = []
        self.package = None
        self.package_path = None
        self.editing_id = None
        self.preview_dialog = None
        self.preview_snapshot = None
        self.fields = {}
        self.loading = False

        header = ttk.Frame(self.dialog, padding=10)
        header.pack(fill='x')
        ttk.Label(header, text='任务包名称 / 新目录名').pack(side='left')
        self.name = tk.StringVar(value='handoff-package')
        self.name_entry = ttk.Entry(header, textvariable=self.name)
        self.name_entry.pack(side='left', fill='x', expand=True, padx=8)
        ttk.Button(header, text='打开任务包', command=self.open_package).pack(side='right')
        self.notice = ttk.Label(self.dialog, text='手动编写，不调用模型。保存任务 → 预览 → 选择上级目录并确认导出。', padding=(10, 0))
        self.notice.pack(fill='x')
        self.tree = ttk.Treeview(self.dialog, columns=('operation', 'self', 'verification'),
                                 show='tree headings', height=4, selectmode='browse')
        self.tree.heading('#0', text='任务 ID / 名称')
        for key, text in (('operation', '操作状态'), ('self', '自报状态'), ('verification', '独立验证')):
            self.tree.heading(key, text=text)
            self.tree.column(key, width=110, minwidth=85, stretch=False)
        self.tree.column('#0', width=260, minwidth=180)
        self.tree.pack(fill='x', padx=10, pady=6)
        self.tree.bind('<<TreeviewSelect>>', self.select_task)
        controls = ttk.Frame(self.dialog, padding=(10, 0))
        controls.pack(fill='x')
        self.new_button = ttk.Button(controls, text='新增任务', command=self.new_task)
        self.new_button.pack(side='left')
        self.delete_button = ttk.Button(controls, text='删除任务', command=self.delete_task)
        self.delete_button.pack(side='left', padx=6)
        self.save_button = ttk.Button(controls, text='保存任务草稿', command=self.save_task)
        self.save_button.pack(side='left')

        footer = ttk.Frame(self.dialog, padding=10)
        footer.pack(side='bottom', fill='x')
        self.export_button = ttk.Button(footer, text='预览与导出', command=self.preview)
        self.export_button.pack(side='left')
        self.import_button = ttk.Button(footer, text='导入所选任务结果', command=self.import_result)
        self.import_button.pack(side='left', padx=8)
        ttk.Button(footer, text='关闭', command=self.close).pack(side='right')

        area = ttk.Frame(self.dialog, padding=(10, 6))
        area.pack(fill='both', expand=True)
        self.canvas = tk.Canvas(area, highlightthickness=0)
        scroll = ttk.Scrollbar(area, orient='vertical', command=self.canvas.yview)
        scroll.pack(side='right', fill='y')
        self.canvas.pack(side='left', fill='both', expand=True)
        self.canvas.configure(yscrollcommand=scroll.set)
        form = ttk.Frame(self.canvas, padding=6)
        window = self.canvas.create_window((0, 0), window=form, anchor='nw')
        form.bind('<Configure>', lambda _event: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self.canvas.bind('<Configure>', lambda event: self.canvas.itemconfigure(window, width=event.width))
        for field, label in (('id', '稳定任务 ID（保存后不可改）'), ('title', '任务名称'),
                             ('instructions', '任务说明'), ('owned_paths', '负责的相对文件 / 目录（每行一个）'),
                             ('acceptance', '验收条件'), ('dependencies', '依赖任务 ID（每行一个，无依赖留空）')):
            ttk.Label(form, text=label).pack(anchor='w', pady=(6, 2))
            if field in ('id', 'title'):
                widget = ttk.Entry(form)
            else:
                row = ttk.Frame(form)
                row.pack(fill='x')
                widget = tk.Text(row, height=4, wrap='word', undo=True)
                bar = ttk.Scrollbar(row, command=widget.yview)
                bar.pack(side='right', fill='y')
                widget.configure(yscrollcommand=bar.set)
                widget.pack(side='left', fill='x', expand=True)
            if field in ('id', 'title'):
                widget.pack(fill='x')
            self.fields[field] = widget
        label = ttk.Label(form, text='\n'.join(LIMITATIONS) + '\n结果报告首行须含 task_id: 任务ID；任务单默认保留。', wraplength=650)
        label.pack(fill='x', pady=12)
        form.bind('<Configure>', lambda event: label.configure(wraplength=max(200, event.width - 20)), add='+')
        for widget in (self.canvas, form, *self.fields.values()):
            widget.bind('<MouseWheel>', self.scroll_form, add='+')
        self.dialog.protocol('WM_DELETE_WINDOW', self.close)
        self.load_editor({})

    def scroll_form(self, event):
        if isinstance(event.widget, tk.Text):
            return None
        self.canvas.yview_scroll(-int(event.delta / 120), 'units')
        return 'break'

    def collect(self):
        values = {key: widget.get('1.0', 'end-1c') if isinstance(widget, tk.Text) else widget.get()
                  for key, widget in self.fields.items()}
        for key in ('owned_paths', 'dependencies'):
            values[key] = [line.strip() for line in values[key].splitlines() if line.strip()]
        return values

    def load_editor(self, task):
        self.editing_id = task.get('id')
        for key, widget in self.fields.items():
            widget.configure(state='normal')
            value = task.get(key, '')
            if isinstance(value, list):
                value = '\n'.join(value)
            if isinstance(widget, tk.Text):
                widget.delete('1.0', 'end')
                widget.insert('1.0', value)
            else:
                widget.delete(0, 'end')
                widget.insert(0, value)
            if self.package_path is not None or (key == 'id' and self.editing_id):
                widget.configure(state='disabled')
        self.saved_editor = self.collect()
        self.canvas.yview_moveto(0)

    def dirty(self):
        return self.collect() != self.saved_editor

    def discard_ok(self):
        return not self.dirty() or messagebox.askyesno('未保存的草稿', '放弃当前未保存编辑？', parent=self.dialog)

    def leave_package_ok(self):
        if self.package_path is None and (self.tasks or self.dirty()):
            return messagebox.askyesno('未导出的任务包', '当前任务包尚未导出，放弃全部草稿？', parent=self.dialog)
        return True

    def refresh(self, selected=None):
        self.loading = True
        self.tree.delete(*self.tree.get_children())
        for task in self.tasks:
            self.tree.insert('', 'end', iid=task['id'], text=f"{task['id']} / {task['title']}",
                             values=(task.get('operation_status', 'not_started'),
                                     task.get('self_reported_status', 'unknown'),
                                     task.get('verification_status', 'unverified')))
        if selected and self.tree.exists(selected):
            self.tree.selection_set(selected)
        self.loading = False

    def select_task(self, _event=None):
        selection = self.tree.selection()
        if self.loading or not selection or selection[0] == self.editing_id:
            return
        if not self.discard_ok():
            if self.editing_id and self.tree.exists(self.editing_id):
                self.tree.selection_set(self.editing_id)
            else:
                self.tree.selection_remove(*selection)
            return
        self.load_editor(next(task for task in self.tasks if task['id'] == selection[0]))

    def new_task(self):
        if self.package_path is not None:
            messagebox.showerror('已导出任务包', '已导出任务包保持只读，请另开窗口编写新包。', parent=self.dialog)
            return
        if self.discard_ok():
            self.tree.selection_remove(*self.tree.selection())
            self.load_editor({})

    def save_task(self):
        try:
            if self.package_path is not None:
                raise ValueError('已导出任务包保持只读。')
            values = self.collect()
            tasks = [deepcopy(task) for task in self.tasks if task['id'] != self.editing_id]
            tasks.append(values)
            normalized = validate_tasks(tasks)
            self.tasks = normalized
            self.refresh(values['id'])
            self.load_editor(next(task for task in self.tasks if task['id'] == values['id']))
            self.notice.configure(text='草稿已保存在本窗口；导出前可继续修改。已应用常见凭据脱敏。')
        except (ValueError, OSError) as error:
            self.show_error(error)

    def delete_task(self):
        if self.package_path is not None:
            return
        if not self.editing_id:
            return
        if any(self.editing_id in task['dependencies'] for task in self.tasks):
            self.show_error(ValueError('其他任务依赖此任务，请先调整依赖。'))
            return
        if messagebox.askyesno('删除草稿任务', '删除当前任务？', parent=self.dialog):
            self.tasks = [task for task in self.tasks if task['id'] != self.editing_id]
            self.refresh()
            self.load_editor({})

    def preview(self):
        try:
            if self.package_path is not None:
                raise ValueError('此任务包已导出；可导入结果或另开窗口创建新包。')
            if self.dirty():
                raise ValueError('请先保存当前任务草稿，再预览导出。')
            tasks = validate_tasks(self.tasks)
            name = _relative(self.name.get())
            if '/' in name:
                raise ValueError('名称只能为一个新目录名，不能含路径分隔符。')
            if _safe_text(name) != name:
                raise ValueError('任务包目录名包含敏感内容，请调整名称。')
            self.preview_snapshot = (name, deepcopy(tasks))
            if self.preview_dialog and self.preview_dialog.winfo_exists():
                self.preview_dialog.destroy()
            self.preview_dialog = tk.Toplevel(self.dialog)
            self.preview_dialog.title('确认任务包导出（已脱敏预览）')
            self.preview_dialog.geometry('780x620')
            self.preview_dialog.transient(self.dialog)
            self.preview_dialog.grab_set()
            buttons = ttk.Frame(self.preview_dialog, padding=10)
            buttons.pack(side='bottom', fill='x')
            ttk.Button(buttons, text='选择上级目录并确认导出', command=self.confirm_export).pack(side='left')
            ttk.Button(buttons, text='取消', command=self.preview_dialog.destroy).pack(side='right')
            frame = ttk.Frame(self.preview_dialog)
            frame.pack(fill='both', expand=True)
            self.preview_text = tk.Text(frame, wrap='word')
            bar = ttk.Scrollbar(frame, command=self.preview_text.yview)
            bar.pack(side='right', fill='y')
            self.preview_text.configure(yscrollcommand=bar.set)
            self.preview_text.pack(side='left', fill='both', expand=True)
            self.preview_text.insert('1.0', f'任务包：{name}\n\n' + '\n'.join(LIMITATIONS) + '\n\n' +
                                     '\n\n'.join(render_task(task) for task in tasks))
            self.preview_text.configure(state='disabled')
            return self.preview_dialog
        except (ValueError, OSError) as error:
            self.show_error(error)
            return None

    def confirm_export(self):
        if self.preview_snapshot is None or self.package_path is not None:
            return
        parent = filedialog.askdirectory(parent=self.preview_dialog, title='选择上级目录（将在其中创建新任务包目录）')
        if not parent:
            return
        name, tasks = self.preview_snapshot
        try:
            destination = Path(parent) / name
            create_package(destination, tasks)
            self.set_package(destination, load_package(destination))
            self.preview_dialog.destroy()
            messagebox.showinfo('导出完成', '任务包已完整写入。交接单默认保留；未启动或批准任何任务。', parent=self.dialog)
        except (ValueError, OSError) as error:
            self.show_error(error)

    def set_package(self, path, package):
        self.package_path = Path(path)
        self.package = package
        self.tasks = package['tasks']
        self.name.set(package['name'])
        self.name_entry.configure(state='disabled')
        for button in (self.save_button, self.new_button, self.delete_button, self.export_button):
            button.configure(state='disabled')
        self.notice.configure(text='任务包已导出（只读）；导入仅存证，自报结果不代表独立验证。')
        selected = self.editing_id if any(task['id'] == self.editing_id for task in self.tasks) else self.tasks[0]['id']
        self.refresh(selected)
        self.load_editor(next(task for task in self.tasks if task['id'] == selected))

    def open_package(self):
        if not self.leave_package_ok():
            return
        path = filedialog.askopenfilename(parent=self.dialog, title='选择任务包 manifest.json',
                                          filetypes=[('任务包', 'manifest.json')])
        if not path:
            return
        try:
            package = load_package(path)
            self.set_package(Path(path).parent, package)
        except (ValueError, OSError) as error:
            self.show_error(error)

    def import_result(self):
        if self.package_path is None or not self.tree.selection():
            self.show_error(ValueError('请先导出或打开任务包，并选择要关联的任务。'))
            return
        path = filedialog.askopenfilename(parent=self.dialog, title='选择 UTF-8 结果报告',
                                          filetypes=[('结果文档', '*.md *.txt'), ('全部文件', '*')])
        if not path:
            return
        try:
            task_id = self.tree.selection()[0]
            record = import_task_result(self.package_path, task_id, path)
            self.set_package(self.package_path, load_package(self.package_path))
            self.notice.configure(text=f"已导入 {task_id}；自报：{record['self_reported_status']}；独立验证：未验证。证据及哈希已保存。")
        except (ValueError, OSError) as error:
            self.show_error(error)

    def show_error(self, error):
        # Filesystem exceptions may contain user paths; show a fixed message for them.
        text = str(error) if isinstance(error, ValueError) else '文件操作失败（' + type(error).__name__ + '），未报告成功；请检查目录权限、占用或已有文件。'
        messagebox.showerror('任务包操作未完成', text, parent=self.dialog)

    def close(self):
        if self.leave_package_ok():
            self.dialog.destroy()
