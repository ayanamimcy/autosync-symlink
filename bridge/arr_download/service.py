"""115 offline downloads presented to Radarr/Sonarr as a qBittorrent client.

115 offline comes first. With `bt` enabled, a torrent 115 has not finished
within bt.after_seconds (it was not instant) also goes to the real qBittorrent,
which moves the finished files onto the CD2 mount; whichever finishes first is
used and the other is dropped. Every state comes from the CD2 offline task list,
from qB, and from the files that actually landed in the job folder.
"""
import json
import os
import posixpath
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from bridge.arr_import.cloud import OperationRejected
from .clients import Arr, OfflineCloud, Qbittorrent, UpstreamError
from .metadata import magnet, magnet_parts, metainfo, offline_magnet

ACTIVE = ("queued", "downloading", "verifying", "warming")
# qB states in which a finished torrent's files are not yet (or no longer) in place.
BUSY = ("moving", "checkingUP", "checkingDL", "checkingResumeData", "metaDL", "forcedMetaDL", "allocating", "missingFiles", "error")
MB = 1024 * 1024
# Fields changed by Arr requests. The worker never overwrites them with a stale copy.
CLIENT_FIELDS = ("removed", "category", "tags")
SUBMIT_GRACE = 600
LARGE = 1024 * 1024
VIDEOS = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm", ".rmvb"}


def warm_file(path, size, head, tail):
    """Read the parts Arr's ffprobe reads, through the same CD2 mount Arr uses."""
    # Listing the folder first makes CD2 refresh the entry before the path lookup.
    os.listdir(os.path.dirname(path))
    actual = os.stat(path).st_size
    if actual != size:
        raise ValueError(f"挂载上的文件大小是 {actual}，应为 {size}")
    with open(path, "rb", buffering=0) as f:
        for offset, length in ((0, min(head, size)), (max(size - tail, 0), min(tail, size))):
            f.seek(offset)
            remaining = length
            while remaining:
                chunk = f.read(min(remaining, 4 * LARGE))
                if not chunk:
                    raise ValueError(f"挂载读取在偏移 {offset + length - remaining} 处提前结束")
                if offset == 0 and remaining == length and not any(chunk[:4096]):
                    raise ValueError("挂载读到的文件头全是 0")
                remaining -= len(chunk)


class Store:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        path.chmod(0o600)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        # A new table: rows of the earlier qB-seeding design are left untouched.
        self.db.execute("CREATE TABLE IF NOT EXISTS offline_jobs (hash TEXT PRIMARY KEY, body TEXT NOT NULL)")
        self.db.commit()

    def get(self, infohash):
        with self.lock:
            row = self.db.execute("SELECT body FROM offline_jobs WHERE hash=?", (infohash,)).fetchone()
            return json.loads(row[0]) if row else None

    def all(self):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute("SELECT body FROM offline_jobs ORDER BY rowid")]

    def save(self, job):
        with self.lock, self.db:
            self.db.execute("INSERT INTO offline_jobs VALUES(?,?) ON CONFLICT(hash) DO UPDATE SET body=excluded.body",
                            (job["hash"], json.dumps(job, ensure_ascii=False)))

    def delete(self, infohash):
        with self.lock, self.db:
            self.db.execute("DELETE FROM offline_jobs WHERE hash=?", (infohash,))

    def close(self):
        self.db.close()


def complete(job, files):
    """Whether the listed folder holds the whole torrent, whatever layout 115 chose."""
    if not files or any(f["local"] or not f["id"] for f in files.values()):
        return False
    if job.get("files"):
        # Match by file name and size: 115 may or may not keep the torrent's root folder.
        have = {}
        for rel, f in files.items():
            key = (rel.rsplit("/", 1)[-1], f["size"])
            have[key] = have.get(key, 0) + 1
        for entry in job["files"]:
            if entry["size"] < LARGE:
                continue  # 115 sometimes skips tiny extras such as .txt/.url
            key = (entry["path"].rsplit("/", 1)[-1], entry["size"])
            if not have.get(key):
                return False
            have[key] -= 1
        return True
    total = sum(f["size"] for f in files.values())
    return total > 0 and (not job.get("size") or total >= job["size"] - LARGE)


class Downloader:
    def __init__(self, config, store, cloud_factory=OfflineCloud, arr_factory=Arr, clock=time.time,
                 qb_factory=Qbittorrent):
        self.config, self.store, self.clock = config, store, clock
        self.cloud_factory, self.arr_factory = cloud_factory, arr_factory
        self.qb_factory, self._qb = qb_factory, None
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.thread = None
        self.extra_categories = set()
        self.warmers = {}  # infohash -> Future of the background pre-read
        self.warm_pool = None  # created on first use, only when pre-read is enabled

    # Paths -----------------------------------------------------------------
    # 115 offline lands in .arr-offline/<hash>, qB in .arr-bt/<hash>: the loser never mixes into the winner.
    @staticmethod
    def sub(job):
        return "/.arr-bt/" if job.get("via") == "bt" else "/.arr-offline/"

    def folder(self, infohash, sub="/.arr-offline/"):
        return self.config["cloud_download_root"] + sub + infohash

    def arr_folder(self, infohash, sub="/.arr-offline/"):
        return self.config["arr_download_root"] + sub + infohash

    def qb(self):
        if self._qb is None:
            self._qb = self.qb_factory(self.config["bt"])
        return self._qb

    def bt_enabled(self):
        return self.config.get("bt", {}).get("enabled", False)

    # Requests from Arr -----------------------------------------------------
    def submit(self, values, torrent=None):
        category = values.get("category", "")
        if not self.config["enabled"]:
            raise ValueError("离线下载已停用")
        if category not in self.config["categories"]:
            raise ValueError("分类未配置为离线下载")
        if torrent is not None:
            meta = metainfo(torrent)
            infohash, name, trackers = meta["hash"], meta["name"], meta["trackers"]
        else:
            link = values.get("urls", "").strip()
            if "\n" in link:
                raise ValueError("每次只接受一个磁力链接")
            meta, infohash = None, magnet(link)
            name, trackers = magnet_parts(link)
        if not self.config["send_trackers"]:
            trackers = []
        with self.lock:
            previous = self.store.get(infohash)
            if previous and not previous.get("removed"):
                raise FileExistsError("同一种子已在离线任务中")
            if previous:
                self.store.delete(infohash)  # Re-grab after removal: start over.
            job = {"hash": infohash, "category": category, "tags": values.get("tags", ""),
                   "name": name or infohash, "size": meta["size"] if meta else 0,
                   "files": meta["files"] if meta else None,
                   "magnet": offline_magnet(infohash, name, trackers),
                   "status": "queued", "message": "等待提交 115 离线", "progress": 0.0, "peers": 0,
                   "added": self.clock(), "errors": 0, "submitted": False, "removed": False}
            self.store.save(job)
            return job

    def remove(self, hashes, delete_data):
        with self.lock:
            for infohash in hashes:
                job = self.store.get(infohash)
                if not job or job.get("removed"):
                    continue
                job["removed"] = True
                job["remove_data"] = bool(delete_data and self.config["delete_files"])
                if job["status"] in ACTIVE:
                    job["message"] = "Arr 已移除；清除 115 离线记录（不删文件）"
                self.store.save(job)

    def set_category(self, hashes, category):
        with self.lock:
            for infohash in hashes:
                job = self.store.get(infohash)
                if job:
                    job["category"] = category
                    self.store.save(job)

    def retry(self, infohash):
        with self.lock:
            job = self.store.get(infohash)
            if not job or job["status"] != "failed":
                raise ValueError("只能重试失败的任务")
            for key in ("offline_dead", "bt", "bt_error", "bt_added", "via"):
                job.pop(key, None)
            job.update(status="downloading" if job["submitted"] else "queued", errors=0,
                       added=self.clock(), message="已安排重试", notify=False, record_cleared=False)
            job.pop("stable_since", None)
            self.store.save(job)
            return self.public(job)

    @staticmethod
    def public(job):
        return {k: job.get(k) for k in ("hash", "category", "name", "size", "status", "message",
                                        "progress", "peers", "removed", "content")}

    # Worker ----------------------------------------------------------------
    def fail(self, job, message):
        try:
            self.drop_bt(job)
        except UpstreamError:
            pass  # A leftover qB torrent only costs disk; the failure itself must be recorded.
        # Arr no longer tracks a removed item: never mark its grab failed.
        job.update(status="failed", message=message, notify=bool(self.instance(job)) and not job.get("removed"),
                   notify_attempts=0)

    def instance(self, job):
        return next((i for i in self.config["arr"] if i["category"] == job["category"]), None)

    def advance(self, job, cloud):
        now = self.clock()
        if now - job["added"] > self.config["timeout_seconds"]:
            self.fail(job, "离线下载或核验超时")
            return
        folder = self.folder(job["hash"])
        if job["status"] == "queued":
            cloud.mkdir(folder, self.config["account_root"])
            if not any(r["hash"] == job["hash"] for r in cloud.offline(folder)):
                if job["submitted"]:
                    if now - job["submitted_at"] > SUBMIT_GRACE:
                        reason = "已提交但 115 离线列表中没有该任务；在 CD2 中核实后重试"
                        if self.bt_enabled():
                            job.update(status="downloading", offline_dead=reason)
                            self.start_bt(job, now)
                        else:
                            self.fail(job, reason)
                    return
                # Persist the intent first: a lost reply is reconciled by listing, never resubmitted.
                job.update(submitted=True, submitted_at=now, message="已提交 115 离线")
                self.persist(job)
                try:
                    cloud.add_offline(job["magnet"], folder)
                except OperationRejected as error:
                    job["submitted"] = False
                    if job.get("record_cleared"):
                        reason = "115 拒绝离线任务（" + str(error) + "；配额、链接无效或资源不可用）"
                        if self.bt_enabled():
                            job.update(status="downloading", offline_dead=reason)
                            self.start_bt(job, now)
                        else:
                            self.fail(job, reason)
                        return
                    # Usually an earlier offline record of the same infohash ("任务已存在"):
                    # drop that record, keeping any files, and submit again on the next pass.
                    cloud.remove_offline(job["hash"], self.config["account_root"])
                    job.update(record_cleared=True, message="115 已有同一资源的离线记录；已清除旧记录，重新提交")
                return
            job.update(submitted=True, status="downloading")
        if job["status"] == "downloading":
            if not self.download(job, cloud, folder, now):
                return
        if job["status"] == "verifying":
            folder = self.folder(job["hash"], self.sub(job))
            files = cloud.walk(folder) or {}
            if not complete(job, files):
                job.pop("stable_since", None)
                job["message"] = "等待离线文件完整出现在离线目录"
                return
            fingerprint = sorted([rel, f["size"], f["hashes"].get(2, "")] for rel, f in files.items())
            if job.get("fingerprint") != fingerprint:
                job.update(fingerprint=fingerprint, stable_since=now, message="离线目录稳定性核验中")
                return
            if now - job["stable_since"] < self.config["settle_seconds"]:
                return
            tops = {rel.split("/", 1)[0] for rel in files}
            job["content"] = tops.pop() if len(tops) == 1 else ""
            if not self.config["warm"]["enabled"]:
                job.update(status="ready", progress=1.0, ready_at=now, message="离线完成，等待 Arr 入库")
                return
            job.update(status="warming", warm_started=now, warm_attempts=0, warm_next=now,
                       message="预读视频文件头尾（确认 CD2 挂载可读）")
        if job["status"] == "warming":
            self.warm(job, now)

    def download(self, job, cloud, folder, now):
        """115 offline and, once 115 proved not instant, qB in parallel. True when one of them finished."""
        row = None
        if not job.get("offline_dead"):
            row = next((r for r in cloud.offline(folder) if r["hash"] == job["hash"]), None)
            if not row:
                job["offline_dead"] = "115 离线任务已不存在"
            elif row["status"] == 3:
                job["offline_dead"], row = "115 离线下载失败", None
        if row:
            if row["name"] and job["name"] == job["hash"]:
                job["name"] = row["name"]
            if row["size"] and not job["size"]:
                job["size"] = row["size"]
            if row["status"] == 2:
                if job.get("bt") == "active":
                    self.qb().delete(job["hash"], True)  # incomplete data only; nothing reached the mount
                    job["bt"] = "dropped"
                job.update(status="verifying", progress=0.99, message="115 离线完成；核验离线目录")
                return True
        torrent = self.poll_bt(job, now)
        if torrent is not None and self.bt_finished(job, torrent):
            if row:
                cloud.remove_offline(job["hash"], self.config["account_root"])  # nothing landed yet
                job["submitted"] = False
            self.qb().delete(job["hash"], False)  # files stay on 115; no seeding
            job.update(bt="done", via="bt", status="verifying", progress=0.99,
                       message="qB 下载完成并已移到 115；等待 CD2 上传完成并核验")
            return True
        after = self.config.get("bt", {}).get("after_seconds", 0)
        if (job.get("bt") is None and self.bt_enabled()
                and (job.get("offline_dead") or now - job.get("submitted_at", now) >= after)):
            self.start_bt(job, now)
            return False
        if job.get("offline_dead") and job.get("bt") in (None, "failed"):
            extra = "；qB 也失败：" + job.get("bt_error", "") if job.get("bt") == "failed" else ""
            self.fail(job, job["offline_dead"] + extra)
            return False
        parts, progress, peers = [], 0.0, 0
        if row:
            progress, peers = min(max(row["percent"], 0.0), 100.0) / 100, row["peers"]
            parts.append(f"115 离线{'下载中' if row['status'] == 1 else '排队中'} {progress:.0%}")
        elif job.get("offline_dead"):
            parts.append(job["offline_dead"])
        if torrent is not None:
            progress, peers = max(progress, torrent.get("progress", 0.0)), max(peers, torrent.get("num_seeds", 0))
            parts.append(f"qB {torrent.get('progress', 0.0):.0%}，{torrent.get('dlspeed', 0) / MB:.1f} MB/s，"
                         f"{torrent.get('num_seeds', 0)} 个做种（{torrent.get('state', '')}）")
        elif job.get("bt") == "failed":
            parts.append("qB 失败：" + job.get("bt_error", ""))
        job.update(progress=min(progress, 1.0) * 0.99, peers=peers, dlspeed=torrent.get("dlspeed", 0) if torrent else 0,
                   message="；".join(parts) or "115 离线排队中")
        return False

    def bt_target(self, job):
        return self.config["bt"]["save_root"] + "/.arr-bt/" + job["hash"]

    def start_bt(self, job, now):
        # Persist first: a restart after a lost reply finds the torrent in qB instead of adding it twice.
        job.update(bt="active", bt_added=now, message="115 未秒传，已同时交给 qB 下载")
        self.persist(job)
        self.qb().add(job["magnet"], self.bt_target(job), self.config["bt"]["category"])

    def poll_bt(self, job, now):
        if job.get("bt") != "active":
            return None
        torrent = self.qb().info(job["hash"])
        if torrent is None:
            if now - job.get("bt_added", now) > SUBMIT_GRACE / 5:
                job.update(bt="failed", bt_error="qB 中没有这个种子（添加失败或被手动删除）")
            else:
                # Not listed yet: the add may have been lost. qB ignores a second add of the same infohash.
                self.qb().add(job["magnet"], self.bt_target(job), self.config["bt"]["category"])
            return None
        if torrent.get("state") in Qbittorrent.GONE:
            self.qb().delete(job["hash"], True)
            job.update(bt="failed", bt_error="qB 状态 " + torrent["state"])
            return None
        return torrent

    def bt_finished(self, job, torrent):
        target = self.bt_target(job)
        return (torrent.get("progress", 0) >= 1 and torrent.get("state") not in BUSY
                and (torrent.get("content_path", "") + "/").startswith(target + "/"))

    def drop_bt(self, job):
        if job.get("bt") == "active":
            self.qb().delete(job["hash"], True)
            job["bt"] = "dropped"

    def warm(self, job, now):
        w = self.config["warm"]
        future = self.warmers.get(job["hash"])
        if future is None:
            if now - job["warm_started"] > w["timeout_seconds"]:
                job.update(status="ready", progress=1.0, ready_at=now,
                           message="预读一直未成功，仍交给 Arr 入库（" + job.get("warm_error", "") + "）")
                return
            if now < job.get("warm_next", 0):
                return
            base = w["mount_root"] + self.sub(job) + job["hash"]
            videos = [(base + "/" + rel, size) for rel, size, _ in job["fingerprint"]
                      if posixpath.splitext(rel)[1].lower() in VIDEOS and size >= 50 * LARGE]
            job["warm_attempts"] = job.get("warm_attempts", 0) + 1

            def run():
                for path, size in videos:
                    warm_file(path, size, w["head_mb"] * LARGE, w["tail_mb"] * LARGE)
            if self.warm_pool is None:
                self.warm_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="arr-warm")
            self.warmers[job["hash"]] = self.warm_pool.submit(run)
            job["message"] = f"预读视频文件头尾（第 {job['warm_attempts']} 次）"
            return
        if not future.done():
            return
        del self.warmers[job["hash"]]
        error = future.exception()
        if error is None:
            job.update(status="ready", progress=1.0, ready_at=now, message="离线完成，预读正常，等待 Arr 入库")
            return
        detail = str(error) if isinstance(error, ValueError) else type(error).__name__ + "：" + str(error)[:120]
        job.update(warm_error=detail, warm_next=now + w["retry_seconds"],
                   message=f"预读失败（第 {job['warm_attempts']} 次）：{detail}；稍后重试")

    def cleanup(self, job, cloud):
        """Arr removed the item: drop the 115 offline record and, with deleteFiles, the folder."""
        if job.get("submitted"):
            # Stops a running offline task and lets a later re-grab submit the same infohash.
            cloud.remove_offline(job["hash"], self.config["account_root"])
            job["submitted"] = False
        self.drop_bt(job)
        if job.get("remove_data"):
            for sub in ("/.arr-offline/", "/.arr-bt/"):
                folder = self.folder(job["hash"], sub)
                if cloud.get_file(folder):
                    cloud.delete(folder)
            job.update(remove_data=False, message="已按 Arr 请求删除离线目录（进入网盘回收站）")

    def notify(self, job):
        instance = self.instance(job)
        if not instance:
            job["notify"] = False
            return
        try:
            found = self.arr_factory(instance).mark_failed(job["hash"])
        except UpstreamError as error:
            job["notify_attempts"] = job.get("notify_attempts", 0) + 1
            if job["notify_attempts"] >= self.config["max_errors"]:
                job.update(notify=False, message=job["message"] + "；通知 Arr 失败（" + str(error) + "）")
            return
        job["notify"] = False
        job["message"] += "；已通知 Arr 标记失败" if found else "；Arr 中没有对应的抓取记录"

    def step(self, job):
        cloud = None
        if job.get("removed") and (job.get("submitted") or job.get("remove_data") or job.get("bt") == "active"):
            cloud = self.cloud_factory(self.config["cloud"])
            self.cleanup(job, cloud)
        if job.get("notify") and job.get("removed"):
            job["notify"] = False
        if job.get("notify"):
            self.notify(job)
        if job["status"] in ACTIVE and not job.get("removed"):
            self.advance(job, cloud or self.cloud_factory(self.config["cloud"]))

    def tick(self):
        for candidate in self.store.all():
            if self.stop.is_set():
                break
            cleanup = candidate.get("removed") and (candidate.get("submitted") or candidate.get("remove_data")
                                                    or candidate.get("bt") == "active")
            if not (candidate["status"] in ACTIVE and not candidate.get("removed") or cleanup or candidate.get("notify")):
                continue
            if not self.config["enabled"] and not cleanup:
                continue
            job = dict(candidate)
            try:
                self.step(job)
            except Exception as error:
                job["errors"] += 1
                detail = str(error) if type(error) in (ValueError, UpstreamError) else type(error).__name__
                job["message"] = "暂时失败：" + detail
                if job["errors"] >= self.config["max_errors"]:
                    if cleanup:
                        # Cleanup after Arr removed the item; the download itself is unaffected.
                        job.update(remove_data=False, submitted=False, bt=None, errors=0,
                                   message="清理离线记录或目录失败，已放弃：" + detail + "（检查 CD2 令牌的删除权限）")
                    else:
                        self.fail(job, "连续出错：" + detail)
            else:
                job["errors"] = 0
            self.persist(job, candidate)

    def persist(self, job, candidate=None):
        with self.lock:
            # Network calls run without the lock; keep what Arr changed meanwhile.
            fresh = self.store.get(job["hash"])
            if not fresh:
                return
            job.update({k: fresh[k] for k in CLIENT_FIELDS if k in fresh})
            if candidate is None or (fresh.get("remove_data") and not candidate.get("remove_data")):
                # Mid-pass save, or a deletion Arr requested while this pass was running.
                job["remove_data"] = fresh.get("remove_data", False)
            self.store.save(job)

    def start(self):
        if self.config["retired_keys"]:
            print("已忽略旧配置项（不再使用真实 qB）：" + ", ".join(self.config["retired_keys"]), flush=True)

        def work():
            while not self.stop.is_set():
                self.tick()
                self.stop.wait(self.config["poll_seconds"])
        self.thread = threading.Thread(target=work, name="arr-download", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.warm_pool:
            self.warm_pool.shutdown(wait=False, cancel_futures=True)
        if self.thread:
            self.thread.join(timeout=60)

    # qB views --------------------------------------------------------------
    def paths(self, job):
        """(save_path, content_path) as Arr sees them."""
        base = self.arr_folder(job["hash"], self.sub(job))
        if job["status"] != "ready":
            return base, base + "/" + job["name"]
        if job.get("content"):
            return base, base + "/" + job["content"]
        # Several top-level entries: present the job folder itself as the content.
        return self.config["arr_download_root"] + self.sub(job).rstrip("/"), base

    def row(self, job):
        save_path, content_path = self.paths(job)
        state = {"queued": "metaDL", "downloading": "downloading", "verifying": "checkingDL", "warming": "checkingDL",
                 "ready": "stoppedUP", "failed": "error"}[job["status"]]
        size = job.get("size") or 0
        done = job["status"] == "ready"
        return {"hash": job["hash"], "name": job["name"], "category": job["category"], "tags": job.get("tags", ""),
                "state": state, "progress": job["progress"], "size": size, "total_size": size,
                "amount_left": 0 if done else int(size * (1 - job["progress"])),
                "completed": size if done else int(size * job["progress"]), "downloaded": 0, "uploaded": 0,
                "dlspeed": job.get("dlspeed", 0) if job["status"] == "downloading" else 0, "upspeed": 0, "eta": 0 if done else 8640000, "num_seeds": job.get("peers", 0),
                "num_leechs": 0, "ratio": 0, "ratio_limit": 0, "seeding_time_limit": -2,
                "inactive_seeding_time_limit": -2, "seeding_time": 0, "max_ratio": 0, "max_seeding_time": -1,
                "added_on": int(job["added"]), "completion_on": int(job.get("ready_at", 0)) if done else -1,
                "last_activity": int(job.get("ready_at") or job["added"]), "auto_tmm": False,
                "save_path": save_path, "content_path": content_path, "download_path": "",
                "magnet_uri": job["magnet"], "priority": 0, "force_start": False}

    def rows(self, category=None, hashes=None):
        return [self.row(j) for j in self.store.all()
                if not j.get("removed") and (category is None or j["category"] == category)
                and (hashes is None or j["hash"] in hashes)]

    def files(self, job):
        save_path, content_path = self.paths(job)
        prefix = content_path[len(save_path) + 1:]
        if job.get("fingerprint") and job["status"] == "ready":
            names = [(rel if job.get("content") else prefix + "/" + rel, size) for rel, size, _ in job["fingerprint"]]
        elif job.get("files"):
            names = [(f["path"], f["size"]) for f in job["files"]]
        else:
            return []
        progress = 1 if job["status"] == "ready" else 0
        return [{"index": i, "name": name, "size": size, "progress": progress, "priority": 1,
                 "is_seed": False, "piece_range": [0, 0], "availability": -1}
                for i, (name, size) in enumerate(names)]

    def properties(self, job):
        save_path, _ = self.paths(job)
        done = job["status"] == "ready"
        return {"hash": job["hash"], "name": job["name"], "save_path": save_path,
                "total_size": job.get("size") or 0, "addition_date": int(job["added"]),
                "completion_date": int(job.get("ready_at", 0)) if done else -1, "creation_date": -1,
                "seeding_time": 0, "share_ratio": 0, "total_downloaded": 0, "total_uploaded": 0,
                "pieces_have": 0, "comment": job["message"], "seeds": job.get("peers", 0)}

