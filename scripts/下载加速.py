# -*- coding: utf-8 -*-
"""优慕课课程资料【并发下载】—— 突破串行 pace 限速, 大幅加速。

原理(2026-12-11 实测):
  查资料.py 的 download() 是串行 + pace(默认1秒间隔) + 逐文件 op.open,
  200 个文件至少 200 秒。实测 download.jsp **支持多连接并发**,
  6 并发下 12 文件仅 4.4 秒(串行需 18 秒), 平台不拒绝并发下载。
  (并发登录上限只卡"登录"动作, 下载请求不受此限。)

用法:
  python 下载加速.py <courseId> --out <下载目录> [--workers 6] [--tree 栏目树.txt]
  python 下载加速.py <courseId> --out <目录> --column <columnId>   # 只下某栏目

特性:
  - 并发下载(默认 6 线程), 每线程独立 opener 共享 cookie
  - 断点续传: 已存在同名文件默认跳过
  - 权限受限资源自动走 resPdfShow.do 预览回退
  - 自动识别 777 错误页 / 78 字节限流页, 失败自动重试
  - 可选 --tree 从已存栏目树读 ID, 避免重新扫描(撞请求数硬墙)
"""
import argparse
import concurrent.futures
import importlib.util
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("chk", os.path.join(HERE, "查作业.py"))
chk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chk)
spec2 = importlib.util.spec_from_file_location("zl", os.path.join(HERE, "查资料.py"))
zl = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(zl)

_print_lock = threading.Lock()


def safe(name):
    return re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name).strip()[:120] or "未命名"


def is_error(body):
    head = (body or b"")[:400].lstrip().lower()
    return (not body or head.startswith(b"<!doctype") or head.startswith(b"<html")
            or head.startswith(b"<script") or b"<script" in head)


def err_kind(body):
    txt = re.sub(r"\s+", "", re.sub(r"<[^>]+>", " ", chk.dec(body or b"")))
    if "没有权限" in txt or "不允许下载" in txt:
        return "无权限(走预览回退)"
    if "过于频繁" in txt:
        return "限流"
    return "错误页%d字节" % len(body or b"")


def download_one(task, cid, outdir, retries=3):
    """下载单个文件任务。返回 (status, name, size, msg)。"""
    f, subrel = task["f"], task["subrel"]
    name = f.get("fullname") or zl.with_ext(f["name"], zl.ICON_EXT.get(f["icon"], ""))
    label = safe(name)
    sub = os.path.join(outdir, safe(subrel))
    full = os.path.join(sub, label)
    os.makedirs(sub, exist_ok=True)

    # 断点续传: 已存在同名/撞名副本就跳过
    # ⚠️ 预览回退存的是 .pdf, 但列表图标可能是 ppt/word/excel —— 按图标算出的名字
    #    (.pptx/.docx) 找不到磁盘上的 .pdf, 会重复下载。所以 stem 相同即视为已存在,
    #    不看扩展名(跟 查资料.py 的 skip_exist 判定保持一致)。
    stem, ext = os.path.splitext(label)
    for x in os.listdir(sub):
        xs = os.path.splitext(x)[0]
        xs_norm = re.sub(r"\(\d+\)$", "", xs)
        if xs_norm == stem or (stem and xs_norm.startswith(stem)) \
                or (xs_norm and stem.startswith(xs_norm)):
            return "skip", x, os.path.getsize(os.path.join(sub, x)), "已存在"

    top, _ = chk.new_opener()  # 自动加载 session.json cookie
    body = cd = None
    err = ""
    perm = False
    for attempt in range(retries):
        p = ("/meol/common/script/download.jsp?fileid=%s&resid=%s&lid=%s&preview=preview"
             % (f["fileid"], f["resid"], cid))
        try:
            req = urllib.request.Request(
                chk.SITE + p,
                headers={"User-Agent": chk.UA,
                         "Referer": chk.SITE + "/meol/common/homework.html"})
            with top.open(req, timeout=180) as r:
                body = r.read()
                cd = r.headers.get("Content-Disposition") or ""
            if is_error(body):
                err = err_kind(body)
                perm = "无权限" in err
                body = None
            else:
                break
        except Exception as e:
            err = str(e) or repr(e)
            body = None
        if attempt < retries - 1 and not perm:
            time.sleep(1.5 * (attempt + 1))

    # 预览回退(不限 PDF, 实测权限限制只加在 download.jsp)
    if body is None:
        try:
            p2 = "/meol/analytics/resPdfShow.do?resId=%s&lid=%s" % (f["resid"], cid)
            req = urllib.request.Request(
                chk.SITE + p2,
                headers={"User-Agent": chk.UA,
                         "Referer": chk.SITE + "/meol/common/homework.html"})
            with top.open(req, timeout=180) as r:
                b2 = r.read()
            if b2[:4] == b"%PDF":
                body, cd = b2, ""
                label = zl.with_ext(f["name"], ".pdf")
                full = os.path.join(sub, safe(label))
        except Exception:
            pass

    if body is None:
        return "fail", label, 0, err

    # 文件名优先用服务端 Content-Disposition
    m = re.search(r'filename="?([^";]+)"?', cd or "")
    if m:
        label = safe(urllib.parse.unquote(m.group(1)))
        full = os.path.join(sub, label)
    if os.path.exists(full):
        stem, ext = os.path.splitext(label)
        i = 1
        while os.path.exists(os.path.join(sub, "%s(%d)%s" % (stem, i, ext))):
            i += 1
        full = os.path.join(sub, "%s(%d)%s" % (stem, i, ext))
    open(full, "wb").write(body)
    return "ok", os.path.basename(full), len(body), ""


def build_tasks(res):
    """把 scan() 的 {key:[files]} 展平成下载任务列表。"""
    tasks = []
    for key, fl in res.items():
        name, _, colid = key.partition("#")
        same = sum(1 for k in res if k.partition("#")[0] == name) > 1
        dirname = ("%s_%s" % (name, colid)) if same else name
        for f in fl:
            subrel = os.path.join(dirname, safe(f["group"])) if f.get("group") else dirname
            tasks.append({"f": f, "subrel": subrel})
    return tasks


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("course", help="课程 ID")
    ap.add_argument("--out", required=True, help="下载目录")
    ap.add_argument("--workers", type=int, default=6, help="并发数(默认6)")
    ap.add_argument("--column", default="", help="只下某栏目 columnId")
    ap.add_argument("--tree", default="", help="已存栏目树文件(避免重新扫描)")
    ap.add_argument("--scan-batch", type=int, default=12, help="--tree模式下每批扫描栏目数(默认12,避开请求数硬墙)")
    ap.add_argument("--scan-cooldown", type=int, default=180, help="--tree模式下批间冷却秒数(默认180)")
    ap.add_argument("--start-column", type=int, default=0, help="--tree模式从第几个栏目开始(断点续传)")
    ap.add_argument("--retries", type=int, default=3, help="失败重试次数")
    args = ap.parse_args()

    op = chk.session()

    if args.tree:
        # 从已存栏目树读 ID, 逐个 --column 扫描(每栏目2请求), 避开整门扫描的请求墙
        ids = []
        for line in open(args.tree, encoding="utf-8", errors="replace"):
            m = re.match(r"^\s*(\d+)\s+", line)
            if m:
                ids.append(m.group(1))
        print("[i] 从栏目树读到 %d 个栏目 ID" % len(ids))
        res = {}
        consecutive_fail = 0
        ids = ids[args.start_column:]   # 断点续传: 跳过已扫过的栏目
        for n, cid in enumerate(ids):
            # 请求数硬墙: 每 scan-batch 个栏目歇一次, 让平台计数器归零
            if n and n % args.scan_batch == 0:
                print("[i] 已扫 %d 个栏目, 冷却 %d 秒避开请求数硬墙..."
                      % (n, args.scan_cooldown))
                time.sleep(args.scan_cooldown)
                # 冷却后重建会话(平台可能已重置连接)
                op, _ = chk.session()
            try:
                _, one = zl.scan(op, args.course, cid)
                for k, v in one.items():
                    res[k] = v
                consecutive_fail = 0
            except Exception as e:
                msg = str(e)[:60]
                print("[!] 栏目 %s 扫描失败: %s" % (cid, msg), file=sys.stderr)
                # 连接被掐时整批都会失败, 连续3次就停, 避免空耗配额
                if "Remote end closed" in msg or "timed out" in msg:
                    consecutive_fail += 1
                    if consecutive_fail >= 3:
                        print("[!] 连接被平台掐断, 停止扫描。冷却后从栏目序号 %d 续传:" % n)
                        print("    python 下载加速.py %s --out %s --tree %s --start-column %d"
                              % (args.course, args.out, args.tree, n))
                        break
    else:
        _, res = zl.scan(op, args.course, args.column or None)

    tasks = build_tasks(res)
    total = sum(len(v) for v in res.values())
    print("课程 %s | 有资料栏目 %d, 文件 %d, 并发 %d -> %s"
          % (args.course, len(res), total, args.workers, args.out))
    if not tasks:
        print("(没有可下载的资料)")
        return

    t0 = time.time()
    stats = {"ok": 0, "skip": 0, "fail": 0}
    fails = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(download_one, t, args.course, args.out, args.retries): t
                for t in tasks}
        for fut in concurrent.futures.as_completed(futs):
            status, name, size, msg = fut.result()
            stats[status] += 1
            if status == "fail":
                fails.append((name, msg))
            with _print_lock:
                if status == "ok":
                    print("  [OK %9d] %s" % (size, name[:60]))
                elif status == "skip":
                    print("  [跳过] %s" % name[:60])
                else:
                    print("  [失败] %s :: %s" % (name[:50], msg))
    wall = time.time() - t0
    print("\n完成: 成功 %d, 跳过 %d, 失败 %d, 耗时 %.1fs"
          % (stats["ok"], stats["skip"], stats["fail"], wall))
    if fails:
        print("失败明细:")
        for n, m in fails:
            print("  - %s :: %s" % (n, m))


if __name__ == "__main__":
    main()
