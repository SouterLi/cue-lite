"""Background worker: Douban sync, PanSou search and Quark transfer polling."""

from __future__ import annotations

import hashlib
import logging
import threading
import time

from . import db
from .douban import DoubanRateLimitError, DoubanSource
from .netutil import clean_folder_title, safe_folder
from .pansou import PansouClient
from .quark import QuarkAuthError, QuarkCapacityError, QuarkDirect, QuarkNotFoundError, with_passcode
from .release import choose_candidate, name_matches_title

logger = logging.getLogger("cue_lite.worker")

DOUBAN_SYNC_INTERVAL = 10 * 60  # 10 minutes
POLL_INTERVAL = 10  # seconds between Quark transfer polls
NO_RESOURCE_RETRY = 6 * 3600
SEARCH_ERROR_RETRY = 30 * 60
VERIFY_MAX_TRIES = 20
MISSING_TASK_GRACE = 180  # seconds to wait for a task id right after entering 'transferring'
TRANSFER_TIMEOUT = 6 * 3600  # give up on a transfer stuck in 'downloading' after this long
AUTO_CHECK_RETRY = 60  # seconds between retries when the automatic Quark check fails


class Worker:
    def __init__(
        self,
        store: db.Store,
        douban_factory=None,
        pansou_factory=None,
        quark_factory=None,
        douban_interval: float = DOUBAN_SYNC_INTERVAL,
        poll_interval: float = POLL_INTERVAL,
    ):
        self.store = store
        self._douban_factory = douban_factory or (lambda: DoubanSource())
        self._pansou_factory = pansou_factory or (
            lambda: PansouClient(store.pansou_url(), store.get_setting("pansou_token"))
        )
        self._quark_factory = quark_factory or (lambda: QuarkDirect({"cookie": store.get_setting("quark_cookie")}))
        self.douban_interval = douban_interval
        self.poll_interval = poll_interval
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sync_lock = threading.Lock()
        self._last_douban_attempt = 0.0
        self._last_poll = 0.0
        self._last_auto_check = 0.0
        self._verify_retries: dict[int, int] = {}
        self.douban_syncing = False

    # ---------- lifecycle ----------

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="cue-lite-worker", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    def wake(self):
        self._wake.set()

    def _run(self):
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:
                logger.exception("worker step failed")
            self._wake.wait(5)
            self._wake.clear()

    def step(self, now: float | None = None):
        """One worker iteration (also used directly by tests)."""
        now = time.time() if now is None else now
        if self._douban_due(now):
            self._last_douban_attempt = now
            try:
                self.sync_douban(now=now)
            except Exception as exc:
                logger.info("auto Douban sync failed: %s", exc)
        self.process_queue(now)
        self.auto_check_quark(now)
        if now - self._last_poll >= self.poll_interval:
            self._last_poll = now
            self.poll_transfers(now)

    # ---------- Douban ----------

    def _douban_due(self, now: float) -> bool:
        if not self.store.get_setting("douban_user_id"):
            return False
        try:
            backoff_until = float(self.store.get_setting("douban_backoff_until", "0") or 0)
        except ValueError:
            backoff_until = 0
        if now < backoff_until:
            return False
        return now - self._last_douban_attempt >= self.douban_interval

    def sync_douban(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        uid = self.store.get_setting("douban_user_id")
        if not uid:
            raise ValueError("请先在设置里填写豆瓣主页链接或豆瓣 ID")
        with self._sync_lock:
            self.douban_syncing = True
            source = None
            try:
                source = self._douban_factory()
                items = source.fetch_wish(uid)
                count = self.store.upsert_douban(items)
                if source.nickname:
                    self.store.set_setting("douban_nickname", source.nickname)
                self.store.set_setting("douban_last_sync", str(now))
                self.store.set_setting("douban_last_message", f"已同步 {count} 部想看")
                self.store.delete_setting("douban_backoff_until")
                return {"ok": True, "count": count, "nickname": source.nickname}
            except DoubanRateLimitError as exc:
                self.store.set_setting("douban_last_message", str(exc))
                self.store.set_setting("douban_backoff_until", str(now + 30 * 60))
                raise
            except Exception as exc:
                self.store.set_setting("douban_last_message", f"同步失败：{exc}")
                raise
            finally:
                self.douban_syncing = False
                if source is not None:
                    source.close()

    # ---------- search + transfer ----------

    def _quark(self) -> QuarkDirect | None:
        if not self.store.get_setting("quark_cookie"):
            return None
        return self._quark_factory()

    def process_queue(self, now: float | None = None):
        now = time.time() if now is None else now
        for _ in range(20):
            movie = self.store.claim_queued(now)
            if not movie:
                break
            self._process_movie(movie, now)

    def _process_movie(self, movie: dict, now: float):
        quark = None
        try:
            try:
                quark = self._quark()
            except ValueError as exc:
                self.store.update_movie(
                    movie["id"], state=db.QUEUED, message=str(exc), next_search_at=now + 30
                )
                return
            if quark is None:
                self.store.update_movie(
                    movie["id"],
                    state=db.QUEUED,
                    message="尚未绑定夸克网盘，绑定后自动开始搜索",
                    next_search_at=now + 30,
                )
                return
            root = self.store.root_dir()
            found = self._find_in_quark(quark, root, movie)
            if found:
                self.store.update_movie(
                    movie["id"],
                    state=db.EXISTS,
                    message=f"夸克网盘已有：{found['path']}",
                    quark_path=found["path"],
                    quark_checked_at=now,
                    last_search=now,
                )
                return
            pansou = self._pansou_factory()
            try:
                candidates = pansou.search(movie["title"])
            finally:
                if hasattr(pansou, "close"):
                    pansou.close()
            candidate = choose_candidate(movie["title"], movie["year"], candidates)
            if not candidate:
                self.store.update_movie(
                    movie["id"],
                    state=db.NO_RESOURCE,
                    message="未找到合适的夸克资源，6 小时后自动重试",
                    next_search_at=now + NO_RESOURCE_RETRY,
                    last_search=now,
                )
                return
            share_url = candidate["share_url"]
            folder = f"{root.rstrip('/')}/{safe_folder(clean_folder_title(movie['title']))} [{_short_hash(share_url)}]"
            self.store.update_movie(
                movie["id"],
                state=db.TRANSFERRING,
                message=f"正在转存：{candidate['name']}",
                share_url=share_url,
                resource_name=candidate["name"],
                resource_size=int(candidate.get("size") or 0),
                resource_resolution=int(candidate.get("resolution") or 0),
                folder=folder,
                transfer_at=now,
                last_search=now,
            )
            try:
                remote_id = quark.submit(share_url, folder)
            except Exception as exc:
                msg = str(exc) if isinstance(exc, ValueError) else "提交夸克转存失败，请重试"
                self.store.update_movie(movie["id"], state=db.FAILED, message=msg)
                return
            self.store.update_movie(
                movie["id"], quark_task_id=remote_id, message="已提交夸克转存，等待完成"
            )
        except (QuarkCapacityError, QuarkAuthError) as exc:
            self.store.update_movie(movie["id"], state=db.FAILED, message=str(exc))
        except ValueError as exc:
            # PanSou 暂时不可用等：稍后自动重试
            self.store.update_movie(
                movie["id"],
                state=db.QUEUED,
                message=f"{exc}（稍后自动重试）",
                next_search_at=now + SEARCH_ERROR_RETRY,
            )
        finally:
            if quark is not None:
                quark.close()

    @staticmethod
    def _match_existing(
        quark: QuarkDirect, items: list[dict], movie: dict, folder_cache: dict | None = None
    ) -> dict | None:
        """First listed item matching the title that actually holds video files (empty folders don't count)."""
        for item in items:
            if not name_matches_title(item["name"], movie["title"], movie["year"]):
                continue
            if not item.get("is_dir"):
                return item
            path = item["path"]
            if folder_cache is not None and path in folder_cache:
                files = folder_cache[path]
            else:
                try:
                    files = quark.media_files(path)
                except QuarkAuthError:
                    raise
                except ValueError:
                    files = []
                if folder_cache is not None:
                    folder_cache[path] = files
            if files:
                return item
        return None

    def _find_in_quark(self, quark: QuarkDirect, root: str, movie: dict) -> dict | None:
        try:
            items = quark.ls(root)
        except QuarkAuthError:
            raise
        except QuarkNotFoundError:
            return None  # 存放目录还不存在
        return self._match_existing(quark, items, movie)

    # ---------- automatic Quark existence check ----------

    def auto_check_quark(self, now: float | None = None):
        """List the Quark root folder once and mark unchecked movies that already exist there."""
        now = time.time() if now is None else now
        pending = self.store.unchecked_for_quark()
        if not pending:
            return
        if self._last_auto_check and now - self._last_auto_check < AUTO_CHECK_RETRY:
            return
        self._last_auto_check = now
        quark = None
        try:
            quark = self._quark()
        except ValueError:
            return
        if quark is None:
            return
        try:
            try:
                items = quark.ls(self.store.root_dir())
            except QuarkNotFoundError:
                items = []
            folder_cache: dict = {}
            for movie in pending:
                found = self._match_existing(quark, items, movie, folder_cache)
                if found:
                    self.store.update_movie_if_state(
                        movie["id"],
                        (db.IDLE, db.NO_RESOURCE, db.FAILED, db.EXISTS),
                        state=db.EXISTS,
                        message=f"夸克网盘已有：{found['path']}",
                        quark_path=found["path"],
                        next_search_at=0,
                        quark_checked_at=now,
                    )
                else:
                    self.store.update_movie_if_state(
                        movie["id"], (db.IDLE, db.NO_RESOURCE, db.FAILED), quark_checked_at=now
                    )
        except (QuarkAuthError, QuarkCapacityError):
            logger.info("auto Quark check skipped: auth or capacity error")
        except ValueError as exc:
            logger.info("auto Quark check failed, will retry later: %s", exc)
        finally:
            quark.close()

    def poll_transfers(self, now: float | None = None):
        now = time.time() if now is None else now
        movies = self.store.transferring()
        manual = self.store.transferring_manual()
        if not movies and not manual:
            return
        quark = None
        try:
            quark = self._quark()
        except ValueError:
            quark = None
        if quark is None:
            return
        try:
            for movie in movies:
                self._poll_one(quark, movie, now)
            for task in manual:
                self._poll_manual(quark, task, now)
        finally:
            quark.close()

    def _poll_one(self, quark: QuarkDirect, movie: dict, now: float | None = None):
        now = time.time() if now is None else now
        started = float(movie.get("transfer_at") or 0) or float(movie.get("updated") or 0)
        try:
            if not movie["quark_task_id"]:
                if now - started >= MISSING_TASK_GRACE:
                    self._verify_retries.pop(movie["id"], None)
                    self.store.update_movie(movie["id"], state=db.FAILED, message="夸克转存任务未成功创建，可重试")
                return
            status = quark.status_task({"remote_id": movie["quark_task_id"], "folder": movie["folder"]})
            if status["status"] == "finished":
                try:
                    files = quark.media_files(movie["folder"])
                except ValueError:
                    files = []
                if files:
                    self._verify_retries.pop(movie["id"], None)
                    self.store.update_movie(
                        movie["id"], state=db.COMPLETED, message=f"已入库：{len(files)} 个视频文件"
                    )
                    return
                tries = self._verify_retries.get(movie["id"], 0) + 1
                if tries >= VERIFY_MAX_TRIES:
                    self._verify_retries.pop(movie["id"], None)
                    self.store.update_movie(
                        movie["id"], state=db.FAILED, message="夸克转存完成但目标目录未检出视频文件"
                    )
                else:
                    self._verify_retries[movie["id"]] = tries
                    self.store.update_movie(movie["id"], message="夸克转存完成，正在验证文件")
            elif status["status"] == "downloading":
                self._verify_retries.pop(movie["id"], None)
                if now - started > TRANSFER_TIMEOUT:
                    self.store.update_movie(movie["id"], state=db.FAILED, message="夸克转存超时，可重试")
                else:
                    self.store.update_movie(movie["id"], message="夸克正在转存")
            elif status["status"] == "error":
                self._verify_retries.pop(movie["id"], None)
                self.store.update_movie(movie["id"], state=db.FAILED, message="夸克转存失败，可重试")
            elif now - started > TRANSFER_TIMEOUT:
                self.store.update_movie(movie["id"], state=db.FAILED, message="夸克转存超时，可重试")
        except (QuarkCapacityError, QuarkAuthError) as exc:
            self._verify_retries.pop(movie["id"], None)
            self.store.update_movie(movie["id"], state=db.FAILED, message=str(exc))
        except Exception:
            logger.info("temporary failure polling transfer for movie %s", movie["id"])

    # ---------- manual search & transfer ----------

    def search_resources(self, query: str) -> list[dict]:
        """Search PanSou for Quark resources, 4K / larger files first."""
        pansou = self._pansou_factory()
        try:
            results = pansou.search(query)
        finally:
            if hasattr(pansou, "close"):
                pansou.close()
        return sorted(
            results,
            key=lambda r: (int(r.get("resolution") or 0), int(r.get("size") or 0)),
            reverse=True,
        )

    def transfer_manual(self, share_url: str, name: str = "", title: str = "", passcode: str = "") -> dict:
        """Submit the chosen resource straight to Quark and track it like a normal transfer."""
        share_url = str(share_url or "").strip()
        if not share_url:
            raise ValueError("缺少夸克分享链接")
        passcode = str(passcode or "").strip()
        if passcode:
            share_url = with_passcode(share_url, passcode)
        quark = self._quark()
        if quark is None:
            raise ValueError("请先在设置里绑定夸克网盘")
        try:
            existing = self.store.manual_task_by_share(share_url)
            if existing:
                return existing
            display_title = (title or name or "未命名资源").strip()
            root = self.store.root_dir()
            folder = (
                f"{root.rstrip('/')}/{safe_folder(clean_folder_title(display_title))} [{_short_hash(share_url)}]"
            )
            now = time.time()
            task = self.store.create_manual_task(
                title=display_title, name=name or display_title, share_url=share_url, folder=folder, now=now
            )
            try:
                remote_id = quark.submit(share_url, folder)
            except Exception as exc:
                msg = str(exc) if isinstance(exc, ValueError) else "提交夸克转存失败，请重试"
                self.store.update_manual_task(task["id"], state=db.FAILED, message=msg)
                raise ValueError(msg) from None
            return self.store.update_manual_task(
                task["id"], quark_task_id=remote_id, message="已提交夸克转存，等待完成"
            )
        finally:
            quark.close()

    def _poll_manual(self, quark: QuarkDirect, task: dict, now: float):
        started = float(task.get("transfer_at") or 0) or float(task.get("updated") or 0)
        key = ("manual", task["id"])
        try:
            if not task["quark_task_id"]:
                if now - started >= MISSING_TASK_GRACE:
                    self._verify_retries.pop(key, None)
                    self.store.update_manual_task(
                        task["id"], state=db.FAILED, message="夸克转存任务未成功创建，可重试"
                    )
                return
            status = quark.status_task({"remote_id": task["quark_task_id"], "folder": task["folder"]})
            if status["status"] == "finished":
                try:
                    files = quark.media_files(task["folder"])
                except ValueError:
                    files = []
                if files:
                    self._verify_retries.pop(key, None)
                    self.store.update_manual_task(
                        task["id"], state=db.COMPLETED, message=f"已入库：{len(files)} 个视频文件"
                    )
                    return
                tries = self._verify_retries.get(key, 0) + 1
                if tries >= VERIFY_MAX_TRIES:
                    self._verify_retries.pop(key, None)
                    self.store.update_manual_task(
                        task["id"], state=db.FAILED, message="夸克转存完成但目标目录未检出视频文件"
                    )
                else:
                    self._verify_retries[key] = tries
                    self.store.update_manual_task(task["id"], message="夸克转存完成，正在验证文件")
            elif status["status"] == "downloading":
                self._verify_retries.pop(key, None)
                if now - started > TRANSFER_TIMEOUT:
                    self.store.update_manual_task(task["id"], state=db.FAILED, message="夸克转存超时，可重试")
                else:
                    self.store.update_manual_task(task["id"], message="夸克正在转存")
            elif status["status"] == "error":
                self._verify_retries.pop(key, None)
                self.store.update_manual_task(task["id"], state=db.FAILED, message="夸克转存失败，可重试")
            elif now - started > TRANSFER_TIMEOUT:
                self.store.update_manual_task(task["id"], state=db.FAILED, message="夸克转存超时，可重试")
        except (QuarkCapacityError, QuarkAuthError) as exc:
            self._verify_retries.pop(key, None)
            self.store.update_manual_task(task["id"], state=db.FAILED, message=str(exc))
        except Exception:
            logger.info("temporary failure polling manual transfer %s", task["id"])

    # ---------- manual actions ----------

    def check_quark(self, movie_id: int) -> dict:
        movie = self.store.movie(movie_id)
        if not movie:
            raise ValueError("影片不存在")
        quark = self._quark()
        if quark is None:
            raise ValueError("请先在设置里绑定夸克网盘")
        try:
            root = self.store.root_dir()
            try:
                items = quark.ls(root)
            except QuarkAuthError:
                raise
            except QuarkNotFoundError:
                items = []
            found = self._match_existing(quark, items, movie)
        finally:
            quark.close()
        if found:
            now = time.time()
            updated = self.store.update_movie_if_state(
                movie_id,
                (db.IDLE, db.QUEUED, db.NO_RESOURCE, db.FAILED, db.EXISTS),
                state=db.EXISTS,
                message=f"夸克网盘已有：{found['path']}",
                quark_path=found["path"],
                quark_checked_at=now,
                next_search_at=0,
            )
            if updated is None:
                # 影片正在转存/已完成/搜索中：只记录路径，不覆盖状态
                self.store.update_movie(movie_id, quark_path=found["path"])
            return {"found": True, "path": found["path"]}
        self.store.clear_exists(movie_id, "夸克网盘中未找到该资源")
        self.store.update_movie_if_state(
            movie_id, (db.IDLE, db.QUEUED, db.NO_RESOURCE, db.FAILED), quark_checked_at=time.time()
        )
        return {"found": False, "path": ""}


def _short_hash(value: str) -> str:
    return hashlib.sha1(("cue-lite\n" + value).encode()).hexdigest()[:8]
