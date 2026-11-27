# -*- coding: utf-8 -*-
"""一键刷课的执行子系统。

模块分工：
  store     三张表（runs / run_items / run_logs）的读写，无业务判断
  planner   预检：读课程状态，算出"这次要做什么"的 item 清单
  executor  执行：后台线程按 item 依次执行，推进度、写日志、支持暂停/继续
  bank      题库：本地题目归档与答案匹配
  examcheck 考试卷核对：交卷前确认每一题都有答案
  review    成绩复核：unconfirmed 的考试按 30s/2min/5min 只读复核
  service   RunService：预检/开始/暂停/继续/取消 的对外面
  autologin 自动登录守护：令牌过期时用已保存密码重登一次
"""

# 对外只暴露 RunService：api.py 里写的是 `from .runner import RunService`
from .service import RunService  # noqa: E402,F401

__all__ = ["RunService"]
