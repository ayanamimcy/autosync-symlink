import json
import ntpath
import os
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from .config import secret, normalized


def map_path(path, server):
    a, b = server["path_from"], server["path_to"]
    if not a:
        return path
    p, src = normalized(path), normalized(a)
    if p == src:
        suffix = ""
    elif p.startswith(src+"/"):
        # Keep the original case; source and actual path have normalized separators.
        suffix = path.replace("\\","/").rstrip("/")[len(a.replace("\\","/").rstrip("/")):]
    else:
        raise ValueError("通知路径未包含在 path_from 中")
    result = b.rstrip("/\\")+suffix.replace("\\","/")
    return result.replace("/","\\") if "\\" in b else result


def send(server, rows, opener=urlopen):
    headers = {"Content-Type":"application/json"}
    base = server["url"].rstrip("/")
    token = secret(server["token"])
    if server["kind"] == "plex":
        headers["X-Plex-Token"] = token
        paths = set()
        for r in rows:
            p = map_path(r["path"],server)
            parent = ntpath.dirname(p) if "\\" in p else str(Path(p).parent)
            paths.add(parent)
        for p in sorted(paths):
            req = Request(base+"/library/sections/"+str(server["section_id"])+"/refresh?"+urlencode({"path":p}),headers=headers)
            with opener(req,timeout=20) as response:
                if not 200 <= response.status < 300:
                    raise ConnectionError("Plex 扫描请求失败")
    else:
        if server["kind"] == "jellyfin":
            headers["Authorization"] = 'MediaBrowser Token="'+token+'"'
        else:
            headers["X-Emby-Token"] = token
        data = {"Updates":[{"Path":map_path(r["path"],server),"UpdateType":r["action"]} for r in rows]}
        req = Request(base+"/Library/Media/Updated",json.dumps(data).encode(),headers,method="POST")
        with opener(req,timeout=20) as response:
            if not 200 <= response.status < 300:
                raise ConnectionError("媒体变更通知失败")


# A symlink whose target the mount cannot open yet is held back (and its source
# directories re-listed) instead of letting the media server scan a dead link.
MOUNT_WAIT_SECONDS = 15
MOUNT_WAIT_ATTEMPTS = 40   # about 10 minutes, then the notice is sent anyway


def target_ready(row, config, listed):
    """True when the notice's output path does not point at a missing mount file.

    The CD2 API (which the scan used) can know a new file before the FUSE mount
    does: a mount on a different storage path (e.g. WebDAV to another CD2) has
    its own directory cache, and looking up a single name does not refresh it.
    Listing each directory from the library source down makes CD2 re-read them.
    """
    if row["action"] == "Deleted":
        return True
    path = row["path"]
    try:
        if not os.path.islink(path):
            return True
        target = os.readlink(path)
    except OSError:
        return True
    if os.path.exists(target):
        return True
    lib = next((x for x in config["libraries"] if x["id"] == row["library"]), None)
    if lib is None or not lib.get("source"):
        return False
    source, target = Path(lib["source"]), Path(target)
    try:
        parts = target.parent.relative_to(source).parts
    except ValueError:
        return False
    folder = source
    for part in ("",) + parts:
        folder = folder/part if part else folder
        if folder in listed:
            continue
        try:
            os.listdir(folder)
        except OSError:
            break
        listed.add(folder)
    return os.path.exists(target)


def deliver(state, config):
    listed = set()   # directories re-listed during this round, shared by all servers
    for server in config["servers"]:
        if not server["enabled"]:
            continue
        rows = state.query("SELECT * FROM notices WHERE server=? AND next_at<=? ORDER BY id LIMIT 100",(server["id"],time.time()))
        waiting, ready = [], []
        for row in rows:
            (ready if row["attempts"] >= MOUNT_WAIT_ATTEMPTS or target_ready(row,config,listed) else waiting).append(row)
        for row in waiting:
            state.execute("UPDATE notices SET attempts=attempts+1,next_at=? WHERE id=? AND version=?",
                          (time.time()+MOUNT_WAIT_SECONDS,row["id"],row["version"]))
        if any(row["attempts"] == 0 for row in waiting):
            state.log("INFO",f"{server['id']}: {len(waiting)} 条通知的源文件挂载里还看不到，已刷新目录，稍后再发")
        late = [row for row in ready if row["attempts"] >= MOUNT_WAIT_ATTEMPTS]
        if late:
            state.log("WARN",f"{server['id']}: {len(late)} 条通知等了约 {MOUNT_WAIT_ATTEMPTS*MOUNT_WAIT_SECONDS//60} 分钟挂载里仍看不到源文件，照常发送")
        rows = ready
        if not rows:
            continue
        try:
            send(server,rows)
        except Exception as e:
            for row in rows:
                delay = min(3600,10*2**min(row["attempts"],9))
                state.execute("UPDATE notices SET attempts=attempts+1,next_at=? WHERE id=? AND version=?",(time.time()+delay,row["id"],row["version"]))
            state.log("WARN",f"{server['id']} 通知未送达 ({type(e).__name__})，已保留并将重试")
        else:
            for row in rows:
                state.execute("DELETE FROM notices WHERE id=? AND version=?",(row["id"],row["version"]))
            state.log("INFO",f"{server['id']} 已接收 {len(rows)} 条媒体变更通知")
