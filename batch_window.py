"""批量投递窗口 —— 导入 Excel、查看岗位池、人工勾选、分批发送。

以非模态 Toplevel 打开，主窗口保持可用。
UI 与后台线程通过 queue.Queue + after 轮询通信，所有 Tk 操作都在主线程。
"""
import datetime as _dt
import os
import queue
import re
import sys
import threading
import tkinter as tk
from collections import Counter
from tkinter import filedialog, messagebox, scrolledtext, ttk

import batch_sender
import excel_parser
import job_classifier
import job_pool
import text_parser
from job_pool import (
    FLAG_LABELS,
    STATUS_FAILED,
    STATUS_LABELS,
    STATUS_NEEDS_REVIEW,
    STATUS_PENDING,
    STATUS_QUEUED,
    STATUS_SENT,
    STATUS_SKIPPED,
    JobPool,
    count_sent_today,
    is_sendable,
    split_emails,
)


def _base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = _base_dir()
JOBS_FILE = os.path.join(BASE_DIR, "jobs.json")
BATCH_STATE_FILE = os.path.join(BASE_DIR, "batch_state.json")
AI_FILTER_CACHE_FILE = os.path.join(BASE_DIR, "ai_filter_cache.json")
RESUMES_DIR = os.path.join(BASE_DIR, "resumes")

BG = "#F0F0F0"


def _work_area(win):
    """主屏可用区域（排除任务栏），逻辑像素 (x, y, w, h)。"""
    screen_w = win.winfo_screenwidth()
    screen_h = win.winfo_screenheight()
    if sys.platform.startswith("win"):
        try:
            import ctypes
            from ctypes import wintypes
            rect = wintypes.RECT()
            # SPI_GETWORKAREA；DPI 未感知进程拿到的就是逻辑像素
            if ctypes.windll.user32.SystemParametersInfoW(
                    0x0030, 0, ctypes.byref(rect), 0):
                return (rect.left, rect.top,
                        rect.right - rect.left, rect.bottom - rect.top)
        except Exception:
            pass
    return 0, 0, screen_w, screen_h


DEFAULT_BATCH = {
    "interval_min": 30,
    "interval_max": 60,
    "batch_size": 30,
    "cooldown_minutes": 20,
    "daily_cap": 80,
    "quiet_hours": {"enabled": False, "start": 22, "end": 8},
    "scan_dir": "",
    "processed_files": {},
    "subject_template": "",
    "body": "尊敬的招聘负责人，\n\n您好！\n\n请查收附件中的个人简历，期待您的回复。\n\n此致\n敬礼",
    "geometry": "",
}


def _truncate(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:max(0, limit - 1)] + "…"


def _safe_filename(name, fallback="简历"):
    name = batch_sender.sanitize_filename(name, fallback)
    root, ext = os.path.splitext(name)
    if len(name) > 120:
        name = root[:120 - len(ext)] + ext
    return name


class ScrollableFrame(tk.Frame):
    """带垂直滚动条的容器，用于放很多岗位/邮箱勾选项。"""

    def __init__(self, parent, bg=BG):
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0,
                                yscrollincrement=20)
        self.scrollbar = ttk.Scrollbar(self, orient=tk.VERTICAL,
                                       command=self.canvas.yview)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._window = self.canvas.create_window((0, 0), window=self.inner,
                                                 anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<MouseWheel>", self._on_mousewheel)

    def _on_inner_configure(self, event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event):
        self.canvas.itemconfigure(self._window, width=event.width)

    def _on_mousewheel(self, event):
        self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
        return "break"

    def bind_wheel_tree(self):
        self._bind_recursive(self.inner)

    def _bind_recursive(self, widget):
        widget.bind("<MouseWheel>", self._on_mousewheel)
        for child in widget.winfo_children():
            self._bind_recursive(child)


class BatchWindow:
    def __init__(self, app, send_email_fn, save_history_fn, save_config_fn):
        self.app = app
        self.send_email_fn = send_email_fn
        self.save_history_fn = save_history_fn
        self.save_config_fn = save_config_fn
        self.records = app.records

        self.f_title = getattr(app, "f_title", ("Microsoft YaHei UI", 14, "bold"))
        self.f_heading = getattr(app, "f_heading", ("Microsoft YaHei UI", 10, "bold"))
        self.f_body = getattr(app, "f_body", ("Microsoft YaHei UI", 10))
        self.f_small = getattr(app, "f_small", ("Microsoft YaHei UI", 9))

        self.batch_cfg = dict(DEFAULT_BATCH)
        saved_cfg = dict(app.config.get("batch") or {})
        self.batch_cfg.update(saved_cfg)
        quiet = dict(DEFAULT_BATCH["quiet_hours"])
        quiet.update(saved_cfg.get("quiet_hours") or {})
        self.batch_cfg["quiet_hours"] = quiet
        if not isinstance(self.batch_cfg.get("processed_files"), dict):
            self.batch_cfg["processed_files"] = {}
        if not self.batch_cfg.get("body"):
            self.batch_cfg["body"] = DEFAULT_BATCH["body"]
        self.body_value = self.batch_cfg["body"]

        self.pool = JobPool(JOBS_FILE)
        self.checked_ids = set()
        self.current_id = None
        self.visible_jobs = []
        self.job_items = {}   # 岗位 ID -> 表格行 ID
        self.item_jobs = {}   # 表格行 ID -> 岗位 ID（鼠标事件里拿到的是行 ID）
        self._refresh_gen = 0
        self._filter_after = None
        self._detail_after = None
        self._closing = False
        self._importing = False
        self._sending_ui = False
        self._active_tasks = []
        self._run_total = 0
        self._run_index = 0
        self._run_sent = 0
        self._run_failed = 0
        self._job_task_counts = Counter()
        self._job_success = Counter()
        self._job_attempts = Counter()
        self._poll_after_id = None

        self.event_queue = queue.Queue()
        self.sender = None

        # 拖动勾选状态
        self._drag_active = False
        self._drag_pressed_check = False
        self._drag_anchor_id = None
        self._drag_target_state = False
        self._drag_moved = False
        self._drag_start_y = 0
        self._last_check_anchor_id = None
        self._auto_scroll_id = None

        self.win = tk.Toplevel(app.root)
        self.win.title("批量投递")
        self.win.configure(bg=BG)
        self.win.minsize(1120, 640)
        self._restore_geometry()
        self.win.protocol("WM_DELETE_WINDOW", self._on_close)

        self.city_filter = set()
        self.city_vars = {}
        # AI 岗位类型 / 自定义方向筛选
        self.type_filter = set()
        self.type_vars = {}
        self.view_type = None          # 仅查看某个类型（不勾选）
        self.type_panel = None         # 自绘下拉面板
        self.type_panel_scroll = None
        self.type_panel_inner = None
        self.type_name_labels = {}
        self._type_panel_open = False
        self.semantic_query = ""
        self.semantic_ids = None
        self.semantic_reasons = {}
        self._semantic_cache = None
        self._ai_busy = ""
        self._ai_cancel = None

        self._build_ui()
        self._refresh_table(rebuild_cities=True)
        self._poll_after_id = self.win.after(150, self._poll_events)
        self.win.after(500, self._check_resume)

    # ------------------------------------------------------------------
    # 窗口
    # ------------------------------------------------------------------

    def _restore_geometry(self):
        wa_x, wa_y, wa_w, wa_h = _work_area(self.win)
        width = min(1320, max(900, wa_w - 80))
        height = min(820, max(600, wa_h - 70))
        x = y = None
        saved = self.batch_cfg.get("geometry") or ""
        match = re.match(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", str(saved))
        if match:
            width = min(max(int(match.group(1)), 1120), wa_w)
            height = min(max(int(match.group(2)), 640),
                         max(640, wa_h - 40))
            x = int(match.group(3))
            y = int(match.group(4))
        if x is None:
            root = self.app.root
            try:
                rx, ry = root.winfo_rootx(), root.winfo_rooty()
                rw, rh = root.winfo_width(), root.winfo_height()
                x = rx + (rw - width) // 2
                y = ry + (rh - height) // 2
            except tk.TclError:
                x = wa_x + (wa_w - width) // 2
                y = wa_y + (wa_h - height) // 2
        # 标题栏 + 边框约占 30~40 逻辑像素，留足余量，避免底部压到任务栏
        frame = 40 if sys.platform.startswith("win") else 28
        x = max(wa_x, min(x, wa_x + wa_w - width - 8))
        y = max(wa_y, min(y, wa_y + wa_h - height - frame))
        self.win.geometry(f"{width}x{height}+{x}+{y}")

    def _build_ui(self):
        main = tk.Frame(self.win, bg=BG)
        main.pack(fill=tk.BOTH, expand=True, padx=6, pady=4)

        # ---- 顶部工具栏 ----
        top = tk.Frame(main, bg=BG)
        top.pack(fill=tk.X)
        self.btn_import = tk.Button(top, text="导入 Excel", font=self.f_small,
                                    command=self._import_dialog)
        self.btn_import.pack(side=tk.LEFT)
        self.btn_scan = tk.Button(top, text="扫描文件夹", font=self.f_small,
                                  command=self._scan_dialog)
        self.btn_scan.pack(side=tk.LEFT, padx=(4, 0))
        self.btn_paste = tk.Button(top, text="粘贴文本", font=self.f_small,
                                   command=self._paste_dialog)
        self.btn_paste.pack(side=tk.LEFT, padx=(4, 0))
        self.count_label = tk.Label(top, text="", font=self.f_small, bg=BG,
                                    fg="#555555")
        self.count_label.pack(side=tk.LEFT, padx=(12, 0))
        self.btn_settings = tk.Button(top, text="设置", font=self.f_small,
                                      command=self._open_settings)
        self.btn_settings.pack(side=tk.RIGHT)

        # ---- 筛选栏（两行） ----
        filters = tk.Frame(main, bg=BG)
        filters.pack(fill=tk.X, pady=(5, 2))

        # 第一行：地点 / 关键词 / 岗位类型 / AI 归类 / 状态
        filter_row1 = tk.Frame(filters, bg=BG)
        filter_row1.pack(fill=tk.X)

        self.city_btn = tk.Menubutton(filter_row1, text="地点：全部",
                                      font=self.f_small, bg="white",
                                      relief=tk.GROOVE, padx=5, pady=2)
        self.city_menu = tk.Menu(self.city_btn, tearoff=False)
        self.city_btn.configure(menu=self.city_menu)
        self.city_btn.pack(side=tk.LEFT)

        tk.Label(filter_row1, text="关键词", font=self.f_small, bg=BG).pack(
            side=tk.LEFT, padx=(10, 3))
        self.keyword_var = tk.StringVar()
        self.keyword_entry = ttk.Entry(filter_row1, textvariable=self.keyword_var,
                                       width=14)
        self.keyword_entry.pack(side=tk.LEFT)
        self.keyword_var.trace_add("write", lambda *args: self._schedule_refresh())

        self.type_btn = tk.Button(filter_row1, text="岗位类型：全部",
                                  font=self.f_small, bg="white",
                                  relief=tk.GROOVE, padx=5, pady=2,
                                  command=self._toggle_type_panel)
        self.type_btn.pack(side=tk.LEFT, padx=(10, 0))
        self.btn_classify = tk.Button(filter_row1, text="AI 归类",
                                      font=self.f_small,
                                      command=self._classify_missing)
        self.btn_classify.pack(side=tk.LEFT, padx=(4, 0))

        self.only_remote = tk.BooleanVar(value=False)
        self.only_unsubmitted = tk.BooleanVar(value=False)
        self.only_review = tk.BooleanVar(value=False)
        for text, var in (("可远程", self.only_remote),
                          ("仅未投", self.only_unsubmitted),
                          ("仅需确认", self.only_review)):
            tk.Checkbutton(filter_row1, text=text, variable=var,
                           font=self.f_small, bg=BG, activebackground=BG,
                           command=self._refresh_table).pack(side=tk.LEFT,
                                                            padx=(8, 0))

        # 第二行：自定义方向 / AI 筛选 / 清除；右侧选中前 N 条
        filter_row2 = tk.Frame(filters, bg=BG)
        filter_row2.pack(fill=tk.X, pady=(3, 0))

        right_filter = tk.Frame(filter_row2, bg=BG)
        right_filter.pack(side=tk.RIGHT)
        tk.Label(right_filter, text="选中前", font=self.f_small, bg=BG).pack(side=tk.LEFT)
        self.n_var = tk.StringVar(value="20")
        ttk.Spinbox(right_filter, from_=1, to=999, width=5,
                    textvariable=self.n_var).pack(side=tk.LEFT, padx=3)
        tk.Label(right_filter, text="条", font=self.f_small, bg=BG).pack(side=tk.LEFT)
        tk.Button(right_filter, text="应用", font=self.f_small,
                  command=self._select_first_n).pack(side=tk.LEFT, padx=(4, 0))

        tk.Label(filter_row2, text="自定义方向", font=self.f_small,
                 bg=BG).pack(side=tk.LEFT)
        self.semantic_var = tk.StringVar()
        self.semantic_entry = ttk.Entry(filter_row2,
                                        textvariable=self.semantic_var, width=22)
        self.semantic_entry.pack(side=tk.LEFT, padx=(3, 4))
        self.semantic_entry.bind("<Return>",
                                 lambda e: self._apply_semantic_filter())
        self.btn_ai_filter = tk.Button(filter_row2, text="AI 筛选",
                                       font=self.f_small,
                                       command=self._apply_semantic_filter)
        self.btn_ai_filter.pack(side=tk.LEFT)
        self.btn_clear_semantic = tk.Button(filter_row2, text="清除",
                                            font=self.f_small,
                                            command=self._clear_semantic_filter)
        self.btn_clear_semantic.pack(side=tk.LEFT, padx=(4, 0))
        self.ai_status = tk.Label(filter_row2, text="", font=self.f_small,
                                  bg=BG, fg="#555555")
        self.ai_progress = ttk.Progressbar(filter_row2, mode="indeterminate",
                                           length=80)
        self.btn_ai_cancel = tk.Button(filter_row2, text="取消",
                                       font=self.f_small,
                                       command=self._cancel_ai_job)

        # ---- 底部先占位，避免窗口偏矮时被表格挤掉 ----
        self._build_bottom(main)

        # ---- 主体：左右分栏 ----
        pw = ttk.PanedWindow(main, orient=tk.HORIZONTAL)
        pw.pack(fill=tk.BOTH, expand=True)
        self._pw = pw

        left = tk.Frame(pw, bg=BG)
        right = tk.Frame(pw, bg=BG)
        pw.add(left, weight=3)
        pw.add(right, weight=2)
        self._build_table(left)
        self._build_detail(right)

    def _build_table(self, parent):
        columns = ("check", "company", "position", "city", "remote",
                   "email", "status", "source")
        style = ttk.Style(self.win)
        style.configure("Batch.Treeview", rowheight=26, font=self.f_body)
        style.configure("Batch.Treeview.Heading", font=self.f_heading)

        self.tree = ttk.Treeview(parent, columns=columns, show="headings",
                                 selectmode="browse", style="Batch.Treeview")
        headings = {
            "check": "☑", "company": "公司", "position": "岗位 / 标题",
            "city": "地点", "remote": "远程", "email": "邮箱",
            "status": "状态", "source": "来源",
        }
        widths = {
            "check": (34, 34), "company": (115, 80), "position": (220, 130),
            "city": (72, 52), "remote": (42, 36), "email": (160, 110),
            "status": (60, 50), "source": (58, 50),
        }
        for col in columns:
            self.tree.heading(col, text=headings[col])
            width, minwidth = widths[col]
            self.tree.column(col, width=width, minwidth=minwidth,
                             stretch=(col == "position"),
                             anchor=("center" if col in
                                     ("check", "city", "remote", "status", "source")
                                     else "w"))

        vsb = ttk.Scrollbar(parent, orient=tk.VERTICAL,
                            command=self.tree.yview)
        hsb = ttk.Scrollbar(parent, orient=tk.HORIZONTAL,
                            command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        parent.rowconfigure(0, weight=1)
        parent.columnconfigure(0, weight=1)

        self.tree.tag_configure("odd", background="#FAFAFA")
        self.tree.tag_configure("checked", background="#E8F2FF")
        self.tree.tag_configure("review", foreground="#B26A00")
        self.tree.tag_configure("sent", foreground="#2E7D32")
        self.tree.tag_configure("failed", foreground="#C62828")
        self.tree.tag_configure("queued", foreground="#1565C0")
        self.tree.tag_configure("skipped", foreground="#888888")

        self.tree.bind("<Button-1>", self._on_tree_press)
        self.tree.bind("<B1-Motion>", self._on_tree_motion)
        self.tree.bind("<ButtonRelease-1>", self._on_tree_release)
        self.tree.bind("<MouseWheel>", self._wheel_tree)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<space>", self._toggle_current)

    def _build_detail(self, parent):
        vpan = ttk.PanedWindow(parent, orient=tk.VERTICAL)
        vpan.pack(fill=tk.BOTH, expand=True)
        top = tk.Frame(vpan, bg=BG)
        bottom = tk.Frame(vpan, bg=BG)
        vpan.add(top, weight=3)
        vpan.add(bottom, weight=2)

        self.detail_title = tk.Label(top, text="未选择岗位", font=self.f_heading,
                                     bg=BG, anchor="w")
        self.detail_title.pack(fill=tk.X, padx=2)

        form = tk.Frame(top, bg=BG)
        form.pack(fill=tk.X, padx=2, pady=(3, 3))
        form.columnconfigure(1, weight=1)

        self.var_company = tk.StringVar()
        self.var_position = tk.StringVar()
        self.var_city = tk.StringVar()
        self.var_emails = tk.StringVar()
        self.var_naming = tk.StringVar()
        self.var_remote = tk.BooleanVar(value=False)
        self._populating = False

        fields = [
            ("公司", self.var_company),
            ("岗位", self.var_position),
            ("地点", self.var_city),
            ("邮箱", self.var_emails),
            ("命名格式", self.var_naming),
        ]
        self._entries = {}
        for row, (label, var) in enumerate(fields):
            tk.Label(form, text=label, font=self.f_small, bg=BG,
                     anchor="e", width=7).grid(row=row, column=0, sticky="e",
                                               padx=(0, 4), pady=1)
            entry = ttk.Entry(form, textvariable=var)
            entry.grid(row=row, column=1, sticky="ew", pady=1)
            entry.bind("<FocusOut>", self._save_fields)
            entry.bind("<Return>", self._save_fields)
            self._entries[label] = entry
        tk.Checkbutton(form, text="可远程", variable=self.var_remote,
                       font=self.f_small, bg=BG, activebackground=BG,
                       command=self._save_fields).grid(
            row=len(fields), column=1, sticky="w", pady=(2, 0))

        self.review_scroll = ScrollableFrame(top, bg=BG)
        self.review_scroll.pack(fill=tk.BOTH, expand=True, padx=2, pady=(2, 0))
        self.review_inner = self.review_scroll.inner

        jd_head = tk.Frame(bottom, bg=BG)
        jd_head.pack(fill=tk.X, padx=2)
        tk.Label(jd_head, text="JD 原文（只读）", font=self.f_small, bg=BG,
                 fg="#555555").pack(side=tk.LEFT)
        self.source_label = tk.Label(jd_head, text="", font=self.f_small,
                                     bg=BG, fg="#777777")
        self.source_label.pack(side=tk.RIGHT)

        self.jd_text = scrolledtext.ScrolledText(
            bottom, wrap=tk.WORD, font=self.f_body, height=8, width=36,
            state=tk.DISABLED,
        )
        self.jd_text.pack(fill=tk.BOTH, expand=True, padx=2, pady=(2, 0))
        self.jd_text.bind("<MouseWheel>", self._wheel_text)

    def _build_bottom(self, main):
        bottom = tk.Frame(main, bg=BG)
        bottom.pack(side=tk.BOTTOM, fill=tk.X, pady=(4, 0))

        subject_row = tk.Frame(bottom, bg=BG)
        subject_row.pack(fill=tk.X)
        tk.Label(subject_row, text="主题模板", font=self.f_small, bg=BG).pack(side=tk.LEFT)
        self.subject_var = tk.StringVar(value=self.batch_cfg.get("subject_template", ""))
        subject_entry = ttk.Entry(subject_row, textvariable=self.subject_var)
        subject_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 4))
        subject_entry.bind("<FocusOut>", lambda e: self._save_batch_config())
        tk.Label(subject_row, text="留空则用命名格式；支持 {岗位} {公司} {姓名}",
                 font=self.f_small, bg=BG, fg="#888888").pack(side=tk.LEFT)
        tk.Button(subject_row, text="编辑正文", font=self.f_small,
                  command=self._edit_body).pack(side=tk.LEFT, padx=(6, 0))

        actions = tk.Frame(bottom, bg=BG)
        actions.pack(fill=tk.X, pady=(4, 0))
        self.selection_label = tk.Label(actions, text="已勾选 0 个岗位",
                                        font=self.f_small, bg=BG,
                                        fg="#333333")
        self.selection_label.pack(side=tk.LEFT)

        self.btn_start = tk.Button(actions, text="开始投递", font=self.f_body,
                                   command=self._start_send, bg="#4A90D9",
                                   fg="white", activebackground="#3A7BC0",
                                   activeforeground="white", padx=10)
        self.btn_start.pack(side=tk.RIGHT)
        tk.Button(actions, text="预览", font=self.f_small,
                  command=self._preview).pack(side=tk.RIGHT, padx=(0, 6))
        tk.Button(actions, text="清空勾选", font=self.f_small,
                  command=self._clear_checks).pack(side=tk.RIGHT, padx=(0, 6))
        tk.Button(actions, text="全选当前筛选", font=self.f_small,
                  command=self._select_all_filtered).pack(side=tk.RIGHT, padx=(0, 6))

        progress_row = tk.Frame(bottom, bg=BG)
        progress_row.pack(fill=tk.X, pady=(4, 0))
        self.progress = ttk.Progressbar(progress_row, mode="determinate",
                                        maximum=100)
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.progress_label = tk.Label(progress_row, text="", font=self.f_small,
                                       bg=BG, fg="#555555")
        self.progress_label.pack(side=tk.LEFT, padx=(8, 6))
        self.btn_pause = tk.Button(progress_row, text="暂停", font=self.f_small,
                                   state=tk.DISABLED, command=self._toggle_pause)
        self.btn_pause.pack(side=tk.LEFT, padx=(0, 4))
        self.btn_cancel = tk.Button(progress_row, text="取消剩余", font=self.f_small,
                                    state=tk.DISABLED, command=self._cancel_send)
        self.btn_cancel.pack(side=tk.LEFT)

        self.status_label = tk.Label(bottom, text="就绪", font=self.f_small,
                                     bg=BG, fg="#666666", anchor="w")
        self.status_label.pack(fill=tk.X, pady=(2, 0))

    # ------------------------------------------------------------------
    # 表格刷新与筛选
    # ------------------------------------------------------------------

    def _schedule_refresh(self):
        if self._filter_after:
            try:
                self.win.after_cancel(self._filter_after)
            except tk.TclError:
                pass
        self._filter_after = self.win.after(250, self._refresh_table)

    def _rebuild_city_menu(self):
        menu = self.city_menu
        menu.delete(0, "end")
        self.city_vars = {}
        menu.add_command(label="全部地点", command=self._clear_city_filter)
        menu.add_separator()
        cities = self.pool.cities()
        for city, count in cities:
            var = tk.BooleanVar(value=city in self.city_filter)
            self.city_vars[city] = var
            menu.add_checkbutton(label=f"{city} ({count})", variable=var,
                                 command=self._on_city_menu_change)
        valid = {city for city, _ in cities}
        self.city_filter &= valid
        self._update_city_button()

    def _update_city_button(self):
        if not self.city_filter:
            text = "地点：全部"
        elif len(self.city_filter) == 1:
            text = "地点：" + next(iter(self.city_filter))
        else:
            text = f"地点：{len(self.city_filter)} 个"
        self.city_btn.configure(text=text)

    def _on_city_menu_change(self):
        self.city_filter = {city for city, var in self.city_vars.items() if var.get()}
        self._update_city_button()
        self._refresh_table()

    def _clear_city_filter(self):
        for var in self.city_vars.values():
            var.set(False)
        self.city_filter = set()
        self._update_city_button()
        self._refresh_table()

    # ------------------------------------------------------------------
    # AI 岗位类型菜单
    # ------------------------------------------------------------------

    def _type_source_jobs(self):
        """类型计数/归类范围：应用除类型和自定义方向外的其他筛选。"""
        return self.pool.filter(
            city_filter=self.city_filter,
            keyword=self.keyword_var.get(),
            only_remote=self.only_remote.get(),
            only_unsubmitted=self.only_unsubmitted.get(),
            only_review=self.only_review.get(),
        )

    def _type_counts(self):
        counts = {}
        unclassified = 0
        for job in self._type_source_jobs():
            types = job_pool.fresh_ai_types(job)
            if not types:
                unclassified += 1
                continue
            for label in set(types):
                counts[label] = counts.get(label, 0) + 1
        return counts, unclassified

    def _update_type_btn(self):
        if self.view_type:
            name = ("未归类" if self.view_type == job_pool.TYPE_UNCLASSIFIED
                    else self.view_type)
            text = f"岗位类型：查看「{name}」"
        else:
            names = sorted(name for name in self.type_filter
                           if name != job_pool.TYPE_UNCLASSIFIED)
            parts = []
            if names:
                shown = "、".join(names[:2])
                if len(names) > 2:
                    shown += "…"
                parts.append(shown)
            if job_pool.TYPE_UNCLASSIFIED in self.type_filter:
                parts.append("未归类")
            text = "岗位类型：" + ("、".join(parts) if parts else "全部")
        try:
            self.type_btn.configure(text=text)
        except tk.TclError:
            pass

    # -- 自绘下拉面板：方框负责勾选，名称负责“仅查看” -----------------

    def _make_type_panel(self):
        if self.type_panel is not None:
            return
        panel = tk.Toplevel(self.win)
        panel.withdraw()
        panel.overrideredirect(True)
        panel.transient(self.win)
        panel.configure(bg="#999999")
        outer = tk.Frame(panel, bg="white")
        outer.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)
        self.type_panel_scroll = ScrollableFrame(outer, bg="white")
        self.type_panel_scroll.pack(fill=tk.BOTH, expand=True)
        self.type_panel_inner = self.type_panel_scroll.inner
        panel.bind("<Escape>", lambda e: self._hide_type_panel())
        panel.bind("<Button-1>", self._on_type_panel_click)
        self.type_panel = panel

    def _populate_type_panel(self):
        inner = self.type_panel_inner
        for child in inner.winfo_children():
            child.destroy()
        self.type_vars = {}
        self.type_name_labels = {}
        counts, unclassified = self._type_counts()

        all_row = tk.Frame(inner, bg="white")
        all_row.pack(fill=tk.X, padx=6, pady=(4, 2))
        all_label = tk.Label(all_row, text="全部", font=self.f_body, bg="white",
                             fg="#1A5FB4", anchor="w", cursor="hand2")
        all_label.pack(fill=tk.X)
        all_label.bind("<Button-1>", lambda e: self._show_all_types())

        ttk.Separator(inner, orient=tk.HORIZONTAL).pack(fill=tk.X, padx=6, pady=2)

        labels = sorted(counts, key=lambda name: (-counts[name], name))
        extra = set(self.type_filter)
        if self.view_type:
            extra.add(self.view_type)
        for label in sorted(extra - {job_pool.TYPE_UNCLASSIFIED}):
            if label not in labels:
                labels.append(label)
        for label in labels:
            self._add_type_row(inner, label, counts.get(label, 0))
        self._add_type_row(inner, job_pool.TYPE_UNCLASSIFIED, unclassified)

        ttk.Separator(inner, orient=tk.HORIZONTAL).pack(fill=tk.X, padx=6, pady=2)
        tk.Button(inner, text="AI 归类未归类岗位", font=self.f_small,
                  bg="white", relief=tk.FLAT, anchor="w",
                  command=self._classify_from_panel).pack(
            fill=tk.X, padx=4, pady=1)
        tk.Button(inner, text="重新归类全部岗位…", font=self.f_small,
                  bg="white", relief=tk.FLAT, anchor="w",
                  command=self._reclassify_from_panel).pack(
            fill=tk.X, padx=4, pady=(1, 4))
        self.type_panel_scroll.bind_wheel_tree()

    def _add_type_row(self, parent, label, count):
        row = tk.Frame(parent, bg="white")
        row.pack(fill=tk.X, padx=4)
        var = tk.BooleanVar(value=label in self.type_filter)
        self.type_vars[label] = var
        tk.Checkbutton(row, variable=var, bg="white",
                       activebackground="white", takefocus=False,
                       command=lambda l=label: self._toggle_type_filter(l)
                       ).pack(side=tk.LEFT, padx=(2, 0))
        name = "未归类" if label == job_pool.TYPE_UNCLASSIFIED else label
        selected = self.view_type == label
        lbl = tk.Label(
            row, text=f"{name} ({count})",
            font=self.f_heading if selected else self.f_body,
            bg="white", fg="#1A5FB4" if selected else "#222222",
            anchor="w", cursor="hand2",
        )
        lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
        lbl.bind("<Button-1>", lambda e, l=label: self._preview_type(l))
        self.type_name_labels[label] = lbl

    def _toggle_type_filter(self, label):
        var = self.type_vars.get(label)
        checked = (bool(var.get()) if var is not None
                   else label in self.type_filter)
        if checked:
            self.type_filter.add(label)
        else:
            self.type_filter.discard(label)
        self.view_type = None
        self._update_type_btn()
        self._refresh_table()

    def _preview_type(self, label):
        self.view_type = label
        self._update_type_btn()
        self._refresh_table()
        for key, lbl in self.type_name_labels.items():
            selected = key == label
            try:
                lbl.configure(
                    font=self.f_heading if selected else self.f_body,
                    fg="#1A5FB4" if selected else "#222222")
            except tk.TclError:
                pass

    def _show_all_types(self):
        self.view_type = None
        self.type_filter = set()
        for var in self.type_vars.values():
            try:
                var.set(False)
            except tk.TclError:
                pass
        self._update_type_btn()
        self._refresh_table()
        for lbl in self.type_name_labels.values():
            try:
                lbl.configure(font=self.f_body, fg="#222222")
            except tk.TclError:
                pass

    def _classify_from_panel(self):
        self._hide_type_panel()
        self._classify_missing()

    def _reclassify_from_panel(self):
        self._hide_type_panel()
        self._reclassify_all()

    def _toggle_type_panel(self):
        if self._type_panel_open:
            self._hide_type_panel()
        else:
            self._show_type_panel()

    def _show_type_panel(self):
        if self._ai_busy or self._importing or self._sending_ui:
            return
        self._make_type_panel()
        self._populate_type_panel()
        try:
            self.type_panel.update_idletasks()
        except tk.TclError:
            return
        if not self.type_panel_inner.winfo_exists():
            return
        panel_width = max(260, self.type_btn.winfo_width() + 30)
        needed = self.type_panel_inner.winfo_reqheight() + 8
        wa_x, wa_y, wa_w, wa_h = _work_area(self.win)
        max_height = min(440, max(160, wa_h - 40))
        height = min(max(120, needed), max_height)
        x = self.type_btn.winfo_rootx()
        y = self.type_btn.winfo_rooty() + self.type_btn.winfo_height() + 2
        if y + height > wa_y + wa_h:
            y = self.type_btn.winfo_rooty() - height - 2
        x = max(wa_x, min(x, wa_x + wa_w - panel_width))
        y = max(wa_y, y)
        try:
            self.type_panel.geometry(f"{panel_width}x{height}+{x}+{y}")
            self.type_panel.deiconify()
            self.type_panel.lift()
        except tk.TclError:
            return
        self._type_panel_open = True
        # 等窗口真正映射后再 grab；否则 Windows 上可能报 window not viewable
        self.type_panel.after(10, self._grab_type_panel)

    def _grab_type_panel(self):
        if not self._type_panel_open or self.type_panel is None:
            return
        try:
            self.type_panel.grab_set()
            self.type_panel.focus_force()
        except tk.TclError:
            pass

    def _hide_type_panel(self):
        self._type_panel_open = False
        if self.type_panel is None:
            return
        try:
            self.type_panel.grab_release()
        except tk.TclError:
            pass
        try:
            self.type_panel.withdraw()
        except tk.TclError:
            pass

    def _on_type_panel_click(self, event=None):
        if self.type_panel is None:
            return
        try:
            if event is not None:
                x, y = event.x_root, event.y_root
            else:
                x = self.type_panel.winfo_pointerx()
                y = self.type_panel.winfo_pointery()
            px = self.type_panel.winfo_rootx()
            py = self.type_panel.winfo_rooty()
            pw = self.type_panel.winfo_width()
            ph = self.type_panel.winfo_height()
        except tk.TclError:
            return
        if not (px <= x < px + pw and py <= y < py + ph):
            self._hide_type_panel()

    def _update_classify_btn(self):
        try:
            missing = sum(1 for job in self.pool.all()
                          if not job_pool.ai_types_fresh(job))
            busy = bool(self._ai_busy) or self._importing or self._sending_ui
            if missing:
                self.btn_classify.configure(
                    text=f"AI 归类 ({missing})",
                    state=tk.DISABLED if busy else tk.NORMAL)
            else:
                self.btn_classify.configure(
                    text="已归类", state=tk.DISABLED)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # AI 语义归类 / 自定义方向筛选
    # ------------------------------------------------------------------

    def _load_semantic_cache(self):
        if self._semantic_cache is None:
            self._semantic_cache = job_classifier.load_query_cache(
                AI_FILTER_CACHE_FILE)
        return self._semantic_cache

    def _save_semantic_cache(self):
        if self._semantic_cache is None:
            return
        try:
            job_classifier.save_query_cache(
                AI_FILTER_CACHE_FILE, self._semantic_cache)
        except Exception:
            pass

    def _known_type_labels(self):
        labels = []
        for job in self.pool.all():
            for label in job_pool.fresh_ai_types(job):
                if label not in labels:
                    labels.append(label)
        return labels

    def _update_ai_control_states(self):
        busy = bool(self._ai_busy) or self._importing or self._sending_ui
        if busy:
            self._hide_type_panel()
        state = tk.DISABLED if busy else tk.NORMAL
        entry_state = "disabled" if busy else "normal"
        try:
            self.btn_ai_filter.configure(state=state)
            self.btn_clear_semantic.configure(state=state)
            self.semantic_entry.configure(state=entry_state)
            self.type_btn.configure(state=state)
        except tk.TclError:
            pass
        self._update_classify_btn()

    def _enter_ai_busy(self, kind, text):
        self._hide_type_panel()
        self._ai_busy = kind
        self._ai_cancel = threading.Event()
        self._update_ai_control_states()
        try:
            self.btn_import.configure(state=tk.DISABLED)
            self.btn_scan.configure(state=tk.DISABLED)
            self.btn_paste.configure(state=tk.DISABLED)
            self.btn_start.configure(state=tk.DISABLED)
        except tk.TclError:
            pass
        try:
            self.ai_status.configure(text=text)
            self.ai_status.pack(side=tk.LEFT, padx=(6, 0))
            self.ai_progress.pack(side=tk.LEFT, padx=(4, 0))
            self.ai_progress.start(12)
            self.btn_ai_cancel.configure(state=tk.NORMAL, text="取消")
            self.btn_ai_cancel.pack(side=tk.LEFT, padx=(4, 0))
        except tk.TclError:
            pass
        self._set_status(text)

    def _exit_ai_busy(self):
        try:
            self.ai_progress.stop()
            self.ai_progress.pack_forget()
            self.ai_status.pack_forget()
            self.ai_status.configure(text="")
            self.btn_ai_cancel.pack_forget()
        except tk.TclError:
            pass
        self._ai_busy = ""
        self._ai_cancel = None
        if not self._importing and not self._sending_ui:
            try:
                self.btn_import.configure(state=tk.NORMAL)
                self.btn_scan.configure(state=tk.NORMAL)
                self.btn_paste.configure(state=tk.NORMAL)
                self.btn_settings.configure(state=tk.NORMAL)
            except tk.TclError:
                pass
        self._update_ai_control_states()
        self._update_selection_label()

    def _cancel_ai_job(self):
        if self._ai_cancel is None:
            return
        self._ai_cancel.set()
        try:
            self.btn_ai_cancel.configure(state=tk.DISABLED, text="取消中…")
        except tk.TclError:
            pass
        self._set_status("正在取消 AI 任务（当前批完成后停止）…")

    def _apply_semantic_filter(self):
        if self._sending_ui:
            messagebox.showinfo("提示", "发送过程中不能修改筛选条件。",
                                parent=self.win)
            return
        if self._importing or self._ai_busy:
            messagebox.showinfo("提示", "正在处理 AI 任务，请稍候。",
                                parent=self.win)
            return
        query = self.semantic_var.get().strip()
        if not query:
            self._clear_semantic_filter()
            return
        if len(query) > 200:
            messagebox.showwarning("方向太长",
                                   "自定义方向请控制在 200 字以内。",
                                   parent=self.win)
            return
        ai_config = self.app._get_ai_config()
        if not job_classifier.ai_ready(ai_config):
            messagebox.showwarning(
                "AI 未启用",
                "智能筛选需要先在主界面开启 AI 并填写 API Key。",
                parent=self.win)
            return
        snapshots = [job_classifier.make_snapshot(job)
                     for job in self.pool.all() if job.get("id")]
        if not snapshots:
            self._set_status("岗位池为空，无法筛选")
            return

        cache = self._load_semantic_cache()
        cached = job_classifier.get_cached_results(cache, query, snapshots)
        cached_ids = set(cached)
        unclassified = {job.get("id") for job in self.pool.all()
                        if not job_pool.ai_types_fresh(job)}
        need = [snapshot for snapshot in snapshots
                if snapshot["id"] not in cached_ids
                or snapshot["id"] in unclassified]
        if not need:
            self._apply_semantic_cached(query, cached)
            return

        known = self._known_type_labels()
        self._enter_ai_busy("query", f"正在智能筛选「{query}」…")
        thread = threading.Thread(
            target=self._semantic_worker,
            args=(query, need, ai_config, cached, snapshots, known),
            daemon=True, name="AIFilter",
        )
        thread.start()

    def _semantic_worker(self, query, need, ai_config, cached, snapshots,
                         known_labels):
        cancel = self._ai_cancel

        def progress(done, total, message):
            self.event_queue.put({
                "type": "ai_filter_progress",
                "message": message,
                "done": done,
                "total": total,
            })

        result = job_classifier.classify_and_match(
            need, ai_config, query=query, known_labels=known_labels,
            progress_cb=progress, cancel_event=cancel,
        )
        result.update({
            "type": "ai_filter_done",
            "query": query,
            "cached": cached,
            "snapshots": snapshots,
        })
        self.event_queue.put(result)

    def _apply_semantic_cached(self, query, cached):
        matched = {job_id for job_id, item in cached.items()
                   if item.get("match") is True}
        reasons = {job_id: item.get("reason", "")
                   for job_id, item in cached.items() if job_id in matched}
        self.semantic_query = query
        self.semantic_ids = matched
        self.semantic_reasons = reasons
        self._refresh_table()
        self._set_status(f"AI 筛选：匹配 {len(matched)} 条（已缓存）")

    def _handle_ai_filter_done(self, event):
        self._exit_ai_busy()
        if self._closing:
            return
        if event.get("cancelled"):
            self._set_status("已取消 AI 筛选")
            self.semantic_var.set(self.semantic_query)
            return
        if event.get("failed_chunks"):
            error = event.get("error") or "部分 AI 请求失败"
            self._set_status(f"AI 筛选失败：{error[:100]}（未应用本次结果）")
            self.semantic_var.set(self.semantic_query)
            messagebox.showwarning(
                "AI 筛选失败",
                "本次筛选结果没有应用，原有筛选保持不变。\n\n" + error[:300],
                parent=self.win)
            return

        query = event.get("query") or self.semantic_var.get().strip()
        snapshots = event.get("snapshots") or []
        results = event.get("results") or {}
        cached = event.get("cached") or {}
        unknown = set(event.get("unknown_ids") or [])
        hash_by_id = {snapshot["id"]: snapshot["hash"]
                      for snapshot in snapshots}

        merged = {}
        for snapshot in snapshots:
            job_id = snapshot["id"]
            if job_id in results:
                merged[job_id] = results[job_id]
            elif job_id in cached:
                merged[job_id] = {
                    "types": [],
                    "summary": "",
                    "match": cached[job_id].get("match"),
                    "reason": cached[job_id].get("reason", ""),
                }
        for job_id, item in merged.items():
            if not isinstance(item.get("match"), bool):
                unknown.add(job_id)

        applied = 0
        now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for job in self.pool.all():
            job_id = job.get("id")
            item = results.get(job_id)
            if not item:
                continue
            if job_classifier.apply_result(
                    job, item, hash_by_id.get(job_id), now):
                applied += 1
        if applied:
            self.pool.save()

        cache = self._load_semantic_cache()
        job_classifier.put_cached_results(cache, query, snapshots, merged, now)
        self._semantic_cache = cache
        self._save_semantic_cache()

        matched = set()
        reasons = {}
        for job_id, item in merged.items():
            if item.get("match") is True:
                matched.add(job_id)
                reasons[job_id] = item.get("reason", "")
        for snapshot in snapshots:
            job_id = snapshot["id"]
            if job_id in unknown or job_id not in merged:
                matched.add(job_id)
                reasons[job_id] = "AI 未能判断，已临时保留"

        self.semantic_query = query
        self.semantic_ids = matched
        self.semantic_reasons = reasons
        self._refresh_table()
        extra = f"，{len(unknown)} 条未能判断已临时保留" if unknown else ""
        self._set_status(f"AI 筛选：匹配 {len(matched)} 条{extra}")

    def _clear_semantic_filter(self):
        if self._ai_busy:
            return
        self.semantic_var.set("")
        self.semantic_query = ""
        self.semantic_ids = None
        self.semantic_reasons = {}
        self._refresh_table()

    # -- 归类 ----------------------------------------------------------

    def _classify_missing(self):
        if self._sending_ui:
            messagebox.showinfo("提示", "发送过程中不能执行 AI 归类。",
                                parent=self.win)
            return
        if self._importing or self._ai_busy:
            messagebox.showinfo("提示", "正在处理 AI 任务，请稍候。",
                                parent=self.win)
            return
        missing = [job for job in self.pool.all()
                   if not job_pool.ai_types_fresh(job)]
        if not missing:
            messagebox.showinfo("提示", "全部岗位都已归类。", parent=self.win)
            return
        ai_config = self.app._get_ai_config()
        if not job_classifier.ai_ready(ai_config):
            messagebox.showwarning(
                "AI 未启用",
                "智能归类需要先在主界面开启 AI 并填写 API Key。",
                parent=self.win)
            return
        self._start_classification(missing, ai_config)

    def _reclassify_all(self):
        if self._sending_ui or self._importing or self._ai_busy:
            messagebox.showinfo("提示", "当前有任务在运行，请稍候。",
                                parent=self.win)
            return
        jobs = list(self.pool.all())
        if not jobs:
            return
        if not messagebox.askyesno(
                "重新归类全部岗位",
                "将清空所有岗位的 AI 归类结果并重新调用 AI，"
                "会消耗 API 额度。\n确定继续？",
                parent=self.win):
            return
        ai_config = self.app._get_ai_config()
        if not job_classifier.ai_ready(ai_config):
            messagebox.showwarning(
                "AI 未启用",
                "智能归类需要先在主界面开启 AI 并填写 API Key。",
                parent=self.win)
            return
        for job in jobs:
            job_classifier.clear_result(job)
        self.pool.save()
        self._start_classification(jobs, ai_config)

    def _auto_classify_after_import(self, added):
        if added <= 0 or self._closing:
            return
        ai_config = self.app._get_ai_config()
        if not job_classifier.ai_ready(ai_config):
            self._set_status("AI 未启用，新导入岗位未自动归类")
            return
        missing = [job for job in self.pool.all()
                   if not job_pool.ai_types_fresh(job)]
        if not missing:
            return
        self._start_classification(missing, ai_config, auto=True)

    def _start_classification(self, jobs, ai_config, auto=False):
        if self._ai_busy or self._importing:
            return
        snapshots = [job_classifier.make_snapshot(job)
                     for job in jobs if job.get("id")]
        if not snapshots:
            return
        known = self._known_type_labels()
        self._enter_ai_busy("classify", "正在智能归类岗位…")
        thread = threading.Thread(
            target=self._classify_worker,
            args=(snapshots, ai_config, known, auto),
            daemon=True, name="AIClassify",
        )
        thread.start()

    def _classify_worker(self, snapshots, ai_config, known_labels, auto):
        cancel = self._ai_cancel

        def progress(done, total, message):
            self.event_queue.put({
                "type": "ai_classify_progress",
                "message": message,
                "done": done,
                "total": total,
            })

        result = job_classifier.classify_and_match(
            snapshots, ai_config, query=None, known_labels=known_labels,
            progress_cb=progress, cancel_event=cancel,
        )
        result.update({
            "type": "ai_classify_done",
            "snapshots": snapshots,
            "auto": auto,
        })
        self.event_queue.put(result)

    def _handle_ai_classify_done(self, event):
        self._exit_ai_busy()
        if self._closing:
            return
        if event.get("cancelled"):
            self._set_status("已取消 AI 归类")
            return
        snapshots = event.get("snapshots") or []
        results = event.get("results") or {}
        hash_by_id = {snapshot["id"]: snapshot["hash"]
                      for snapshot in snapshots}
        applied = 0
        now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for job in self.pool.all():
            item = results.get(job.get("id"))
            if not item:
                continue
            if job_classifier.apply_result(
                    job, item, hash_by_id.get(job.get("id")), now):
                applied += 1
        if applied:
            self.pool.save()
        self._update_type_btn()
        self._update_classify_btn()
        self._refresh_table()
        failed = len(event.get("failed_ids") or [])
        if failed:
            self._set_status(
                f"智能归类完成：更新 {applied} 条；{failed} 条失败，可稍后重试")
        else:
            self._set_status(f"智能归类完成：更新 {applied} 条")

    def _clean_checked(self):
        for job_id in list(self.checked_ids):
            job = self.pool.get(job_id)
            if not job or not is_sendable(job):
                self.checked_ids.discard(job_id)

    def _refresh_table(self, rebuild_cities=False):
        if self._closing:
            return
        if rebuild_cities:
            self._rebuild_city_menu()
        # 菜单内容在展开时通过 postcommand 重建；这里只更新按钮文字/状态，
        # 避免每次输入关键词或勾选类型都把正在展开的菜单关掉。
        self._update_type_btn()
        self._update_classify_btn()
        self._clean_checked()
        effective_type_filter = ({self.view_type} if self.view_type
                                 else self.type_filter)
        jobs = self.pool.filter(
            city_filter=self.city_filter,
            keyword=self.keyword_var.get(),
            only_remote=self.only_remote.get(),
            only_unsubmitted=self.only_unsubmitted.get(),
            only_review=self.only_review.get(),
            type_filter=effective_type_filter,
            match_ids=self.semantic_ids,
        )
        self.visible_jobs = jobs
        self._refresh_gen += 1
        gen = self._refresh_gen
        self.tree.delete(*self.tree.get_children())
        self.job_items = {}
        self.item_jobs = {}
        self._set_status(self._filter_summary(len(jobs)))
        self._insert_chunk(gen, jobs, 0)

    def _insert_chunk(self, gen, jobs, start):
        if self._closing or gen != self._refresh_gen:
            return
        end = min(start + 200, len(jobs))
        for job in jobs[start:end]:
            item = self.tree.insert("", "end", values=self._row_values(job))
            self.job_items[job["id"]] = item
            self.item_jobs[item] = job["id"]
            self._apply_tags(item, job)
        if end < len(jobs):
            self.win.after(1, lambda: self._insert_chunk(gen, jobs, end))
        else:
            self._finish_refresh()

    def _finish_refresh(self):
        if self._closing:
            return
        if not self.visible_jobs:
            self.current_id = None
            self._clear_detail()
            self._update_counts()
            self._update_selection_label()
            return
        target = self.current_id if self.current_id in self.job_items else self.visible_jobs[0]["id"]
        item = self.job_items.get(target)
        if item:
            self._tree_select(item)
            self.tree.see(item)
        self._show_detail_for(target)
        self._update_counts()
        self._update_selection_label()

    def _tree_select(self, item):
        try:
            self.tree.selection_set(item)
            self.tree.focus(item)
        except tk.TclError:
            pass

    def _row_values(self, job):
        job_id = job.get("id")
        positions = job.get("positions") or []
        cities = job.get("city") or []
        emails = job.get("emails") or []
        return (
            self._check_symbol(job),
            _truncate(job.get("company", "") or "（未知公司）", 20),
            _truncate(" / ".join(positions) or "（未识别岗位）", 40),
            _truncate("、".join(cities), 12),
            "可" if job.get("remote") else "",
            _truncate(", ".join(emails), 40),
            self._status_display(job),
            f"第{job.get('source_row', 0)}行",
        )

    def _check_symbol(self, job):
        status = job.get("status")
        if status == STATUS_SENT:
            return "✓"
        if status == STATUS_QUEUED:
            return "◷"
        if status == STATUS_FAILED:
            return "✗"
        if status == STATUS_SKIPPED:
            return "—"
        if status == STATUS_NEEDS_REVIEW:
            return "⚠"
        if not is_sendable(job):
            return "⚠"
        return "☑" if job.get("id") in self.checked_ids else "☐"

    def _status_display(self, job):
        status = job.get("status")
        if status == STATUS_PENDING and not is_sendable(job):
            return "待补全"
        return STATUS_LABELS.get(status, status or "")

    def _apply_tags(self, item, job):
        tags = []
        try:
            if self.tree.index(item) % 2:
                tags.append("odd")
        except tk.TclError:
            pass
        if job.get("id") in self.checked_ids:
            tags.append("checked")
        status_tag = {
            STATUS_NEEDS_REVIEW: "review",
            STATUS_SENT: "sent",
            STATUS_FAILED: "failed",
            STATUS_QUEUED: "queued",
            STATUS_SKIPPED: "skipped",
        }.get(job.get("status"))
        if status_tag:
            tags.append(status_tag)
        try:
            self.tree.item(item, tags=tuple(tags))
        except tk.TclError:
            pass

    def _refresh_row(self, job_id):
        item = self.job_items.get(job_id)
        job = self.pool.get(job_id)
        if not item or not job:
            return
        try:
            self.tree.item(item, values=self._row_values(job))
            self._apply_tags(item, job)
        except tk.TclError:
            pass
        if job_id == self.current_id:
            self._populate_detail(job)

    def _update_counts(self):
        counts = self.pool.counts()
        today = count_sent_today(self.records)
        try:
            cap = int(self.batch_cfg.get("daily_cap", 80))
        except (TypeError, ValueError):
            cap = 80
        self.count_label.configure(
            text=(f"岗位 {counts['total']} · 待投 {counts['pending']} · "
                  f"需确认 {counts['needs_review']} · 已投 {counts['sent']} · "
                  f"今日 {today}/{cap}")
        )

    def _count_tasks(self, job):
        return sum(1 for _ in self._iter_job_targets(job))

    def _update_selection_label(self):
        jobs = [self.pool.get(job_id) for job_id in self.checked_ids]
        jobs = [job for job in jobs if job and is_sendable(job)]
        total = sum(self._count_tasks(job) for job in jobs)
        hidden = 0
        if total:
            visible_ids = {job.get("id") for job in self.visible_jobs}
            hidden = sum(1 for job in jobs if job.get("id") not in visible_ids)
            params = self._sender_params(validate=False)
            try:
                seconds = batch_sender.estimate_seconds(
                    total, params["batch_size"], params["interval_min"],
                    params["interval_max"], params["cooldown_minutes"],
                )
                duration = batch_sender.format_duration(seconds)
            except Exception:
                duration = "未知"
            text = (f"已勾选 {len(jobs)} 个岗位 · 共 {total} 封 · "
                    f"预计约 {duration}")
        else:
            text = "已勾选 0 个岗位"
        if hidden:
            text += (f" · ⚠ 另有 {hidden} 个已勾选岗位不在当前筛选结果中，"
                     "仍会发送")
        try:
            self.selection_label.configure(
                text=text, fg="#B26A00" if hidden else "#333333")
        except tk.TclError:
            pass
        if self._sending_ui:
            self.btn_start.configure(state=tk.DISABLED, text="发送中…")
        elif self._importing:
            self.btn_start.configure(state=tk.DISABLED, text="解析中…")
        elif self._ai_busy:
            self.btn_start.configure(state=tk.DISABLED, text="AI 处理中…")
        elif total:
            self.btn_start.configure(state=tk.NORMAL, text=f"开始投递 {total} 封")
        else:
            self.btn_start.configure(state=tk.DISABLED, text="开始投递")

    def _filter_summary(self, count):
        parts = [f"显示 {count} 条岗位"]
        if self.view_type:
            name = ("未归类" if self.view_type == job_pool.TYPE_UNCLASSIFIED
                    else self.view_type)
            parts.append(f"查看：{name}（未勾选）")
        else:
            names = sorted(name for name in self.type_filter
                           if name != job_pool.TYPE_UNCLASSIFIED)
            if names or job_pool.TYPE_UNCLASSIFIED in self.type_filter:
                type_parts = []
                if names:
                    shown = "、".join(names[:3])
                    if len(names) > 3:
                        shown += "…"
                    type_parts.append(shown)
                if job_pool.TYPE_UNCLASSIFIED in self.type_filter:
                    type_parts.append("未归类")
                parts.append("类型：" + "、".join(type_parts))
        if self.semantic_query and self.semantic_ids is not None:
            parts.append(
                f"AI 方向：{self.semantic_query}（匹配 {len(self.semantic_ids)} 条）")
        return " · ".join(parts)

    def _set_status(self, text):
        try:
            self.status_label.configure(text=text)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # 勾选 / 拖动刷选
    # ------------------------------------------------------------------

    def _why_not_sendable(self, job):
        status = job.get("status")
        if status == STATUS_NEEDS_REVIEW:
            return "该岗位需要先在右侧确认，确认后才能勾选"
        if status == STATUS_SENT:
            return "该岗位已投递"
        if status == STATUS_QUEUED:
            return "该岗位正在排队发送"
        if status == STATUS_SKIPPED:
            return job.get("skip_reason") or "该岗位不可投递"
        if status == STATUS_FAILED:
            return "该岗位发送失败，可在右侧点击「重试此岗位」"
        if not split_emails(job.get("emails")):
            return "该岗位缺少邮箱，请先在右侧补全"
        if not (job.get("positions") or []):
            return "该岗位缺少岗位名称，请先在右侧补全"
        return "该岗位当前不可勾选"

    def _on_tree_press(self, event):
        item = self.tree.identify_row(event.y)
        if not item:
            return "break"
        job_id = self.item_jobs.get(item)
        if not job_id:
            return "break"

        self._tree_select(item)
        if job_id != self.current_id:
            self._show_detail_for(job_id)

        job = self.pool.get(job_id)
        if not job:
            return "break"

        pressed_check = self.tree.identify_column(event.x) == "#1"
        self._drag_active = False
        self._drag_pressed_check = pressed_check
        self._drag_anchor_id = job_id
        self._drag_moved = False
        self._drag_start_y = event.y

        shift = bool(event.state & 0x0001)
        ctrl = bool(event.state & 0x0004)

        if pressed_check:
            if shift and self._last_check_anchor_id:
                anchor_job = self.pool.get(self._last_check_anchor_id)
                target = not (anchor_job and is_sendable(anchor_job)
                              and self._last_check_anchor_id in self.checked_ids)
                self._paint_range(self._last_check_anchor_id, job_id, target)
                self._drag_target_state = target
                return "break"
            if ctrl:
                if is_sendable(job):
                    self._set_check_id(job_id, job_id not in self.checked_ids)
                else:
                    self._set_status(self._why_not_sendable(job))
                self._last_check_anchor_id = job_id
                return "break"

            if not is_sendable(job):
                self._set_status(self._why_not_sendable(job))
                self._last_check_anchor_id = job_id
                return "break"

            new_state = job_id not in self.checked_ids
            self._set_check_id(job_id, new_state)
            self._last_check_anchor_id = job_id
            self._drag_target_state = new_state
            self._drag_active = True
            self._start_auto_scroll()
            return "break"

        # 非勾选列：只查看；拖动时按起点状态刷选
        if not is_sendable(job):
            self._set_status(self._why_not_sendable(job))
            return "break"
        self._drag_target_state = job_id not in self.checked_ids
        self._drag_active = True
        return "break"

    def _on_tree_motion(self, event):
        if not self._drag_active or not self._drag_anchor_id:
            return "break"
        if not self._drag_moved and abs(event.y - self._drag_start_y) <= 4:
            return "break"
        self._drag_moved = True
        item = self.tree.identify_row(event.y)
        target_id = self.item_jobs.get(item) if item else None
        if target_id:
            self._paint_range(self._drag_anchor_id, target_id,
                              self._drag_target_state)
        if not self._auto_scroll_id:
            self._start_auto_scroll()
        return "break"

    def _on_tree_release(self, event):
        self._drag_active = False
        self._drag_anchor_id = None
        self._stop_auto_scroll()
        self._update_selection_label()

    def _paint_range(self, start_id, end_id, state):
        if not start_id or not end_id:
            return
        ids = [job.get("id") for job in self.visible_jobs]
        try:
            start = ids.index(start_id)
            end = ids.index(end_id)
        except ValueError:
            return
        if start > end:
            start, end = end, start
        for index in range(start, end + 1):
            job = self.visible_jobs[index]
            if state:
                if is_sendable(job):
                    self._set_check_id(job["id"], True)
            else:
                if job["id"] in self.checked_ids:
                    self._set_check_id(job["id"], False)
        self._update_selection_label()

    def _set_check_id(self, job_id, state):
        job = self.pool.get(job_id)
        if not job:
            return False
        if state:
            if not is_sendable(job):
                return False
            self.checked_ids.add(job_id)
        else:
            self.checked_ids.discard(job_id)
        item = self.job_items.get(job_id)
        if item:
            try:
                self.tree.set(item, "check", self._check_symbol(job))
                self._apply_tags(item, job)
            except tk.TclError:
                pass
        return True

    def _start_auto_scroll(self):
        if self._auto_scroll_id:
            return
        self._auto_scroll_tick()

    def _stop_auto_scroll(self):
        if self._auto_scroll_id:
            try:
                self.win.after_cancel(self._auto_scroll_id)
            except tk.TclError:
                pass
            self._auto_scroll_id = None

    def _auto_scroll_tick(self):
        self._auto_scroll_id = None
        if not self._drag_active or not self._drag_anchor_id:
            return
        try:
            pointer_y = self.win.winfo_pointery()
            tree_y = self.tree.winfo_rooty()
            tree_h = self.tree.winfo_height()
        except tk.TclError:
            return
        local_y = pointer_y - tree_y
        direction = 0
        if local_y < 25:
            direction = -1
        elif local_y > tree_h - 25:
            direction = 1
        if direction:
            self.tree.yview_scroll(direction, "units")
            clamped = max(0, min(tree_h - 1, local_y))
            item = self.tree.identify_row(clamped)
            target_id = self.item_jobs.get(item) if item else None
            if target_id:
                self._paint_range(self._drag_anchor_id, target_id,
                                  self._drag_target_state)
        self._auto_scroll_id = self.win.after(80, self._auto_scroll_tick)

    def _toggle_current(self, event=None):
        if not self.current_id:
            return "break"
        job = self.pool.get(self.current_id)
        if not job:
            return "break"
        if is_sendable(job):
            self._set_check_id(self.current_id,
                               self.current_id not in self.checked_ids)
            self._last_check_anchor_id = self.current_id
        else:
            self._set_status(self._why_not_sendable(job))
        self._update_selection_label()
        return "break"

    def _clear_checks(self):
        self.checked_ids.clear()
        for job_id in list(self.job_items):
            job = self.pool.get(job_id)
            if job:
                self._refresh_row(job_id)
        self._update_selection_label()
        self._set_status("已清空勾选")

    def _select_first_n(self):
        try:
            n = int(self.n_var.get())
        except (TypeError, ValueError):
            messagebox.showwarning("提示", "请输入有效的数字", parent=self.win)
            return
        if n <= 0:
            return
        count = 0
        for job in self.visible_jobs:
            if count >= n:
                break
            if is_sendable(job):
                if self._set_check_id(job["id"], True):
                    count += 1
        self._update_selection_label()
        if count < n:
            self._set_status(f"当前筛选下只有 {count} 条可投岗位")
        else:
            self._set_status(f"已勾选前 {count} 条可投岗位")

    def _select_all_filtered(self):
        count = 0
        for job in self.visible_jobs:
            if is_sendable(job) and self._set_check_id(job["id"], True):
                count += 1
        self._update_selection_label()
        self._set_status(f"已勾选当前筛选下的 {count} 条可投岗位")

    def _wheel_tree(self, event):
        self.tree.yview_scroll(-3 if event.delta > 0 else 3, "units")
        return "break"

    def _wheel_text(self, event):
        self.jd_text.yview_scroll(-3 if event.delta > 0 else 3, "units")
        return "break"

    # ------------------------------------------------------------------
    # 右侧详情 / 确认
    # ------------------------------------------------------------------

    def _on_tree_select(self, event=None):
        selection = self.tree.selection()
        if not selection:
            return
        job_id = self.item_jobs.get(selection[0])
        if not job_id or job_id == self.current_id:
            return
        if self._detail_after:
            try:
                self.win.after_cancel(self._detail_after)
            except tk.TclError:
                pass
        self._detail_after = self.win.after(100, lambda: self._show_detail_for(job_id))

    def _show_detail_for(self, job_id):
        if self._detail_after:
            try:
                self.win.after_cancel(self._detail_after)
            except tk.TclError:
                pass
            self._detail_after = None
        if self._closing or not job_id:
            return
        self._save_fields()
        job = self.pool.get(job_id)
        if not job:
            return
        self.current_id = job_id
        self._populate_detail(job)

    def _populate_detail(self, job):
        self._populating = True
        try:
            positions = job.get("positions") or []
            self.var_company.set(job.get("company", ""))
            self.var_position.set(" / ".join(positions))
            self.var_city.set("、".join(job.get("city") or []))
            self.var_emails.set(", ".join(job.get("emails") or []))
            self.var_naming.set(job.get("naming_format", ""))
            self.var_remote.set(bool(job.get("remote")))
            state = tk.NORMAL if len(positions) <= 1 else tk.DISABLED
            self._entries["岗位"].configure(state=state)
        finally:
            self._populating = False

        company = job.get("company") or "（未知公司）"
        primary = (job.get("positions") or ["（未识别岗位）"])[0]
        self.detail_title.configure(text=f"{company} · {primary}")
        self.source_label.configure(
            text=f"来源：{_truncate(job.get('source_file', ''), 40)} "
                 f"/ {job.get('source_sheet', '')} 第{job.get('source_row', 0)}行"
        )
        try:
            self.jd_text.configure(state=tk.NORMAL)
            self.jd_text.delete("1.0", tk.END)
            self.jd_text.insert("1.0", job.get("jd_text", "") or "（无原文）")
            self.jd_text.configure(state=tk.DISABLED)
        except tk.TclError:
            pass
        self._rebuild_review(job)

    def _clear_detail(self):
        self.detail_title.configure(text="未选择岗位")
        self.source_label.configure(text="")
        self._populating = True
        for var in (self.var_company, self.var_position, self.var_city,
                    self.var_emails, self.var_naming):
            var.set("")
        self.var_remote.set(False)
        self._populating = False
        for child in self.review_inner.winfo_children():
            child.destroy()
        try:
            self.jd_text.configure(state=tk.NORMAL)
            self.jd_text.delete("1.0", tk.END)
            self.jd_text.configure(state=tk.DISABLED)
        except tk.TclError:
            pass

    def _save_fields(self, event=None):
        if self._populating or not self.current_id:
            return
        job = self.pool.get(self.current_id)
        if not job:
            return
        if job.get("status") in (STATUS_SENT, STATUS_QUEUED):
            # 已发的记录允许改展示字段，但不改状态
            pass
        old_hash = job_pool.job_content_hash(job)

        company = self.var_company.get().strip()
        positions = job.get("positions") or []
        if len(positions) <= 1:
            text = self.var_position.get().strip()
            positions = [text] if text else []
        emails = split_emails(self.var_emails.get())
        city = excel_parser.normalize_cities(self.var_city.get())
        naming = self.var_naming.get().strip()
        remote = bool(self.var_remote.get())

        job["company"] = company
        job["positions"] = positions
        job["emails"] = emails
        job["city"] = city
        job["naming_format"] = naming
        job["remote"] = remote
        job["selected_positions"] = [
            p for p in (job.get("selected_positions") or []) if p in positions
        ]
        job["email_position_map"] = {
            k: v for k, v in (job.get("email_position_map") or {}).items()
            if k in emails
        }
        if len(emails) == 1:
            if job.get("email_mode") in ("unresolved", "", None):
                job["email_mode"] = "first"
        elif len(emails) > 1:
            if job.get("email_mode") in ("first", "", None):
                job["email_mode"] = "unresolved"

        # 只重新判断"编辑后是否变得不可投"，多岗位/多邮箱的确认结果不被覆盖
        flags = set(job.get("flags") or [])
        for flag in ("missing_email", "missing_position"):
            flags.discard(flag)
        if not emails:
            flags.add("missing_email")
        if not positions:
            flags.add("missing_position")
        job["flags"] = sorted(flags)

        # 只有"编辑后确实缺数据"才重新打回待确认；多岗位/多邮箱的确认结果不能因
        # 切换选中行时的一次保存又被覆盖。
        if job.get("status") == STATUS_PENDING and (
                flags & {"missing_email", "missing_position"}):
            job["status"] = STATUS_NEEDS_REVIEW

        # 公司/岗位/JD 变了，旧的 AI 归类与匹配结果立即失效
        ai_invalidated = False
        if job_pool.job_content_hash(job) != old_hash:
            had_ai = bool(job.get("ai_types"))
            in_matches = (self.semantic_ids is not None
                          and job.get("id") in self.semantic_ids)
            if had_ai or in_matches:
                job_classifier.clear_result(job)
                if self.semantic_ids is not None:
                    self.semantic_ids.discard(job.get("id"))
                    self.semantic_reasons.pop(job.get("id"), None)
                ai_invalidated = True

        self.pool.save()
        self._update_row_only(self.current_id)
        self._update_selection_label()
        self._update_counts()
        if ai_invalidated:
            self._update_type_btn()
            self._update_classify_btn()
            self._set_status("岗位信息已修改，AI 归类已清除，请重新筛选")
            if self.semantic_ids is not None:
                self.win.after(200, self._refresh_table)

    def _update_row_only(self, job_id):
        item = self.job_items.get(job_id)
        job = self.pool.get(job_id)
        if not item or not job:
            return
        try:
            self.tree.item(item, values=self._row_values(job))
            self._apply_tags(item, job)
        except tk.TclError:
            pass

    def _rebuild_review(self, job):
        for child in self.review_inner.winfo_children():
            child.destroy()
        self._pos_vars = {}
        self._email_vars = {}
        self._email_mode_var = None
        self._build_ai_info(job)

        status = job.get("status")
        flags = job.get("flags") or []

        if status == STATUS_NEEDS_REVIEW:
            tk.Label(self.review_inner, text="需要人工确认", font=self.f_heading,
                     bg=BG, fg="#B26A00", anchor="w").pack(fill=tk.X, pady=(4, 2))
            labels = [FLAG_LABELS.get(f, f) for f in flags
                      if f in ("multi_position", "multi_email", "missing_email",
                               "missing_position", "low_confidence", "parse_error")]
            if labels:
                tk.Label(self.review_inner, text="、".join(labels),
                         font=self.f_small, bg=BG, fg="#8A5A00",
                         anchor="w", wraplength=380, justify=tk.LEFT).pack(
                    fill=tk.X, pady=(0, 3))

        positions = job.get("positions") or []
        emails = job.get("emails") or []

        if status == STATUS_NEEDS_REVIEW and len(positions) > 1:
            tk.Label(self.review_inner, text="请勾选要投递的岗位（可多选）：",
                     font=self.f_small, bg=BG, anchor="w").pack(fill=tk.X, pady=(3, 1))
            existing = set(job.get("selected_positions") or [])
            for position in positions:
                var = tk.BooleanVar(value=position in existing)
                self._pos_vars[position] = var
                tk.Checkbutton(self.review_inner, text=position, variable=var,
                               font=self.f_body, bg=BG, activebackground=BG,
                               anchor="w", justify=tk.LEFT).pack(fill=tk.X)
            tk.Label(self.review_inner, text="勾选多个岗位会分别发送多封邮件",
                     font=self.f_small, bg=BG, fg="#888888",
                     anchor="w").pack(fill=tk.X, pady=(1, 3))

        if status == STATUS_NEEDS_REVIEW and len(emails) > 1:
            tk.Label(self.review_inner, text="请选择邮箱投递策略：",
                     font=self.f_small, bg=BG, anchor="w").pack(fill=tk.X, pady=(3, 1))
            mode = job.get("email_mode")
            if mode not in ("all", "first", "separate"):
                mode = "all"
            self._email_mode_var = tk.StringVar(value=mode)
            options = [
                ("all", "全部作为收件人（每个岗位发 1 封）"),
                ("first", "只投第一个邮箱（每个岗位 1 封）"),
                ("separate", "每个邮箱分别投（发送量会成倍增加）"),
            ]
            for value, text in options:
                tk.Radiobutton(self.review_inner, text=text, value=value,
                               variable=self._email_mode_var, font=self.f_small,
                               bg=BG, activebackground=BG, anchor="w").pack(
                    fill=tk.X)
            tk.Label(self.review_inner, text="参与投递的邮箱：",
                     font=self.f_small, bg=BG, anchor="w").pack(fill=tk.X, pady=(3, 1))
            for email in emails:
                var = tk.BooleanVar(value=True)
                self._email_vars[email] = var
                tk.Checkbutton(self.review_inner, text=email, variable=var,
                               font=self.f_small, bg=BG,
                               activebackground=BG, anchor="w").pack(fill=tk.X)
            mapping = job.get("email_position_map") or {}
            if mapping:
                lines = "\n".join(f"{email} → {pos}" for email, pos in mapping.items())
                tk.Label(self.review_inner,
                         text="AI 识别到的邮箱-岗位对应关系：\n" + lines,
                         font=self.f_small, bg=BG, fg="#555555",
                         anchor="w", justify=tk.LEFT, wraplength=380).pack(
                    fill=tk.X, pady=(3, 1))
            else:
                tk.Label(self.review_inner,
                         text="原文没有明确邮箱与岗位的对应关系，请人工判断。",
                         font=self.f_small, bg=BG, fg="#8A5A00",
                         anchor="w", wraplength=380, justify=tk.LEFT).pack(
                    fill=tk.X, pady=(3, 1))

        if status == STATUS_NEEDS_REVIEW and not emails:
            tk.Label(self.review_inner,
                     text="没有识别到投递邮箱。请在上方「邮箱」框手动填写后再确认。",
                     font=self.f_small, bg=BG, fg="#C62828",
                     anchor="w", wraplength=380, justify=tk.LEFT).pack(
                fill=tk.X, pady=(3, 1))

        other = job.get("other_channels") or ""
        if other:
            text = "该招聘信息还提到其他投递方式：\n" + other
            if job.get("channel_type") == "other_only":
                text += "\n（仅其他方式，无法通过邮箱投递）"
            tk.Label(self.review_inner, text=text, font=self.f_small,
                     bg="#FFF4D6", fg="#8A5A00", anchor="w",
                     justify=tk.LEFT, wraplength=380, padx=6, pady=4).pack(
                fill=tk.X, pady=(4, 2))

        if status == STATUS_NEEDS_REVIEW:
            tk.Button(self.review_inner, text="确认此条", font=self.f_body,
                      bg="#4A90D9", fg="white", activebackground="#3A7BC0",
                      activeforeground="white",
                      command=self._confirm_current).pack(pady=(6, 4))
        elif status == STATUS_SENT:
            tk.Label(self.review_inner,
                     text=f"已投递：{job.get('sent_at', '')}",
                     font=self.f_small, bg=BG, fg="#2E7D32", anchor="w").pack(
                fill=tk.X, pady=(4, 2))
        elif status == STATUS_FAILED:
            tk.Label(self.review_inner,
                     text="发送失败：" + (job.get("error") or "未知错误"),
                     font=self.f_small, bg=BG, fg="#C62828", anchor="w",
                     wraplength=380, justify=tk.LEFT).pack(fill=tk.X, pady=(4, 2))
            tk.Button(self.review_inner, text="重试此岗位", font=self.f_small,
                      command=self._restore_pending).pack(anchor="w", pady=(2, 4))
        elif status == STATUS_SKIPPED:
            tk.Label(self.review_inner,
                     text=job.get("skip_reason") or "该岗位不可投递",
                     font=self.f_small, bg=BG, fg="#888888", anchor="w",
                     wraplength=380, justify=tk.LEFT).pack(fill=tk.X, pady=(4, 2))
            tk.Button(self.review_inner, text="恢复为待投", font=self.f_small,
                      command=self._restore_pending).pack(anchor="w", pady=(2, 4))
        elif status == STATUS_QUEUED:
            tk.Label(self.review_inner, text="正在排队发送…", font=self.f_small,
                     bg=BG, fg="#1565C0", anchor="w").pack(fill=tk.X, pady=(4, 2))
        elif status == STATUS_PENDING:
            if not is_sendable(job):
                tk.Label(self.review_inner, text="请先补全岗位/邮箱后再勾选。",
                         font=self.f_small, bg=BG, fg="#B26A00",
                         anchor="w").pack(fill=tk.X, pady=(4, 2))

        self.review_scroll.bind_wheel_tree()

    def _build_ai_info(self, job):
        job_id = job.get("id")
        fresh_types = job_pool.fresh_ai_types(job)
        if fresh_types:
            text = "AI 方向：" + "、".join(fresh_types)
            summary = str(job.get("ai_summary", "") or "").strip()
            if summary:
                text += f"｜{summary}"
            tk.Label(self.review_inner, text=text, font=self.f_small, bg=BG,
                     fg="#555555", anchor="w", wraplength=380,
                     justify=tk.LEFT).pack(fill=tk.X, pady=(4, 0))
        elif job.get("ai_types"):
            tk.Label(self.review_inner, text="岗位信息已修改，AI 归类待更新",
                     font=self.f_small, bg=BG, fg="#B26A00", anchor="w",
                     wraplength=380, justify=tk.LEFT).pack(
                fill=tk.X, pady=(4, 0))
        if (self.semantic_query and self.semantic_ids is not None
                and job_id in self.semantic_ids):
            reason = self.semantic_reasons.get(job_id, "")
            text = f"AI 判断：匹配「{self.semantic_query}」"
            if reason:
                text += f"——{reason}"
            tk.Label(self.review_inner, text=text, font=self.f_small, bg=BG,
                     fg="#2E7D32", anchor="w", wraplength=380,
                     justify=tk.LEFT).pack(fill=tk.X, pady=(2, 0))

    def _confirm_current(self):
        if not self.current_id:
            return
        self._save_fields()
        job = self.pool.get(self.current_id)
        if not job:
            return

        positions = job.get("positions") or []
        if self._pos_vars:
            selected_positions = [p for p, var in self._pos_vars.items() if var.get()]
            if not selected_positions:
                messagebox.showwarning("请选择岗位", "请至少勾选一个要投递的岗位。",
                                       parent=self.win)
                return
        else:
            selected_positions = positions[:1]
        if not selected_positions:
            messagebox.showwarning("缺少岗位", "请先填写岗位名称。", parent=self.win)
            return

        emails = job.get("emails") or []
        if self._email_vars:
            selected_emails = [
                email for email in emails
                if email not in self._email_vars or self._email_vars[email].get()
            ]
        else:
            selected_emails = list(emails)
        if not selected_emails:
            messagebox.showwarning("缺少邮箱", "请至少保留一个投递邮箱。",
                                   parent=self.win)
            return

        if self._email_mode_var is not None:
            email_mode = self._email_mode_var.get()
        else:
            email_mode = "first" if len(selected_emails) == 1 else "all"

        flags = [f for f in (job.get("flags") or [])
                 if f not in ("low_confidence", "missing_email", "parse_error",
                              "missing_position")]
        job["selected_positions"] = selected_positions
        job["emails"] = selected_emails
        job["email_mode"] = email_mode
        job["email_position_map"] = {
            k: v for k, v in (job.get("email_position_map") or {}).items()
            if k in selected_emails
        }
        job["flags"] = flags
        job["status"] = STATUS_PENDING
        job["confirmed_at"] = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        job["error"] = ""
        self.pool.save()
        self._refresh_row(self.current_id)
        self._rebuild_review(job)
        self._update_counts()
        self._update_selection_label()
        self._set_status("已确认，可勾选发送")

    def _restore_pending(self):
        job = self.pool.get(self.current_id) if self.current_id else None
        if not job:
            return
        job["status"] = STATUS_PENDING
        job["error"] = ""
        job["skip_reason"] = ""
        flags = [f for f in (job.get("flags") or []) if f != "history_duplicate"]
        job["flags"] = flags
        self.pool.save()
        self._refresh_row(self.current_id)
        self._rebuild_review(job)
        self._update_counts()
        self._set_status("已恢复为待投")

    # ------------------------------------------------------------------
    # 导入
    # ------------------------------------------------------------------

    def _import_dialog(self):
        paths = filedialog.askopenfilenames(
            title="选择招聘信息 Excel / CSV",
            filetypes=[("Excel/CSV", "*.xlsx *.xlsm *.xls *.csv"),
                       ("所有文件", "*.*")],
            parent=self.win,
        )
        if paths:
            self._start_import(list(paths))

    def _scan_dialog(self):
        folder = filedialog.askdirectory(
            title="选择存放招聘 Excel 的文件夹",
            initialdir=self.batch_cfg.get("scan_dir") or BASE_DIR,
            parent=self.win,
        )
        if not folder:
            return
        self.batch_cfg["scan_dir"] = folder
        self._save_batch_config()

        files = []
        for root, dirs, names in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in names:
                if name.startswith("~$"):
                    continue
                if os.path.splitext(name)[1].lower() in excel_parser.SUPPORTED_EXTS:
                    files.append(os.path.join(root, name))
        files.sort()
        if not files:
            messagebox.showinfo("扫描结果", "该文件夹里没有找到 Excel / CSV 文件。",
                                parent=self.win)
            return
        self._start_import(files)

    def _start_import(self, paths):
        if self._importing:
            messagebox.showinfo("提示", "正在解析文件，请稍候。", parent=self.win)
            return
        if self._ai_busy:
            messagebox.showinfo("提示", "正在执行 AI 归类/筛选，请稍候再导入。",
                                parent=self.win)
            return
        if self._sending_ui:
            messagebox.showinfo("提示", "正在发送邮件，请等发送结束后再导入。",
                                parent=self.win)
            return
        ai_config = self.app._get_ai_config()
        if not ai_config.get("api_key"):
            messagebox.showwarning(
                "未配置 AI",
                "批量解析需要 AI API Key。请先在主界面的 AI 设置里填写并保存。",
                parent=self.win,
            )
            return

        processed = set((self.batch_cfg.get("processed_files") or {}).keys())
        self._importing = True
        self.btn_import.configure(state=tk.DISABLED)
        self.btn_scan.configure(state=tk.DISABLED)
        self.btn_paste.configure(state=tk.DISABLED)
        self.btn_start.configure(state=tk.DISABLED)
        try:
            self.progress.configure(mode="indeterminate", value=0)
            self.progress.start(12)
        except tk.TclError:
            pass
        self._set_status(f"准备解析 {len(paths)} 个文件…")

        thread = threading.Thread(
            target=self._import_worker,
            args=(list(paths), ai_config, processed),
            daemon=True,
        )
        thread.start()

    def _import_worker(self, paths, ai_config, processed):
        results = []
        for index, path in enumerate(paths):
            if self._closing:
                return
            try:
                fingerprint = excel_parser.file_fingerprint(path)
                if fingerprint in processed:
                    results.append({"path": path, "skipped": True})
                    continue
                self.event_queue.put({
                    "type": "import_progress",
                    "message": f"正在解析 {os.path.basename(path)} "
                               f"({index + 1}/{len(paths)})…",
                })
                result = excel_parser.parse_file(
                    path, ai_config,
                    progress=lambda message: self.event_queue.put({
                        "type": "import_progress", "message": message,
                    }),
                )
                if result.get("ok", True):
                    processed.add(fingerprint)
                results.append({"path": path, "result": result})
            except Exception as e:
                results.append({"path": path, "error": str(e)})
        self.event_queue.put({"type": "import_done", "results": results})

    def _handle_import_done(self, results):
        self._importing = False
        self.btn_import.configure(state=tk.NORMAL)
        self.btn_scan.configure(state=tk.NORMAL)
        self.btn_paste.configure(state=tk.NORMAL)
        try:
            self.progress.stop()
            self.progress.configure(mode="determinate", value=0)
        except tk.TclError:
            pass

        added = duplicates = history_dup = skipped = 0
        errors = []
        warnings = []
        for item in results:
            path = item.get("path", "")
            name = os.path.basename(path)
            if item.get("skipped"):
                skipped += 1
                continue
            if item.get("error"):
                errors.append(f"{name}：{item['error']}")
                continue
            result = item.get("result") or {}
            jobs = result.get("jobs") or []
            a, d, h = self.pool.add_many(jobs, self.records)
            added += a
            duplicates += d
            history_dup += h
            warnings.extend(result.get("warnings") or [])
            if result.get("ok", True) and result.get("fingerprint"):
                self.batch_cfg.setdefault("processed_files", {})[
                    result["fingerprint"]] = {
                    "name": name,
                    "time": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "jobs": len(jobs),
                }
            elif result.get("fingerprint"):
                warnings.append(
                    f"{name}：有分块解析失败，已导入成功的部分；该文件未标记为已处理，"
                    "可稍后重新导入补全。")

        self.pool.save()
        self._save_batch_config()
        self._refresh_table(rebuild_cities=True)
        self._update_counts()

        summary = [
            f"新增岗位：{added} 条",
            f"重复跳过：{duplicates} 条",
            f"历史已投过：{history_dup} 条",
            f"已处理过的文件跳过：{skipped} 个",
        ]
        if errors:
            summary.append(f"解析失败：{len(errors)} 个文件")
        if warnings:
            summary.append(f"提示：{len(warnings)} 条")
        self._set_status("；".join(summary[:2]))

        lines = list(summary)
        if errors:
            lines.append("")
            lines.append("【失败】")
            lines.extend(errors)
        if warnings:
            lines.append("")
            lines.append("【提示】")
            lines.extend(warnings)
        self._show_text_dialog("导入结果", "\n".join(lines))
        # 导入完成后自动归类新岗位（用户已确认此行为）
        self._auto_classify_after_import(added)

    def _show_text_dialog(self, title, content):
        win = tk.Toplevel(self.win)
        win.title(title)
        win.geometry("760x520")
        win.configure(bg=BG)
        win.transient(self.win)
        text = scrolledtext.ScrolledText(win, wrap=tk.WORD, font=self.f_small)
        text.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        text.insert("1.0", content)
        text.configure(state=tk.DISABLED)
        tk.Button(win, text="关闭", font=self.f_body,
                  command=win.destroy).pack(pady=(0, 8))
        try:
            win.grab_set()
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # 粘贴文本批量导入
    # ------------------------------------------------------------------

    def _paste_dialog(self):
        if self._importing or self._ai_busy or self._sending_ui:
            messagebox.showinfo("提示", "当前有任务在进行，请稍后再试。",
                                parent=self.win)
            return
        win = tk.Toplevel(self.win)
        win.title("粘贴文本批量导入")
        win.geometry("700x540")
        win.configure(bg=BG)
        win.transient(self.win)
        tk.Label(
            win,
            text="粘贴多个招聘信息：每个以独占一行的【公司名】开头；没有【】时按空行分隔",
            font=self.f_small, bg=BG, anchor="w",
        ).pack(fill=tk.X, padx=8, pady=(8, 2))
        text = scrolledtext.ScrolledText(win, wrap=tk.WORD, font=self.f_body)
        text.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)
        try:
            clip = self.win.clipboard_get()
        except tk.TclError:
            clip = ""
        if clip and len(clip) < 30000 and any(k in clip for k in ("@", "【", "投递", "命名")):
            text.insert("1.0", clip)
        tk.Label(
            win,
            text="每段由 AI 识别投递邮箱、命名格式、岗位，并自动预填每封的简历文件名/主题",
            font=self.f_small, bg=BG, fg="#888888", anchor="w",
        ).pack(fill=tk.X, padx=8)

        def submit():
            content = text.get("1.0", "end-1c").strip()
            if not content:
                messagebox.showwarning("提示", "请先粘贴招聘信息。", parent=win)
                return
            win.destroy()
            self._start_text_import(content)

        buttons = tk.Frame(win, bg=BG)
        buttons.pack(pady=(6, 8))
        tk.Button(buttons, text="解析并加入岗位池", font=self.f_body, width=18,
                  command=submit).pack(side=tk.LEFT, padx=4)
        tk.Button(buttons, text="取消", font=self.f_body, width=8,
                  command=win.destroy).pack(side=tk.LEFT, padx=4)
        try:
            win.grab_set()
        except tk.TclError:
            pass
        text.focus_set()

    def _start_text_import(self, text):
        if self._importing:
            messagebox.showinfo("提示", "正在解析，请稍候。", parent=self.win)
            return
        if self._ai_busy:
            messagebox.showinfo("提示", "正在执行 AI 归类/筛选，请稍候再导入。",
                                parent=self.win)
            return
        if self._sending_ui:
            messagebox.showinfo("提示", "正在发送邮件，请等发送结束后再导入。",
                                parent=self.win)
            return
        ai_config = self.app._get_ai_config()
        if not ai_config.get("api_key"):
            messagebox.showwarning(
                "未配置 AI",
                "粘贴文本批量解析需要 AI API Key。请先在主界面的 AI 设置里填写并保存。",
                parent=self.win,
            )
            return

        self._importing = True
        for btn in (self.btn_import, self.btn_scan, self.btn_paste, self.btn_start):
            btn.configure(state=tk.DISABLED)
        try:
            self.progress.configure(mode="indeterminate", value=0)
            self.progress.start(12)
        except tk.TclError:
            pass
        self._set_status("准备解析粘贴的招聘信息…")

        user_info = dict(self._collect_user_info())
        thread = threading.Thread(
            target=self._text_import_worker,
            args=(text, ai_config, user_info),
            daemon=True, name="TextImport",
        )
        thread.start()

    def _text_import_worker(self, text, ai_config, user_info):
        def progress(message):
            self.event_queue.put({"type": "import_progress", "message": message})

        try:
            result = text_parser.parse_text(
                text, ai_config, user_info, progress=progress)
        except Exception as exc:
            result = {"ok": False, "jobs": [], "errors": [str(exc)],
                      "warnings": [], "blocks": 0}
        self.event_queue.put({"type": "text_import_done", "result": result})

    def _handle_text_import_done(self, result):
        self._importing = False
        try:
            self.progress.stop()
            self.progress.configure(mode="determinate", value=0)
        except tk.TclError:
            pass
        for btn in (self.btn_import, self.btn_scan, self.btn_paste):
            btn.configure(state=tk.NORMAL)

        jobs = result.get("jobs") or []
        errors = result.get("errors") or []
        warnings = result.get("warnings") or []
        added = duplicates = history_dup = 0
        if jobs:
            added, duplicates, history_dup = self.pool.add_many(jobs, self.records)
            self.pool.save()
        self._refresh_table(rebuild_cities=True)
        self._update_counts()
        self._update_selection_label()

        summary = [
            f"识别到招聘信息：{result.get('blocks', 0)} 段",
            f"新增岗位：{added} 条",
            f"重复跳过：{duplicates} 条",
            f"历史已投过：{history_dup} 条",
        ]
        if errors:
            summary.append(f"解析失败：{len(errors)} 段")
        if warnings:
            summary.append(f"提示：{len(warnings)} 条")
        self._set_status("；".join(summary[:3]))

        lines = list(summary)
        if errors:
            lines += ["", "【失败】"] + list(errors)
        if warnings:
            lines += ["", "【提示】"] + list(warnings)
        lines += ["", "请在表格中勾选要投递的岗位，确认无误后点击「开始投递」。"]
        self._show_text_dialog("粘贴导入结果", "\n".join(lines))
        self._auto_classify_after_import(added)

    # ------------------------------------------------------------------
    # 生成发送任务
    # ------------------------------------------------------------------

    def _iter_job_targets(self, job):
        """产出 (收件人列表, 岗位)。多邮箱/多岗位策略在这里统一展开。"""
        positions = job.get("selected_positions") or job.get("positions") or []
        emails = job.get("emails") or []
        if not positions or not emails:
            return
        mode = job.get("email_mode") or "all"
        if mode == "unresolved":
            mode = "all"

        if mode == "all":
            for position in positions:
                yield list(emails), position
            return

        if mode == "first":
            for position in positions:
                yield [emails[0]], position
            return

        # separate：每个邮箱分别投
        mapping = job.get("email_position_map") or {}
        if mapping:
            def norm(text):
                return re.sub(r"\s+", "", str(text or "")).lower()

            assigned = set()
            norm_positions = {norm(p): p for p in positions}
            for norm_position, position in norm_positions.items():
                matched = [e for e in emails if norm(mapping.get(e)) == norm_position]
                if matched:
                    yield matched, position
                    assigned.update(matched)
            leftover = [e for e in emails if e not in assigned]
            if leftover:
                yield leftover, positions[0]
        else:
            for position in positions:
                for email in emails:
                    yield [email], position

    def _collect_user_info(self):
        """汇总当前个人信息，供 AI 填充命名格式使用。"""
        app = self.app
        location_var = getattr(app, "user_current_location", None)
        location = location_var.get().strip() if location_var else ""
        info = {
            "name": app.user_name.get().strip(),
            "phone": app.user_phone.get().strip(),
            "school": app.user_school.get().strip(),
            "internship_duration": app.internship_duration.get().strip(),
            "arrival_time": app.arrival_time.get().strip(),
            "weekly_attendance": app.weekly_attendance.get().strip(),
            "undergrad_school": app.undergrad_school.get().strip(),
            "grad_school": app.grad_school.get().strip(),
            "undergrad_major": app.undergrad_major.get().strip(),
            "grad_major": app.grad_major.get().strip(),
            "graduation_time": app.graduation_time.get().strip(),
            "grade": app.user_grade.get().strip(),
            "current_location": location,
        }
        if location:
            info["当前所在地"] = location
        known = set(info)
        for key, value in (app.personal or {}).items():
            if key in known or key == "当前所在地":
                continue
            if isinstance(value, str) and value.strip():
                info[key] = value.strip()
        return info

    def _build_tasks(self, jobs):
        name = self.app.user_name.get().strip()
        resume_path = self.app.resume_path.get().strip()
        _, resume_ext = os.path.splitext(resume_path)
        resume_ext = resume_ext or ".pdf"
        subject_template = self.subject_var.get().strip()
        user_info = self._collect_user_info()
        tasks = []

        for job in jobs:
            for email_list, position in self._iter_job_targets(job):
                raw_fmt = job.get("naming_format") or ""
                company_name = job.get("company", "")
                filled = ""
                if raw_fmt:
                    ui = text_parser.with_job_context(
                        user_info, company_name, position)
                    stored = job.get("filled_naming_format") or ""
                    if stored and job.get("fill_sig") == text_parser.fill_sig(ui):
                        filled = stored
                    else:
                        try:
                            filled = self.app._fill_template(
                                raw_fmt,
                                {"position": position, "company": company_name},
                            )
                        except Exception:
                            filled = ""
                filled = (filled or "").strip()
                subject_base = re.sub(
                    r"\.(pdf|docx?)$", "", filled, flags=re.IGNORECASE).strip()

                if subject_template:
                    subject = (subject_template
                               .replace("{岗位}", position)
                               .replace("{公司}", job.get("company", ""))
                               .replace("{姓名}", name))
                else:
                    subject = subject_base
                if not subject:
                    subject = f"应聘{position}-{name}" if name else f"应聘{position}"

                fallback = f"应聘{position}-{name}" if name else f"应聘{position}"
                filename = _safe_filename(filled or fallback, fallback)
                root, ext = os.path.splitext(filename)
                if not ext:
                    filename = filename + resume_ext

                tasks.append({
                    "job_id": job.get("id"),
                    "to": ", ".join(email_list),
                    "subject": subject,
                    "company": job.get("company", ""),
                    "position": position,
                    "naming_fmt": subject_base,
                    "target_filename": filename,
                    "jd_text": job.get("jd_text", ""),
                    "source_file": job.get("source_file", ""),
                    "source_row": job.get("source_row", 0),
                })
        return tasks

    def _checked_jobs(self):
        checked = set(self.checked_ids)
        return [job for job in self.pool.all()
                if job.get("id") in checked and is_sendable(job)]

    def _sender_params(self, validate=True):
        def int_cfg(key, default, low, high):
            try:
                value = int(self.batch_cfg.get(key, default))
            except (TypeError, ValueError):
                value = default
            return max(low, min(high, value))

        interval_min = int_cfg("interval_min", 30, 5, 600)
        interval_max = int_cfg("interval_max", 60, 5, 600)
        if interval_max < interval_min:
            interval_min, interval_max = interval_max, interval_min
        quiet = self.batch_cfg.get("quiet_hours") or {}
        return {
            "sender": self.app.sender_email.get().strip(),
            "auth": self.app.auth_code.get().strip(),
            "cc": "",
            "body": self.body_value,
            "resume_path": self.app.resume_path.get().strip(),
            "resumes_dir": RESUMES_DIR,
            "interval_min": interval_min,
            "interval_max": interval_max,
            "batch_size": int_cfg("batch_size", 30, 5, 60),
            "cooldown_minutes": int_cfg("cooldown_minutes", 20, 0, 240),
            "daily_cap": int_cfg("daily_cap", 80, 10, 500),
            "quiet_hours": {
                "enabled": bool(quiet.get("enabled")),
                "start": int(quiet.get("start", 22)),
                "end": int(quiet.get("end", 8)),
            },
        }

    def _preview(self):
        jobs = self._checked_jobs()
        if not jobs:
            messagebox.showinfo("预览", "请先勾选要投递的岗位。", parent=self.win)
            return
        tasks = self._build_tasks(jobs)
        if not tasks:
            messagebox.showwarning("预览", "没有生成可发送的任务，请检查邮箱和岗位。",
                                   parent=self.win)
            return
        params = self._sender_params()
        batches = batch_sender.split_batches(len(tasks), params["batch_size"])
        first = tasks[0]
        lines = [
            f"本次共 {len(tasks)} 封，分 {len(batches)} 批："
            + " + ".join(str(b) for b in batches),
            "",
            f"收件人：{first['to']}",
            f"主题：{first['subject']}",
            f"附件名：{first['target_filename']}",
            "",
            "正文：",
            self.body_value,
            "",
            "（以上只展示第 1 封；实际每封的主题/附件名按各自命名格式生成）",
        ]
        self._show_text_dialog("发送预览", "\n".join(lines))

    def _start_send(self):
        if self._sending_ui:
            return
        if self._importing:
            messagebox.showinfo("提示", "文件还在解析中，请稍候再开始投递。",
                                parent=self.win)
            return
        if self._ai_busy:
            messagebox.showinfo("提示", "正在执行 AI 归类/筛选，请稍候再开始投递。",
                                parent=self.win)
            return
        jobs = self._checked_jobs()
        if not jobs:
            messagebox.showinfo("提示", "请先勾选要投递的岗位。", parent=self.win)
            return

        sender = self.app.sender_email.get().strip()
        if not sender:
            self.app._update_sender_email()
            sender = self.app.sender_email.get().strip()
        auth = self.app.auth_code.get().strip()
        resume = self.app.resume_path.get().strip()
        if not sender or not auth:
            messagebox.showwarning("缺少发件信息",
                                   "请先在主界面填写发件邮箱和授权码。",
                                   parent=self.win)
            return
        if not resume or not os.path.exists(resume):
            messagebox.showwarning("缺少简历",
                                   "请先在主界面选择有效的简历文件。",
                                   parent=self.win)
            return

        tasks = self._build_tasks(jobs)
        if not tasks:
            messagebox.showwarning("提示", "没有生成可发送的任务。", parent=self.win)
            return
        covered = {task["job_id"] for task in tasks}
        missing = [job for job in jobs if job.get("id") not in covered]
        if missing:
            names = "、".join((job.get("company") or "未知公司") for job in missing[:8])
            messagebox.showwarning(
                "部分岗位无法发送",
                f"{len(missing)} 个岗位没有生成发送任务（邮箱对应关系可能不完整）：\n"
                f"{names}\n\n请检查后再试。",
                parent=self.win,
            )
            return

        params = self._sender_params()
        batches = batch_sender.split_batches(len(tasks), params["batch_size"])
        seconds = batch_sender.estimate_seconds(
            len(tasks), params["batch_size"], params["interval_min"],
            params["interval_max"], params["cooldown_minutes"],
        )
        today = count_sent_today(self.records)
        cap = int(params.get("daily_cap", self.batch_cfg.get("daily_cap", 80)) or 80)
        after = today + len(tasks)
        notes = []
        multi_position_jobs = [
            job for job in jobs
            if len(job.get("selected_positions") or job.get("positions") or []) > 1
        ]
        if multi_position_jobs:
            notes.append(
                f"其中 {len(multi_position_jobs)} 个岗位含多个子岗位，会分别发送多封。")
        other_channel_jobs = [
            job for job in jobs if "other_channel" in (job.get("flags") or [])
        ]
        if other_channel_jobs:
            notes.append(
                f"其中 {len(other_channel_jobs)} 个岗位的原文还提到其他投递方式，"
                "如有需要请自行补充投递。")
        plan_lines = [
            f"本次将发送 {len(tasks)} 封邮件，分 {len(batches)} 批："
            + " + ".join(str(b) for b in batches),
            f"每封间隔 {params['interval_min']}~{params['interval_max']} 秒，"
            f"批间冷却 {params['cooldown_minutes']} 分钟",
            f"预计总耗时约 {batch_sender.format_duration(seconds)}",
            "",
            f"今日已发 {today} 封，本次后约 {after} 封（每日软上限 {cap}）",
            "",
        ]
        plan_lines.extend(notes)
        if notes:
            plan_lines.append("")
        plan_lines.extend([
            "发送前请确认收件人和数量无误。开始后可以暂停/取消，进度会自动保存。",
            "",
            "确认开始投递？",
        ])
        plan = "\n".join(plan_lines)
        if not messagebox.askyesno("确认批量投递", plan, parent=self.win):
            return
        if after > cap:
            if not messagebox.askyesno(
                    "超过每日软上限",
                    f"本次发送后今日将达到约 {after} 封，超过软上限 {cap} 封。\n"
                    "继续可能增加邮箱被风控的风险，确定继续？",
                    parent=self.win):
                return

        self._save_batch_config()
        for job in jobs:
            job["status"] = STATUS_QUEUED
            job["queued_at"] = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            job["error"] = ""
        self.pool.save()

        self.checked_ids.clear()
        self._active_tasks = tasks
        self._job_task_counts = Counter(task["job_id"] for task in tasks)
        self._job_success = Counter()
        self._job_attempts = Counter()
        self._run_total = len(tasks)
        self._run_index = 0
        self._run_sent = 0
        self._run_failed = 0
        self.progress.configure(value=0)
        self._update_progress_labels()

        self.sender = batch_sender.BatchSender(
            tasks, params, self.send_email_fn, BATCH_STATE_FILE,
            self.event_queue.put,
        )
        self.sender.start()
        self._set_sending_ui(True)
        self._refresh_table()
        self._set_status("开始发送…")

    # ------------------------------------------------------------------
    # 发送事件
    # ------------------------------------------------------------------

    def _set_sending_ui(self, sending):
        self._sending_ui = sending
        if sending:
            self.btn_import.configure(state=tk.DISABLED)
            self.btn_scan.configure(state=tk.DISABLED)
            self.btn_paste.configure(state=tk.DISABLED)
            self.btn_settings.configure(state=tk.DISABLED)
            self.btn_start.configure(state=tk.DISABLED, text="发送中…")
            self.btn_pause.configure(state=tk.NORMAL, text="暂停")
            self.btn_cancel.configure(state=tk.NORMAL)
            self._update_ai_control_states()
        else:
            self.btn_import.configure(state=tk.NORMAL)
            self.btn_scan.configure(state=tk.NORMAL)
            self.btn_paste.configure(state=tk.NORMAL)
            self.btn_settings.configure(state=tk.NORMAL)
            self.btn_pause.configure(state=tk.DISABLED, text="暂停")
            self.btn_cancel.configure(state=tk.DISABLED)
            self.sender = None
            self._active_tasks = []
            self._refresh_table()
            self._update_ai_control_states()

    def _reset_sending_ui(self):
        self._sending_ui = False
        self.btn_import.configure(state=tk.NORMAL)
        self.btn_scan.configure(state=tk.NORMAL)
        self.btn_paste.configure(state=tk.NORMAL)
        self.btn_settings.configure(state=tk.NORMAL)
        self.btn_pause.configure(state=tk.DISABLED, text="暂停")
        self.btn_cancel.configure(state=tk.DISABLED)
        self.sender = None
        self._active_tasks = []
        self._refresh_table()
        self._update_ai_control_states()

    def _update_progress_labels(self):
        try:
            self.progress_label.configure(
                text=(f"进度 {self._run_index}/{self._run_total} · "
                      f"成功 {self._run_sent} · 失败 {self._run_failed}")
            )
            if self._run_total:
                self.progress.configure(
                    value=self._run_index / self._run_total * 100)
        except tk.TclError:
            pass

    def _poll_events(self):
        if self._closing:
            return
        while True:
            try:
                event = self.event_queue.get_nowait()
            except queue.Empty:
                break
            try:
                self._handle_event(event)
            except tk.TclError:
                return
            except Exception:
                pass
        try:
            self._poll_after_id = self.win.after(150, self._poll_events)
        except tk.TclError:
            pass

    def _handle_event(self, event):
        kind = event.get("type")
        if kind == "import_progress":
            self._set_status(event.get("message", ""))
        elif kind == "import_done":
            self._handle_import_done(event.get("results") or [])
        elif kind == "text_import_done":
            self._handle_text_import_done(event.get("result") or {})
        elif kind == "sent":
            self._handle_sent(event)
        elif kind == "failed":
            self._handle_failed(event)
        elif kind == "batch_done":
            self._set_status(
                f"本批完成（已发 {event.get('index', 0)}/{event.get('total', 0)}），"
                f"冷却 {event.get('cooldown_minutes', 0):g} 分钟后继续…"
            )
        elif kind == "waiting":
            seconds = event.get("seconds", 0)
            self._set_status(f"等待 {batch_sender.format_duration(seconds)} 后发送下一封…")
        elif kind == "retry":
            delay = event.get("delay", 0)
            error = str(event.get("error", ""))[:80]
            self._set_status(
                f"发送失败，{batch_sender.format_duration(delay)}后重试"
                f"（第 {event.get('attempt', 2)}/{event.get('max_attempts', 2)} 次）：{error}"
            )
        elif kind == "ai_filter_progress":
            self._set_status(event.get("message", "正在智能筛选…"))
        elif kind == "ai_filter_done":
            self._handle_ai_filter_done(event)
        elif kind == "ai_classify_progress":
            self._set_status(event.get("message", "正在智能归类…"))
        elif kind == "ai_classify_done":
            self._handle_ai_classify_done(event)
        elif kind == "quiet":
            self._set_status(
                f"夜间暂停中，将在约 {batch_sender.format_duration(event.get('seconds', 0))} 后继续"
            )
        elif kind == "paused":
            self._handle_paused(event)
        elif kind == "finished":
            self._handle_finished(event)
        elif kind == "cancelled":
            self._handle_cancelled(event)

    def _handle_sent(self, event):
        task = event.get("task") or {}
        job_id = task.get("job_id")
        job = self.pool.get(job_id) if job_id else None
        now = event.get("time") or _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if job:
            job["status"] = STATUS_SENT
            job["sent_at"] = now
            job["error"] = ""
            self.pool.save()

        record = {
            "company": task.get("company") or "未知",
            "position": task.get("position") or "未知",
            "email": task.get("to") or "",
            "time": now,
            "naming_format": task.get("naming_fmt") or "",
            "resume_file": task.get("target_filename") or "",
            "jd_text": task.get("jd_text") or "",
            "stages": {
                "已投递": "pass", "简历通过": "pending", "一面": "pending",
                "二面": "pending", "三面": "pending", "已Offer": "pending",
            },
        }
        self.records.insert(0, record)
        try:
            self.save_history_fn(self.records)
        except Exception:
            pass

        self._job_success[job_id] += 1
        self._run_sent += 1
        self._run_index = int(event.get("index", self._run_index)) + 1
        self._run_total = int(event.get("total", self._run_total))
        self._update_progress_labels()
        if job_id:
            self._refresh_row(job_id)
        self._update_counts()

    def _handle_failed(self, event):
        task = event.get("task") or {}
        job_id = task.get("job_id")
        job = self.pool.get(job_id) if job_id else None
        self._job_attempts[job_id] += 1
        if job:
            if self._job_success.get(job_id, 0) == 0:
                job["status"] = STATUS_FAILED
                job["error"] = event.get("error") or "发送失败"
            else:
                job["error"] = "部分收件人发送失败：" + (event.get("error") or "")
            self.pool.save()
        self._run_failed += 1
        self._run_index = int(event.get("index", self._run_index)) + 1
        self._run_total = int(event.get("total", self._run_total))
        self._update_progress_labels()
        if job_id:
            self._refresh_row(job_id)
        self._update_counts()
        self._set_status(f"发送失败：{event.get('error', '')[:120]}")

    def _handle_paused(self, event):
        reason = event.get("reason") or "发送已暂停"
        self._set_status("已暂停：" + reason)
        try:
            self.btn_pause.configure(text="继续", state=tk.NORMAL)
            self.btn_cancel.configure(state=tk.NORMAL)
        except tk.TclError:
            pass
        messagebox.showwarning(
            "批量投递已暂停",
            reason + "\n\n进度已保存。可以点击「继续」稍后重试，或「取消剩余」。",
            parent=self.win,
        )

    def _handle_finished(self, event):
        self._run_index = int(event.get("total", self._run_total))
        self._run_sent = int(event.get("sent", self._run_sent))
        self._run_failed = int(event.get("failed", self._run_failed))
        self._update_progress_labels()
        self._reset_sending_ui()
        self._set_status("批量投递完成")
        messagebox.showinfo(
            "完成",
            f"批量投递完成。\n成功 {self._run_sent} 封，失败 {self._run_failed} 封。",
            parent=self.win,
        )

    def _handle_cancelled(self, event):
        index = int(event.get("index", 0))
        tasks = self._active_tasks or []
        touched = set()
        for task in tasks[index:]:
            job_id = task.get("job_id")
            if not job_id or job_id in touched:
                continue
            touched.add(job_id)
            job = self.pool.get(job_id)
            if job and job.get("status") == STATUS_QUEUED:
                job["status"] = STATUS_PENDING
        if touched:
            self.pool.save()
        batch_sender.delete_state(BATCH_STATE_FILE)
        self._reset_sending_ui()
        self._set_status("已取消剩余发送")
        messagebox.showinfo("已取消",
                            "已取消剩余发送，未发送的岗位已恢复为待投。",
                            parent=self.win)

    def _toggle_pause(self):
        if not self._sending_ui:
            return
        if self.sender and self.sender.is_alive():
            if self.sender.is_paused():
                self.sender.resume()
                self.btn_pause.configure(text="暂停")
                self._set_status("已继续发送")
            else:
                self.sender.pause()
                self.btn_pause.configure(text="继续")
                self._set_status("已暂停，点击「继续」恢复")
            return
        # 线程已因风控暂停退出：从状态文件恢复
        state = batch_sender.load_state(BATCH_STATE_FILE)
        if not state:
            messagebox.showinfo("提示", "没有可继续的发送队列。", parent=self.win)
            self._reset_sending_ui()
            return
        if self._start_from_state(state):
            self._set_status("已继续发送")

    def _cancel_send(self):
        if not self._sending_ui:
            return
        if not messagebox.askyesno(
                "取消剩余发送",
                "确定取消剩余发送吗？已发送的邮件不受影响。",
                parent=self.win):
            return
        if self.sender and self.sender.is_alive():
            self.sender.cancel()
            self._set_status("正在取消…")
            return
        state = batch_sender.load_state(BATCH_STATE_FILE)
        if state:
            index = int(state.get("current_index", 0))
            touched = set()
            for task in (state.get("tasks") or [])[index:]:
                job_id = task.get("job_id")
                if not job_id or job_id in touched:
                    continue
                touched.add(job_id)
                job = self.pool.get(job_id)
                if job and job.get("status") == STATUS_QUEUED:
                    job["status"] = STATUS_PENDING
            if touched:
                self.pool.save()
            batch_sender.delete_state(BATCH_STATE_FILE)
        self._reset_sending_ui()
        self._set_status("已取消剩余发送")

    # ------------------------------------------------------------------
    # 断点恢复
    # ------------------------------------------------------------------

    def _check_resume(self):
        # 发送中绝不能再去读断点文件（那里正是当前任务写下的进度），
        # 否则会再起一个发送器，造成重复发送。
        if self._closing or self._sending_ui:
            return
        state = batch_sender.load_state(BATCH_STATE_FILE)
        if not state:
            return
        total = len(state.get("tasks") or [])
        index = int(state.get("current_index", 0))
        if index >= total:
            batch_sender.delete_state(BATCH_STATE_FILE)
            return
        remaining = total - index
        if not messagebox.askyesno(
                "发现未完成的批量投递",
                f"上次还有 {remaining} 封未发送（已完成 {index}/{total}）。\n"
                "是否继续？选择「否」会把未发送的岗位恢复为待投。",
                parent=self.win):
            self._restore_state_jobs_to_pending(state)
            batch_sender.delete_state(BATCH_STATE_FILE)
            self._refresh_table()
            return
        self._start_from_state(state)

    def _restore_state_jobs_to_pending(self, state):
        index = int(state.get("current_index", 0))
        touched = set()
        for task in (state.get("tasks") or [])[index:]:
            job_id = task.get("job_id")
            if not job_id or job_id in touched:
                continue
            touched.add(job_id)
            job = self.pool.get(job_id)
            if job and job.get("status") == STATUS_QUEUED:
                job["status"] = STATUS_PENDING
        if touched:
            self.pool.save()

    def _start_from_state(self, state):
        if self._sending_ui:
            return False
        sender = self.app.sender_email.get().strip()
        if not sender:
            self.app._update_sender_email()
            sender = self.app.sender_email.get().strip()
        auth = self.app.auth_code.get().strip()
        resume = self.app.resume_path.get().strip()
        if not sender or not auth:
            messagebox.showwarning("缺少发件信息",
                                   "请先在主界面填写发件邮箱和授权码，再继续。",
                                   parent=self.win)
            return False
        if not resume or not os.path.exists(resume):
            messagebox.showwarning("缺少简历",
                                   "简历文件不存在，请先在主界面重新选择简历。",
                                   parent=self.win)
            return False

        state = dict(state)
        state["paused"] = False
        tasks = state.get("tasks") or []
        index = int(state.get("current_index", 0))
        if index >= len(tasks):
            batch_sender.delete_state(BATCH_STATE_FILE)
            return False

        saved_params = state.get("params") or {}
        params = self._sender_params()
        for key in ("interval_min", "interval_max", "batch_size",
                    "cooldown_minutes", "quiet_hours"):
            if key in saved_params:
                params[key] = saved_params[key]
        params["body"] = saved_params.get("body", params["body"])
        params["cc"] = saved_params.get("cc", "")
        params["resumes_dir"] = saved_params.get("resumes_dir") or RESUMES_DIR

        for task in tasks[index:]:
            job = self.pool.get(task.get("job_id"))
            if job and job.get("status") != STATUS_SENT:
                job["status"] = STATUS_QUEUED
                job["error"] = ""
        self.pool.save()

        self._active_tasks = tasks
        self._job_task_counts = Counter(task.get("job_id") for task in tasks)
        self._job_success = Counter()
        self._job_attempts = Counter()
        self._run_total = len(tasks)
        self._run_index = index
        self._run_sent = int(state.get("sent_count", 0))
        self._run_failed = int(state.get("failed_count", 0))
        self.progress.configure(value=index / max(1, len(tasks)) * 100)
        self._update_progress_labels()

        self.sender = batch_sender.BatchSender(
            tasks, params, self.send_email_fn, BATCH_STATE_FILE,
            self.event_queue.put, resume_state=state,
        )
        self.sender.start()
        self._set_sending_ui(True)
        self._refresh_table()
        self._set_status("从断点继续发送…")
        return True

    # ------------------------------------------------------------------
    # 设置 / 正文
    # ------------------------------------------------------------------

    def _open_settings(self):
        win = tk.Toplevel(self.win)
        win.title("批量投递设置")
        win.configure(bg=BG)
        win.transient(self.win)
        win.resizable(False, False)

        frame = tk.Frame(win, bg=BG, padx=14, pady=10)
        frame.pack(fill=tk.BOTH, expand=True)

        def int_var(key, default):
            try:
                value = int(self.batch_cfg.get(key, default))
            except (TypeError, ValueError):
                value = default
            return tk.StringVar(value=str(value))

        v_imin = int_var("interval_min", 30)
        v_imax = int_var("interval_max", 60)
        v_batch = int_var("batch_size", 30)
        v_cool = int_var("cooldown_minutes", 20)
        v_cap = int_var("daily_cap", 80)
        quiet = self.batch_cfg.get("quiet_hours") or {}
        v_qen = tk.BooleanVar(value=bool(quiet.get("enabled")))
        v_qs = tk.StringVar(value=str(quiet.get("start", 22)))
        v_qe = tk.StringVar(value=str(quiet.get("end", 8)))

        rows = [
            ("每封间隔（秒）", "最小", v_imin, 5, 600),
            ("", "最大", v_imax, 5, 600),
            ("每批上限（封）", "", v_batch, 5, 60),
            ("批间冷却（分钟）", "", v_cool, 0, 240),
            ("每日软上限（封）", "", v_cap, 10, 500),
        ]
        row_index = 0
        for label, sub, var, low, high in rows:
            if sub:
                tk.Label(frame, text=label, font=self.f_small, bg=BG,
                         anchor="e", width=16).grid(
                    row=row_index, column=0, sticky="e", pady=2)
                tk.Label(frame, text=sub, font=self.f_small, bg=BG).grid(
                    row=row_index, column=1, sticky="e", padx=(0, 4))
                ttk.Spinbox(frame, from_=low, to=high, width=8,
                            textvariable=var).grid(row=row_index, column=2,
                                                   sticky="w", pady=2)
            else:
                tk.Label(frame, text=label, font=self.f_small, bg=BG,
                         anchor="e", width=16).grid(
                    row=row_index, column=0, sticky="e", pady=2)
                ttk.Spinbox(frame, from_=low, to=high, width=8,
                            textvariable=var).grid(row=row_index, column=2,
                                                   sticky="w", pady=2)
            row_index += 1

        tk.Checkbutton(frame, text="启用夜间暂停（不发送）", variable=v_qen,
                       font=self.f_small, bg=BG,
                       activebackground=BG).grid(row=row_index, column=0,
                                                 columnspan=3, sticky="w",
                                                 pady=(8, 2))
        row_index += 1
        quiet_row = tk.Frame(frame, bg=BG)
        quiet_row.grid(row=row_index, column=0, columnspan=3, sticky="w")
        tk.Label(quiet_row, text="从", font=self.f_small, bg=BG).pack(side=tk.LEFT)
        ttk.Spinbox(quiet_row, from_=0, to=23, width=5,
                    textvariable=v_qs).pack(side=tk.LEFT, padx=3)
        tk.Label(quiet_row, text="点到次日", font=self.f_small, bg=BG).pack(side=tk.LEFT)
        ttk.Spinbox(quiet_row, from_=0, to=23, width=5,
                    textvariable=v_qe).pack(side=tk.LEFT, padx=3)
        tk.Label(quiet_row, text="点", font=self.f_small, bg=BG).pack(side=tk.LEFT)

        hint = tk.Label(
            frame,
            text="建议保持 30~60 秒间隔、每批 30 封、冷却 20 分钟，\n"
                 "这样最接近人工发送节奏，能显著降低被邮箱风控的概率。",
            font=self.f_small, bg=BG, fg="#777777", justify=tk.LEFT,
        )
        hint.grid(row=row_index + 1, column=0, columnspan=3, sticky="w",
                  pady=(10, 4))

        def save_settings():
            try:
                imin = max(5, min(600, int(v_imin.get())))
                imax = max(5, min(600, int(v_imax.get())))
                batch = max(5, min(60, int(v_batch.get())))
                cool = max(0, min(240, int(v_cool.get())))
                cap = max(10, min(500, int(v_cap.get())))
                qs = max(0, min(23, int(v_qs.get())))
                qe = max(0, min(23, int(v_qe.get())))
            except (TypeError, ValueError):
                messagebox.showwarning("提示", "请填写有效的数字。", parent=win)
                return
            if imax < imin:
                imin, imax = imax, imin
            self.batch_cfg.update({
                "interval_min": imin,
                "interval_max": imax,
                "batch_size": batch,
                "cooldown_minutes": cool,
                "daily_cap": cap,
                "quiet_hours": {"enabled": bool(v_qen.get()),
                                "start": qs, "end": qe},
            })
            self._save_batch_config()
            self._update_counts()
            self._update_selection_label()
            win.destroy()

        buttons = tk.Frame(frame, bg=BG)
        buttons.grid(row=row_index + 2, column=0, columnspan=3, pady=(6, 0))
        tk.Button(buttons, text="保存", font=self.f_body, width=8,
                  command=save_settings).pack(side=tk.LEFT, padx=4)
        tk.Button(buttons, text="取消", font=self.f_body, width=8,
                  command=win.destroy).pack(side=tk.LEFT, padx=4)

        try:
            win.grab_set()
        except tk.TclError:
            pass

    def _edit_body(self):
        win = tk.Toplevel(self.win)
        win.title("批量投递 — 邮件正文")
        win.geometry("700x520")
        win.configure(bg=BG)
        win.transient(self.win)
        text = scrolledtext.ScrolledText(win, wrap=tk.WORD, font=self.f_body)
        text.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        text.insert("1.0", self.body_value)

        def save():
            self.body_value = text.get("1.0", "end-1c").strip()
            self.batch_cfg["body"] = self.body_value
            self._save_batch_config()
            win.destroy()
            self._set_status("邮件正文已更新")

        buttons = tk.Frame(win, bg=BG)
        buttons.pack(pady=(0, 8))
        tk.Button(buttons, text="保存", font=self.f_body, width=8,
                  command=save).pack(side=tk.LEFT, padx=4)
        tk.Button(buttons, text="取消", font=self.f_body, width=8,
                  command=win.destroy).pack(side=tk.LEFT, padx=4)
        try:
            win.grab_set()
        except tk.TclError:
            pass

    def _save_batch_config(self):
        self.batch_cfg["subject_template"] = self.subject_var.get().strip()
        self.batch_cfg["body"] = self.body_value
        self.app.config["batch"] = self.batch_cfg
        try:
            self.save_config_fn(self.app.config)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 关闭
    # ------------------------------------------------------------------

    def on_app_close(self):
        """主窗口关闭时调用。返回 False 表示阻止关闭。"""
        if self._sending_ui:
            if not messagebox.askyesno(
                    "批量投递进行中",
                    "关闭软件会停止本次批量发送（进度已保存，下次打开可继续）。\n"
                    "确定关闭？",
                    parent=self.win):
                return False
            if self.sender and self.sender.is_alive():
                self.sender.pause()
                self.sender.cancel()
        if self._ai_cancel is not None:
            self._ai_cancel.set()
        self._hide_type_panel()
        self._closing = True
        self._save_geometry()
        return True

    def _on_close(self):
        if self._sending_ui:
            if not messagebox.askyesno(
                    "批量投递进行中",
                    "关闭窗口会停止本次批量发送（进度已保存，下次打开可继续）。\n"
                    "确定关闭？",
                    parent=self.win):
                return
            if self.sender and self.sender.is_alive():
                self.sender.pause()
                self.sender.cancel()
        if self._ai_cancel is not None:
            self._ai_cancel.set()
        self._hide_type_panel()
        self._closing = True
        self._save_geometry()
        try:
            self.win.destroy()
        except tk.TclError:
            pass
        try:
            self.app._batch_window = None
        except Exception:
            pass

    def _save_geometry(self):
        try:
            self.batch_cfg["geometry"] = self.win.geometry()
        except tk.TclError:
            return
        self._save_batch_config()
