"""Human-readable projection only; never replaces approval-bound source data."""

def readable_proposal(proposal):
    plan = proposal.get('auto_plan')
    if not isinstance(plan, dict): return proposal['plan']
    names = {item['id']: item.get('name', item['id']) for item in plan.get('candidates', [])}
    def member(identifier):
        return names.get(identifier, {'codex':'CODEX', 'dsh':'DSH', 'claude':'CLAUDE'}.get(identifier, identifier or '未指定'))
    lines = ['待批准的实施方案（尚未创建或修改文件）', '', '你的需求：' + proposal['goal'],
             '目标目录：' + proposal['target'],
             '操作：' + ('修改已有项目' if proposal.get('workflow') == 'modify_project' else '创建新项目'), '',
             '分工：规划 ' + member(plan.get('planner')) + '；整合 ' + member(plan.get('integrator')) + '；复核 ' + member(plan.get('verifier')),
             '最多同时执行 ' + str(plan.get('max_workers', 3)) + ' 项任务；依赖任务等待前置完成。', '', '准备完成的工作']
    for index, task in enumerate(plan.get('tasks', []), 1):
        lines += ['', str(index) + '. ' + task['goal'], '负责人：' + member(task['member_id']),
                  '涉及文件：' + '、'.join(task.get('allowed_paths', [])),
                  '前置任务：' + ('、'.join(task.get('depends_on', [])) or '无，可先开始'),
                  '所需材料与约定：' + str(task.get('inputs', '未说明')),
                  '分配依据：' + str(task.get('reason', '未说明')), '验收要求：']
        lines += ['  • ' + text for text in task.get('acceptance', [])]
    for key, label in [('constraints','限制与风险'), ('required_user_inputs','仍需你提供的信息'),
                       ('verification_commands','批准后执行的机器检查（目前尚未运行）'), ('manual_checks','人工检查（未执行不算通过）')]:
        values = plan.get(key, [])
        if values: lines += ['', label] + ['• ' + str(value) for value in values]
    lines += ['', '下一步', '确认需求、目录、文件范围和验收要求后，点击“审阅并批准”。',
              '批准后在隔离副本实施；机器验收与交付校验通过后才交付。仍需额外原生 Codex 检查，可能收费。',
              '若上面仍缺必要信息，请先补齐再重新规划，不要批准不符合需求的方案。',
              '完整原文与配置绑定仍保存在协作证据中；审批窗口可切换查看。']
    return '\n'.join(lines)
