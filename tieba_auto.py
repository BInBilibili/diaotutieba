#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
贴吧爬虫一体化脚本
==================
合并了原来的三个脚本：
  - 爬取tid.py          选帖 → 爬取 → 上传 GitHub
  - run_every_hour.py   定时循环、阻止电脑休眠
  - clean_scraped_data.py  清空仓库里的帖子数据

用法：
  python tieba_auto.py                 跑一轮（默认）
  python tieba_auto.py --hourly        常驻，每 60 分钟一轮
  python tieba_auto.py --interval 30   自定义间隔（分钟）
  python tieba_auto.py --dry-run       只显示会爬哪些帖子，不下载
  python tieba_auto.py --clean         清空帖子数据并推送（会删本地正本，危险）
  python tieba_auto.py --reset-history 删除 git 历史，只保留当前数据（防 .git 膨胀）
  python tieba_auto.py --no-upload     只爬取，不上传

爬取范围配置见下面的 FORUMS：只写吧名 = 从第一个非置顶帖开始、爬 DEFAULT_COUNT 个。
"""

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime

# ============================================================
# 路径
#   CODE_DIR：本文件（爬虫代码）所在目录
#   BASE_DIR：数据目录（git 仓库根）。默认与代码同目录；
#             设了环境变量 TIEBA_DATA_ROOT 时以它为准（GitHub Actions 用：
#             代码在别的仓库，数据在本次 checkout 的工作区）
# ============================================================
CODE_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.abspath(os.environ.get("TIEBA_DATA_ROOT") or CODE_DIR)

REPO_PATH = BASE_DIR                      # git 仓库根 = 数据目录
SRC_DIR = os.path.join(CODE_DIR, "TiebaArchiver-main", "src")
SCRAPED_DIR = os.path.join(BASE_DIR, "scraped_data")

os.chdir(BASE_DIR)

# ============================================================
# 配置
# ============================================================
# 爬取范围：每个吧一行，默认从第 0 个（第一个非置顶帖）开始，爬 DEFAULT_COUNT 个
#   "steam"            → 从第 0 个开始，爬 1 个
#   ("steam", 3)       → 从第 0 个开始，爬 3 个
#   ("steam", 2, 3)    → 跳过前 2 个，爬 3 个
#   置顶帖自动跳过，永远不占编号
DEFAULT_COUNT = 1            # 只写吧名时的默认爬取数量
FORUMS = [
    ("V", 0, 10),            # 从第 0 个（最新）起，爬 10 个
    ("搬石", 0, 10),
    ("steam", 0, 10),
]

AVATAR_MODE = "low"          # 用户头像：none / low / high
UPLOAD_TO_GITHUB = True      # 是否上传到 GitHub
RUN_INTERVAL_MINUTES = 60    # --hourly 模式的间隔（分钟）
REPO_BRANCH = "data"         # 数据所在分支（main 分支放代码）
HISTORY_WARN_MB = 2048       # .git 超过这个大小就提醒可以重置历史
SAVE_TID_LIST = False        # 是否把每轮选中的 tid 写到 tieba_data/（纯记录，爬取不依赖）
MAX_UPLOAD_MB = 50           # 单文件超过这个大小就不上传（GitHub 50 MB 警告、100 MB 直接拒收）
SINGLE_COMMIT_HISTORY = True # True：data 分支永远只有 1 个提交（每次强推快照，不产生历史）
PRUNE_KEEP_HOURS = 8         # 清理时保留最近几小时抓的帖子（8 小时 ≈ 每天 00:00 清空前一天的）
MAX_REPLY_NUM = 1000         # 回复数超过这个值的帖子直接跳过（水楼/超长盖楼，抓不完且体积爆炸）

# ============================================================
# 导入爬虫本体
# 注意：头像模式必须在导入 modules 之前设置，
# 因为 api.tieba_api 在导入时就把头像 URL 前缀固定下来了
# ============================================================
sys.path.insert(0, SRC_DIR)

from scrape_config import ScrapeConfig  # noqa: E402

ScrapeConfig.DOWNLOAD_USER_AVATAR_MODE = AVATAR_MODE

from modules.scrape_module import scrape  # noqa: E402
import aiotieba as tb  # noqa: E402


# ============================================================
# 小工具
# ============================================================

def safe_print(msg):
    """打印时遇到编码问题自动降级，避免 emoji/中文把脚本打崩"""
    try:
        print(msg)
    except UnicodeEncodeError:
        try:
            print(str(msg).encode("gbk", errors="replace").decode("gbk"))
        except Exception:
            print(repr(msg))


def run_git_command(args, cwd=REPO_PATH, timeout=120):
    cmd_str = " ".join(["git"] + args)
    try:
        return subprocess.run(
            ["git"] + args,
            capture_output=True,
            cwd=cwd,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        safe_print(f"[Git] 超时: {cmd_str}")
    except Exception as e:
        safe_print(f"[Git] 失败: {cmd_str} -> {e}")
    return None


def save_tids_to_file(tids, filename):
    """保存本次抓取的 tid 清单到 tieba_data/"""
    save_dir = os.path.join(BASE_DIR, "tieba_data")
    os.makedirs(save_dir, exist_ok=True)
    filepath = os.path.join(save_dir, filename)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(tids, f, ensure_ascii=False, indent=2)
    safe_print(f"[选帖] tid 已保存到 {filepath}（{len(tids)} 个）")


def prevent_sleep():
    """Windows 下阻止休眠（允许关屏）；其它平台直接跳过"""
    try:
        import ctypes

        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        return True
    except Exception:
        return False


def allow_sleep():
    try:
        import ctypes

        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
    except Exception:
        pass


# ============================================================
# 选帖
# ============================================================

def split_top_threads(threads):
    """剔除置顶帖，返回 (非置顶帖列表, 跳过的置顶数)"""
    items = list(threads)
    normal = [t for t in items if not getattr(t, "is_top", False)]
    return normal, len(items) - len(normal)


def normalize_forum_spec(spec):
    """
    把配置项统一成 (吧名, 起始偏移, 数量)。支持四种写法：
        "steam"           → ("steam", 0, DEFAULT_COUNT)
        ("steam",)        → 同上
        ("steam", 3)      → ("steam", 0, 3)
        ("steam", 2, 3)   → ("steam", 2, 3)
    """
    if isinstance(spec, str):
        return spec, 0, DEFAULT_COUNT

    spec = tuple(spec)
    if len(spec) == 1:
        return spec[0], 0, DEFAULT_COUNT
    if len(spec) == 2:
        name, count = spec
        start = 0
    elif len(spec) == 3:
        name, start, count = spec
    else:
        raise ValueError(f"无法识别的贴吧配置: {spec!r}（支持 吧名 / (吧名,数量) / (吧名,起始,数量)）")

    start = int(start)
    count = int(count)
    if start < 0:
        raise ValueError(f"{name}: 起始偏移不能为负（0 = 第一个帖子）")
    if count <= 0:
        raise ValueError(f"{name}: 数量必须大于 0")
    return name, start, count


async def crawl_forum(client, forum_name, start, count, dry_run=False):
    """爬取单个吧：跳置顶 → 从 start 开始取 count 个 → 逐个抓取"""
    safe_print(f"\n{'=' * 52}")
    safe_print(f"开始爬取: {forum_name}吧   从第 {start} 个起，共 {count} 个（均不含置顶）")
    safe_print(f"{'=' * 52}")

    threads = await client.get_threads(forum_name)
    normal_threads, top_count = split_top_threads(threads)
    if top_count:
        safe_print(f"已跳过 {top_count} 个置顶帖（不参与编号）")

    # 先剔除超大帖（水楼 / 超长盖楼）：这类帖子回复上万，抓一遍要几十分钟且体积失控
    candidates = [t for t in normal_threads if getattr(t, "reply_num", 0) <= MAX_REPLY_NUM]
    skipped_big = len(normal_threads) - len(candidates)
    if skipped_big:
        safe_print(f"已跳过 {skipped_big} 个超大帖（回复 > {MAX_REPLY_NUM}）")

    picked = candidates[start:start + count]
    if len(picked) < count:
        safe_print(f"提示: 该页只有 {len(normal_threads)} 个非置顶帖，实际取到 {len(picked)} 个")

    tids = []
    for thread in picked:
        tids.append(thread.tid)
        safe_print(f"  第 {start + len(tids) - 1} 个: {thread.title} (tid={thread.tid})")

    # 选帖清单只是给人看的记录，爬取和上传都不依赖它；默认不写
    if SAVE_TID_LIST:
        save_tids_to_file(tids, f"tid_{forum_name}.json")

    if dry_run:
        safe_print(f"[dry-run] {forum_name}吧 选中 {len(tids)} 个帖子，未下载")
        return []

    new_post_dirs = []
    for i, tid in enumerate(tids, 1):
        safe_print(f"\n----- 抓取第 {i}/{len(tids)} 个 (tid={tid}) -----")
        try:
            # 重抓前先删掉旧目录：否则图片会先下载、再因 pid 重复插入失败，留下孤儿文件
            if os.path.isdir(SCRAPED_DIR):
                for item in os.listdir(SCRAPED_DIR):
                    item_path = os.path.join(SCRAPED_DIR, item)
                    if os.path.isdir(item_path) and f"[{tid}]" in item:
                        shutil.rmtree(item_path, ignore_errors=True)
                        safe_print(f"已删除旧目录（将重新抓取）: {item}")

            await scrape(tid)

            for item in os.listdir(SCRAPED_DIR):
                item_path = os.path.join(SCRAPED_DIR, item)
                if os.path.isdir(item_path) and f"[{tid}]" in item:
                    new_post_dirs.append(item_path)
                    safe_print(f"完成: {item}")
        except Exception as e:
            safe_print(f"抓取 tid={tid} 失败: {e}")

        if i < len(tids):
            await asyncio.sleep(2)

    safe_print(f"\n{forum_name}吧 完成，本次 {len(new_post_dirs)} 个帖子")
    return new_post_dirs


# ============================================================
# 上传
# ============================================================

def _rel_to_repo(path):
    """绝对路径 → 仓库内相对路径（正斜杠，供 git pathspec 使用）"""
    return os.path.relpath(path, REPO_PATH).replace("\\", "/")


def scan_upload_candidates():
    """
    挑出两类不该进 git 的文件：
      - 运行时临时文件：*.db-wal / *.db-shm（SQLite 的 WAL 边车文件，随时会变）
      - 超过 MAX_UPLOAD_MB 的大文件（GitHub 单文件 50 MB 警告、100 MB 直接拒收）
    返回 (oversize[(path, size)], transient[path])
    """
    oversize, transient = [], []
    if not os.path.isdir(SCRAPED_DIR):
        return oversize, transient
    limit = MAX_UPLOAD_MB * 1024 * 1024
    for root, _dirs, files in os.walk(SCRAPED_DIR):
        for name in files:
            p = os.path.join(root, name)
            try:
                size = os.path.getsize(p)
            except OSError:
                continue
            if name.endswith((".db-wal", ".db-shm")):
                transient.append(p)
            elif size > limit:
                oversize.append((p, size))
    return oversize, transient


def _gitignore_escape(path):
    """把路径里的正则/通配字符转义，才能作为 gitignore 的字面量模式"""
    return "".join(("\\" + ch) if ch in "\\[]*?#!" else ch for ch in path)


def ensure_git_exclude(patterns):
    """把模式写进 .git/info/exclude（本地生效、不会提交），已存在的跳过"""
    exclude_path = os.path.join(REPO_PATH, ".git", "info", "exclude")
    os.makedirs(os.path.dirname(exclude_path), exist_ok=True)
    text = ""
    if os.path.exists(exclude_path):
        with open(exclude_path, "r", encoding="utf-8") as f:
            text = f.read()
    existing = {line.strip() for line in text.splitlines()}
    missing = [p for p in patterns if p and p not in existing]
    if not missing:
        return
    with open(exclude_path, "a", encoding="utf-8") as f:
        if text and not text.endswith("\n"):
            f.write("\n")
        for p in missing:
            f.write(p + "\n")


def stage_scraped_data():
    """暂存 scraped_data，自动排除 WAL 文件与超大文件"""
    oversize, transient = scan_upload_candidates()

    # WAL/SHM 永久忽略，超大文件也写进本地忽略，避免工作区永远是脏的
    ensure_git_exclude(["*.db-wal", "*.db-shm"])
    if oversize:
        ensure_git_exclude(["/" + _gitignore_escape(_rel_to_repo(p)) for p, _s in oversize])

    pathspecs = [
        "scraped_data",
        ":(exclude,glob)**/*.db-wal",
        ":(exclude,glob)**/*.db-shm",
    ]
    for p, _size in oversize:
        pathspecs.append(":(exclude,literal)" + _rel_to_repo(p))

    run_git_command(["add", "-A", "-f", "--"] + pathspecs, cwd=REPO_PATH)

    # 已经被跟踪的临时/超大文件，从索引里移除（本地文件保留）
    for p in [item[0] for item in oversize] + transient:
        rel = _rel_to_repo(p)
        check = run_git_command(["ls-files", "--error-unmatch", "--", rel], cwd=REPO_PATH)
        if check is not None and check.returncode == 0:
            run_git_command(["rm", "--cached", "-q", "--", rel], cwd=REPO_PATH)
            safe_print(f"[上传] 从仓库移除（本地保留）: {os.path.basename(p)}")

    if oversize:
        total = sum(size for _p, size in oversize) / 1024 / 1024
        safe_print(f"[上传] ⚠️ {len(oversize)} 个文件超过 {MAX_UPLOAD_MB} MB（共 {total:.1f} MB），只留本地不上传")
        for p, size in oversize[:5]:
            safe_print(f"    {size / 1024 / 1024:.1f} MB  {os.path.basename(p)}")
        if len(oversize) > 5:
            safe_print(f"    ... 还有 {len(oversize) - 5} 个")

    return oversize, transient


def _upload_single_commit():
    """
    单提交模式：把当前数据做成一个「孤立提交」（没有父提交），再强推覆盖 data 分支。
    效果：data 分支永远只有 1 个提交，运行多少次都不会累积历史、不会撑大仓库。
    """
    tmp_branch = "__snapshot"

    old_tree = None
    r = run_git_command(["rev-parse", f"{REPO_BRANCH}^{{tree}}"], cwd=REPO_PATH)
    if r is not None and r.returncode == 0:
        old_tree = r.stdout.strip()

    safe_print("[上传] 单提交模式：生成数据快照")
    r = run_git_command(["checkout", "--orphan", tmp_branch], cwd=REPO_PATH)
    if r is None or r.returncode != 0:
        safe_print("[上传] 创建孤立分支失败")
        if r is not None and r.stderr:
            safe_print(f"  {r.stderr.strip()}")
        return False

    stage_scraped_data()

    r = run_git_command(["write-tree"], cwd=REPO_PATH)
    new_tree = r.stdout.strip() if r is not None and r.returncode == 0 else ""
    if old_tree and new_tree and old_tree == new_tree:
        run_git_command(["checkout", "-f", REPO_BRANCH], cwd=REPO_PATH)
        safe_print("[上传] 数据没有变化，跳过")
        return True

    msg = f"数据快照 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    # --allow-empty：数据被清空后也要能提交（存在“空快照”这种合法状态）
    r = run_git_command(["commit", "--allow-empty", "-q", "-m", msg], cwd=REPO_PATH)
    if r is None or r.returncode != 0:
        safe_print("[上传] 提交失败")
        if r is not None and r.stderr:
            safe_print(f"  {r.stderr.strip()}")
        return False

    # 用这个孤立提交顶替 data 分支
    run_git_command(["branch", "-M", REPO_BRANCH], cwd=REPO_PATH)
    safe_print(f"[上传] 已生成快照: {msg}")

    result = run_git_command(["push", "-f", "origin", REPO_BRANCH], cwd=REPO_PATH, timeout=1800)
    if result is not None and result.returncode == 0:
        safe_print("[上传] ✓ 已强推（data 分支保持 1 个提交）")
        commits = run_git_command(["rev-list", "--count", REPO_BRANCH], cwd=REPO_PATH)
        if commits is not None and commits.returncode == 0:
            safe_print(f"[上传] data 分支提交数: {commits.stdout.strip()}")
        return True

    safe_print("[上传] ✗ 推送失败（本地快照已生成，可稍后重试）")
    if result is not None and result.stderr:
        safe_print(f"  {result.stderr.strip()}")
    return False


def upload_to_github(post_dirs=None):
    """
    直接提交根目录的 scraped_data。
    仓库根就是项目根（.git 在项目根），所以数据不需要任何副本。
    post_dirs 参数保留只为兼容旧调用，实际不再使用。
    """
    if not os.path.isdir(os.path.join(REPO_PATH, ".git")):
        safe_print(f"[上传] 跳过：{REPO_PATH} 不是 git 仓库")
        return False

    safe_print("\n===== 上传到 GitHub =====")
    safe_print(f"[上传] 仓库根: {REPO_PATH}")
    safe_print(f"[上传] 提交目标: {SCRAPED_DIR} → 分支 {REPO_BRANCH}")

    if SINGLE_COMMIT_HISTORY:
        return _upload_single_commit()

    # 1) 暂存（自动排除 WAL 和超大文件）
    stage_scraped_data()

    # 只看“暂存区”有没有变化（工作区里未跟踪的脚本文件不算，避免 GitHub Actions 里误判）
    staged = run_git_command(["diff", "--cached", "--quiet"], cwd=REPO_PATH)
    if staged is not None and staged.returncode == 0:
        safe_print("[上传] 没有变化，跳过提交")
        return True

    msg = f"更新爬取的帖子数据 - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    result = run_git_command(["commit", "-m", msg], cwd=REPO_PATH)
    if result is None or result.returncode != 0:
        safe_print("[上传] 提交失败")
        if result is not None and result.stderr:
            safe_print(f"  {result.stderr.strip()}")
        return False
    safe_print(f"[上传] 已提交: {msg}")

    run_git_command(["pull", "--no-rebase", "origin", REPO_BRANCH,
                     "--allow-unrelated-histories"], cwd=REPO_PATH, timeout=180)

    result = run_git_command(["push", "origin", REPO_BRANCH], cwd=REPO_PATH, timeout=300)
    if result is not None and result.returncode == 0:
        safe_print("[上传] ✓ 推送成功")
        git_mb = dir_size_mb(os.path.join(REPO_PATH, ".git"))
        if git_mb > HISTORY_WARN_MB:
            safe_print(f"[提示] .git 已增长到 {git_mb:.0f} MB，"
                       f"可运行 python tieba_auto.py --reset-history 瘦身")
        return True

    safe_print("[上传] ✗ 推送失败")
    err = (result.stderr or "") if result is not None else ""
    if err:
        safe_print(f"  {err.strip()}")
    low = err.lower()
    if "file size" in low or "gh001" in low or "exceeds" in low or "too large" in low:
        safe_print("[上传] 原因：有文件超过 GitHub 的单文件限制（50 MB 警告 / 100 MB 拒收）")
        safe_print(f"[上传] 处理：把大文件移出 scraped_data，或调小 MAX_UPLOAD_MB（当前 {MAX_UPLOAD_MB}）后重跑")
    safe_print(f"  手动推送: cd {REPO_PATH} && git push origin {REPO_BRANCH}")
    return False


# ============================================================
# 清空仓库数据
# ============================================================

def clean_remote_data(confirm=True):
    """
    ⚠️ 危险操作：清空 scraped_data 并推送。
    现在仓库根就是项目根，这里的 scraped_data 就是唯一的正本，
    删掉 = 本地数据也没了（只能从 git 历史恢复）。
    """
    if not os.path.isdir(SCRAPED_DIR):
        safe_print("[清理] 没有 scraped_data，无需清理")
        return True

    items = os.listdir(SCRAPED_DIR)
    safe_print(f"[清理] 将要删除本地正本里的 {len(items)} 个项目（不可撤销）")
    if confirm:
        answer = input("这会删除本地全部帖子数据，确认？输入 yes 继续: ").strip().lower()
        if answer != "yes":
            safe_print("[清理] 已取消")
            return False

    for item in items:
        path = os.path.join(SCRAPED_DIR, item)
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.remove(path)
            except OSError:
                pass
    safe_print(f"[清理] 已删除 {len(items)} 个项目")

    run_git_command(["add", "-A", "-f", "scraped_data"], cwd=REPO_PATH)
    run_git_command(["commit", "-m", "清空帖子数据"], cwd=REPO_PATH)
    result = run_git_command(["push", "origin", REPO_BRANCH], cwd=REPO_PATH, timeout=300)
    if result is not None and result.returncode == 0:
        safe_print("[清理] ✓ 已推送")
        return True
    safe_print("[清理] ✗ 推送失败")
    return False


# ============================================================
# 删除 git 历史（只保留当前数据）
# ============================================================

def dir_size_mb(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total / 1024 / 1024


def remove_tree_force(path):
    """删除目录，遇到只读文件（git 的 pack 文件常见）先改权限再删"""
    def _onerror(func, p, _exc):
        try:
            os.chmod(p, 0o700)
            func(p)
        except Exception:
            pass

    shutil.rmtree(path, onerror=_onerror)


def reset_git_history(confirm=True, repo_path=None):
    """
    删除 .git 并重建为「单提交」仓库，然后强推远端。
    只保留当前 scraped_data 的数据，历史全部丢弃（.git 体积从数 GB 降到几百 MB）。

    :param repo_path: 仓库根目录，默认当前项目根（便于测试）
    """
    repo = repo_path or REPO_PATH
    git_dir = os.path.join(repo, ".git")
    data_dir = os.path.join(repo, "scraped_data")

    if not os.path.isdir(data_dir):
        safe_print(f"[重置] 找不到数据目录 {data_dir}，已中止")
        return False
    if not os.path.isdir(git_dir):
        safe_print("[重置] 没有 .git，无需重置")
        return False

    def get_cfg(key):
        r = run_git_command(["config", "--get", key], cwd=repo)
        return r.stdout.strip() if r and r.returncode == 0 else ""

    url = get_cfg("remote.origin.url")
    branch = "main"
    r = run_git_command(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo)
    if r and r.returncode == 0 and r.stdout.strip():
        branch = r.stdout.strip()
    name = get_cfg("user.name") or "TiebaScraper"
    email = get_cfg("user.email") or "scraper@example.com"
    http_proxy = get_cfg("http.proxy")
    https_proxy = get_cfg("https.proxy")

    old_mb = dir_size_mb(git_dir)
    r_count = run_git_command(["rev-list", "--count", "HEAD"], cwd=repo)
    commit_count = r_count.stdout.strip() if r_count and r_count.returncode == 0 else "?"
    safe_print(f"[重置] 当前 .git 大小: {old_mb:.1f} MB，提交数: {commit_count}")
    safe_print(f"[重置] 分支: {branch}   远端: {url or '（无）'}")

    if confirm:
        safe_print("[重置] ⚠️ 这会丢弃全部 git 历史，并且强推覆盖远端")
        if input("确认？输入 yes 继续: ").strip().lower() != "yes":
            safe_print("[重置] 已取消")
            return False

    # 1) 删掉旧仓库
    remove_tree_force(git_dir)
    if os.path.isdir(git_dir):
        safe_print("[重置] 删除 .git 失败，可能被占用；请关掉 VSCode/Git 客户端后重试")
        return False

    # 2) 重建
    run_git_command(["init", "-b", branch], cwd=repo)
    run_git_command(["config", "user.name", name], cwd=repo)
    run_git_command(["config", "user.email", email], cwd=repo)
    if http_proxy:
        run_git_command(["config", "http.proxy", http_proxy], cwd=repo)
    if https_proxy:
        run_git_command(["config", "https.proxy", https_proxy], cwd=repo)

    # 3) 只跟踪 scraped_data
    os.makedirs(os.path.join(git_dir, "info"), exist_ok=True)
    with open(os.path.join(git_dir, "info", "exclude"), "w", encoding="utf-8") as f:
        f.write("/*\n!/scraped_data/\n")

    # 4) 提交
    run_git_command(["add", "-A", "-f", "scraped_data"], cwd=repo)
    result = run_git_command(
        ["commit", "-m", "初始提交：帖子数据（历史已重置）"], cwd=repo
    )
    if result is None or result.returncode != 0:
        safe_print("[重置] 提交失败")
        return False

    # 5) 强推（没有远端就到此为止）
    if url:
        run_git_command(["remote", "add", "origin", url], cwd=repo)
        result = run_git_command(
            ["push", "-f", "-u", "origin", branch], cwd=repo, timeout=1800
        )
        if result is None or result.returncode != 0:
            safe_print("[重置] ✗ 强推失败，本地仓库已重建，可稍后手动 push")
            if result is not None and result.stderr:
                safe_print(f"  {result.stderr.strip()}")
            return False
        safe_print("[重置] ✓ 已强推覆盖远端")

    new_mb = dir_size_mb(git_dir)
    safe_print(f"[重置] 完成：.git {old_mb:.1f} MB → {new_mb:.1f} MB")
    return True


# ============================================================
# 清理旧帖子
# ============================================================

def prune_posts(keep_hours=None):
    """
    删除超过 keep_hours 小时没有再被抓取的帖子目录。
    判定依据是 scrape_info.json 的 update_time（最近一次抓取时间），
    取不到就退回目录修改时间。

    默认 8 小时：配合每天 00:00 运行，等于清空前一天抓的所有帖子。

    :return: (删除数, 保留数)
    """
    if keep_hours is None:
        keep_hours = PRUNE_KEEP_HOURS
    if not os.path.isdir(SCRAPED_DIR):
        return 0, 0

    cutoff = time.time() - keep_hours * 3600
    removed = kept = 0

    for name in os.listdir(SCRAPED_DIR):
        path = os.path.join(SCRAPED_DIR, name)
        if not os.path.isdir(path):
            continue

        ts = None
        try:
            with open(os.path.join(path, "scrape_info.json"), "r", encoding="utf-8") as f:
                info = json.load(f)
            ts = info.get("update_time") or info.get("create_time")
        except Exception:
            ts = None
        if ts is None:
            try:
                ts = int(os.path.getmtime(path))
            except OSError:
                ts = 0

        if ts < cutoff:
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
        else:
            kept += 1

    return removed, kept


def run_prune(keep_hours=None, upload=True):
    """清理旧帖并把结果推上去"""
    removed, kept = prune_posts(keep_hours)
    hours = PRUNE_KEEP_HOURS if keep_hours is None else keep_hours
    safe_print(f"\n[清理] 保留最近 {hours} 小时：删除 {removed} 个，保留 {kept} 个")
    if upload and UPLOAD_TO_GITHUB:
        return upload_to_github([])
    return True


# ============================================================
# 主流程
# ============================================================

async def run_once(dry_run=False, upload=True):
    """跑一轮：遍历 FORUMS → 爬取 → 上传"""
    safe_print(f"头像模式: {ScrapeConfig.DOWNLOAD_USER_AVATAR_MODE}   "
               f"上传: {'开' if (upload and UPLOAD_TO_GITHUB) else '关'}   "
               f"正本目录: {SCRAPED_DIR}")

    all_post_dirs = []
    async with tb.Client() as client:
        for index, spec in enumerate(FORUMS, 1):
            forum_name, start, count = normalize_forum_spec(spec)
            safe_print(f"\n[进度 {index}/{len(FORUMS)}] {forum_name}吧")
            try:
                dirs = await crawl_forum(client, forum_name, start, count, dry_run=dry_run)
                all_post_dirs.extend(dirs)
            except Exception as e:
                safe_print(f"处理 {forum_name}吧 出错: {e}")
            if index < len(FORUMS):
                await asyncio.sleep(3)

    safe_print(f"\n{'=' * 52}")
    safe_print(f"本轮完成：共 {len(all_post_dirs)} 个帖子")
    safe_print(f"{'=' * 52}")

    if dry_run:
        return
    if upload and UPLOAD_TO_GITHUB:
        upload_to_github(all_post_dirs)
    else:
        safe_print("[配置] 本次不上传 GitHub")


def main():
    parser = argparse.ArgumentParser(description="贴吧爬虫一体化脚本")
    parser.add_argument("--hourly", action="store_true", help="常驻模式，按间隔循环")
    parser.add_argument("--interval", type=int, default=RUN_INTERVAL_MINUTES,
                        help=f"循环间隔分钟数（默认 {RUN_INTERVAL_MINUTES}）")
    parser.add_argument("--dry-run", action="store_true", help="只显示选中哪些帖子，不下载")
    parser.add_argument("--clean", action="store_true", help="清空帖子数据并推送（会删本地正本）")
    parser.add_argument("--prune", action="store_true",
                        help=f"清理超过 {PRUNE_KEEP_HOURS} 小时的帖子并推送")
    parser.add_argument("--prune-hours", type=int, default=PRUNE_KEEP_HOURS,
                        help=f"配合 --prune，保留最近几小时的帖子（默认 {PRUNE_KEEP_HOURS}）")
    parser.add_argument("--reset-history", action="store_true",
                        help="删除 git 历史，只保留当前数据，并强推覆盖远端")
    parser.add_argument("--no-upload", action="store_true", help="本次不上传")
    parser.add_argument("--yes", action="store_true", help="--clean / --reset-history 时跳过确认")
    args = parser.parse_args()

    if args.prune:
        ok = run_prune(keep_hours=args.prune_hours, upload=not args.no_upload)
        return 0 if ok else 1

    if args.reset_history:
        ok = reset_git_history(confirm=not args.yes)
        return 0 if ok else 1

    if args.clean:
        ok = clean_remote_data(confirm=not args.yes)
        return 0 if ok else 1

    if not args.hourly:
        asyncio.run(run_once(dry_run=args.dry_run, upload=not args.no_upload))
        return 0

    # 常驻模式
    safe_print(f"常驻模式：每 {args.interval} 分钟跑一轮，Ctrl+C 退出")
    if prevent_sleep():
        safe_print("[系统] 已阻止电脑休眠（允许关屏）")
    try:
        while True:
            started = time.time()
            asyncio.run(run_once(dry_run=args.dry_run, upload=not args.no_upload))
            elapsed = time.time() - started
            wait = max(args.interval * 60 - elapsed, 0)
            safe_print(f"\n[等待] {wait / 60:.0f} 分钟后开始下一轮（{datetime.now():%H:%M:%S}）")
            time.sleep(wait)
    except KeyboardInterrupt:
        safe_print("\n[退出] 收到 Ctrl+C")
    finally:
        allow_sleep()
    return 0


if __name__ == "__main__":
    sys.exit(main())
