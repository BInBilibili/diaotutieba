import os
import re
import uuid

import aiofiles
import aiohttp


def find_existing_file(save_dir: str, stem: str) -> str | None:
    """
    在目录中查找已存在的 <stem>.<任意后缀> 文件，返回文件名；找不到返回 None。
    用于内容寻址（按 hash 命名）时的去重：同一个 hash 只保留一份文件。
    """
    try:
        with os.scandir(save_dir) as it:
            for entry in it:
                if entry.is_file() and entry.name.startswith(stem + "."):
                    return entry.name
    except FileNotFoundError:
        pass
    return None


async def download_file_dedup(
        url, save_dir, filename_stem, extname=None, retries=3
) -> tuple[str, str]:
    """
    按内容寻址下载：同名文件（<filename_stem>.<任意后缀>）已存在时直接复用，不重复下载。

    先下载到临时文件名，再原子重命名，避免多个协程同时写同一目标时读到半截文件。

    :return: 保存的文件名和完整路径
    """
    existing = find_existing_file(save_dir, filename_stem)
    if existing:
        return existing, os.path.join(save_dir, existing)

    tmp_stem = f"{filename_stem}.tmp{uuid.uuid4().hex}"
    tmp_name, tmp_path = await download_file(url, save_dir, tmp_stem, extname, retries)

    suffix = tmp_name[len(tmp_stem) + 1:]  # 去掉 "tmp_stem."
    final_name = f"{filename_stem}.{suffix}"
    final_path = os.path.join(save_dir, final_name)

    # 并发情况下可能别的协程已经写好了同一个目标，保留先到的
    if os.path.exists(final_path):
        os.remove(tmp_path)
        return final_name, final_path

    os.replace(tmp_path, final_path)
    return final_name, final_path


async def download_file(
        url, save_dir, filename_without_extname, extname=None, retries=3
) -> tuple[str, str]:
    """
    下载文件并保存到指定目录，根据 Content-Type 设置文件扩展名。

    :param url: 文件的 URL
    :param save_dir: 保存文件的目录
    :param filename_without_extname: 文件名（不包含扩展名）
    :param extname: 扩展名（如果不指定，则根据 Content-Type 自动确定）带上.
    :param retries: 下载错误时的重试次数，默认值为3

    :return: 保存的文件名和路径
    """
    attempt = 0

    # 必须显式设超时：aiohttp 默认单个请求可挂 5 分钟，
    # 遇到慢图/失效头像会把整个爬取卡死（CI 里表现为任务卡住不结束）
    timeout = aiohttp.ClientTimeout(total=60, connect=15, sock_read=30)

    while attempt < retries:
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as response:
                    response.raise_for_status()  # 检查请求是否成功

                    if extname is None:
                        content_type = response.content_type

                        if content_type:
                            extname = content_type.split("/")[1]
                        else:
                            extname = os.path.splitext(url)[1].split("?")[0][1:]

                    filename = f"{filename_without_extname}.{extname}"
                    full_path = os.path.join(save_dir, filename)

                    os.makedirs(save_dir, exist_ok=True)
                    async with aiofiles.open(full_path, "wb") as file:
                        while True:
                            chunk = await response.content.read(8192)
                            if not chunk:
                                break
                            await file.write(chunk)

                    return filename, full_path

        except aiohttp.ClientError as e:
            attempt += 1

    raise Exception(f"Failed to download {url} after {retries} attempts")


async def delete_matching_files(directory: str, pattern: str):
    deleted_files = []  # 用于存储被删除的文件名
    regex = re.compile(pattern)

    # 遍历目录及其所有子目录
    for dir_path, _, filenames in os.walk(directory):
        for filename in filenames:
            if regex.search(filename):
                file_path = os.path.join(dir_path, filename)
                async with aiofiles.open(file_path, "rb") as f:
                    await f.close()
                os.remove(file_path)  # 删除文件
                deleted_files.append(filename)  # 记录被删除的文件路径

    return deleted_files  # 返回被删除的文件路径列表
