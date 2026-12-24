# -*- coding: utf-8 -*-
"""让 `python -m unittest discover -s tests` 在任何机器 clone 后直接能跑。

Muse01 沙箱实测报 `ModuleNotFoundError: activation_v2`：测试文件 import 的是
converters/ 里的模块，而 unittest discover 只把 tests/ 目录放进 sys.path，
除非调用方记得手动设 PYTHONPATH，否则整套单测直接 7 个 ERROR。
这里把 converters/ 挂进 sys.path，把「记得设环境变量」这个隐藏前提消掉。
"""
import os
import sys

_CONV = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "converters")
if os.path.isdir(_CONV) and _CONV not in sys.path:
    sys.path.insert(0, _CONV)
