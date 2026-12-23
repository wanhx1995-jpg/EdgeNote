import sys
import os
import json
import uuid
import time
import base64
import sqlite3
from pathlib import Path

import requests
from PySide6.QtCore import (
    Qt, QPoint, QTimer, QPropertyAnimation, QEasingCurve,
    QBuffer, QIODevice, QThread, Signal
)
from PySide6.QtGui import (
    QAction, QCursor, QImage, QIcon, QPixmap, QPainter, QColor, QFont
)
from PySide6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QPushButton,
    QListWidget, QListWidgetItem, QTextEdit, QLabel, QFileDialog,
    QDialog, QLineEdit, QMessageBox, QSystemTrayIcon, QMenu,
    QFrame, QSplitter, QCheckBox
)

# Windows 注册表模块（兼容非 Windows 环境调试）
try:
    import winreg
except ImportError:
    winreg = None

# ==========================================
# 默认云端配置（也可直接在软件的“登录/账号”界面里填写，无需重新打包）
# ==========================================
DEFAULT_SUPABASE_URL = ""
DEFAULT_SUPABASE_ANON_KEY = ""

APP_NAME = "EdgeNote"
COLLAPSED_VISIBLE_WIDTH = 10   # 收缩后贴边露出的触发条宽度
EXPANDED_WIDTH = 360           # 展开后窗口宽度
WINDOW_HEIGHT = 600            # 窗口高度


def get_app_data_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    data_dir = Path(base) / APP_NAME
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


# ==========================================
# 开机自启管理（Windows 注册表）
# ==========================================
class AutoStartManager:
    REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"

    @classmethod
    def get_launch_command(cls) -> str:
        if getattr(sys, "frozen", False):
            return f'"{sys.executable}"'
        python_exe = sys.executable.replace("python.exe", "pythonw.exe")
        if not os.path.exists(python_exe):
            python_exe = sys.executable
        script_path = os.path.abspath(__file__)
        return f'"{python_exe}" "{script_path}"'

    @classmethod
    def is_enabled(cls) -> bool:
        if not winreg:
            return False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, cls.REG_PATH, 0, winreg.KEY_READ) as key:
                winreg.QueryValueEx(key, APP_NAME)
                return True
        except OSError:
            return False

    @classmethod
    def set_enabled(cls, enable: bool) -> bool:
        if not winreg:
            return False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, cls.REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                if enable:
                    winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, cls.get_launch_command())
                else:
                    try:
                        winreg.DeleteValue(key, APP_NAME)
                    except FileNotFoundError:
                        pass
            return True
        except OSError:
            return False


# ==========================================
# 本地 SQLite 数据库（离线兜底）
# ==========================================
class LocalDatabase:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS notes (
                    id TEXT PRIMARY KEY,
                    title TEXT DEFAULT '',
                    content_html TEXT DEFAULT '',
                    updated_at REAL NOT NULL,
                    is_deleted INTEGER DEFAULT 0,
                    synced INTEGER DEFAULT 0
                )
            """)
            conn.commit()

    def count_all_notes(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM notes").fetchone()
            return int(row["cnt"]) if row else 0

    def list_active_notes(self):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM notes WHERE is_deleted = 0 ORDER BY updated_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_note(self, note_id: str):
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
            return dict(row) if row else None

    def get_all_notes_for_sync(self):
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM notes").fetchall()
            return [dict(r) for r in rows]

    def save_note(self, note_id: str, title: str, content_html: str,
                  updated_at: float = None, is_deleted: int = 0, synced: int = 0):
        ts = updated_at if updated_at is not None else time.time()
        with self._connect() as conn:
            conn.execute("""
                INSERT INTO notes (id, title, content_html, updated_at, is_deleted, synced)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    content_html = excluded.content_html,
                    updated_at = excluded.updated_at,
                    is_deleted = excluded.is_deleted,
                    synced = excluded.synced
            """, (note_id, title, content_html, ts, is_deleted, synced))
            conn.commit()

    def soft_delete_note(self, note_id: str):
        with self._connect() as conn:
            conn.execute(
                "UPDATE notes SET is_deleted = 1, updated_at = ?, synced = 0 WHERE id = ?",
                (time.time(), note_id)
            )
            conn.commit()

    def mark_synced(self, note_ids: list):
        if not note_ids:
            return
        with self._connect() as conn:
            placeholders = ",".join("?" for _ in note_ids)
            conn.execute(f"UPDATE notes SET synced = 1 WHERE id IN ({placeholders})", note_ids)
            conn.commit()


# ==========================================
# 云端账号认证与双向同步（Supabase REST）
# ==========================================
class CloudClient:
    def __init__(self, session_path: Path, config_path: Path):
        self.session_path = session_path
        self.config_path = config_path
        self.config = self._load_json(self.config_path)
        self.session = self._load_json(self.session_path)

    @staticmethod
    def _load_json(path: Path) -> dict:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save_json(self, path: Path, data: dict):
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def get_supabase_url(self) -> str:
        return (self.config.get("supabase_url") or DEFAULT_SUPABASE_URL).strip().rstrip("/")

    def get_supabase_key(self) -> str:
        return (self.config.get("supabase_anon_key") or DEFAULT_SUPABASE_ANON_KEY).strip()

    def save_cloud_config(self, url: str, anon_key: str):
        self.config["supabase_url"] = url.strip().rstrip("/")
        self.config["supabase_anon_key"] = anon_key.strip()
        self._save_json(self.config_path, self.config)

    def is_configured(self) -> bool:
        url = self.get_supabase_url()
        key = self.get_supabase_key()
        return url.startswith("https://") and len(key) > 20

    def is_logged_in(self) -> bool:
        return bool(self.session.get("access_token") and self.session.get("user_id"))

    def get_email(self) -> str:
        return self.session.get("email", "")

    def logout(self):
        self.session = {}
        self._save_json(self.session_path, self.session)

    def _headers(self, use_auth=False):
        headers = {
            "apikey": self.get_supabase_key(),
            "Content-Type": "application/json",
        }
        if use_auth and self.session.get("access_token"):
            headers["Authorization"] = f"Bearer {self.session['access_token']}"
        return headers

    def sign_up(self, email: str, password: str) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "请先填写下方云端服务地址（Supabase URL 与 Anon Key）"
        try:
            resp = requests.post(
                f"{self.get_supabase_url()}/auth/v1/signup",
                headers=self._headers(),
                json={"email": email, "password": password},
                timeout=12
            )
            data = resp.json()
            if resp.status_code not in (200, 201):
                return False, data.get("msg") or data.get("error_description") or "注册失败"
            if data.get("access_token"):
                self._store_auth_response(data)
                return True, "注册并登录成功"
            return True, "注册成功！请检查邮箱验证后再登录（或在 Supabase 后台关闭邮箱验证）"
        except requests.RequestException as e:
            return False, f"网络错误：{e}"

    def sign_in(self, email: str, password: str) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "请先填写下方云端服务地址（Supabase URL 与 Anon Key）"
        try:
            resp = requests.post(
                f"{self.get_supabase_url()}/auth/v1/token?grant_type=password",
                headers=self._headers(),
                json={"email": email, "password": password},
                timeout=12
            )
            data = resp.json()
            if resp.status_code != 200:
                return False, data.get("error_description") or data.get("msg") or "账号或密码错误"
            self._store_auth_response(data)
            return True, "登录成功"
        except requests.RequestException as e:
            return False, f"网络错误：{e}"

    def _store_auth_response(self, data: dict):
        user = data.get("user") or {}
        self.session = {
            "access_token": data.get("access_token"),
            "refresh_token": data.get("refresh_token"),
            "user_id": user.get("id"),
            "email": user.get("email", ""),
        }
        self._save_json(self.session_path, self.session)

    def _refresh_token(self) -> bool:
        refresh_token = self.session.get("refresh_token")
        if not refresh_token or not self.is_configured():
            return False
        try:
            resp = requests.post(
                f"{self.get_supabase_url()}/auth/v1/token?grant_type=refresh_token",
                headers=self._headers(),
                json={"refresh_token": refresh_token},
                timeout=10
            )
            if resp.status_code == 200:
                self._store_auth_response(resp.json())
                return True
        except requests.RequestException:
            pass
        return False

    def sync(self, db: LocalDatabase) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "未配置云端（本地模式）"
        if not self.is_logged_in():
            return False, "未登录（本地模式）"

        try:
            base_url = self.get_supabase_url()
            url = f"{base_url}/rest/v1/notes?user_id=eq.{self.session['user_id']}&select=*"
            resp = requests.get(url, headers=self._headers(use_auth=True), timeout=15)
            if resp.status_code == 401 and self._refresh_token():
                resp = requests.get(url, headers=self._headers(use_auth=True), timeout=15)
            if resp.status_code != 200:
                return False, f"同步拉取失败 ({resp.status_code})"

            remote_notes = {n["id"]: n for n in resp.json()}
            local_notes = {n["id"]: n for n in db.get_all_notes_for_sync()}

            to_push = []
            all_ids = set(remote_notes.keys()) | set(local_notes.keys())
            for nid in all_ids:
                loc = local_notes.get(nid)
                rem = remote_notes.get(nid)

                if loc and not rem:
                    to_push.append(loc)
                elif rem and not loc:
                    db.save_note(
                        note_id=rem["id"],
                        title=rem.get("title", ""),
                        content_html=rem.get("content_html", ""),
                        updated_at=float(rem["updated_at"]),
                        is_deleted=1 if rem.get("is_deleted") else 0,
                        synced=1
                    )
                else:
                    loc_ts = float(loc["updated_at"])
                    rem_ts = float(rem["updated_at"])
                    if rem_ts > loc_ts + 0.01:
                        db.save_note(
                            note_id=rem["id"],
                            title=rem.get("title", ""),
                            content_html=rem.get("content_html", ""),
                            updated_at=rem_ts,
                            is_deleted=1 if rem.get("is_deleted") else 0,
                            synced=1
                        )
                    elif loc_ts > rem_ts + 0.01 or loc["synced"] == 0:
                        to_push.append(loc)

            if to_push:
                payload = [
                    {
                        "id": n["id"],
                        "user_id": self.session["user_id"],
                        "title": n["title"],
                        "content_html": n["content_html"],
                        "updated_at": n["updated_at"],
                        "is_deleted": bool(n["is_deleted"]),
                    }
                    for n in to_push
                ]
                push_headers = self._headers(use_auth=True)
                push_headers["Prefer"] = "resolution=merge-duplicates"
                push_resp = requests.post(
                    f"{base_url}/rest/v1/notes",
                    headers=push_headers,
                    json=payload,
                    timeout=20
                )
                if push_resp.status_code not in (200, 201):
                    return False, f"云端写入失败 ({push_resp.status_code})"
                db.mark_synced([n["id"] for n in to_push])

            return True, f"已同步 {time.strftime('%H:%M:%S')}"
        except requests.RequestException:
            return False, "网络不可用（已本地保存）"


class SyncWorker(QThread):
    finished_sync = Signal(bool, str)

    def __init__(self, cloud: CloudClient, db: LocalDatabase):
        super().__init__()
        self.cloud = cloud
        self.db = db

    def run(self):
        ok, msg = self.cloud.sync(self.db)
        self.finished_sync.emit(ok, msg)


# ==========================================
# 支持粘贴/插入/保存图片的富文本编辑器
# ==========================================
class RichNoteEditor(QTextEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setPlaceholderText("输入便签内容... 支持文字复制粘贴、直接 Ctrl+V 粘贴截图")
        self.setAcceptRichText(True)

    def canInsertFromMimeData(self, source):
        if source.hasImage() or source.hasUrls():
            return True
        return super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):
        if source.hasImage():
            image = QImage(source.imageData())
            if not image.isNull():
                self.insert_qimage(image)
                return
        if source.hasUrls():
            inserted = False
            for url in source.urls():
                if url.isLocalFile():
                    path = url.toLocalFile()
                    if path.lower().endswith((".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif")):
                        img = QImage(path)
                        if not img.isNull():
                            self.insert_qimage(img)
                            inserted = True
            if inserted:
                return
        super().insertFromMimeData(source)

    def insert_qimage(self, image: QImage):
        max_save_width = 900
        if image.width() > max_save_width:
            image = image.scaledToWidth(max_save_width, Qt.TransformationMode.SmoothTransformation)

        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        if image.hasAlphaChannel():
            image.save(buf, "PNG")
            mime = "image/png"
        else:
            image.save(buf, "JPEG", 82)
            mime = "image/jpeg"

        b64 = base64.b64encode(bytes(buf.data())).decode("ascii")
        display_width = min(image.width(), 290)
        html = f'<p><img src="data:{mime};base64,{b64}" width="{display_width}" /></p>'
        self.textCursor().insertHtml(html)


# ==========================================
# 登录 / 注册 / 云端配置弹窗
# ==========================================
class AccountDialog(QDialog):
    def __init__(self, cloud: CloudClient, parent=None):
        super().__init__(parent)
        self.cloud = cloud
        self.setWindowTitle("云端账号与同步配置")
        self.setFixedWidth(350)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        layout.addWidget(QLabel("云端服务配置（Supabase，免费自建）："))
        self.url_input = QLineEdit(self.cloud.get_supabase_url())
        self.url_input.setPlaceholderText("Project URL，例如 https://xxxx.supabase.co")
        self.key_input = QLineEdit(self.cloud.get_supabase_key())
        self.key_input.setPlaceholderText("Anon Public Key")
        self.key_input.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
        layout.addWidget(self.url_input)
        layout.addWidget(self.key_input)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #E2E8F0;")
        layout.addWidget(sep)

        if self.cloud.is_logged_in():
            info = QLabel(f"当前已登录账号：\n{self.cloud.get_email()}")
            info.setStyleSheet("font-weight: bold; color: #1E293B;")
            layout.addWidget(info)

            btn_save_cfg = QPushButton("保存云端配置")
            btn_save_cfg.clicked.connect(self._save_cfg_only)
            layout.addWidget(btn_save_cfg)

            btn_logout = QPushButton("退出登录（保留本地便签）")
            btn_logout.clicked.connect(self._on_logout)
            layout.addWidget(btn_logout)
        else:
            layout.addWidget(QLabel("登录同一账号，换电脑自动同步全部便签："))
            self.email_input = QLineEdit()
            self.email_input.setPlaceholderText("邮箱地址")
            self.pwd_input = QLineEdit()
            self.pwd_input.setPlaceholderText("密码（至少 6 位）")
            self.pwd_input.setEchoMode(QLineEdit.EchoMode.Password)

            layout.addWidget(self.email_input)
            layout.addWidget(self.pwd_input)

            btn_row = QHBoxLayout()
            btn_login = QPushButton("登录")
            btn_login.clicked.connect(self._on_login)
            btn_reg = QPushButton("注册新账号")
            btn_reg.clicked.connect(self._on_register)
            btn_row.addWidget(btn_login)
            btn_row.addWidget(btn_reg)
            layout.addLayout(btn_row)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #64748B; font-size: 12px;")
        layout.addWidget(self.status_label)

    def _apply_cfg(self):
        self.cloud.save_cloud_config(self.url_input.text(), self.key_input.text())

    def _save_cfg_only(self):
        self._apply_cfg()
        self.status_label.setText("云端配置已保存")

    def _on_login(self):
        self._apply_cfg()
        email = self.email_input.text().strip()
        pwd = self.pwd_input.text().strip()
        if not email or len(pwd) < 6:
            self.status_label.setText("请输入有效邮箱及至少 6 位密码")
            return
        ok, msg = self.cloud.sign_in(email, pwd)
        self.status_label.setText(msg)
        if ok:
            self.accept()

    def _on_register(self):
        self._apply_cfg()
        email = self.email_input.text().strip()
        pwd = self.pwd_input.text().strip()
        if not email or len(pwd) < 6:
            self.status_label.setText("请输入有效邮箱及至少 6 位密码")
            return
        ok, msg = self.cloud.sign_up(email, pwd)
        self.status_label.setText(msg)
        if ok and self.cloud.is_logged_in():
            self.accept()

    def _on_logout(self):
        self.cloud.logout()
        self.accept()


# ==========================================
# 主悬浮贴边窗口
# ==========================================
class EdgeNoteWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.data_dir = get_app_data_dir()
        self.db = LocalDatabase(self.data_dir / "notes.db")
        self.cloud = CloudClient(self.data_dir / "session.json", self.data_dir / "config.json")

        self.current_note_id = None
        self._loading_note = False
        self._is_expanded = False
        self._is_pinned = False
        self._dialog_open = False
        self._sync_worker = None

        self._init_window()
        self._build_ui()
        self._init_tray()
        self._init_timers()

        # 仅在首次全新安装（数据库完全为空）时创建一条欢迎便签
        if self.db.count_all_notes() == 0:
            welcome_id = str(uuid.uuid4())
            self.db.save_note(
                welcome_id,
                "欢迎使用 EdgeNote",
                "<p>鼠标移到屏幕右侧边缘展开，移开自动收起。</p>"
            )

        self.refresh_note_list(select_first=True)
        self.position_to_edge(collapsed=True, animate=False)

        if self.cloud.is_logged_in():
            QTimer.singleShot(1200, self.trigger_sync)

    def _init_window(self):
        self.setWindowTitle(APP_NAME)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setFixedSize(EXPANDED_WIDTH, WINDOW_HEIGHT)

        self.anim = QPropertyAnimation(self, b"pos")
        self.anim.setDuration(180)
        self.anim.setEasingCurve(QEasingCurve.Type.OutCubic)

    def _build_ui(self):
        self.setStyleSheet("""
            QWidget {
                background-color: #FFFFFF;
                color: #1E293B;
                font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
                font-size: 13px;
            }
            QFrame#ContentBox {
                border-top: 1px solid #CBD5E1;
                border-bottom: 1px solid #CBD5E1;
                border-right: 1px solid #CBD5E1;
                background-color: #FFFFFF;
            }
            QPushButton {
                background-color: #F1F5F9;
                border: 1px solid #E2E8F0;
                border-radius: 5px;
                padding: 4px 8px;
                color: #334155;
            }
            QPushButton:hover {
                background-color: #E2E8F0;
            }
            QPushButton#PrimaryBtn {
                background-color: #3B82F6;
                color: #FFFFFF;
                border: none;
            }
            QPushButton#PrimaryBtn:hover {
                background-color: #2563EB;
            }
            QPushButton#DangerBtn:hover {
                background-color: #FEE2E2;
                color: #DC2626;
                border-color: #FCA5A5;
            }
            QListWidget {
                border: 1px solid #E2E8F0;
                border-radius: 6px;
                background-color: #F8FAFC;
                outline: none;
            }
            QListWidget::item {
                padding: 7px 8px;
                border-bottom: 1px solid #EEF2F6;
            }
            QListWidget::item:selected {
                background-color: #DBEAFE;
                color: #1E40AF;
                font-weight: bold;
            }
            QTextEdit {
                border: 1px solid #E2E8F0;
                border-radius: 6px;
                padding: 6px;
                background-color: #FFFFFF;
            }
        """)

        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self.edge_handle = QFrame()
        self.edge_handle.setFixedWidth(COLLAPSED_VISIBLE_WIDTH)
        self.edge_handle.setStyleSheet("""
            QFrame {
                background-color: #3B82F6;
                border-top-left-radius: 6px;
                border-bottom-left-radius: 6px;
            }
        """)
        root_layout.addWidget(self.edge_handle)

        content_box = QFrame()
        content_box.setObjectName("ContentBox")
        main_layout = QVBoxLayout(content_box)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(8)

        top_bar = QHBoxLayout()
        title_lbl = QLabel("EdgeNote 便签")
        title_lbl.setStyleSheet("font-size: 14px; font-weight: bold; color: #0F172A;")
        top_bar.addWidget(title_lbl)
        top_bar.addStretch()

        self.btn_pin = QPushButton("固定")
        self.btn_pin.setCheckable(True)
        self.btn_pin.setToolTip("固定展开不自动收缩")
        self.btn_pin.toggled.connect(self._toggle_pin)
        top_bar.addWidget(self.btn_pin)

        self.btn_account = QPushButton("账号")
        self.btn_account.clicked.connect(self._open_account_dialog)
        top_bar.addWidget(self.btn_account)

        self.btn_sync = QPushButton("同步")
        self.btn_sync.clicked.connect(self.trigger_sync)
        top_bar.addWidget(self.btn_sync)
        main_layout.addLayout(top_bar)

        action_bar = QHBoxLayout()
        self.btn_new = QPushButton("+ 新建便签")
        self.btn_new.setObjectName("PrimaryBtn")
        self.btn_new.clicked.connect(self.create_new_note)
        action_bar.addWidget(self.btn_new)

        self.btn_img = QPushButton("插入图片")
        self.btn_img.clicked.connect(self.insert_image_from_file)
        action_bar.addWidget(self.btn_img)

        self.btn_delete = QPushButton("删除")
        self.btn_delete.setObjectName("DangerBtn")
        self.btn_delete.clicked.connect(self.delete_current_note)
        action_bar.addWidget(self.btn_delete)
        main_layout.addLayout(action_bar)

        splitter = QSplitter(Qt.Orientation.Vertical)
        self.note_list = QListWidget()
        self.note_list.currentItemChanged.connect(self._on_note_selected)
        self.note_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.note_list.customContextMenuRequested.connect(self._show_note_list_menu)
        splitter.addWidget(self.note_list)

        self.editor = RichNoteEditor()
        self.editor.textChanged.connect(self._on_editor_changed)
        splitter.addWidget(self.editor)

        splitter.setSizes([170, 340])
        main_layout.addWidget(splitter, 1)

        bottom_bar = QHBoxLayout()
        self.chk_autostart = QCheckBox("开机自启")
        self.chk_autostart.setChecked(AutoStartManager.is_enabled())
        self.chk_autostart.toggled.connect(self._on_autostart_toggled)
        bottom_bar.addWidget(self.chk_autostart)

        bottom_bar.addStretch()
        self.status_lbl = QLabel("离线本地保存")
        self.status_lbl.setStyleSheet("color: #64748B; font-size: 11px;")
        bottom_bar.addWidget(self.status_lbl)
        main_layout.addLayout(bottom_bar)

        root_layout.addWidget(content_box, 1)
        self._update_account_btn_text()

    def _create_tray_icon(self) -> QIcon:
        pm = QPixmap(32, 32)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(QColor("#3B82F6"))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(2, 2, 28, 28, 7, 7)
        p.setPen(QColor("#FFFFFF"))
        p.setFont(QFont("Segoe UI", 14, QFont.Weight.Bold))
        p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "N")
        p.end()
        return QIcon(pm)

    def _init_tray(self):
        self.tray = QSystemTrayIcon(self._create_tray_icon(), self)
        menu = QMenu()
        act_show = QAction("展开便签", self)
        act_show.triggered.connect(lambda: self.position_to_edge(collapsed=False, animate=True))
        act_sync = QAction("立即同步", self)
        act_sync.triggered.connect(self.trigger_sync)
        act_quit = QAction("退出程序", self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_show)
        menu.addAction(act_sync)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self.tray.setToolTip("EdgeNote 桌面悬浮便签")
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _init_timers(self):
        self.collapse_timer = QTimer(self)
        self.collapse_timer.setSingleShot(True)
        self.collapse_timer.timeout.connect(self._check_and_collapse)

        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.timeout.connect(self.save_current_note)

        self.auto_sync_timer = QTimer(self)
        self.auto_sync_timer.timeout.connect(self._auto_sync_tick)
        self.auto_sync_timer.start(180_000)

    def _screen_right_and_y(self):
        geo = QApplication.primaryScreen().availableGeometry()
        right_edge = geo.x() + geo.width()
        center_y = geo.y() + max(20, (geo.height() - WINDOW_HEIGHT) // 2)
        return right_edge, center_y

    def position_to_edge(self, collapsed: bool, animate: bool = True):
        right_edge, y = self._screen_right_and_y()
        target_x = (
            right_edge - COLLAPSED_VISIBLE_WIDTH
            if collapsed
            else right_edge - EXPANDED_WIDTH
        )
        self._is_expanded = not collapsed

        if animate:
            self.anim.stop()
            self.anim.setStartValue(self.pos())
            self.anim.setEndValue(QPoint(target_x, y))
            self.anim.start()
        else:
            self.move(target_x, y)

    def enterEvent(self, event):
        self.collapse_timer.stop()
        if not self._is_expanded:
            self.position_to_edge(collapsed=False, animate=True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        if not self._is_pinned and not self._dialog_open:
            self.collapse_timer.start(350)
        super().leaveEvent(event)

    def _check_and_collapse(self):
        if self._is_pinned or self._dialog_open:
            return
        if self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            return
        self.save_current_note()
        self.position_to_edge(collapsed=True, animate=True)

    def _toggle_pin(self, checked: bool):
        self._is_pinned = checked
        self.btn_pin.setText("已固定" if checked else "固定")

    def _set_empty_editor_state(self):
        self._loading_note = True
        self.current_note_id = None
        self.editor.clear()
        self.editor.setEnabled(False)
        self.editor.setPlaceholderText("暂无便签，请点击上方「+ 新建便签」开始记录")
        self.btn_img.setEnabled(False)
        self.btn_delete.setEnabled(False)
        self._loading_note = False

    def refresh_note_list(self, select_id: str = None, select_first: bool = False):
        notes = self.db.list_active_notes()
        self.note_list.blockSignals(True)
        self.note_list.clear()

        if not notes:
            self.note_list.blockSignals(False)
            self._set_empty_editor_state()
            return

        target_row = 0
        for idx, n in enumerate(notes):
            title = (n["title"] or "无标题便签").strip()
            ts_str = time.strftime("%m-%d %H:%M", time.localtime(n["updated_at"]))
            item = QListWidgetItem(f"{title}\n{ts_str}")
            item.setData(Qt.ItemDataRole.UserRole, n["id"])
            self.note_list.addItem(item)
            if select_id and n["id"] == select_id:
                target_row = idx

        self.note_list.blockSignals(False)
        if select_id or select_first:
            self.note_list.setCurrentRow(target_row)
            self._load_note_into_editor(self.note_list.currentItem())

    def _on_note_selected(self, current: QListWidgetItem, previous: QListWidgetItem):
        if previous is not None and self.current_note_id:
            self.save_current_note()
        self._load_note_into_editor(current)

    def _load_note_into_editor(self, item: QListWidgetItem):
        if not item:
            self._set_empty_editor_state()
            return
        note_id = item.data(Qt.ItemDataRole.UserRole)
        note = self.db.get_note(note_id)
        if not note:
            self._set_empty_editor_state()
            return
        self._loading_note = True
        self.current_note_id = note_id
        self.editor.setEnabled(True)
        self.editor.setPlaceholderText("输入便签内容... 支持文字复制粘贴、直接 Ctrl+V 粘贴截图")
        self.btn_img.setEnabled(True)
        self.btn_delete.setEnabled(True)
        self.editor.setHtml(note["content_html"] or "")
        self._loading_note = False

    def _on_editor_changed(self):
        if self._loading_note or not self.current_note_id:
            return
        self.save_timer.start(700)

    def _extract_title(self) -> str:
        plain = self.editor.toPlainText().strip()
        for line in plain.splitlines():
            line = line.strip()
            if line:
                return line[:22]
        if "<img" in self.editor.toHtml():
            return "[图片便签]"
        return "空白便签"

    def save_current_note(self):
        self.save_timer.stop()
        if not self.current_note_id or self._loading_note:
            return
        title = self._extract_title()
        html = self.editor.toHtml()
        now = time.time()
        self.db.save_note(self.current_note_id, title, html, updated_at=now, is_deleted=0, synced=0)

        item = self.note_list.currentItem()
        if item and item.data(Qt.ItemDataRole.UserRole) == self.current_note_id:
            ts_str = time.strftime("%m-%d %H:%M", time.localtime(now))
            item.setText(f"{title}\n{ts_str}")

        self.status_lbl.setText("已保存到本地")

    def create_new_note(self):
        self.save_current_note()
        new_id = str(uuid.uuid4())
        self.db.save_note(new_id, "新建便签", "", updated_at=time.time(), is_deleted=0, synced=0)
        self.refresh_note_list(select_id=new_id)
        self.editor.setFocus()

    def _show_note_list_menu(self, pos: QPoint):
        item = self.note_list.itemAt(pos)
        if not item:
            return
        self.note_list.setCurrentItem(item)
        self._dialog_open = True
        self.collapse_timer.stop()
        menu = QMenu(self)
        act_del = menu.addAction("删除此便签")
        chosen = menu.exec(self.note_list.mapToGlobal(pos))
        self._dialog_open = False
        if chosen == act_del:
            self.delete_current_note()

    def delete_current_note(self):
        target_id = self.current_note_id
        if not target_id:
            item = self.note_list.currentItem()
            if item:
                target_id = item.data(Qt.ItemDataRole.UserRole)
        if not target_id:
            self.status_lbl.setText("没有可删除的便签")
            return

        self.save_timer.stop()
        self.collapse_timer.stop()
        self._dialog_open = True

        msg = QMessageBox(self)
        msg.setWindowTitle("确认删除")
        msg.setText("确定要删除当前选中的便签吗？")
        msg.setIcon(QMessageBox.Icon.Question)
        msg.setWindowFlags(msg.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        btn_yes = msg.addButton("确认删除", QMessageBox.ButtonRole.AcceptRole)
        msg.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        msg.exec()

        self._dialog_open = False

        if msg.clickedButton() == btn_yes:
            self.db.soft_delete_note(target_id)
            self.current_note_id = None
            self.refresh_note_list(select_first=True)
            self.status_lbl.setText("已删除便签")
            if self.cloud.is_logged_in():
                self.trigger_sync()

    def insert_image_from_file(self):
        if not self.current_note_id:
            self.create_new_note()
        self.collapse_timer.stop()
        self._dialog_open = True
        file_path, _ = QFileDialog.getOpenFileName(
            self, "选择图片", "",
            "图片文件 (*.png *.jpg *.jpeg *.bmp *.webp *.gif)"
        )
        self._dialog_open = False
        if file_path:
            img = QImage(file_path)
            if not img.isNull():
                self.editor.insert_qimage(img)
                self.save_current_note()

    def _update_account_btn_text(self):
        if self.cloud.is_logged_in():
            email = self.cloud.get_email()
            self.btn_account.setText("已登录")
            self.btn_account.setToolTip(f"当前账号：{email}")
        else:
            self.btn_account.setText("登录")
            self.btn_account.setToolTip("登录账号以开启跨设备云端同步")

    def _open_account_dialog(self):
        self.save_current_note()
        self.collapse_timer.stop()
        self._dialog_open = True
        dlg = AccountDialog(self.cloud, self)
        accepted = dlg.exec() == QDialog.DialogCode.Accepted
        self._dialog_open = False
        self._update_account_btn_text()
        if accepted and self.cloud.is_logged_in():
            self.trigger_sync()

    def trigger_sync(self):
        self.save_current_note()
        if self._sync_worker and self._sync_worker.isRunning():
            return
        if not self.cloud.is_logged_in():
            self.status_lbl.setText("未登录（仅本地存储）")
            return
        self.status_lbl.setText("正在同步...")
        self.btn_sync.setEnabled(False)
        self._sync_worker = SyncWorker(self.cloud, self.db)
        self._sync_worker.finished_sync.connect(self._on_sync_finished)
        self._sync_worker.start()

    def _on_sync_finished(self, ok: bool, msg: str):
        self.btn_sync.setEnabled(True)
        self.status_lbl.setText(msg)
        if ok:
            self.refresh_note_list(select_id=self.current_note_id, select_first=(self.current_note_id is None))

    def _auto_sync_tick(self):
        if self.cloud.is_logged_in():
            self.trigger_sync()

    def _on_autostart_toggled(self, checked: bool):
        ok = AutoStartManager.set_enabled(checked)
        if not ok and sys.platform == "win32":
            self.status_lbl.setText("开机自启设置失败")

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.position_to_edge(collapsed=self._is_expanded, animate=True)

    def _quit_app(self):
        self.save_current_note()
        self.tray.hide()
        QApplication.quit()


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    win = EdgeNoteWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
