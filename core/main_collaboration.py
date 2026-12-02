"""主页面绑定已有自动协作控制器，不创建第二个任务窗口。"""
from __future__ import annotations

import queue
import threading

from .auto_ui import AutomaticWindow


CONTINUE_REQUESTS = {'继续', '继续做', '继续执行', '接着做', '接着执行'}


def is_continuation(text):
    return text.strip().rstrip('。！!？?').strip() in CONTINUE_REQUESTS


def continuation_goal(chat, project, workflow):
    from pathlib import Path
    if (chat.collaboration_mode != 'automatic' or Path(chat.project).resolve() != Path(project).resolve()
            or chat.workflow != workflow):
        raise ValueError('项目或工作方式已改变，不能继续旧任务；请明确输入完整需求。')
    for message in reversed(chat.messages):
        if message.get('role') != 'user': continue
        text = message.get('automatic_goal') or message.get('text', '')
        if not isinstance(text, str):
            raise ValueError('原任务记录损坏，请重新输入完整需求。')
        if 'automatic_project' in message and (not isinstance(message['automatic_project'], str) or not message['automatic_project'].strip()):
            raise ValueError('原任务项目绑定损坏，请重新输入完整需求。')
        if not text.strip() or is_continuation(text): continue
        if ('automatic_project' in message and
                (Path(message['automatic_project']).resolve() != Path(project).resolve()
                 or message.get('automatic_workflow') != workflow)):
            raise ValueError('原任务绑定的项目或工作方式不同，请明确输入完整需求。')
        return text
    raise ValueError('当前会话没有可继续的原任务，请先输入完整需求；不会单独发送“继续做”。')


class MainCollaboration(AutomaticWindow):
    def __init__(self, app, parent):
        self.app = app
        self.dialog = app.root
        self.events = queue.Queue()
        self.busy = self.closed = False
        self.cancel_event = threading.Event()
        self.plan = self.directory = self.text_directory = None
        self.active_member_ids = []
        self._pending_goal = None
        self._text_context = None
        self._evaluated = False
        self.member_vars = {}
        self.candidates = []
        tk, ttk = app.tk, app.ttk
        self.panel = ttk.Frame(parent)
        self.panel.grid(row=10, column=0, sticky='ew', pady=(6, 12))
        ttk.Label(self.panel, text='本次使用的 Agent', style='Section.TLabel').pack(anchor='w')
        ttk.Label(self.panel, text='启用＝可用；勾选＝本次候选', style='Muted.TLabel').pack(anchor='w')
        self.member_frame = ttk.Frame(self.panel); self.member_frame.pack(fill='x', pady=5)
        self.manage_button = ttk.Button(self.panel, text='管理 Agent…', command=self.manage)
        self.manage_button.pack(fill='x')
        ttk.Label(self.panel, text='规划负责人（仅从本次候选选择）').pack(anchor='w', pady=(8, 2))
        self.planner = tk.StringVar()
        self.planner_combo = ttk.Combobox(self.panel, textvariable=self.planner, state='readonly', width=18)
        self.planner_combo.pack(fill='x')
        self.planner_combo.bind('<<ComboboxSelected>>', self.selection_changed)
        self.eval_button = ttk.Button(self.panel, text='评估本次所选成员…', command=self.evaluate)
        self.eval_button.pack(fill='x', pady=(5, 0))
        self.retry_button = ttk.Button(self.panel, text='重试失败文本任务', command=lambda: self.start(True), state='disabled')
        self.retry_button.pack(fill='x', pady=5)
        ttk.Button(self.panel, text='打开协作证据', command=self.open_evidence).pack(fill='x')
        ttk.Button(self.panel, text='任务与验收…', command=self.open_workbench).pack(fill='x', pady=5)
        for letter, title in [('b', '待办与产物…'), ('a', '验收与恢复…'), ('c', '配置与运行服务…')]:
            ttk.Button(self.panel, text=title, command=lambda key=letter: self.open_enhancement(key)).pack(fill='x', pady=2)
        self.build_budget_controls(self.panel)
        self.dependency = tk.StringVar()
        ttk.Label(self.panel, textvariable=self.dependency, wraplength=205, style='Muted.TLabel').pack(fill='x', pady=5)
        self.task_type = tk.StringVar(value='纯文本')
        self.project = app.project_var
        self.goal = app.goal_text
        self.output = app.execution_output
        self.status = app.status_var
        self.start_button = app.start_button
        self.cancel_button = app.cancel_button
        self.tabs = app.execution_tabs
        self.output_page = self.output.frame.master
        self.refresh_members(initial=True)
        app.root.after(100, self.poll)

    def selected_ids(self):
        return [c['id'] for c in self.candidates if self.member_vars[c['id']].get()]

    def clear_context(self):
        self.plan = self.text_directory = self._text_context = None
        self.retry_button.configure(state='disabled')

    def open_workbench(self):
        from .workbench_ui import open_workbench
        return open_workbench(self.app)

    def open_enhancement(self, letter):
        from .seven_b_ui import open_enhancement
        try:
            return open_enhancement(self.app, letter)
        except (OSError, ValueError, ImportError, TypeError, KeyError):
            self.app.messagebox.showerror('增强面板打开失败', '模块或记录异常，请检查安装与运行记录。', parent=self.app.root)

    def context(self):
        from pathlib import Path
        return (self.app.current_chat.id, str(Path(self.project.get()).resolve()), self.app.workflow_var.get())

    def refresh_members(self, initial=False):
        if self.busy: return
        from .auto_collaboration import build_candidates
        old = self.selected_ids()
        old_planner = self.planner.get()
        self.candidates = build_candidates(self.app.settings)
        for widget in self.member_frame.winfo_children(): widget.destroy()
        self.member_vars = {}
        configured = {a['id']: a for a in self.app.settings.agents}
        for c in self.candidates:
            identifier = c['id']
            selected = c.get('available', False) if initial else identifier in old
            var = self.app.tk.BooleanVar(value=selected)
            self.member_vars[identifier] = var
            model = configured.get(identifier, {}).get('model') or ('原生配置' if c.get('kind')=='native' else '模型未填')
            short_id = identifier[:8] if sum(x['id'][:8]==identifier[:8] for x in self.candidates)==1 else identifier
            text = c['name']
            self.app.ttk.Checkbutton(self.member_frame, text=text, variable=var,
                command=self.selection_changed).pack(fill='x', pady=3)
            self.app.ttk.Label(self.member_frame,
                text=f"[{short_id}] {model}\n{c.get('kind', '未知')} · {'可用' if c.get('available') else '未就绪'} · {c.get('capability','未知')}",
                wraplength=200, style='Muted.TLabel').pack(fill='x')
        self.selection_changed()
        if not initial and old_planner and old_planner not in self.planner_combo['values']:
            self.planner.set('')
            self.update_heading()
        if not initial and set(old) - set(self.member_vars):
            self.status.set('部分成员已停用或删除，本次选择已移除；未自动替换，请检查后开始。')

    def selection_changed(self, _event=None):
        if self.busy:
            for identifier, var in self.member_vars.items(): var.set(identifier in self.active_member_ids)
            return
        selected = self.selected_ids()
        planners = [f"{c['name']} [{c['id']}]" for c in self.candidates
                    if c['id'] in selected and c.get('planning')]
        previous = self.planner.get()
        self.planner_combo.configure(values=planners)
        self.planner.set(previous if previous in planners else (planners[0] if planners else ''))
        self.app.pending_proposal = None
        self.app.approve_button.configure(state='disabled')
        self.app._update_start_state()
        self.update_heading()

    def update_heading(self):
        if self.app.collaboration_var.get() == '自动分工':
            planner = self.planner.get()
            label = planner.rsplit(' [',1)[0] if planner else '未选择可规划成员'
            self.app.chat_heading.set('任务与讨论 · 规划：'+label)
        file_task = self.app._selected_workflow() in {'modify_project','new_project'}
        self.dependency.set('文件任务额外依赖：原生 Codex 只读检查与机器验收；不冒充所选 API 已读取项目。批准后才写入隔离副本。'
            if file_task else '纯文本只使用提供的材料；不代表已读取项目或完成联网调研。费用未知；评估不是前置要求。')

    def manage(self):
        if self.app._is_running(): return
        from .agent_ui import manage_agents
        from copy import deepcopy
        # The manager edits a draft and rolls it back if this persistence callback fails.
        agents = deepcopy(self.app.settings.agents)
        def persist():
            self.app.save_agent_configs(agents)
        manage_agents(self.app, self.app.root, agents, persist)

    def fee_confirm(self):
        names = [c['name'] for c in self.candidates if c['id'] in self.selected_ids()]
        message = '将调用本次所选成员，可能产生费用；不会自动换站或重试。\n候选：'+'、'.join(names)
        if self.task_type.get() != '纯文本':
            message += '\n文件方案批准后还需额外调用原生 Codex 进行只读检查及验收，也可能收费；缺少此能力时不能交付。'
        message += getattr(self, '_continuation_note', '')
        message += '\n通用 CLI 以当前用户权限运行，可访问文件和网络；只应选择信任的程序。'+getattr(self, '_budget_confirmation', '')+'\n继续吗？'
        return self.app.messagebox.askyesno('确认真实调用', message, parent=self.dialog)

    def append(self, text):
        self.output.configure(state='normal')
        super().append(text)
        self.output.configure(state='disabled')

    def start(self, retry=False):
        if self.app._is_running(): return
        self._continuation_note = ''
        requested = self.goal.get('1.0', 'end-1c').strip()
        self._resolved_goal = requested
        if not retry and is_continuation(requested):
            try:
                self._resolved_goal = continuation_goal(self.app.current_chat, self.project.get(), self.app._selected_workflow())
            except ValueError as error:
                self.status.set(str(error)); return
            self._continuation_note = '\n将继续原任务：' + self._resolved_goal + '\n本次重新规划，可能重复调用；不沿用旧审批，文件方案仍需重新批准。'
            self.goal.delete('1.0', 'end'); self.goal.insert('1.0', self._resolved_goal)
        if retry and self._text_context != self.context():
            self.clear_context()
            self.status.set('会话、项目或工作方式已改变，请开始新的协作。'); return
        from .auto_collaboration import selected_candidates
        selected = self.selected_ids()
        try: selected_candidates(self.app.settings, selected)
        except ValueError as error:
            self.status.set(str(error)+'；请点击“管理 Agent”。'); return
        if not self.planner.get():
            self.status.set('请勾选至少一个可规划的 API／原生成员；通用 CLI 只能接文本子任务。'); return
        self.task_type.set({'modify_project':'修改已有项目', 'new_project':'创建新项目'}.get(self.app._selected_workflow(), '纯文本'))
        if not retry:
            if not self.app._ensure_chat_context(): return
            self.app.pending_proposal = None
            self.plan = None
            self.app._set_text(self.output, '')
            self._text_context = self.context()
        self.active_member_ids = list(selected)
        self._pending_goal = None if retry else requested
        super().start(retry)

    def launch(self, work):
        if self._pending_goal:
            message = dict(role='user', text=self._pending_goal,
                automatic_goal=self._resolved_goal, automatic_project=str(self.project.get()),
                automatic_workflow=self.app._selected_workflow())
            messages = self.app.current_chat.messages
            if not messages or messages[-1] != message:
                messages.append(message)
            if not self.app._save_chat():
                self.app._render_chat()
                self.status.set('对话保存失败，尚未调用模型；输入已保留，请解决保存问题后重试。')
                return
            self.app._render_chat()
            self.app.chat_input.delete('1.0','end')
        self._pending_goal = None
        self.app._set_busy(True)
        super().launch(work)
        self.app._update_start_state()

    def set_controls(self, busy):
        self.budget_entry.configure(state='disabled' if busy else 'normal')
        for widget in self.member_frame.winfo_children(): widget.configure(state='disabled' if busy else 'normal')
        self.manage_button.configure(state='disabled' if busy else 'normal')
        self.planner_combo.configure(state='disabled' if busy else 'readonly')
        self.eval_button.configure(state='disabled' if busy else 'normal')
        self.retry_button.configure(state='disabled' if busy or not self.plan or self.plan.get('task_type')!='text' else 'normal')

    def finished(self):
        self.app._set_busy(False)
        if self._evaluated:
            self._evaluated = False
            self.refresh_members()
        self.app._update_start_state()

    def show_plan(self, plan):
        output = self.output
        self.output = self.app.final_output
        self.app._set_text(self.output, '')
        try: super().show_plan(plan)
        finally: self.output = output
        self.app.reference_tabs.select(self.app.final_output.frame.master)
        self.app.last_run_directory = self.directory

    def record_proposal(self, proposal):
        from .plan_presentation import readable_proposal
        summary = readable_proposal(proposal)
        self.app._set_text(self.app.final_output, summary)
        self.app.final_output.see("1.0")
        self.app.reference_tabs.select(self.app.final_output.frame.master)
        self.app.current_chat.committee = proposal['plan']
        self.app.current_chat.messages.append(dict(role='assistant', name='自动协作方案（待批准）', text=summary))
        self.app._save_chat(); self.app._render_chat()

    def record_result(self, result):
        text = f"结果：{result.get('status', '未知')}\n"+self.output.get('1.0', 'end-1c')
        self.app.current_chat.messages.append(dict(role='assistant', name='自动协作产物', text=text))
        self.app.current_chat.committee = text
        self.app._save_chat(); self.app._render_chat()

    def evaluate(self):
        if self.app._is_running(): return
        self._continuation_note = ''
        members = self.selected_ids()
        if not members:
            self.status.set('请先勾选要评估的成员。'); return
        self.task_type.set('纯文本')
        self._budget_confirmation = '\n此次为独立能力评估，不属于任务预算；另行收费确认，不自动触发。'
        if not self.fee_confirm(): return
        from .pipeline import app_runs_root
        from .agent_evaluation import evaluate_agents
        from copy import deepcopy
        import uuid
        self.directory = app_runs_root()/('evaluation-'+uuid.uuid4().hex)
        settings = deepcopy(self.app.settings)
        self.active_member_ids = list(members)
        self._pending_goal = None
        def work():
            evaluate_agents(settings, members, run_directory=self.directory,
                cancel_event=self.cancel_event, emit=lambda k,p: self.events.put((k,p)))
            if not self.cancel_event.is_set(): self.events.put(('evaluated', {}))
        self.launch(work)

    def refresh_evaluations(self):
        self._evaluated = True
        self.append('能力评估已保存；仅作固定小样本参考，配置改变后旧结果失效。')
        from .agent_evaluation import load_evaluations, work_recommendation
        try:
            records = load_evaluations(self.app.settings)
        except (OSError, ValueError):
            self.append('无法读取能力建议，请检查评估记录。')
            return
        for candidate in self.candidates:
            if candidate['id'] in self.active_member_ids and candidate['id'] in records:
                self.append(candidate['name'] + '：' + work_recommendation(records[candidate['id']]))


    def close(self):
        if self.busy: self.cancel()
