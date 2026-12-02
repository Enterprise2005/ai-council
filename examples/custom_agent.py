"""自定义 CLI 示例：python.exe examples/custom_agent.py --model demo。

提示词由 stdin 输入，回答由 stdout 输出，诊断写入 stderr；退出码非零表示失败。
与原生适配器不同，本示例不具备文件工具或工具禁用保证。CLI token 上限仅为提示，
应用另有 max_output_chars 字符上限及进程输出 16 MiB 安全上限。
"""
import argparse
import sys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--model', default='demo')
    parser.add_argument('--fail', action='store_true')
    args = parser.parse_args()
    prompt = sys.stdin.read()
    if args.fail:
        print('示例请求失败', file=sys.stderr)
        return 1
    print(f'[{args.model}] 收到提示词：{prompt}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
