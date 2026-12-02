"""Acceptance evidence; all paid recovery still uses the original controller."""
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox
from tkinter.scrolledtext import ScrolledText


def open_panel(app, parent, run_directory=None):
    from .completion_contracts import read_record, file_results, confirm_human
    window=tk.Toplevel(parent); window.title('验收与恢复'); window.geometry('880x640')
    if hasattr(app,'_prepare_toplevel'):
        app._prepare_toplevel(window,width_ratio=.8,height_ratio=.8,max_size=(1000,760),min_size=(740,520))
    window.grid_columnconfigure(0,weight=1)
    window.grid_rowconfigure(1,weight=3)
    window.grid_rowconfigure(2,weight=2)
    root=Path(run_directory) if run_directory else None
    ttk.Label(window,text='逐条完成条件：模型意见不代表机器通过；人工确认只记录人工判断。',wraplength=840).grid(row=0,column=0,sticky='w',padx=10,pady=8)
    tree=ttk.Treeview(window,columns=('status','source','evidence'),show='tree headings',height=9)
    tree.heading('#0',text='完成条件'); tree.heading('status',text='核验结果'); tree.heading('source',text='证据来源'); tree.heading('evidence',text='证据文件')
    tree.column('#0',width=370);tree.column('status',width=90);tree.column('source',width=90);tree.column('evidence',width=210)
    tree.grid(row=1,column=0,sticky='nsew',padx=10)
    output=ScrolledText(window,wrap='word',height=10);output.grid(row=2,column=0,sticky='nsew',padx=10,pady=8)
    if hasattr(app,'_style_text_widget'): app._style_text_widget(output)
    status=tk.StringVar(value='未选择运行' if root is None else str(root))
    ttk.Label(window,textvariable=status,wraplength=840).grid(row=3,column=0,sticky='w',padx=10)
    evidence_var=tk.StringVar()
    evidence_row=ttk.Frame(window);evidence_row.grid(row=4,column=0,sticky='ew',padx=10)
    ttk.Label(evidence_row,text='人工证据（运行目录内相对文件）：').pack(side='left')
    ttk.Entry(evidence_row,textvariable=evidence_var).pack(side='left',fill='x',expand=True)
    contract=None
    def busy():
        controller=getattr(app,'automatic_window',None)
        worker=getattr(app,'worker',None)
        return bool((controller and controller.busy) or (worker and worker.is_alive()))
    def refresh():
        nonlocal contract
        tree.delete(*tree.get_children()); output.configure(state='normal');output.delete('1.0','end')
        try:
            contract=read_record(root,'completion-contract.json') if root else None
            results=(file_results(root) if contract and contract['task_type']=='files' else read_record(root,'completion-results.json')) if root else None
            if not contract: output.insert('end','完成条件：未记录。旧运行不会推断通过。\n')
            rows={r['id']:r for r in (results or {}).get('conditions',[])}
            for c in (contract or {}).get('conditions',[]):
                r=rows.get(c['id'],{})
                tree.insert('', 'end',iid=c['id'],text=c['text'],values=({'passed':'通过','failed':'失败','unverified':'未验证'}.get(r.get('status'),'未记录'),{'human':'人工','model':'模型意见','machine':'机器','not_recorded':'未记录'}.get(r.get('evidence_source'),'未记录'),r.get('evidence_path') or '无证据'))
            brakes=read_record(root,'run-brakes.json') if root else None
            output.insert('end','预算上限与失败熔断分开：恢复不放宽预算或原批准。\n')
            for member,item in (brakes or {}).get('members',{}).items():
                output.insert('end',f"成员 {member}：{'暂停' if item['paused'] else '可调用'}；连续失败 {item['failures']}；原因 {item['reason'] or '无'}\n范围：仅本运行的该成员；已发出调用等待完成并保留有效成果。\n")
            history=read_record(root,'recovery-records.json') if root else None
            for item in (history or {}).get('attempts',[]):
                output.insert('end',f"恢复尝试 {item['attempt']}：{item.get('previous_status','未记录')} → {item.get('result','未记录')}\n复用：{', '.join(item.get('reused',[])) or '无'}；重跑：{', '.join(item.get('rerun',[])) or '无'}\n")
            status.set(str(root) if root else '未选择运行；仅展示说明')
        except (OSError,ValueError,TypeError,KeyError) as error:
            contract=None;status.set('记录损坏或无法安全读取：'+type(error).__name__)
        finally: output.configure(state='disabled')
    def recover():
        controller=getattr(app,'automatic_window',None)
        if busy() or not root or not controller or not controller.text_directory or Path(controller.text_directory).resolve()!=root.resolve():
            messagebox.showerror('不能恢复','需回到原会话与原任务，等待正在执行的任务结束；文件任务仍走原审批恢复入口。',parent=window);return
        controller.start(True)
        refresh()
    def confirm(passed):
        selected=tree.selection()
        if busy() or not root or not contract or not selected: status.set('请先选择条件，并等待运行结束。');return
        try:
            results=read_record(root,'completion-results.json') or file_results(root)
            if not results: raise ValueError('暂无可确认的产物记录')
            if results['contract_sha256'] != contract['sha256']: raise ValueError('完成条件已改变，请刷新后重新选择')
            row=next((r for r in results['conditions'] if r['id']==selected[0]),None)
            if row is None: raise ValueError('完成条件已改变，请刷新后重新选择')
            evidence=evidence_var.get().strip() or row.get('evidence_path')
            if not evidence: raise ValueError('该条件缺少产物证据，不能确认')
            if not messagebox.askyesno('人工确认','你已人工检查所选证据？此操作只记录人工判断，不代表机器通过。',parent=window): return
            confirm_human(root,selected[0],contract['sha256'],evidence,passed=passed,authorized=True)
            refresh()
        except (OSError,ValueError,KeyError) as error: status.set(str(error))
    buttons=ttk.Frame(window);buttons.grid(row=5,column=0,sticky='ew',padx=10,pady=8)
    ttk.Button(buttons,text='刷新记录',command=refresh).pack(side='left')
    ttk.Button(buttons,text='人工确认通过',command=lambda:confirm(True)).pack(side='left',padx=5)
    ttk.Button(buttons,text='人工确认失败',command=lambda:confirm(False)).pack(side='left')
    ttk.Button(buttons,text='原控制器确认恢复…',command=recover).pack(side='right')
    refresh()
    return window
