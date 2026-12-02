"""Conservative per-member brakes; existing CallBudget remains the independent cap."""
from contextlib import contextmanager
import threading
from .completion_contracts import read_record, write_record


class CallPaused(RuntimeError): pass


class RunBrakes:
    def __init__(self, root):
        self.root=root
        self.lock=threading.RLock()
        self.member_locks={}
        self.persistence_failed=False
        self.data=read_record(root,'run-brakes.json') or dict(members={})
        members=self.data.get('members')
        if not isinstance(members,dict): raise ValueError('熔断记录损坏')
        for key,item in members.items():
            if (not isinstance(key,str) or not isinstance(item,dict) or type(item.get('failures')) is not int
                    or item['failures']<0 or type(item.get('paused')) is not bool
                    or item.get('reason') not in ('authentication','consecutive_failures','invalid_artifact',None)):
                raise ValueError('熔断记录损坏')

    def snapshot(self):
        with self.lock:
            import copy
            return copy.deepcopy(self.data)

    def check(self, member):
        with self.lock:
            if self.persistence_failed: raise OSError('熔断记录保存失败，停止后续派发；需显式恢复')
            item=self.data['members'].get(member,{})
            if item.get('paused'): raise CallPaused('成员已暂停：'+str(item['reason'])+'；需原控制器人工确认恢复；不会探测或换站')

    def failure(self, member, error):
        from .call_budget import BudgetExceeded, CallCancelled, CallDeadlineExceeded
        if isinstance(error,(CallPaused,BudgetExceeded,CallCancelled,CallDeadlineExceeded)): return
        from .process_runner import ProcessExecutionError
        if isinstance(error, ProcessExecutionError) and getattr(error.result, 'cancelled', False):
            return
        with self.lock:
            item=self.data['members'].setdefault(member,dict(failures=0,paused=False,reason=None))
            item['failures']+=1
            code=getattr(error,'diagnostic_code',None)
            if code=='authentication': item.update(paused=True,reason='authentication')
            elif item['failures']>=3: item.update(paused=True,reason='invalid_artifact' if code=='incomplete' else 'consecutive_failures')
            item.update(scope='member_in_this_run', recovery='原上下文显式重试并重新确认费用；配置变化需重新规划', in_flight='已派发调用等待完成并保留有效成果，不撤销费用')
            self._save()

    def _save(self):
        try:
            self.data=write_record(self.root,'run-brakes.json',self.data)
        except OSError:
            self.persistence_failed=True
            raise
        self.persistence_failed=False

    def resume(self, member, *, authorized=False):
        if authorized is not True: raise ValueError('恢复需要显式人工授权')
        with self.lock:
            item=self.data['members'].get(member)
            if item:
                item.update(failures=0,paused=False,reason=None)
                self._save()

    @contextmanager
    def guard(self, member):
        with self.lock: lock=self.member_locks.setdefault(member,threading.Lock())
        # One member is serial, so authentication failure is observed before its next send.
        with lock:
            self.check(member)
            try: yield
            except Exception as error:
                try:
                    self.failure(member,error)
                except OSError as persistence_error:
                    error.add_note('熔断记录保存失败：' + type(persistence_error).__name__)
                raise
            else:
                with self.lock:
                    item=self.data['members'].get(member)
                    if item and not item['paused']:
                        item.update(failures=0,reason=None)
                        self._save()


_registry = {}
_registry_lock = threading.Lock()


def get_brakes(root):
    from pathlib import Path
    key=Path(root).resolve()
    with _registry_lock:
        if key not in _registry: _registry[key]=RunBrakes(key)
        return _registry[key]


def guarded_call(root, member, runner):
    from pathlib import Path
    if root is None or not (Path(root)/'completion-contract.json').exists(): return runner()
    with get_brakes(root).guard(member.casefold()): return runner()



def release_brakes(root):
    from pathlib import Path
    with _registry_lock: _registry.pop(Path(root).resolve(),None)
