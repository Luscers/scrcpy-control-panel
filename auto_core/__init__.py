# -*- coding: utf-8 -*-
"""通用手机自动化内核（auto_core）。

模块划分：
  device    adb 封装：点击/滑动/截屏/当前窗口/启动 App
  screen    读屏：截图 + Windows OCR（文字 + 坐标）
  tasks     TaskDef 定义 + 任务行定位（标题/按钮）
  state     当日任务状态持久化（断点续跑）
  actions   通用动作：浏览、打开 App、听歌、看视频
  runner    调度循环：扫描任务 → 执行 → 验证 → 记录
"""
