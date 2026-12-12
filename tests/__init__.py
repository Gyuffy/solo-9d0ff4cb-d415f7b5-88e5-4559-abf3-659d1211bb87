import os
import sys

# 兼容 `python3 -I`（隔离模式不把当前目录加入 sys.path）：
# 以本文件位置定位项目根目录，保证测试能 import app 包。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
