"""自动协作桌面入口；文件执行继续使用主窗口批准链。"""
from __future__ import annotations
import json
import os
import queue
import threading
import time
import uuid
from copy import deepcopy
from pathlib import Path
from datetime import datetime

TYPES = {'纯文本': 'text', '修改已有项目': 'modify_project', '创建新项目': 'new_project'}

class AutomaticWindow:
    def __init__(self, app):
        from .auto_collaboration import build_candidates
        self.app = app
        tk, ttk = app.tk, app.ttk
        self.dialog = tk.Toplevel(app.root); self.dialog.title('自动协作')
        self.dialog.transient(app.root)
        app._prepare_toplevel(self.dialog, width_ratio=.8, height_ratio=.85,
                             max_size=(1150, 900), min_size=(760, 600))
        self.events = queue.Queue(); self.busy = False; self.closed = False
        self.cancel_event = threading.Event(); self.plan = None; self.directory = None; self.text_directory = None
        self.dialog.protocol('WM_DELETE_WINDOW', self.close)
        self.candidates = build_candidates(app.settings)
        outer = ttk.Frame(self.dialog, padding=12); outer.pack(fill='both', expand=True)
        self.tabs = ttk.Notebook(outer); self.tabs.pack(fill='both',expand=True)
        body = ttk.Frame(self.tabs); self.tabs.add(body,text='任务与成员')
        self.output_page=ttk.Frame(self.tabs); self.tabs.add(self.output_page,text='进度与产物')
        self.task_type = tk.StringVar(value='纯文本')
        ttk.Label(body, text='任务类型').pack(anchor='w')
        self.type_combo = ttk.Combobox(body, textvariable=self.task_type, values=list(TYPES), state='readonly')
        self.type_combo.pack(fill='x')
        self.project = tk.StringVar(value=app.project_var.get())
        row = ttk.Frame(body); row.pack(fill='x', pady=5)
        ttk.Label(row, text='项目／新项目目标目录').pack(side='left')
        ttk.Entry(row, textvariable=self.project).pack(side='left', fill='x', expand=True)
        ttk.Button(row, text='浏览', command=self.browse).pack(side='right')
        planners = [f"{c['name']} [{c['id']}]" for c in self.candidates if c.get('planning')]
        self.planner = tk.StringVar(value=planners[0] if planners else '')
        ttk.Label(body, text='规划入口（默认第一个可规划成员；失败不会自动换站）').pack(anchor='w')
        self.planner_combo = ttk.Combobox(body, textvariable=self.planner, values=planners, state='readonly')
        self.planner_combo.pack(fill='x')
        self.build_budget_controls(body)
        ttk.Label(body, text='输入任务即可，无需填写特长或 JSON。API／CLI 调用可能收费；费用未知不推算。').pack(anchor='w', pady=5)
        self.goal = tk.Text(body, height=4, wrap='word'); self.goal.pack(fill='x')
        ttk.Label(body, text='可选能力评估：选择启用成员后点击评估；小样本结果不代表可靠排名。').pack(anchor='w', pady=5)
        self.members = ttk.Treeview(body, columns=('basis',), show='tree headings', height=3, selectmode='extended')
        self.members.heading('#0', text='启用成员'); self.members.heading('basis', text='能力与限制／评估依据')
        self.members.column('#0', width=150); self.members.column('basis', width=600)
        self.members.pack(fill='x')
        for c in self.candidates:
            self.members.insert('', 'end', iid=c['id'], text=c['name'], values=(c.get('capability', '')+'；'+c.get('limitation','')+'；'+c.get('unavailable_reason',''),))
        self.refresh_evaluations()
        buttons = ttk.Frame(outer); buttons.pack(fill='x', pady=8)
        self.start_button = ttk.Button(buttons, text='开始自动协作', command=self.start); self.start_button.pack(side='left')
        self.retry_button = ttk.Button(buttons, text='重试失败文本任务', command=lambda: self.start(True), state='disabled'); self.retry_button.pack(side='left', padx=5)
        self.eval_button = ttk.Button(buttons, text='评估选中成员…', command=self.evaluate); self.eval_button.pack(side='left')
        self.cancel_button = ttk.Button(buttons, text='取消并清理', command=self.cancel, state='disabled'); self.cancel_button.pack(side='left', padx=5)
        ttk.Button(buttons, text='打开证据目录', command=self.open_evidence).pack(side='right')
        self.status = tk.StringVar(value='就绪；文本直接执行，文件方案生成后仍须在主窗口批准。')
        ttk.Label(outer, textvariable=self.status, wraplength=1000).pack(anchor='w')
        from tkinter.scrolledtext import ScrolledText
        self.output = ScrolledText(self.output_page, wrap='word', height=14); self.output.pack(fill='both', expand=True)
        if hasattr(app,'_style_text_widget'):
            app._style_text_widget(self.goal); app._style_text_widget(self.output)
        self.dialog.after(100, self.poll)

    def browse(self):
        from tkinter import filedialog
        path = filedialog.askdirectory(parent=self.dialog)
        if path: self.project.set(path)

    def build_budget_controls(self, parent):
        tk, ttk = self.app.tk, self.app.ttk
        ttk.Label(parent, text='本次调用上限\n留空不限额', wraplength=205).pack(anchor='w', pady=(6, 0))
        self.budget_limit = tk.StringVar()
        self.budget_entry = ttk.Entry(parent, textvariable=self.budget_limit, width=12)
        self.budget_entry.pack(fill='x')
        self.budget_status = tk.StringVar(value='仅适用自动模式；费用未知；CLI 内部请求不计为独立应用调用。能力评估不在任务预算内，需单独确认费用。')
        ttk.Label(parent, textvariable=self.budget_status, wraplength=205).pack(fill='x')

    def read_budget_limit(self):
        value = self.budget_limit.get().strip()
        if not value: return None
        if not value.isascii() or not value.isdecimal() or int(value) <= 0:
            raise ValueError('调用次数必须为正整数，或留空不限额')
        return int(value)

    def budget_confirmation(self, limit, retry):
        text = '\n新尝试额度：'+('不限额' if limit is None else str(limit))+'；费用未知。'
        if retry:
            from .execution import call_budget_snapshot
            snapshot = call_budget_snapshot(self.text_directory)
            total = snapshot['reserved'] + snapshot.get('historical_reserved', 0) if snapshot else '未知'
            text += f'\n历史累计调用：{total}；保留已完成子任务，重跑未完成子任务及整合/验收；仍须验证原配置绑定。'
            from .auto_collaboration import read_text_retry_record
            record = read_text_retry_record(Path(self.text_directory)/'automatic-result.json', self.plan)
            preserved = [key for key, item in record['tasks'].items() if item.get('status') == 'completed']
            rerun = [key for key, item in record['tasks'].items() if item.get('status') != 'completed']
            text += '\n保留：'+(', '.join(preserved) or '无')+'\n重跑：'+(', '.join(rerun) or '无子任务')+'；整合及验收重新调用。'
        return text

    def refresh_evaluations(self):
        from .agent_evaluation import load_evaluations, work_recommendation
        try: records = load_evaluations(self.app.settings)
        except (OSError,ValueError): records = {}
        for member, record in records.items():
            if self.members.exists(member):
                current = self.members.item(member, 'values')[0]
                scores = work_recommendation(record)
                self.append(str(self.members.item(member, 'text')) + '：' + scores)
                self.members.item(member, values=(current+'；评估：'+('已过期' if record.get('stale') else record.get('status', '未知'))+' '+scores,))

    def append(self, text):
        self.output.insert('end', str(text)+'\n'); self.output.see('end')

    def show_plan(self, plan):
        self.append('规划入口：'+str(plan.get('planner_id', plan.get('planner','未知'))))
        self.append(f"并发上限：{plan.get('max_workers',3)}；同一路径冲突会拒绝，依赖任务等待前置完成。")
        for task in plan.get('tasks',[]):
            member=next((c['name'] for c in self.candidates if c['id']==task['member_id']),task['member_id'])
            self.append(f"\n{task['id']} · {member} [{task['member_id']}]：{task['goal']}\n选择依据：{task['reason']}\n"
                        f"等待前置：{'、'.join(task.get('depends_on',[])) or '无'}\n验收：{'；'.join(task['acceptance'])}")
            if task.get('allowed_paths'): self.append('允许文件：'+'、'.join(task['allowed_paths']))
        if plan.get('task_type')=='files':
            self.append('文件由应用在隔离副本确定性合并；模型整合报告和统一机器验收分别记录。')

    def fee_confirm(self):
        return self.app.messagebox.askyesno('确认真实调用', '将调用所选成员，可能产生费用；未知费用无法估算。启用的通用 CLI 可承担文本任务，以当前用户权限访问文件和网络，应用无法验证其隔离；仅应启用你信任的程序。'+getattr(self, '_budget_confirmation', '')+'\n继续吗？', parent=self.dialog)

    def launch(self, work):
        self.busy = True; self.cancel_event = threading.Event()
        self._run_started = time.monotonic()
        self._last_output = None
        self._run_phase = '准备调用'
        self._run_terminal = False
        self.tabs.select(self.output_page)
        for button in (self.start_button, self.retry_button, self.eval_button): button.configure(state='disabled')
        self.cancel_button.configure(state='normal'); self.status.set('正在执行；等待、并发及验收进度见下方。')
        self.budget_entry.configure(state='disabled')
        def worker():
            try: work()
            except Exception as error:
                from .execution import release_call_budget
                if self.directory: release_call_budget(self.directory)
                self.events.put(('error', {'message': str(error)}))
            finally:
                if self.cancel_event.is_set() and self.directory:
                    from .execution import release_call_budget
                    release_call_budget(self.directory)
                self.events.put(('finished', {}))
        try:
            threading.Thread(target=worker, name='automatic-collaboration', daemon=True).start()
        except RuntimeError:
            self.events.put(('error', {'message': '后台线程启动失败，尚未派发本次模型调用，请稍后重试。'}))
            self.events.put(('finished', {}))

    def start(self, retry=False):
        if self.busy: return
        if getattr(self.app,'worker',None) and self.app.worker.is_alive():
            self.status.set('主窗口任务正在执行，请等待其结束。'); return
        goal = self.goal.get('1.0','end-1c').strip()
        if not goal or not self.planner.get():
            self.status.set('请输入任务并配置至少一个可规划的启用成员。'); return
        kind = self.plan['task_type'] if retry and self.plan else TYPES[self.task_type.get()]
        target = Path(self.project.get()).resolve() if self.project.get().strip() else None
        if kind != 'text' and target is None:
            self.status.set('请填写项目目标目录。'); return
        if retry and (not self.plan or self.plan.get('task_type') != 'text'): return
        if retry and (kind!='text' or goal!=self.plan['goal'] or not self.text_directory):
            self.status.set('任务内容或类型已改变，请点击“开始自动协作”建立新运行。'); return
        try:
            limit = self.read_budget_limit()
            self._budget_confirmation = self.budget_confirmation(limit, retry)
        except (OSError, ValueError, TypeError) as error:
            self.status.set(str(error)); return
        if not self.fee_confirm(): return
        from .pipeline import app_runs_root
        if not retry:
            self.directory = app_runs_root()/('auto-'+uuid.uuid4().hex)
            if kind=='text': self.text_directory=self.directory
        else: self.directory=self.text_directory
        planner = self.planner.get().rsplit('[',1)[-1].rstrip(']')
        settings = deepcopy(self.app.settings)
        selected = self.selected_ids() if hasattr(self, 'selected_ids') else None
        if retry and selected is not None and selected != self.plan.get('selected_member_ids'):
            self.status.set('本次成员已改变，请重新开始协作。'); return
        def work():
            from .auto_collaboration import plan_automatically, run_text_plan
            emit = lambda k,p: self.events.put((k,p))
            from .execution import bind_call_budget, release_call_budget
            from .call_budget import CallBudget
            self.budget_token = bind_call_budget(self.directory, CallBudget(limit), self.cancel_event, emit)
            if not retry:
                self.plan = plan_automatically(goal, settings, project=target, task_type='text' if kind=='text' else 'files',
                    run_directory=self.directory, cancel_event=self.cancel_event, emit=emit, preferred_planner=planner,
                    selected_member_ids=selected)
                self.events.put(('plan', self.plan))
            if self.cancel_event.is_set(): return
            if kind == 'text':
                result = run_text_plan(self.plan, settings, run_directory=self.directory,
                    cancel_event=self.cancel_event, emit=emit, retry_failed=retry)
                self.events.put(('result', result))
                release_call_budget(self.directory)
            else:
                from .auto_files import execution_plan_text
                from .modification import preflight_git_project
                from .execution import validate_new_project_target
                if kind == 'modify_project': base = preflight_git_project(target).head
                else:
                    validate_new_project_target(target, app_root=Path(__file__).resolve().parents[1]); base = None
                proposal = dict(goal=goal, target=str(target), workflow=kind, plan=execution_plan_text(self.plan, settings),
                    run_directory=str(self.directory), auto_plan=self.plan, base_head=base, budget_token=self.budget_token)
                from .pipeline import _write_text
                _write_text(self.directory/'04-codex-final.md', proposal['plan'])
                self.events.put(('proposal', proposal))
        self.launch(work)

    def evaluate(self):
        if self.busy: return
        if getattr(self.app,'worker',None) and self.app.worker.is_alive():
            self.status.set('主窗口任务正在执行，请等待其结束。'); return
        members = list(self.members.selection())
        if not members:
            self.status.set('请先选中要评估的启用成员。'); return
        self._budget_confirmation = '\n此次为独立能力评估，不属于任务预算，需单独确认费用。'
        if not self.fee_confirm(): return
        from .pipeline import app_runs_root
        self.directory = app_runs_root()/('evaluation-'+uuid.uuid4().hex)
        def work():
            from .agent_evaluation import evaluate_agents
            evaluate_agents(self.app.settings, members, run_directory=self.directory, cancel_event=self.cancel_event,
                emit=lambda k,p: self.events.put((k,p)))
            self.events.put(('evaluated', {}))
        self.launch(work)

    def cancel(self):
        if self.busy:
            self.cancel_event.set(); self.status.set('正在取消并等待所有调用清理完成…')

    def update_run_indicator(self):
        if not self.busy or getattr(self, '_run_terminal', False): return
        started = getattr(self, '_run_started', None)
        if started is None: return
        now = time.monotonic()
        elapsed = max(0, int(now - started))
        waiting = '尚无模型输出' if self._last_output is None else f'距最近输出 {max(0, int(now-self._last_output))} 秒'
        phase = '正在取消，等待调用清理' if self.cancel_event.is_set() else self._run_phase
        self.status.set(f'运行中 · {phase} · 已等待 {elapsed//60:02d}:{elapsed%60:02d} · {waiting}（不代表模型已有进展）')

    def poll(self):
        if self.closed: return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind in ('error', 'result', 'proposal', 'evaluated'):
                    self._run_terminal = True
                if kind == 'log' and payload.get('line'):
                    self._last_output = time.monotonic()
                if kind == 'state':
                    self._run_phase = {'automatic_planning': '正在规划分工', 'integration': '正在整合',
                                       'acceptance': '正在验收'}.get(payload.get('stage'), payload.get('message') or '正在执行')
                elif kind == 'task':
                    self._run_phase = '任务执行 · ' + str(payload.get('task_id', payload.get('id', '')))
                elif kind == 'evaluation':
                    self._run_phase = '能力评估 · ' + str(payload.get('kind', ''))

                if kind == 'finished':
                    self.busy = False
                    self.start_button.configure(state='normal'); self.eval_button.configure(state='normal')
                    self.cancel_button.configure(state='disabled')
                    self.budget_entry.configure(state='normal')
                    if self.plan and self.plan.get('task_type') == 'text': self.retry_button.configure(state='normal')
                    if self.cancel_event.is_set(): self.status.set('调用已结束并完成清理；已完成成果保留。')
                    if hasattr(self, 'finished'): self.finished()
                elif kind == 'plan': self.show_plan(payload)
                elif kind == 'proposal':
                    if self.cancel_event.is_set():
                        self.status.set('已取消；方案不进入批准入口。'); continue
                    self.app.goal_text.delete('1.0','end'); self.app.goal_text.insert('1.0',payload['goal'])
                    self.app.project_var.set(payload['target'])
                    self.app.events.put(('proposal_ready', payload))
                    self.status.set('文件方案已就绪；请回主窗口审阅并批准。')
                    if hasattr(self, 'record_proposal'): self.record_proposal(payload)
                elif kind == 'result':
                    self.append('\n最终产物：\n'+payload.get('text','尚无完整整合产物'))
                    for task_id,task in payload.get('tasks',{}).items():
                        self.append(f"{task_id}：{task['status']}"+(f" · {task['error']}" if task.get('error') else ''))
                        if payload.get('status')!='completed' and task.get('text'): self.append(task['text'])
                    acceptance=payload.get('acceptance',{})
                    self.append('验收依据：'+'；'.join(acceptance.get('evidence',[])))
                    self.append('未验证项：'+'；'.join([*payload.get('limitations',[]),*acceptance.get('limitations',[])]))
                    self.append(f"本次执行等待（不含规划）：{payload.get('wall_duration_seconds','未知')} 秒；调用与用量见证据目录。")
                    self.status.set('结果：'+('cancelled' if self.cancel_event.is_set() else payload.get('status','未知'))+'；验收与未验证项见记录。')
                    if hasattr(self, 'record_result'): self.record_result(payload)
                elif kind == 'evaluated':
                    self.refresh_evaluations(); self.status.set('评估完成；固定小样本结果不构成可靠排名。')
                elif kind == 'budget':
                    self.budget_status.set(f"已占用 {payload['reserved']}；剩余 {payload['remaining'] if payload['remaining'] is not None else '不限额'}；费用未知；历史累计 {payload.get('historical_reserved',0)}")
                else:
                    if kind=='task': self.append(f"任务 {payload.get('task_id',payload.get('id',''))}：{payload.get('status','未知')}")
                    elif kind=='state': self.append(payload.get('message',''))
                    elif kind=='evaluation': self.append(f"评估 {payload.get('member_id','')} · {payload.get('kind','')}：{payload.get('status','')}，固定检查得分 {payload.get('score','未知')}")
                    elif kind=='log':
                        if hasattr(self.app, '_append_log'): self.app._append_log(payload.get('line',''))
                        else: self.append(payload.get('line',''))
                    else: self.append(payload.get('message',str(payload)))
                    if kind == 'error': self.status.set('失败：'+payload.get('message','未知错误')+'；不会自动换站或重试。')
        except queue.Empty: pass
        self.update_run_indicator()
        self.dialog.after(100, self.poll)

    def open_evidence(self):
        if self.directory and self.directory.is_dir(): os.startfile(self.directory)

    def close(self):
        if self.busy:
            self.cancel(); return
        self.closed = True; self.dialog.destroy()
